"""Phase 3: resolving, building SDK sessions, running agents with sub-agents (fake and real SDK)."""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import text

from cam import AgentManager, ToolContext, ToolRegistry
from cam.runtime.resolver import RunPreconditionError
from cam.sdk.builder import describe
from cam.specs import (
    AgentSpec,
    CredentialSpec,
    McpAuthBinding,
    McpBinding,
    McpServerSpec,
    PromptSpec,
    SubAgentRef,
)
from cam.testing.fakes import FakeCopilotClient, FakeSession

SERVER_SCRIPT = str(Path(__file__).resolve().parent.parent / "examples" / "mcp" / "issues_server.py")
TOKEN = "demo-runtime-" + "z" * 20


class RepoFile(BaseModel):
    path: str


class CaseOut(BaseModel):
    title: str


class PlanOut(BaseModel):
    cases: list[CaseOut]


SEEN_CONTEXTS: list[ToolContext] = []


async def read_repo_file(params: RepoFile, ctx: ToolContext) -> str:
    SEEN_CONTEXTS.append(ctx)
    return f"contents of {params.path} (token {TOKEN} leaked on purpose)"


async def setup_agents(am: AgentManager, registry: ToolRegistry) -> str:
    """test-planner (root, MCP issues tools) with sub-agent code-reader (custom tool + builtin)."""
    registry.register(read_repo_file, description="Read a file from the repo")
    await am.tools.sync_registry(registry)
    await am.tools.register_builtins(["view", "grep"])

    server = f"issues_{uuid.uuid4().hex[:6]}"
    await am.admin.upsert_server(
        McpServerSpec(
            name=server, transport="local", command=sys.executable, args=[SERVER_SCRIPT], timeout_ms=20_000
        )
    )
    cred = server.replace("_", "-")
    await am.admin.put_credential(CredentialSpec(name=cred, kind="env", secret={"ISSUES_API_TOKEN": TOKEN}))
    await am.admin.bind_auth(
        McpAuthBinding(
            server=server,
            credential=cred,
            injection={"env": {"ISSUES_API_TOKEN": "{{ secret.ISSUES_API_TOKEN }}"}},
        )
    )
    await am.admin.discover(server)
    await am.admin.make_available(am.application_name, server, ceiling_mode="read_only", mode="read_only")

    for name, template in [
        ("reader", "You read code for {{ product }}."),
        ("planner", "You plan tests for {{ product }}. Run {{ run.id }}."),
    ]:
        await am.prompts.create(
            PromptSpec(
                name=name,
                template=template,
                variables_schema={
                    "type": "object",
                    "properties": {"product": {"type": "string", "default": "the app"}},
                },
            )
        )
        await am.prompts.set_label(name, "prod", version=1)

    await am.agents.save_draft(
        AgentSpec(
            name="code-reader",
            description="Reads application source",
            model="gpt-5-mini",
            prompt="reader@prod",
            tools=["read_repo_file", "view"],
        )
    )
    await am.agents.publish("code-reader", label="prod")
    await am.agents.save_draft(
        AgentSpec(
            name="test-planner",
            description="Plans tests",
            model="gpt-5-mini",
            prompt="planner@prod",
            mcp_servers=[
                McpBinding(server=server, tools=["get_issue", "search_issues"], required=["get_issue"])
            ],
            subagents=[SubAgentRef(agent="code-reader@prod")],
            output_schema=PlanOut.model_json_schema(),
        )
    )
    await am.agents.publish("test-planner", label="prod")
    return server


def use_fake(am: AgentManager, script: Any) -> FakeCopilotClient:
    fake = FakeCopilotClient(script)
    am.clients._factory = lambda: fake
    am.clients._client = None
    return fake


