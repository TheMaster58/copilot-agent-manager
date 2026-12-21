# copilot-agent-manager (`cam`)

A Python library for building pipelines of AI agents on the
[Microsoft Copilot SDK 2.0](https://pypi.org/project/microsoft-copilot-sdk/).
Agents, prompts, tools, skills, MCP servers and pipelines are stored and versioned in
Postgres, so the projects that use them can publish, label and roll back agents
without redeploying code.

> Status: **all six phases of the design are implemented** (v0.6.0). See the [roadmap](#roadmap).

## What it does

- **A registry in Postgres.** Applications, prompts, skills, tools and agents, each with immutable
  versions and movable labels (`prod`, `staging`), so you publish and roll back without a deploy.
  Keep definitions in YAML in Git and `cam apply` them.
- **MCP servers with least privilege.** cam lists every tool each MCP server offers, and you limit
  them per application and again per agent. Application owners choose tools within a ceiling that
  a platform admin sets. A tool whose schema changes is held until someone approves it again, and
  an application can also hold newly discovered tools for review.
- **Credentials encrypted in Postgres.** AES-256-GCM per credential, with key-encryption keys in a
  local keyring, AWS KMS, Azure Key Vault or HashiCorp Vault. OAuth tokens refresh themselves.
  Each tenant can run on its own Copilot token.
- **Agents with sub-agents** through the Copilot SDK 2.0's own sub-agent support, with structured
  output, tool permissions enforced at runtime, and every event stored (with secrets scrubbed).
- **Pipelines.** A DAG of agent, parallel, transform and approval steps, run inline or by workers.
  Runs survive crashes (a killed worker's run continues elsewhere, reopening the SDK session with
  `resume_session`), pause for approvals, retry by failure type and can be cancelled. A worker
  only picks up runs whose transforms it has loaded.
- **Operations.** OpenTelemetry traces and metrics, retention with monthly partitions, key-rotation
  drills, and a load test of 32 concurrent sessions per process with keys rotated under traffic.
- **Testing without a model.** `cam.testing.FakeCopilotClient` scripts the Copilot SDK, so you can
  test your agents and pipelines in CI without premium requests.

## Documentation

- [Guide](docs/guide.md): every feature with examples
- [Operations](docs/operations.md): workers, scaling, retention, key rotation, KMS, telemetry, upgrades
- [Security](docs/security.md): how secrets, permissions and tool access are protected
- [Configuration](docs/configuration.md): every `CAM_*` setting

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
        p = await am.prompts.create(PromptSpec(
            name="planner", template="You plan tests for {{ product }}.",
            variables_schema={"type": "object", "properties": {"product": {"type": "string", "default": "the app"}}}))
        await am.prompts.set_label("planner", "prod", version=p.version)
        await am.tools.register_builtins(["view", "grep"])
        await am.agents.save_draft(AgentSpec(
            name="planner", description="Plans tests", model="gpt-5.4",
            prompt="planner@prod", tools=["view", "grep"]))
        v = await am.agents.publish("planner", label="prod")
        print(v.agent, v.version, v.status)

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
| 5 | Durability: workers, leases, crash recovery with `resume_session`, approvals, cancel | ✅ v0.5.0 |
| 6 | Hardening: telemetry, KMS providers, tenant Copilot tokens, retention, load test | ✅ v0.6.0 |

Each phase ships with a **Phase demo** workflow (Actions → Phase demo → Run workflow) that runs an
end-to-end scenario and writes the results to the run summary.

## License

MIT
