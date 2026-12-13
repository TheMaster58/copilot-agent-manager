"""End-to-end demo for a delivery phase. Writes a Markdown report.

    python scripts/phase_demo.py --phase 1 [--dsn postgresql://...] [--report demo.md]

In GitHub Actions the report goes to the run summary ($GITHUB_STEP_SUMMARY), so it
can be read on a phone. The script exits non-zero if any check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import traceback
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import text

from cam import AgentManager, CamSettings, ToolRegistry, ValidationFailedError
from cam.apply import ApplyReport, apply_definitions
from cam.db import migrate
from cam.specs import AgentSpec

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples" / "qa"


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.checks: list[tuple[str, bool]] = []

    def h(self, text_: str) -> None:
        self.lines += ["", f"### {text_}", ""]

    def p(self, text_: str) -> None:
        self.lines += [text_, ""]

    def table(self, header: list[str], rows: list[list[Any]]) -> None:
        self.lines.append("")
        self.lines.append("| " + " | ".join(header) + " |")
        self.lines.append("|" + "---|" * len(header))
        for r in rows:
            self.lines.append(
                "| " + " | ".join("" if v is None else str(v).replace("|", "\\|") for v in r) + " |"
            )
        self.lines.append("")

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, ok))
        self.lines.append(f"- {'✅' if ok else '❌'} {name}{f' — {detail}' if detail else ''}")

    def render(self, title: str) -> str:
        passed = sum(ok for _, ok in self.checks)
        head = [f"## {title}", "", f"**{passed}/{len(self.checks)} checks passed**", ""]
        return "\n".join(head + self.lines) + "\n"


def changes_table(r: Report, rep: ApplyReport) -> None:
    r.table(
        ["kind", "name", "action", "version", "detail"],
        [[c.kind, c.name, c.action, c.version, c.detail] for c in rep.changes],
    )


async def phase1(dsn: str, r: Report) -> None:
    settings = CamSettings(dsn=dsn)

    r.h("1. Install the schema")
    await migrate.upgrade(dsn)
    current = await migrate.current(dsn)
    r.check("migrations applied", current == migrate.head_revision(), f"revision `{current}`")

    r.h("2. Apply the example definitions (examples/qa/v1)")
    rep = await apply_definitions(EXAMPLES / "v1", settings=settings, actor="phase-demo")
    changes_table(r, rep)
    r.check(
        "agents created",
        {c.name for c in rep.changes if c.kind == "agent"} == {"code-reader", "test-planner"},
    )

    r.h("3. Apply the same file again")
    again = await apply_definitions(EXAMPLES / "v1", settings=settings, actor="phase-demo")
    r.check("second apply changes nothing", not again.changed)

    r.h("4. Apply the second revision (examples/qa/v2)")
    v2 = await apply_definitions(EXAMPLES / "v2", settings=settings, actor="phase-demo")
    changes_table(r, v2)

    async with AgentManager.from_settings(settings, application="qa-pipeline", registry=ToolRegistry()) as am:
        reader = await am.agents.versions("code-reader")
        planner = await am.agents.versions("test-planner")
        r.table(
            ["agent", "version", "status", "model", "prompt", "labels"],
            [
                [
                    v.agent,
                    v.version,
                    v.status,
                    v.model,
                    f"{v.prompt} v{v.prompt_version}",
                    ", ".join(v.labels),
                ]
                for v in reader + planner
            ],
        )
        r.check(
            "code-reader got v2 with the new model",
            reader[-1].version == 2 and reader[-1].model == "gpt-5.4-mini",
        )
        r.check(
            "test-planner got v2 pinned to prompt v2",
            planner[-1].version == 2 and planner[-1].prompt_version == 2,
        )
        r.check("prod label moved to v2", (await am.agents.get("code-reader@prod")).version == 2)

        r.h("5. Roll back code-reader by moving the prod label")
        await am.agents.set_label(
            "code-reader", "prod", version=1, actor="phase-demo", reason="demo rollback"
        )
        r.check("prod points at v1 again", (await am.agents.get("code-reader")).version == 1)
        hist = await am.agents.label_history("code-reader")
        r.table(
            ["label", "from", "to", "by", "reason"],
            [[h["label"], h["from_version"], h["to_version"], h["moved_by"], h["reason"]] for h in hist],
        )

        r.h("6. Publishing is validated")
        try:
            await am.agents.save_draft(
                AgentSpec(
                    name="broken",
                    description="x",
                    model="gpt-5.4",
                    prompt="nope@prod",
                    tools=["no_such_tool"],
                )
            )
            r.check("invalid agent refused", False, "draft was accepted")
        except ValidationFailedError as exc:
            r.p("Refused with:\n" + "\n".join(f"- {p}" for p in exc.problems))
            r.check("invalid agent refused", len(exc.problems) == 2, f"{len(exc.problems)} problems reported")

        r.h("7. Published versions are frozen by the database")
        frozen = False
        try:
            async with am.db.transaction() as s:
                await s.execute(
                    text("UPDATE agent_versions SET model = 'tampered' WHERE status = 'published'")
                )
        except Exception as exc:
            frozen = "cannot be changed" in str(exc)
            r.p(f"Postgres said: `{str(exc).splitlines()[0][:160]}`")
        r.check("direct UPDATE of a published version is refused", frozen)


async def phase2(dsn: str, r: Report) -> None:
    import base64
    import secrets as pysecrets

    from cam import LocalKeyring, NotAuthorizedError, generate_key
    from cam.manager import open_admin
    from cam.specs import CredentialSpec, McpAuthBinding, McpBinding, McpServerSpec, PromptSpec

    settings = CamSettings(dsn=dsn)
    admin_actor, owner_actor = "platform-admin@demo", "qa-owner@demo"
    key_v1 = generate_key()
    keys = LocalKeyring.from_string(f"v1:{key_v1}")
    token = "demo-" + pysecrets.token_hex(12)
    script = str(ROOT / "examples" / "mcp" / "issues_server.py")

    def server(variant: str) -> McpServerSpec:
        return McpServerSpec(
            name="issues",
            transport="local",
            command=sys.executable,
            args=[script],
            env={"ISSUES_VARIANT": variant},
            description="Demo issue tracker",
            timeout_ms=30_000,
        )

    def statuses(tools: list[Any]) -> dict[str, str]:
        return {t.name: t.app_status for t in tools}

    r.h("1. Schema and the Phase 1 example")
    await migrate.upgrade(dsn)
    r.check(
        "migrations applied",
        await migrate.current(dsn) == migrate.head_revision(),
        f"revision `{await migrate.current(dsn)}`",
    )
    await apply_definitions(EXAMPLES / "v1", settings=settings, actor="phase-demo")
    async with open_admin(settings, actor=admin_actor, key_provider=keys) as admin:
        if not await admin.bootstrap():
            from cam.db.engine import Database
            from cam.services.roles import RoleService

            db = Database(dsn)
            await RoleService(db).grant(admin_actor, "platform_admin", None, actor="phase-demo")
            await db.dispose()
        r.p(f"`{admin_actor}` is the platform admin.")

        r.h("2. Register an MCP server and discover its tools")
        await admin.upsert_server(server("1"))
        try:
            await admin.discover("issues")
            r.check("discovery fails while no credential is bound", False)
        except Exception as exc:
            r.check("discovery fails while no credential is bound", True, f"`{str(exc)[:110]}`")

        await admin.put_credential(
            CredentialSpec(name="issues-bot", kind="env", secret={"ISSUES_API_TOKEN": token})
        )
        await admin.bind_auth(
            McpAuthBinding(
                server="issues",
                credential="issues-bot",
                injection={"env": {"ISSUES_API_TOKEN": "{{ secret.ISSUES_API_TOKEN }}"}},
            )
        )
        rep = await admin.discover("issues")
        r.check(
            "discovery with the encrypted credential finds 4 tools",
            rep.total_active == 4,
            ", ".join(rep.added),
        )

    r.h("3. The credential is stored only as ciphertext")
    async with AgentManager(
        settings, application="qa-pipeline", actor=admin_actor, key_provider=keys, registry=ToolRegistry()
    ) as am:
        async with am.db.transaction() as s:
            row = (
                (await s.execute(text("SELECT * FROM credentials WHERE name = 'issues-bot'")))
                .mappings()
                .one()
            )
        raw = b"".join(v if isinstance(v, bytes) else str(v).encode() for v in row.values())
        r.table(
            ["column", "value"],
            [
                ["kind", row["kind"]],
                ["kek_id", row["kek_id"]],
                ["ciphertext", f"{len(row['ciphertext'])} bytes"],
                ["nonce", f"{len(row['nonce'])} bytes"],
                ["fingerprint", row["fingerprint"]],
                ["public_meta", row["public_meta"]],
            ],
        )
        r.check("the token appears nowhere in the stored row", token.encode() not in raw)

        r.h("4. Make the server available to qa-pipeline, with limits")
        await am.admin.make_available(
            "qa-pipeline", "issues", ceiling_mode="read_only", owner_can_bind_credentials=True
        )
        await am.admin.grant_role(owner_actor, "app_owner", "qa-pipeline")
        r.p(f"Ceiling `read_only`; `{owner_actor}` owns qa-pipeline.")

    async with AgentManager(
        settings, application="qa-pipeline", actor=owner_actor, key_provider=keys, registry=ToolRegistry()
    ) as owner:
        await owner.admin.set_mode("qa-pipeline", "issues", "read_only")
        await owner.admin.allow_tools("qa-pipeline", "issues", ["add_comment"], note="triager posts findings")
        await owner.admin.deny_tools("qa-pipeline", "issues", ["delete_issue"])
        try:
            await owner.admin.set_mode("qa-pipeline", "issues", "all")
            r.check("owner cannot go above the ceiling", False)
        except ValidationFailedError:
            r.check("owner cannot go above the ceiling", True)
        try:
            await owner.admin.make_available("billing", "issues")
            r.check("owner cannot make servers available", False)
        except NotAuthorizedError:
            r.check("owner cannot make servers available", True)

        tools = await owner.mcp.list_tools("issues")
        r.table(
            ["tool", "read-only", "destructive", "qa-pipeline status"],
            [[t.name, t.read_only, t.destructive, t.app_status] for t in tools],
        )
        r.check(
            "statuses match the grant",
            statuses(tools)
            == {
                "get_issue": "allowed",
                "search_issues": "allowed",
                "add_comment": "allowed",
                "delete_issue": "denied",
            },
        )

        r.h("5. Agents pick from what the application allows")
        if "issue-triager" not in await owner.prompts.list():
            await owner.prompts.create(
                PromptSpec(name="issue-triager", template="Triage the issue and comment.")
            )
            await owner.prompts.set_label("issue-triager", "prod", version=1)
        await owner.agents.save_draft(
            AgentSpec(
                name="issue-triager",
                description="Reads an issue and posts triage notes",
                model="gpt-5.4",
                prompt="issue-triager@prod",
                mcp_servers=[
                    McpBinding(server="issues", tools=["get_issue", "add_comment"], required=["get_issue"])
                ],
            )
        )
        v = await owner.agents.publish("issue-triager", label="prod")
        r.check("agent with allowed tools publishes", v.status == "published", f"issue-triager v{v.version}")
        await owner.agents.save_draft(
            AgentSpec(
                name="issue-cleaner",
                description="Deletes stale issues",
                model="gpt-5.4",
                prompt="issue-triager@prod",
                mcp_servers=[McpBinding(server="issues", tools=["delete_issue"])],
            )
        )
        try:
            await owner.agents.publish("issue-cleaner")
            r.check("agent with a denied tool is refused", False)
        except ValidationFailedError as exc:
            r.check("agent with a denied tool is refused", True, f"`{exc.problems[0]}`")

    async with AgentManager(
        settings,
        application="billing",
        actor=admin_actor,
        key_provider=keys,
        registry=ToolRegistry(),
        create_application=True,
    ) as billing:
        r.check(
            "another application sees the tools but may use none",
            set(statuses(await billing.mcp.list_tools("issues")).values()) == {"not_granted"},
        )

    r.h("6. The server changes a tool behind your back")
    async with AgentManager(
        settings, application="qa-pipeline", actor=admin_actor, key_provider=keys, registry=ToolRegistry()
    ) as am:
        await am.admin.upsert_server(server("2"))
        rep = await am.admin.discover("issues")
        r.p(f"Discovery: added `{', '.join(rep.added)}`, changed `{', '.join(rep.changed)}`.")
        access = (await am.agents.mcp_access("issue-triager@prod"))["issues"]
        r.check(
            "changed tool is blocked until re-approved",
            access.get("add_comment") == "needs_review",
            str(access),
        )
        r.check(
            "new tool is not allowed automatically",
            statuses(await am.mcp.list_tools("issues"))["link_issues"] == "not_allowed",
        )
        await am.admin.approve_schema("qa-pipeline", "issues", ["add_comment"])
        access = (await am.agents.mcp_access("issue-triager@prod"))["issues"]
        r.check(
            "after re-approval the agent has its tools again",
            set(access.values()) == {"allowed"},
            str(access),
        )

    r.h("7. Rotate the master key")
    key_v2 = generate_key()
    both = LocalKeyring.from_string(f"v2:{key_v2},v1:{key_v1}")
    async with open_admin(settings, actor=admin_actor, key_provider=both) as admin:
        rk = await admin.rekey()
        r.p(f"Re-wrapped {rk.moved} credential(s) under `{rk.kek_id}`.")
    only_v2 = LocalKeyring.from_string(f"v2:{key_v2}")
    async with open_admin(settings, actor=admin_actor, key_provider=only_v2) as admin:
        rep = await admin.discover("issues")
        r.check("discovery works with only the new key", rep.total_active == 5)
    assert base64.b64decode(key_v1)  # keys never leave this process


class RepoFile(BaseModel):
    path: str = Field(description="Path inside the demo repository, e.g. login.py")


class PlannedCase(BaseModel):
    title: str
    expected: str


class Plan(BaseModel):
    cases: list[PlannedCase]


async def read_repo_file(params: RepoFile, ctx: Any) -> str:
    """Custom tool for the code-reader sub-agent: reads examples/demo_repo/<path>."""
    root = (ROOT / "examples" / "demo_repo").resolve()
    target = (root / params.path).resolve()
    if root not in target.parents or not target.is_file():
        return f"no such file: {params.path}"
    return target.read_text(encoding="utf-8")


async def publish_agents(am: AgentManager, model: str) -> Any:
    from cam.specs import McpBinding, SubAgentRef

    await am.agents.save_draft(
        AgentSpec(
            name="code-reader",
            description="Reads the application's source code (login.py and others) and explains "
            "exactly how it behaves",
            model=model,
            prompt="reader@prod",
            tools=["read_repo_file"],
        )
    )
    await am.agents.publish("code-reader", label="prod")
    await am.agents.save_draft(
        AgentSpec(
            name="test-planner",
            description="Turns an issue into a short test plan",
            model=model,
            prompt="planner@prod",
            mcp_servers=[
                McpBinding(server="issues", tools=["get_issue", "search_issues"], required=["get_issue"])
            ],
            subagents=[SubAgentRef(agent="code-reader@prod")],
            output_schema=Plan.model_json_schema(),
        )
    )
    return await am.agents.publish("test-planner", label="prod")


def explain_copilot_error(exc: Exception) -> str:
    """Pull the human-readable reason out of a Copilot runtime error."""
    import re as _re

    text_ = str(exc)
    body = _re.search(r'"body":"((?:[^"\\]|\\.)*)"', text_)
    status = _re.search(r'"status":(\d+)', text_)
    if body:
        reason = body.group(1).replace('\\"', '"').replace("\\n", " ").strip()
        return f"HTTP {status.group(1) if status else '?'}: {reason}"
    return text_[:300]


async def phase3(dsn: str, r: Report) -> None:
    import json
    import secrets as pysecrets

    from cam import LocalKeyring, generate_key
    from cam.manager import open_admin
    from cam.sdk.builder import describe
    from cam.specs import CredentialSpec, McpAuthBinding, McpServerSpec, PromptSpec
    from cam.testing.fakes import FakeCopilotClient, FakeSession

    token = "demo-" + pysecrets.token_hex(12)
    keys = LocalKeyring.from_string(f"v1:{generate_key()}")
    admin_actor = "platform-admin@demo"
    script = str(ROOT / "examples" / "mcp" / "issues_server.py")
    model = os.environ.get("CAM_DEMO_MODEL", "auto")

    r.h("1. Set up: MCP server, credential, grant, a custom tool and two agents")
    await migrate.upgrade(dsn)
    registry = ToolRegistry()
    registry.register(read_repo_file, description="Read a file from the application's repository")
    settings = CamSettings(dsn=dsn)
    async with open_admin(settings, actor=admin_actor, key_provider=keys) as admin:
        if not await admin.bootstrap():
            from cam.db.engine import Database
            from cam.services.roles import RoleService

            db = Database(dsn)
            await RoleService(db).grant(admin_actor, "platform_admin", None, actor="phase-demo")
            await db.dispose()
        await admin.upsert_server(
            McpServerSpec(
                name="issues", transport="local", command=sys.executable, args=[script], timeout_ms=30_000
            )
        )
        try:
            await admin.put_credential(
                CredentialSpec(name="issues-bot", kind="env", secret={"ISSUES_API_TOKEN": token})
            )
            await admin.bind_auth(
                McpAuthBinding(
                    server="issues",
                    credential="issues-bot",
                    injection={"env": {"ISSUES_API_TOKEN": "{{ secret.ISSUES_API_TOKEN }}"}},
                )
            )
        except Exception:
            await admin.rotate_credential("issues-bot", {"ISSUES_API_TOKEN": token})
        await admin.discover("issues")

    async with AgentManager(
        settings,
        application="qa-runtime",
        actor=admin_actor,
        key_provider=keys,
        registry=registry,
        create_application=True,
    ) as am:
        await am.admin.make_available("qa-runtime", "issues", ceiling_mode="read_only", mode="read_only")
        await am.tools.register_builtins(["view"])
        for name, template in [
            (
                "reader",
                "You are code-reader. Use read_repo_file to read source files and explain precisely how the "
                "code behaves. Never guess file contents.",
            ),
            (
                "planner",
                "You are test-planner for {{ product }}. Read the issue with the issues tool, ask the "
                "code-reader sub-agent how the relevant code behaves, then reply with JSON only.",
            ),
        ]:
            info = await am.prompts.new_version(
                PromptSpec(
                    name=name,
                    template=template,
                    variables_schema={
                        "type": "object",
                        "properties": {"product": {"type": "string", "default": "the app"}},
                    },
                )
            )
            await am.prompts.set_label(name, "prod", version=info.version)
        planner = await publish_agents(am, model)
        r.p(
            f"`test-planner` v{planner.version} (model `{model}`) with MCP tools `issues-get_issue`, "
            "`issues-search_issues` and sub-agent `code-reader` (custom tool `read_repo_file`)."
        )

        r.h("2. A run with a scripted model (free, no Copilot call)")
        captured: dict[str, Any] = {}

        async def fake_script(session: FakeSession, prompt: str) -> str:
            captured.update(session.kwargs)
            await session.call_tool("issues-get_issue", {"key": "PROJ-1"})
            child = session.start_subagent("code-reader")
            await session.call_tool("read_repo_file", {"path": "login.py"}, agent_id=child)
            await session.call_tool(
                "issues-get_issue", {"key": "PROJ-2"}, agent_id=child
            )  # not code-reader's tool
            await session.call_tool("issues-delete_issue", {"key": "PROJ-1"})  # never granted
            session.finish_subagent(child, "code-reader")
            return json.dumps({"cases": [{"title": "empty password", "expected": "ValueError"}]})

        real_factory = am.clients._factory
        am.clients._factory = lambda: FakeCopilotClient(fake_script)
        fake = await am.run_agent("test-planner", "Plan tests for issue PROJ-1", output=Plan)
        await am.clients.stop()
        am.clients._factory = real_factory
        k = describe(captured)
        r.table(
            ["session option", "value"],
            [
                ["available_tools", ", ".join(k["tools"]["available_tools"])],
                ["sub-agent code-reader tools", ", ".join(k["agents"]["definitions"][0]["tools"])],
                ["hidden from main agent", ", ".join(k["agents"]["default"]["excluded_tools"])],
                ["MCP server env (names only)", ", ".join(k["mcp"]["servers"]["issues"]["env"])],
            ],
        )
        denied = [e for e in await am.runs.events(fake.run_id) if e["type"] == "cam.mcp_scope_denied"]
        r.check(
            "scripted run succeeded with a validated plan",
            fake.ok and isinstance(fake.data, Plan),
            fake.error or "",
        )
        r.check(
            "sub-agent and out-of-scope MCP calls were denied",
            len(denied) == 2,
            ", ".join(f"{e['data']['agent']} → {e['data']['tool']}" for e in denied),
        )
        async with am.db.transaction() as s:
            dump = " ".join(
                x[0]
                for x in (
                    await s.execute(
                        text("SELECT r::text FROM agent_runs r UNION ALL SELECT e::text FROM run_events e")
                    )
                ).all()
            )
        r.check("no run record or event contains the MCP credential", token not in dump)

        r.h("3. A live run through the Copilot SDK")
        if not am.clients.token:
            r.p("`COPILOT_GITHUB_TOKEN` is not set, so the live run was skipped.")
            r.check(
                "Copilot token available",
                not os.environ.get("GITHUB_ACTIONS"),
                "add the COPILOT_GITHUB_TOKEN repository secret",
            )
            return
        try:
            client = await am.clients.client()
            status = await client.get_auth_status()
            r.p(
                f"Signed in as `{status.login}` ({status.auth_type}); {status.status_message or 'no message'}."
            )
            models = await am.clients.models()
            r.p(
                "Models this token can use: "
                + (", ".join(f"`{m['id']}`" for m in models[:12]) or "none listed")
            )
        except Exception as exc:
            r.check("token accepted by Copilot", False, f"`{explain_copilot_error(exc)}`")
            return
        r.check("token accepted by Copilot", bool(status.is_authenticated), f"{len(models)} models listed")

        # Try the requested model, then what the account lists, then common names. An unavailable
        # model fails before any inference, so these attempts cost no premium requests.
        candidates = list(
            dict.fromkeys(
                [model, *[m["id"] for m in models][:3], "auto", "gpt-5-mini", "gpt-4.1", "claude-haiku-4.5"]
            )
        )
        tried: list[str] = []
        live = None
        for candidate in candidates:
            if candidate != model or tried:
                await publish_agents(am, candidate)
            tried.append(candidate)
            live = await am.run_agent(
                "test-planner", "Plan two tests for issue PROJ-1.", output=Plan, timeout_s=240
            )
            if live.ok or "is not available" not in (live.error or ""):
                break
        assert live is not None
        r.p(f"Models tried: {', '.join(f'`{t}`' for t in tried)}.")
        if not live.ok and "is not available" in (live.error or ""):
            r.p(
                "No model was available. Check that Copilot is enabled for this account at "
                "github.com/settings/copilot (Copilot Free needs to be switched on once)."
            )
        events = await am.runs.events(live.run_id)
        tools_used = [e["data"].get("tool_name") for e in events if e["type"] == "tool.execution_start"]
        by_call = {e["tool_call_id"]: e for e in events if e["type"] == "tool.execution_complete"}
        rows = []
        for e in events:
            if e["type"] == "tool.execution_start":
                done = by_call.get(e["tool_call_id"], {}).get("data", {})
                err = done.get("error")
                rows.append(
                    [
                        e["agent"],
                        e["data"].get("tool_name"),
                        json.dumps(e["data"].get("arguments"))[:60],
                        done.get("success"),
                        (json.dumps(err) if err else "")[:140],
                    ]
                )
            elif e["type"] in ("cam.permission", "cam.mcp_scope_denied"):
                rows.append(
                    [e["agent"], e["type"], json.dumps(e["data"])[:60], e["data"].get("approved"), ""]
                )
        if rows:
            r.table(["agent", "tool / decision", "arguments", "success", "error"], rows[:30])
        r.table(
            ["result", "value"],
            [
                ["status", live.status],
                ["error", live.error or ""],
                ["duration", f"{live.duration_ms} ms"],
                ["tokens in / out", f"{live.input_tokens} / {live.output_tokens}"],
                ["tool calls", ", ".join(str(t) for t in tools_used)],
                ["sub-agents used", ", ".join(live.subagents_used) or "none"],
            ],
        )
        if live.data is not None:
            r.table(["test case", "expected"], [[c.title, c.expected] for c in live.data.cases])
        r.check(
            "live run succeeded with output matching the schema",
            live.ok and isinstance(live.data, Plan),
            live.error or "",
        )
        mcp_calls = [
            by_call.get(e["tool_call_id"], {}).get("data", {}).get("success")
            for e in events
            if e["type"] == "tool.execution_start" and str(e["data"].get("tool_name")).startswith("issues-")
        ]
        r.check("the agent called the MCP issue tool", bool(mcp_calls))
        r.check("cam approved the MCP call and it returned data", any(ok is True for ok in mcp_calls))
        task_calls = [
            by_call.get(e["tool_call_id"], {}).get("data", {})
            for e in events
            if e["type"] == "tool.execution_start" and e["data"].get("tool_name") == "task"
        ]
        if task_calls:
            r.check(
                "the delegation to code-reader completed",
                any(d.get("success") is True for d in task_calls),
                next((json.dumps(d.get("error"))[:140] for d in task_calls if d.get("error")), ""),
            )
        if not live.subagents_used:
            r.p("Note: the model chose not to delegate to `code-reader` this time; that choice is the SDK's.")


PHASES: dict[int, Callable[[str, Report], Awaitable[None]]] = {1: phase1, 2: phase2, 3: phase3}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", type=int, default=max(PHASES), choices=sorted(PHASES))
    ap.add_argument("--dsn", default=os.environ.get("CAM_DSN"))
    ap.add_argument("--report", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    args = ap.parse_args()
    if not args.dsn:
        print("set CAM_DSN or pass --dsn", file=sys.stderr)
        return 2

    r = Report()
    try:
        await PHASES[args.phase](args.dsn, r)
    except Exception:
        r.check("demo ran to the end", False)
        r.lines += ["```", traceback.format_exc()[-3000:], "```"]
    md = r.render(f"Phase {args.phase} demo")
    print(md)
    if args.report:
        with open(args.report, "a", encoding="utf-8") as fh:  # noqa: ASYNC230 - one small write at exit
            fh.write(md)
    return 0 if r.checks and all(ok for _, ok in r.checks) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