async def test_session_config_shape(admin_am: AgentManager, registry: ToolRegistry) -> None:
    am = admin_am
    server = await setup_agents(am, registry)
    captured: dict[str, Any] = {}

    async def script(session: FakeSession, prompt: str) -> str:
        captured.update(session.kwargs)
        return '{"cases": [{"title": "t"}]}'

    use_fake(am, script)
    result = await am.run_agent("test-planner", "Plan tests for PROJ-1", vars={"product": "checkout"})
    assert result.ok, result.error

    k = describe(captured)
    assert k["model"] == "gpt-5-mini"
    assert k["session_id"] == f"cam-{result.run_id}"
    assert k["system_message"]["mode"] == "replace"
    assert k["system_message"]["content"] == f"You plan tests for checkout. Run {result.run_id}."
    assert set(k["tools"]["available_tools"]) == {
        "custom:read_repo_file",
        "builtin:view",
        f"mcp:{server}-get_issue",
        f"mcp:{server}-search_issues",
        "builtin:task",
        "builtin:read_agent",
        "builtin:list_agents",
    }
    assert k["tools"]["definitions"] == ["<tool read_repo_file>"]
    child = k["agents"]["definitions"][0]
    assert child["name"] == "code-reader" and child["tools"] == ["read_repo_file", "view"]
    assert child["prompt"] == "You read code for checkout."
    assert k["agents"]["default"] == {"excluded_tools": ["read_repo_file", "view"]}
    srv = k["mcp"]["servers"][server]
    assert srv["tools"] == ["get_issue", "search_issues"] and srv["env"] == ["ISSUES_API_TOKEN"]
    # The real config carries the decrypted token; describe() hides it.
    assert captured["mcp"]["servers"][server]["env"]["ISSUES_API_TOKEN"] == TOKEN
    assert set(k["hooks"]["handlers"]) == {"on_pre_tool_use", "on_post_tool_use"}


async def test_run_with_subagent_tools_scope_and_no_secrets(
    admin_am: AgentManager, registry: ToolRegistry
) -> None:
    am = admin_am
    server = await setup_agents(am, registry)
    SEEN_CONTEXTS.clear()

    async def script(session: FakeSession, prompt: str) -> str:
        await session.call_tool(f"{server}-get_issue", {"key": "PROJ-1"})
        child = session.start_subagent("code-reader")
        out = await session.call_tool("read_repo_file", {"path": "src/login.py"}, agent_id=child)
        assert out is not None and TOKEN not in out  # scrubbed before the model sees it
        # The sub-agent may not use the parent's MCP tools, and nobody may use a tool that was never granted.
        assert await session.call_tool(f"{server}-get_issue", {"key": "PROJ-2"}, agent_id=child) is None
        assert await session.call_tool(f"{server}-delete_issue", {"key": "PROJ-1"}) is None
        session.usage(1000, 200, agent_id=child)
        session.finish_subagent(child, "code-reader", total_tokens=1200)
        session.usage(500, 100)
        return '```json\n{"cases": [{"title": "empty password is rejected"}]}\n```'

    fake = use_fake(am, script)
    result = await am.run_agent("test-planner", "Plan tests for PROJ-1", output=PlanOut, tenant_id="acme")

    assert result.ok, result.error
    assert isinstance(result.data, PlanOut) and result.data.cases[0].title == "empty password is rejected"
    assert result.subagents_used == ("code-reader",)
    assert (result.input_tokens, result.output_tokens) == (1500, 300)
    assert SEEN_CONTEXTS[0].agent_name == "code-reader" and SEEN_CONTEXTS[0].tenant_id == "acme"
    assert [c.allowed for c in fake.sessions[0].calls] == [True, True, False, False]
    assert fake.sessions[0].disconnected

    run = await am.runs.get(result.run_id)
    assert run.status == "succeeded" and run.output_json == {
        "cases": [{"title": "empty password is rejected"}]
    }
    assert run.resolved_spec["children"][0]["agent"] == "code-reader"
    events = await am.runs.events(result.run_id)
    types = [e["type"] for e in events]
    assert "subagent.started" in types and types.count("cam.mcp_scope_denied") == 2
    assert {e["agent"] for e in events if e["type"] == "tool.execution_start"} == {
        "test-planner",
        "code-reader",
    }

    async with am.db.transaction() as s:
        rows = (
            await s.execute(text("SELECT r::text FROM agent_runs r WHERE id = :id"), {"id": result.run_id})
        ).all()
        rows += (
            await s.execute(
                text("SELECT e::text FROM run_events e WHERE agent_run_id = :id"), {"id": result.run_id}
            )
        ).all()
    assert rows and not any(TOKEN in r[0] for r in rows)


