# Web backend (`cam-server`)

`cam-server` is a FastAPI app that puts an HTTP API in front of the library, so a web frontend
can manage agents, prompts, MCP servers and pipelines and launch and watch runs. It is built in
phases; this page describes what exists now.

| Phase | Scope | Status |
| --- | --- | --- |
| WB-1 | Skeleton: app factory, settings, probes, problem+json errors, request ids, OpenAPI contract, Docker Compose | ✅ |
| WB-2 | Sign-in through the organization's identity provider, cookie sessions, API tokens, roles | planned |
| WB-3 | Registry API: applications, agents, prompts, skills, tools, pipelines, config apply/export | planned |
| WB-4 | MCP API: servers, discovery, catalog, grants, write-only credentials | planned |
| WB-5 | Runs: queue, worker, cancel, permission decisions, live events over SSE | planned |
| WB-6 | Remote runners and the MCP gateway | planned |
| WB-7 | Hardening: rate limits, audit API, telemetry, deployment guide | planned |

## Run it

With Docker (Postgres, migrations and the API):

```bash
docker compose up --build
# API docs:  http://localhost:8000/api/docs
# Readiness: http://localhost:8000/readyz
```

Without Docker:

```bash
pip install "copilot-agent-manager[server,cli] @ git+https://github.com/TheMaster58/copilot-agent-manager"
export CAM_DSN="postgresql://user:password@localhost:5432/mydb"
cam db upgrade
cam-server api --reload          # development; add --host 0.0.0.0 to listen on all interfaces
```

In code, `create_app()` returns the FastAPI app (run it with any ASGI server):

```python
from cam_server import ServerSettings, create_app

app = create_app(ServerSettings(cors_origins=["http://localhost:5173"]))
```

`create_app()` does not connect to the database or read `CAM_DSN`; that happens when the server
starts. The API serves its own `CAM_*` settings (see [Configuration](configuration.md)) plus:

| Variable | Default | What it does |
| --- | --- | --- |
| `CAM_SERVER_HOST` | `127.0.0.1` | Interface `cam-server api` binds to (`0.0.0.0` in the Docker image) |
| `CAM_SERVER_PORT` | `8000` | Port |
| `CAM_SERVER_ROOT_PATH` | empty | Path prefix when a proxy serves the app under a sub-path, e.g. `/cam` |
| `CAM_SERVER_CORS_ORIGINS` | `[]` | JSON list of frontend origins that may call the API from another origin. Leave empty when the frontend is served from the same origin |
| `CAM_SERVER_DOCS` | `true` | Serve the interactive docs at `/api/docs` |
| `CAM_SERVER_REQUEST_ID_HEADER` | `X-Request-ID` | Header that carries the request id |
| `CAM_SERVER_READINESS_TIMEOUT_S` | `3` | How long `/readyz` waits for the database |

`CAM_AUTO_MIGRATE=true` makes the server upgrade the schema at startup. In production prefer a
separate `cam db upgrade` step (the Compose file has a `migrate` service for that).

## Probes

| Path | Meaning |
| --- | --- |
| `GET /healthz` | The process is up. Never touches the database, so use it for liveness |
| `GET /readyz` | 200 when the database answers and its schema is at the migration head this server needs; 503 otherwise. Use it for readiness and load-balancer health checks |

`/readyz` reports `{"status", "database", "migrations": {"current", "head", "up_to_date"}}` and
never includes host names or error text. After `cam db upgrade` it turns ready without a restart.

## Errors

Every error is `application/problem+json` ([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)):

```json
{
  "type": "urn:cam:problem:validation-failed",
  "title": "Validation failed",
  "status": 422,
  "detail": "agent 'test-planner' failed validation",
  "instance": "/api/v1/agents/test-planner/publish",
  "request_id": "6f1c0e5d2b7a4f0e9d3c8b1a2e4f6a7b",
  "errors": [{ "message": "model 'gpt-x' is not in CAM_ALLOWED_MODELS" }]
}
```

Switch on `type`. `request_id` matches the `X-Request-ID` response header and the server logs;
callers may send their own `X-Request-ID` (letters, digits, `.`, `_`, `:`, `-`, up to 128
characters) and it is echoed back.

| `type` | Status | Raised for |
| --- | --- | --- |
| `urn:cam:problem:invalid-request` | 422 | The request did not match the endpoint; `errors[].loc` says where, e.g. `["query", "limit"]` |
| `urn:cam:problem:validation-failed` | 422 | cam refused to save or publish; `errors[]` lists every reason |
| `urn:cam:problem:not-found` | 404 | A named application, agent, prompt, ... does not exist |
| `urn:cam:problem:already-exists` | 409 | The name is taken |
| `urn:cam:problem:immutable-version` | 409 | The version is published and can no longer change |
| `urn:cam:problem:run-busy` | 409 | Another executor holds the run |
| `urn:cam:problem:lease-lost` | 409 | The run was taken over by another executor |
| `urn:cam:problem:invalid-reference` | 400 | A reference such as `name@label` could not be parsed |
| `urn:cam:problem:forbidden` | 403 | The caller lacks the role this action needs |
| `urn:cam:problem:credential-error` | 422 | A credential could not be stored, opened or refreshed |
| `urn:cam:problem:mcp-discovery-failed` | 502 | An MCP server could not be reached or listed |
| `urn:cam:problem:schema-out-of-date` | 503 | The database needs `cam db upgrade` |
| `urn:cam:problem:bad-request` | 400 | Any other cam error |
| `about:blank` | any | Plain HTTP errors: unknown path (404), wrong method (405), and unexpected server errors (500, with no internal details) |

## OpenAPI and the frontend client

The OpenAPI 3.1 document is at `/api/openapi.json`; `cam-server openapi -o openapi.json` writes it
without a database. Every operation has a stable `operationId` of `<tag>_<function>` (for example
`health_readiness`), so a generated client keeps its method names when a path changes. Error
responses are documented with the `Problem` schema.

Generate a typed TypeScript client in the frontend project, for example:

```bash
npx openapi-typescript http://localhost:8000/api/openapi.json -o src/api/schema.d.ts
```

`tests/fixtures/openapi.json` is a snapshot of the contract. CI fails when the API changes and
the snapshot does not; after an intended change run
`cam-server openapi -o tests/fixtures/openapi.json` and regenerate the frontend client.

## Adding a router (for contributors)

Put versioned routers in `src/cam_server/api/v1/` and include them in `api/v1/__init__.py`. Give
each router one tag (it prefixes the `operationId`), keep handlers thin (call `cam.services`), and
take the database through the dependencies in `cam_server.deps`:

```python
from cam_server.deps import SessionDep

@router.get("/things")
async def list_things(session: SessionDep) -> list[Thing]:
    ...  # one transaction per request: committed on success, rolled back on any error
```

Raise cam's own exceptions (`NotFoundError`, `ValidationFailedError`, ...); the app turns them
into problems. Document other failure statuses with `responses=problem_responses(404, 409)`
from `cam_server.openapi`.
