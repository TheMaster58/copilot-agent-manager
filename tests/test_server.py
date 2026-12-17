"""cam-server (WB-1): app factory, probes, problem+json errors, request ids, OpenAPI contract."""

from __future__ import annotations

import io
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, redirect_stdout
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from sqlalchemy import text

from cam import CamSettings
from cam.db import migrate
from cam.errors import (
    AlreadyExistsError,
    CamError,
    DiscoveryError,
    ImmutableVersionError,
    InvalidRefError,
    NotAuthorizedError,
    NotFoundError,
    SchemaOutOfDateError,
    ValidationFailedError,
)
from cam.pipeline import RunBusyError
from cam_server import ServerSettings, create_app
from cam_server.__main__ import main as server_main
from cam_server.deps import SessionDep
from tests.conftest import _create_db

SNAPSHOT = Path(__file__).parent / "fixtures" / "openapi.json"
PROBLEM = "application/problem+json"


@asynccontextmanager
async def serve(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """Run the app's lifespan and talk to it in-process."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://cam.test") as client:
            yield client


@pytest.fixture
async def client(dsn: str) -> AsyncIterator[httpx.AsyncClient]:
    async with serve(create_app(ServerSettings(), cam_settings=CamSettings(dsn=dsn))) as c:
        yield c


# --- probes -------------------------------------------------------------------------------


async def test_liveness_does_not_need_the_database() -> None:
    app = create_app(ServerSettings(), cam_settings=CamSettings(dsn="postgresql://nobody@127.0.0.1:1/none"))
    async with serve(app) as c:
        r = await c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_ready_when_schema_is_at_head(client: httpx.AsyncClient) -> None:
    r = await client.get("/readyz")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ready"
    assert body["database"] == "ok"
    assert body["migrations"] == {
        "current": migrate.head_revision(),
        "head": migrate.head_revision(),
        "up_to_date": True,
    }


async def test_not_ready_until_migrated_then_ready_without_restart(admin_dsn: str) -> None:
    url = await _create_db(admin_dsn, f"cam_srv_{uuid.uuid4().hex[:8]}")
    async with serve(create_app(ServerSettings(), cam_settings=CamSettings(dsn=url))) as c:
        r = await c.get("/readyz")
        assert r.status_code == 503
        assert r.json()["status"] == "not_ready"
        assert r.json()["migrations"]["current"] is None
        await migrate.upgrade(url)
        r = await c.get("/readyz")
        assert r.status_code == 200
        assert r.json()["migrations"]["up_to_date"] is True


async def test_auto_migrate_upgrades_at_startup(admin_dsn: str) -> None:
    url = await _create_db(admin_dsn, f"cam_srv_{uuid.uuid4().hex[:8]}")
    app = create_app(ServerSettings(), cam_settings=CamSettings(dsn=url, auto_migrate=True))
    async with serve(app) as c:
        r = await c.get("/readyz")
    assert r.status_code == 200
    assert await migrate.current(url) == migrate.head_revision()


async def test_not_ready_when_database_unreachable() -> None:
    app = create_app(
        ServerSettings(readiness_timeout_s=2),
        cam_settings=CamSettings(dsn="postgresql://nobody:secret@127.0.0.1:1/none"),
    )
    async with serve(app) as c:
        r = await c.get("/readyz")
    assert r.status_code == 503
    assert r.json() == {"status": "not_ready", "database": "unreachable", "migrations": None}
    assert "secret" not in r.text and "127.0.0.1" not in r.text


async def test_meta(client: httpx.AsyncClient) -> None:
    import cam

    r = await client.get("/api/v1/meta")
    assert r.status_code == 200
    assert r.json() == {
        "service": "cam-server",
        "version": cam.__version__,
        "api_version": "v1",
        "schema_head": migrate.head_revision(),
    }


# --- database dependency ------------------------------------------------------------------


async def test_session_dependency_uses_cam_schema_and_rolls_back_on_error(dsn: str) -> None:
    app = create_app(ServerSettings(), cam_settings=CamSettings(dsn=dsn))
    probe = APIRouter()
    table = f"wb1_probe_{uuid.uuid4().hex[:8]}"

    @probe.get("/_t/schema")
    async def schema(session: SessionDep) -> dict[str, Any]:
        return {"schema": (await session.execute(text("SELECT current_schema()"))).scalar_one()}

    @probe.post("/_t/write-then-fail")
    async def write_then_fail(session: SessionDep) -> None:
        await session.execute(text(f"CREATE TABLE public.{table} (id int)"))
        raise NotFoundError("thing", "x")

    app.include_router(probe)
    async with serve(app) as c:
        assert (await c.get("/_t/schema")).json() == {"schema": "agent_manager"}
        assert (await c.post("/_t/write-then-fail")).status_code == 404
        db = app.state.db
        async with db.engine.connect() as conn:
            exists = await conn.scalar(text("SELECT to_regclass(:t)"), {"t": f"public.{table}"})
    assert exists is None, "the request's transaction should have been rolled back"


# --- problem+json errors --------------------------------------------------------------------


ERRORS: list[tuple[Callable[[], Exception], int, str]] = [
    (lambda: NotFoundError("agent", "ghost"), 404, "urn:cam:problem:not-found"),
    (lambda: AlreadyExistsError("agent", "dup"), 409, "urn:cam:problem:already-exists"),
    (lambda: ImmutableVersionError("v3 is published"), 409, "urn:cam:problem:immutable-version"),
    (lambda: InvalidRefError("bad ref 'a@'"), 400, "urn:cam:problem:invalid-reference"),
    (lambda: NotAuthorizedError("needs owner"), 403, "urn:cam:problem:forbidden"),
    (lambda: DiscoveryError("timed out"), 502, "urn:cam:problem:mcp-discovery-failed"),
    (lambda: RunBusyError("busy"), 409, "urn:cam:problem:run-busy"),
    (lambda: SchemaOutOfDateError("behind"), 503, "urn:cam:problem:schema-out-of-date"),
    (lambda: CamError("something odd"), 400, "urn:cam:problem:bad-request"),
]


@pytest.fixture
def failing_app(dsn: str) -> FastAPI:
    app = create_app(ServerSettings(), cam_settings=CamSettings(dsn=dsn))
    r = APIRouter()

    @r.get("/_t/raise/{index}")
    async def raise_(index: int) -> None:
        raise ERRORS[index][0]()

    @r.get("/_t/invalid")
    async def invalid() -> None:
        raise ValidationFailedError("agent 'x'", ["model is not allowed", "prompt is missing"])

    @r.get("/_t/boom")
    async def boom() -> None:
        raise RuntimeError("database password is hunter2")

    @r.get("/_t/params")
    async def params(limit: int, name: str) -> dict[str, Any]:
        return {"limit": limit, "name": name}

    app.include_router(r)
    return app


@pytest.mark.parametrize("index", range(len(ERRORS)))
async def test_cam_errors_become_problems(failing_app: FastAPI, index: int) -> None:
    _, status, type_ = ERRORS[index]
    async with serve(failing_app) as c:
        r = await c.get(f"/_t/raise/{index}")
    assert r.status_code == status
    assert r.headers["content-type"] == PROBLEM
    body = r.json()
    assert body["type"] == type_
    assert body["status"] == status
    assert body["title"]
    assert body["detail"]
    assert body["instance"] == f"/_t/raise/{index}"
    assert body["request_id"] == r.headers["x-request-id"]


async def test_validation_failed_lists_each_problem(failing_app: FastAPI) -> None:
    async with serve(failing_app) as c:
        r = await c.get("/_t/invalid")
    assert r.status_code == 422
    body = r.json()
    assert body["type"] == "urn:cam:problem:validation-failed"
    assert body["detail"] == "agent 'x' failed validation"
    assert [e["message"] for e in body["errors"]] == ["model is not allowed", "prompt is missing"]


async def test_request_validation_is_a_problem(failing_app: FastAPI) -> None:
    async with serve(failing_app) as c:
        r = await c.get("/_t/params", params={"limit": "lots"})
    assert r.status_code == 422
    assert r.headers["content-type"] == PROBLEM
    body = r.json()
    assert body["type"] == "urn:cam:problem:invalid-request"
    by_loc = {tuple(e["loc"]): e for e in body["errors"]}
    assert by_loc[("query", "limit")]["type"] == "int_parsing"
    assert by_loc[("query", "name")]["type"] == "missing"


async def test_unknown_path_and_wrong_method_are_problems(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/nope")
    assert r.status_code == 404
    assert r.headers["content-type"] == PROBLEM
    assert r.json()["type"] == "about:blank"
    assert r.json()["title"] == "Not Found"

    r = await client.post("/healthz")
    assert r.status_code == 405
    assert r.headers["content-type"] == PROBLEM
    assert r.headers["allow"] == "GET"


async def test_unexpected_errors_hide_details_but_keep_the_request_id(
    failing_app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    async with serve(failing_app) as c:
        r = await c.get("/_t/boom", headers={"X-Request-ID": "trace-123"})
    assert r.status_code == 500
    assert r.headers["content-type"] == PROBLEM
    assert r.headers["x-request-id"] == "trace-123"
    assert r.json()["request_id"] == "trace-123"
    assert "hunter2" not in r.text
    assert any("trace-123" in rec.getMessage() for rec in caplog.records)


# --- request ids and CORS -------------------------------------------------------------------


async def test_request_id_is_generated_or_echoed(client: httpx.AsyncClient) -> None:
    r = await client.get("/healthz")
    assert len(r.headers["x-request-id"]) == 32

    r = await client.get("/healthz", headers={"X-Request-ID": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123"

    # Unsafe values (spaces, markup, too long) are replaced, so they never reach logs or responses.
    for unsafe in ["bad id<x>", "x" * 200]:
        r = await client.get("/healthz", headers={"X-Request-ID": unsafe})
        assert r.headers["x-request-id"] != unsafe
        assert len(r.headers["x-request-id"]) == 32


async def test_cors_only_for_configured_origins(dsn: str) -> None:
    app = create_app(
        ServerSettings(cors_origins=["http://localhost:5173"]), cam_settings=CamSettings(dsn=dsn)
    )
    preflight = {"Access-Control-Request-Method": "POST"}
    async with serve(app) as c:
        ok = await c.options("/api/v1/meta", headers={"Origin": "http://localhost:5173", **preflight})
        bad = await c.options("/api/v1/meta", headers={"Origin": "https://evil.example", **preflight})
        get = await c.get("/api/v1/meta", headers={"Origin": "http://localhost:5173"})
    assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert ok.headers["access-control-allow-credentials"] == "true"
    assert "access-control-allow-origin" not in bad.headers
    assert "x-request-id" in get.headers["access-control-expose-headers"].lower()


async def test_no_cors_headers_by_default(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/meta", headers={"Origin": "http://localhost:5173"})
    assert "access-control-allow-origin" not in r.headers


# --- OpenAPI contract -----------------------------------------------------------------------


def _normalised(schema: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(schema))
    out["info"]["version"] = "<version>"
    return out


def test_openapi_matches_snapshot() -> None:
    schema = create_app(ServerSettings()).openapi()
    assert SNAPSHOT.exists(), "run: cam-server openapi -o tests/fixtures/openapi.json"
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert _normalised(schema) == _normalised(expected), (
        "The API contract changed. If that is intended, update the snapshot with "
        "`cam-server openapi -o tests/fixtures/openapi.json` and regenerate the frontend client."
    )


def test_operation_ids_are_stable_and_unique() -> None:
    schema = create_app(ServerSettings()).openapi()
    ids = [op["operationId"] for item in schema["paths"].values() for op in item.values()]
    assert len(ids) == len(set(ids))
    assert {"health_liveness", "health_readiness", "meta_server_info"} <= set(ids)


def test_openapi_documents_problems_not_fastapi_validation_errors(failing_app: FastAPI) -> None:
    schema = failing_app.openapi()
    resp = schema["paths"]["/_t/params"]["get"]["responses"]["422"]
    assert resp["content"] == {PROBLEM: {"schema": {"$ref": "#/components/schemas/Problem"}}}
    meta500 = schema["paths"]["/api/v1/meta"]["get"]["responses"]["500"]
    assert list(meta500["content"]) == [PROBLEM]
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    assert "Problem" in schema["components"]["schemas"]


def test_docs_can_be_turned_off() -> None:
    assert create_app(ServerSettings(docs=False)).docs_url is None
    assert create_app(ServerSettings()).docs_url == "/api/docs"


def test_cli_prints_openapi_without_a_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CAM_DSN", raising=False)
    out = io.StringIO()
    with redirect_stdout(out):
        assert server_main(["openapi"]) == 0
    assert json.loads(out.getvalue())["info"]["title"] == "cam-server"