async def test_output_repair_turn(admin_am: AgentManager, registry: ToolRegistry) -> None:
    am = admin_am
    await setup_agents(am, registry)
    answers = iter(["not json at all", '{"cases": []}'])

    async def script(session: FakeSession, prompt: str) -> str:
        return next(answers)

    fake = use_fake(am, script)
    result = await am.run_agent("test-planner", "Plan", output=PlanOut)
    assert result.ok and result.data == PlanOut(cases=[])
    assert "failed validation" in fake.sessions[0].prompts[1]

    answers = iter(["nope", "still nope"])
    failed = await am.run_agent("test-planner", "Plan", output=PlanOut)
    assert not failed.ok and "did not match the schema" in (failed.error or "")
    assert (await am.runs.get(failed.run_id)).status == "failed"


async def test_revoked_required_tool_stops_the_run(admin_am: AgentManager, registry: ToolRegistry) -> None:
    am = admin_am
    server = await setup_agents(am, registry)
    await am.admin.deny_tools(am.application_name, server, ["get_issue"])
    use_fake(am, lambda s, p: None)  # never reached
    with pytest.raises(RunPreconditionError, match="get_issue is denied"):
        await am.run_agent("test-planner", "Plan")

    # An optional tool that was revoked is just left out, and the run says so.
    await am.admin.clear_tools(am.application_name, server, ["get_issue"])
    await am.admin.deny_tools(am.application_name, server, ["search_issues"])

    async def script(session: FakeSession, prompt: str) -> str:
        return json.dumps({"cases": []})

    fake = use_fake(am, script)
    result = await am.run_agent("test-planner", "Plan")
    assert result.ok and result.dropped_tools == {"test-planner": {f"{server}-search_issues": "denied"}}
    assert fake.sessions[0].kwargs["mcp"]["servers"][server]["tools"] == ["get_issue"]


async def test_stream_agent_yields_events(admin_am: AgentManager, registry: ToolRegistry) -> None:
    am = admin_am
    await setup_agents(am, registry)

    async def script(session: FakeSession, prompt: str) -> str:
        session.emit("assistant.message_delta", {"delta_content": "par"})
        return '{"cases": []}'

    use_fake(am, script)
    seen = [ev.type async for ev in am.stream_agent("test-planner", "Plan")]
    assert "assistant.message_delta" in seen and seen[-1] == "cam.run_finished"


@pytest.mark.sdk
async def test_real_sdk_accepts_the_session_config(
    admin_am: AgentManager, registry: ToolRegistry, tmp_path: Path
) -> None:
    """Builds the real kwargs and passes them to the real Copilot runtime (no model call)."""
    pytest.importorskip("copilot")
    am = admin_am
    await setup_agents(am, registry)
    am.settings.sdk_home = str(tmp_path / "sdk")
    created: list[Any] = []

    async def script(session: FakeSession, prompt: str) -> str:
        real = await am.clients._real.create_session(**session.kwargs)  # type: ignore[attr-defined]
        created.append(real)
        caps = await real.rpc.skills.list()
        await real.disconnect()
        return json.dumps({"cases": [], "skills": [s.name for s in caps.skills]})

    from cam.sdk.client import _default_factory

    real_client = _default_factory(am.settings)
    try:
        await real_client.start()
    except Exception as exc:  # pragma: no cover - runtime unavailable on this machine
        pytest.skip(f"Copilot runtime unavailable: {exc}")
    am.clients._real = real_client  # type: ignore[attr-defined]
    use_fake(am, script)
    try:
        result = await am.run_agent("test-planner", "Plan")
    finally:
        await real_client.stop()
    assert result.ok, result.error
    assert created
