# copilot-agent-manager (`cam`)

A Python library for building pipelines of AI agents on the
[Microsoft Copilot SDK 2.0](https://pypi.org/project/microsoft-copilot-sdk/).
Agents, prompts, tools, skills, MCP servers and pipelines are stored and versioned in
Postgres, so the projects that use them can publish, label and roll back agents
without redeploying code.

> Status: **Phase 5 – durability**: pipelines run inline or on workers, survive crashes, pause for
> approvals and can be cancelled. Hardening (telemetry, KMS, load tests) is Phase 6. See the [roadmap](#roadmap).

## What Phase 1 gives you

- **Applications.** Each project that uses cam is an application; everything below belongs to one.
- **Prompts and skills** with immutable versions and movable labels (`prod`, `staging`, …).
- **Tools**: builtin SDK tools and your own Python functions (`@cam.tool`), registered per application.
- **Agents** with drafts, validated publishing, labels and rollback. An agent version pins the
  exact prompt and skill versions it was published with, plus its tools and sub-agents.
- **`cam apply`**: keep definitions in YAML in Git and apply them; unchanged items are left alone.
- **Postgres schema** in its own `agent_manager` schema, managed by Alembic migrations that do not
  clash with your own.

## What Phase 5 adds

- **Workers.** `am.pipelines.start(...)` queues a run; `cam worker --app my-app --import my_project.cam`
  (or `am.pipelines.worker().run(stop=event)`) claims runs with `FOR UPDATE SKIP LOCKED`, so any number
  of workers share one queue. A worker wakes on Postgres `NOTIFY` and also polls.
- **Leases and crash recovery.** Every execution holds a lease (`CAM_LEASE_S`, default 30 s, renewed every
  third). If a process dies, another worker takes the run once the lease expires:
  - finished steps and finished parallel items are not run again;
  - an interrupted step continues in the same attempt, so it does not use up a retry, and a transform
    keeps its `step_run_id` idempotency key;
  - an interrupted agent session is reopened with the SDK's `resume_session` and asked to continue,
    falling back to a new session when its state is gone.
  On SIGTERM a worker gives runs `grace_s` to finish, then hands them over at once.
- **Approval steps.** `type: approval` parks the run as `waiting` (no lease held) until
  `am.pipelines.approve(run_id, step, by=..., approved=...)` or `cam pipelines approve|reject`. They support
  `approvers`, `timeout_s` with `on_timeout`, and `on_reject: fail | continue`; later steps can branch on
  `steps.<key>.output.approved`.
- **Cancel.** `am.pipelines.cancel(run_id)` / `cam pipelines cancel`: queued and waiting runs stop at once,
  running ones within a third of the lease, with open sessions aborted.
- **OAuth refresh under load.** Concurrent sessions share one token refresh per process, and the row lock
  covers other processes. A refresh no longer holds a pooled connection while waiting for another.

```python
run_id = await am.pipelines.start("release", {"what": "v2"})        # a worker picks it up
...
await am.pipelines.approve(run_id, "review", by="lead@example.com")  # the run is queued again
result = await am.pipelines.result(run_id)
```

## What Phase 4 adds

Composition has two levels: **inside a step the model chooses** (the SDK's sub-agents), **across
steps the code chooses** (a DAG cam executes). Use steps when order, typed hand-offs, retries or
fan-out must be guaranteed.

- **Pipelines** with drafts, validated publishing, labels and rollback, like agents. A version is
  immutable; agent steps refer to agents by label (`test-planner@prod`) or pin a version (`:3`).
- **Step types**: `agent` (one session), `parallel` (one session per item of a list, with its own
  concurrency limit and fail-fast), and `transform` (your Python function, `@cam.transform`).
- **Wiring in Jinja2**: templates and expressions see `input`, `steps.<key>.output` and `run`;
  `when:` skips a step; `vars:` fills the agent's prompt variables.
- **Retries** per step (`max_attempts`, exponential `backoff_s`, `retry_on: [error, timeout, validation]`).
  A step's `output_schema` is enforced, with one repair turn before an attempt counts as failed.
- **Run records**: `pipeline_runs` and one `step_runs` row per attempt, each linked to the
  `agent_runs` it started. `cam pipelines run-show latest` prints the tree with tokens and errors.

```python
import cam
from cam import PipelineSpec, StepSpec, RetrySpec

@cam.transform("write_tests")
async def write_tests(ctx: cam.TransformContext) -> dict:
    ...  # ctx.steps["generate"] is a list of GeneratedTest dicts; ctx.step_run_id is an idempotency key
    return {"files": [...]}

qa = PipelineSpec(
    name="qa-from-issue",
    input_schema={"type": "object", "required": ["issue_key"], "properties": {"issue_key": {"type": "string"}}},
    steps=[
        StepSpec(key="context", type="agent", agent="requirements-analyst",
                 input_template="Read issue {{ input.issue_key }} and list its requirements."),
        StepSpec(key="plan", type="agent", agent="test-planner", depends_on=["context"],
                 input_template="{{ steps.context.output | tojson }}"),
        StepSpec(key="generate", type="parallel", agent="test-writer", depends_on=["plan"],
                 config={"over": "steps.plan.output.cases", "as": "case", "max_concurrency": 3},
                 input_template="Write a test for {{ case | tojson }}", output_schema=GeneratedTest,
                 retry=RetrySpec(max_attempts=2, retry_on=["validation", "timeout"])),
        StepSpec(key="write", type="transform", depends_on=["generate"], config={"fn": "write_tests"}),
    ],
)

async with cam.AgentManager.from_settings(application="qa-pipeline") as am:
    await am.pipelines.apply(qa)                      # draft + publish + move the prod label
    result = await am.pipelines.run("qa-from-issue", {"issue_key": "PROJ-1"})
    print(result.status, result.output, result.input_tokens)
```

Pipelines can also live in `cam.yaml` under `pipelines:`. From the CLI:
`cam pipelines list | show | versions | publish | label | history | run | runs | run-show`
(`cam pipelines run NAME --input '{"issue_key": "PROJ-1"}' --import my_project.transforms`).

## What Phase 3 adds

- **`am.run_agent(...)`** resolves an agent version, renders its prompts, decrypts MCP credentials,
  writes skills to a local cache and runs everything in **one Copilot SDK session**: the agent is the
  main agent and its sub-agents become the SDK's custom agents, which the SDK delegates to on its own.
- **Least privilege in the session**: the client runs in `empty` mode, every tool is listed by name,
  each sub-agent gets an explicit tool list, child-only tools are hidden from the main agent, and a
  pre-tool hook refuses any MCP call outside the calling agent's allowed tools.
- **Typed output**: pass a Pydantic model (or publish an `output_schema`); invalid JSON gets one repair turn.
- **Run records**: `agent_runs` and `run_events` store the resolved agent tree, tokens, tool calls,
  sub-agent activity and errors. Secrets are scrubbed from tool output, events and records.
- `cam agents run`, `cam runs list | show | events`, and `am.stream_agent(...)` for live events.
- `cam.testing.FakeCopilotClient` to test your agents without a model.

```python
from pydantic import BaseModel
import cam

class Plan(BaseModel):
    cases: list[str]

async with cam.AgentManager.from_settings(application="qa-pipeline") as am:   # COPILOT_GITHUB_TOKEN in env
    result = await am.run_agent("test-planner", "Plan tests for PROJ-1", output=Plan, vars={"product": "checkout"})
    print(result.status, result.data, result.subagents_used, result.tool_calls)
```

The token is a fine-grained personal access token owned by your personal account with the account
permission **Copilot Requests: Read**. Each run uses premium requests from your Copilot plan.

## What Phase 2 adds

- **MCP servers** (local or HTTP), shared across applications. Secrets are refused in their config.
- **Discovery**: cam connects to each server with the official MCP client, lists every tool and keeps a
  catalog with added, removed and changed tools (`cam mcp discover`, `cam mcp sync`).
- **Three layers of limits**: the server catalog → what each **application** may use (grant mode
  `explicit` / `read_only` / `all`, plus allow and deny rules) → what each **agent** pins at publish.
  A tool whose schema changes after approval is blocked until someone re-approves it.
- **Encrypted credentials in Postgres**: AES-256-GCM with a fresh data key per write, wrapped by a
  master key that never enters the database (`CAM_MASTER_KEYS`). Bearer, API key, basic, env and
  OAuth (client credentials, refresh token with automatic renewal). Rotation and master-key rekeying.
- **Roles**: platform admins manage servers and set a ceiling per application; application owners
  manage their own app's tools and credentials within it.

```bash
cam secrets new-key                          # put the output in CAM_MASTER_KEYS (not in Git)
cam admin bootstrap you@example.com          # first platform admin
export CAM_ACTOR=you@example.com
cam mcp add issues --transport local --command python --arg server.py
cam secrets put issues-bot --kind env --field ISSUES_API_TOKEN      # prompts, hidden
cam mcp auth bind issues issues-bot --env 'ISSUES_API_TOKEN={{ secret.ISSUES_API_TOKEN }}'
cam mcp discover issues
cam apps make-available qa-pipeline issues --ceiling read_only
cam apps mode qa-pipeline issues read_only
cam apps allow qa-pipeline issues add_comment
cam mcp tools issues --app qa-pipeline       # every tool, with the app's status and the agents using it
```

## Install

```bash
pip install "copilot-agent-manager[cli] @ git+https://github.com/TheMaster58/copilot-agent-manager"
export CAM_DSN="postgresql://user:password@localhost:5432/mydb"
cam db upgrade
```

## Quick start (YAML)

```yaml
# cam.yaml
application: qa-pipeline
tools:
  builtin: [view, grep, glob]
prompts:
  - name: code-reader
    template: "You read source code and explain behaviour. Never edit files."
    labels: [prod]
agents:
  - name: code-reader
    description: Reads application source to explain how a feature behaves
    model: gpt-5.4
    prompt: code-reader@prod
    tools: [view, grep, glob]
    labels: [prod]
```

```bash
cam apply cam.yaml            # creates the app, prompt v1, agent v1, labels
cam agents list --app qa-pipeline
cam agents show code-reader --app qa-pipeline
cam agents label code-reader prod --version 1 --app qa-pipeline   # roll back by moving a label
```

## Quick start (Python)

```python
import asyncio
import cam
from cam.specs import AgentSpec, ApplicationSpec, PromptSpec

async def main() -> None:
    async with cam.AgentManager.from_settings(application="qa-pipeline", create_application=True) as am:
        p = await am.prompts.create(PromptSpec(name="planner", template="You plan tests for {{ product }}."))
        await am.prompts.set_label("planner", "prod", version=p.version)
        await am.tools.register_builtins(["view", "grep"])
        await am.agents.save_draft(AgentSpec(
            name="planner", description="Plans tests", model="gpt-5.4",
            prompt="planner@prod", tools=["view", "grep"]))
        v = await am.agents.publish("planner", label="prod")
        print(v.name, v.version, v.status)

asyncio.run(main())
```

## Development

```bash
uv venv && . .venv/bin/activate
uv pip install -e ".[dev,local-pg]"
pytest            # starts an embedded Postgres when CAM_TEST_DSN is not set
ruff check . && mypy src
```

## Roadmap

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | Registry: applications, prompts, skills, tools, agents, labels, `cam apply` | ✅ v0.1.0 |
| 2 | MCP servers, tool discovery, app and agent tool limits, encrypted credentials | ✅ v0.2.0 |
| 3 | Runtime: run agents and sub-agents through the Copilot SDK | ✅ v0.3.0 |
| 4 | Pipelines: DAG engine, agent / parallel / transform steps, inline runs | ✅ v0.4.0 |
| 5 | Durability: workers, leases, crash recovery with `resume_session`, approvals, cancel | ✅ this release |
| 6 | Hardening: telemetry, KMS, tenant credentials, retention, load tests | next |

Each phase ships with a **Phase demo** workflow (Actions → Phase demo → Run workflow) that runs an
end-to-end scenario and writes the results to the run summary.

## License

MIT
