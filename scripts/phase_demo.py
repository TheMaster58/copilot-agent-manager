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

            db = Database(settings.dsn)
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
        # add_comment writes, so it is above the read_only ceiling: only an admin may allow it.
        await am.admin.allow_tools("qa-pipeline", "issues", ["add_comment"], note="triager posts findings")
        r.p(
            f"Ceiling `read_only`; `{owner_actor}` owns qa-pipeline. The admin allows `add_comment` as an override."
        )

    async with AgentManager(
        settings, application="qa-pipeline", actor=owner_actor, key_provider=keys, registry=ToolRegistry()
    ) as owner:
        await owner.admin.set_mode("qa-pipeline", "issues", "read_only")
        try:
            await owner.admin.allow_tools("qa-pipeline", "issues", ["delete_issue"])
            r.check("owner cannot allow a tool above the ceiling", False)
        except NotAuthorizedError:
            r.check("owner cannot allow a tool above the ceiling", True)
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
            [[t.name, t.read_only, t.destructive, t.status_text] for t in tools],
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


async def setup_issues_mcp(settings: CamSettings, keys: Any, admin_actor: str, token: str) -> None:
    """The demo issue tracker as an MCP server, with its token stored encrypted and bound to it."""
    from cam.manager import open_admin
    from cam.specs import CredentialSpec, McpAuthBinding, McpServerSpec

    script = str(ROOT / "examples" / "mcp" / "issues_server.py")
    async with open_admin(settings, actor=admin_actor, key_provider=keys) as admin:
        if not await admin.bootstrap():
            from cam.db.engine import Database
            from cam.services.roles import RoleService

            db = Database(settings.dsn)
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


async def phase3(dsn: str, r: Report) -> None:
    import json
    import secrets as pysecrets

    from cam import LocalKeyring, generate_key
    from cam.sdk.builder import describe
    from cam.specs import PromptSpec
    from cam.testing.fakes import FakeCopilotClient, FakeSession

    token = "demo-" + pysecrets.token_hex(12)
    keys = LocalKeyring.from_string(f"v1:{generate_key()}")
    admin_actor = "platform-admin@demo"
    str(ROOT / "examples" / "mcp" / "issues_server.py")
    model = os.environ.get("CAM_DEMO_MODEL", "auto")

    r.h("1. Set up: MCP server, credential, grant, a custom tool and two agents")
    await migrate.upgrade(dsn)
    registry = ToolRegistry()
    registry.register(read_repo_file, description="Read a file from the application's repository")
    settings = CamSettings(dsn=dsn)
    await setup_issues_mcp(settings, keys, admin_actor, token)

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
            r.p(
                "`COPILOT_GITHUB_TOKEN` is not set for this run, so the live part was skipped. "
                "On pull requests only the newest phase talks to Copilot; run this phase from the "
                "Actions tab to include it."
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


# -- Phase 4 ----------------------------------------------------------------------------------
class Requirements(BaseModel):
    issue: str
    summary: str
    requirements: list[str]


class GeneratedTest(BaseModel):
    filename: str = Field(description="test_<something>.py")
    code: str = Field(description="the whole pytest file")


async def write_tests(ctx: Any) -> dict[str, Any]:
    """Transform: write each generated test to a folder named after the pipeline run (idempotent)."""
    import re as _re
    import tempfile

    out = Path(tempfile.gettempdir()) / "cam-demo-tests" / str(ctx.pipeline_run_id)
    out.mkdir(parents=True, exist_ok=True)
    files, invalid = [], []
    for i, t in enumerate(ctx.steps["generate"]):
        stem = _re.sub(r"[^a-z0-9_]", "_", Path(t["filename"]).stem.lower()) or "generated"
        name = f"test_{i}_{stem.removeprefix('test_')}.py"
        try:
            compile(t["code"], name, "exec")
        except SyntaxError as exc:
            invalid.append(f"{name}: {exc.msg} (line {exc.lineno})")
        (out / name).write_text(t["code"], encoding="utf-8")
        files.append(name)
    return {"dir": str(out), "files": files, "invalid": invalid}


async def run_tests(ctx: Any) -> dict[str, Any]:
    """Transform: run the generated tests with pytest against examples/demo_repo."""
    import re as _re

    env = dict(os.environ, PYTHONPATH=str(ROOT / "examples" / "demo_repo"))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", ctx.steps["write"]["dir"],
        ctx.steps["write"]["dir"], env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )  # fmt: skip
    raw, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
    text_ = raw.decode("utf-8", "replace")
    summary = next((ln for ln in reversed(text_.splitlines()) if _re.search(r"passed|failed|error", ln)), "")
    count = lambda word: int(m.group(1)) if (m := _re.search(rf"(\d+) {word}", summary)) else 0  # noqa: E731
    return {"exit_code": proc.returncode, "summary": summary.strip("= "), "passed": count("passed"),
            "failed": count("failed") + count("error")}  # fmt: skip


def qa_pipeline_spec() -> Any:
    from cam.specs import PipelineSpec, RetrySpec, StepSpec

    return PipelineSpec(
        name="qa-from-issue",
        description="Issue -> requirements -> test plan -> one pytest file per case -> run them",
        input_schema={
            "type": "object",
            "required": ["issue_key"],
            "properties": {
                "issue_key": {"type": "string"},
                "max_cases": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
                "product": {"type": "string"},
            },
        },
        max_concurrency=4,
        steps=[
            StepSpec(
                key="context", type="agent", agent="requirements-analyst",
                input_template="Read issue {{ input.issue_key }} and list the requirements it implies.",
            ),
            StepSpec(
                key="plan", type="agent", agent="test-planner", depends_on=["context"],
                vars={"product": "input.product"},
                input_template=(
                    "Requirements for {{ input.issue_key }}:\n{{ steps.context.output | tojson(2) }}\n\n"
                    "Plan exactly {{ input.max_cases | default(2) }} test cases for login.py."
                ),
            ),
            StepSpec(
                key="generate", type="parallel", agent="test-writer", depends_on=["plan"],
                config={"over": "steps.plan.output.cases[: input.max_cases | default(2)]", "as": "case",
                        "max_concurrency": 2},
                input_template="Write the pytest file for case {{ index + 1 }}:\n{{ case | tojson(2) }}",
                output_schema=GeneratedTest.model_json_schema(),
                retry=RetrySpec(max_attempts=2, retry_on=["validation", "timeout"]),
            ),
            StepSpec(key="write", type="transform", depends_on=["generate"], config={"fn": "write_tests"}),
            StepSpec(key="check", type="transform", depends_on=["write"], config={"fn": "run_tests"}),
        ],
        output="{'files': steps.write.output.files, 'pytest': steps.check.output.summary}",
    )  # fmt: skip


async def phase4(dsn: str, r: Report) -> None:
    import json
    import secrets as pysecrets

    from cam import LocalKeyring, TransformRegistry, generate_key
    from cam.specs import McpBinding, PromptSpec, SubAgentRef
    from cam.testing.fakes import FakeCopilotClient, FakeSession

    token = "demo-" + pysecrets.token_hex(12)
    keys = LocalKeyring.from_string(f"v1:{generate_key()}")
    admin_actor = "platform-admin@demo"
    model = os.environ.get("CAM_DEMO_MODEL", "auto")
    app = "qa-pipelines"

    r.h("1. Set up: MCP server, four agents, two transforms and the pipeline")
    await migrate.upgrade(dsn)
    registry = ToolRegistry()
    registry.register(read_repo_file, description="Read a file from the application's repository")
    transforms = TransformRegistry()
    transforms.register("write_tests", write_tests)
    transforms.register("run_tests", run_tests)
    settings = CamSettings(dsn=dsn)
    await setup_issues_mcp(settings, keys, admin_actor, token)

    async with AgentManager(
        settings, application=app, actor=admin_actor, key_provider=keys, registry=registry,
        create_application=True, transforms=transforms,
    ) as am:  # fmt: skip
        await am.admin.make_available(app, "issues", ceiling_mode="read_only", mode="read_only")
        prompts = {
            "analyst": "You are requirements-analyst. Read the issue with the issues tool (get_issue), then reply "
            "with JSON only: the issue key, a one-line summary, and the concrete requirements it implies.",
            "reader": "You are code-reader. Use read_repo_file to read source files and explain precisely how the "
            "code behaves. Never guess file contents.",
            "planner": "You are test-planner for {{ product }}. Ask the code-reader sub-agent how login.py "
            "behaves, then reply with JSON only: the planned test cases, each with a title and the expected "
            "behaviour.",
            "writer": "You are test-writer. Read login.py with read_repo_file, then write one self-contained "
            "pytest file for the test case you are given. The module under test is importable as `login` "
            "(`from login import login`). Reply with JSON only: a filename like test_<what>.py and the full "
            "file content in code.",
        }
        for name, template in prompts.items():
            info = await am.prompts.new_version(
                PromptSpec(
                    name=name, template=template,
                    variables_schema={"type": "object", "properties": {"product": {"type": "string",
                                                                                   "default": "the app"}}},
                )
            )  # fmt: skip
            await am.prompts.set_label(name, "prod", version=info.version)
        agents = [
            AgentSpec(name="requirements-analyst", description="Reads an issue and lists its requirements",
                      model=model, prompt="analyst@prod", output_schema=Requirements.model_json_schema(),
                      mcp_servers=[McpBinding(server="issues", tools=["get_issue"], required=["get_issue"])]),
            AgentSpec(name="code-reader", description="Reads the application's source code (login.py and "
                      "others) and explains exactly how it behaves", model=model, prompt="reader@prod",
                      tools=["read_repo_file"]),
            AgentSpec(name="test-planner", description="Turns requirements into a short test plan", model=model,
                      prompt="planner@prod", subagents=[SubAgentRef(agent="code-reader@prod")],
                      output_schema=Plan.model_json_schema()),
            AgentSpec(name="test-writer", description="Writes one pytest file for one planned case", model=model,
                      prompt="writer@prod", tools=["read_repo_file"]),
        ]  # fmt: skip
        for spec in agents:
            await am.agents.save_draft(spec)
            await am.agents.publish(spec.name, label="prod")
        pv = await am.pipelines.apply(qa_pipeline_spec())
        r.p(f"Pipeline `{pv.pipeline}` v{pv.version} (label prod), agents on model `{model}`:")
        r.table(
            ["step", "type", "agent / transform", "after", "notes"],
            [[st.key, st.type, st.agent or st.config.get("fn"), ", ".join(st.depends_on),
              f"one session per item of `{st.config['over']}`, 2 at a time, retry on validation"
              if st.type == "parallel" else ""] for st in pv.steps],
        )  # fmt: skip
        again = await am.pipelines.apply(qa_pipeline_spec())
        r.check(
            "publishing the same definition again reuses v1", again.reused and again.version == pv.version
        )

        r.h("2. A run with a scripted model (free, no Copilot call)")
        state = {"bad": 2, "active": 0, "max_active": 0, "writers": 0}
        two_writers = asyncio.Event()

        async def fake_script(session: FakeSession, prompt: str) -> str:
            system = session.kwargs["system_message"]["content"]
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            try:
                if "test-writer" in system:  # meet the other writer, so overlap does not depend on timing
                    state["writers"] += 1
                    if state["writers"] >= 2:
                        two_writers.set()
                    try:
                        await asyncio.wait_for(two_writers.wait(), 3)
                    except TimeoutError:
                        pass
                    finally:
                        state["writers"] -= 1
                await asyncio.sleep(0.05)
                session.usage(120, 30)
                if "requirements-analyst" in system:
                    await session.call_tool("issues-get_issue", {"key": "PROJ-1"})
                    return json.dumps(
                        {
                            "issue": "PROJ-1",
                            "summary": "Empty password crashes login",
                            "requirements": ["reject an empty password with a clear error"],
                        }
                    )
                if "test-planner" in system:
                    return json.dumps(
                        {
                            "cases": [
                                {
                                    "title": "empty password is rejected",
                                    "expected": "ValueError('password is required')",
                                },
                                {
                                    "title": "short password is rejected",
                                    "expected": "ValueError('password too short')",
                                },
                                {"title": "a third case the pipeline caps away", "expected": "-"},
                            ]
                        }
                    )
                if "for case " in prompt:  # first turn; a repair turn keeps the session's case
                    session.n = int(prompt.split("for case ")[1].split(":")[0])  # type: ignore[attr-defined]
                n = session.n  # type: ignore[attr-defined]
                if n == 1 and state["bad"] > 0:  # case 1 answers prose twice: the attempt fails validation
                    state["bad"] -= 1
                    return "Sure! Here is your test."
                pw, msg = ("''", "password is required") if n == 1 else ("'short'", "password too short")
                code = (
                    f"import pytest\nfrom login import login\n\n\ndef test_case_{n}():\n"
                    f"    with pytest.raises(ValueError, match='{msg}'):\n        login('alice', {pw})\n"
                )
                return json.dumps({"filename": f"test_case_{n}.py", "code": code})
            finally:
                state["active"] -= 1

        real_factory = am.clients._factory
        am.clients._factory = lambda: FakeCopilotClient(fake_script)
        am.clients._client = None
        fake = await am.pipelines.run("qa-from-issue", {"issue_key": "PROJ-1", "max_cases": 2})
        await am.clients.stop()
        am.clients._factory = real_factory
        am.clients._client = None
        step_table(r, await am.pipelines.runs.get(fake.run_id))
        r.check("scripted pipeline run succeeded", fake.ok, fake.error or "")
        if fake.ok:
            r.check("plan was capped to 2 cases and 2 test files were written", len(fake.output["files"]) == 2,
                    ", ".join(fake.output["files"]))  # fmt: skip
            r.check("generated tests ran with pytest", fake.steps["check"].output["passed"] == 2,
                    fake.output["pytest"])  # fmt: skip
            r.check("the two writer sessions ran in parallel", state["max_active"] == 2)
            info = await am.pipelines.runs.get(fake.run_id)
            gen = next(s for s in info.steps if s.key == "generate")
            r.check("the bad answer for case 1 was retried in a new session",
                    [a.status for a in gen.agent_runs if a.item == 0] == ["failed", "succeeded"])  # fmt: skip

        r.h("3. A live run through the Copilot SDK")
        if not am.clients.token:
            r.p("`COPILOT_GITHUB_TOKEN` is not set for this run, so the live part was skipped.")
            return
        r.p("This uses roughly 4 to 6 premium requests: one per agent session, plus any repair turns.")
        live = await am.pipelines.run(
            "qa-from-issue", {"issue_key": "PROJ-1", "max_cases": 2, "product": "login"}
        )
        info = await am.pipelines.runs.get(live.run_id)
        step_table(r, info)
        if live.ok:
            r.p(f"Output: `{json.dumps(live.output)}`")
        r.check("live pipeline run succeeded", live.ok, live.error or "")
        ctx_run = next((a for s in info.steps if s.key == "context" for a in s.agent_runs), None)
        tools = []
        if ctx_run is not None:
            tools = [e["data"].get("tool_name") for e in await am.runs.events(ctx_run.id)
                     if e["type"] == "tool.execution_start"]  # fmt: skip
        r.check("requirements-analyst read the issue through MCP", "issues-get_issue" in tools,
                ", ".join(map(str, tools)))  # fmt: skip
        if live.ok:
            w = live.steps["write"].output
            r.check("one test file per planned case, all valid Python",
                    len(w["files"]) == 2 and not w["invalid"], "; ".join(w["invalid"]))  # fmt: skip
            c = live.steps["check"].output
            r.p(f"pytest on the generated tests: **{c['summary'] or 'no summary'}** "
                "(informational: the model wrote these tests, cam only runs them)")  # fmt: skip
            r.check("tokens were counted across all sessions", live.input_tokens > 0 and live.output_tokens > 0,
                    f"{live.input_tokens} in / {live.output_tokens} out")  # fmt: skip


def step_table(r: Report, info: Any) -> None:
    import json

    rows: list[list[Any]] = []
    for st in info.steps:
        err = (st.error or {}).get("error") or ""
        rows.append([st.key, st.attempt, st.status, "", st.duration_ms, err[:120]])
        for a in st.agent_runs:
            item = f"item {a.item}: " if a.item is not None else ""
            rows.append(["", "", a.status, f"{item}{a.agent} v{a.version}, {a.input_tokens}+{a.output_tokens} tokens, "
                         f"{a.tool_calls} tool calls, {a.subagent_runs} sub-agent runs", a.duration_ms,
                         (a.error or "")[:120]])  # fmt: skip
    r.table(["step", "attempt", "status", "agent session", "ms", "error"], rows)
    if info.status != "succeeded" and info.error:
        r.p(f"Run error: `{json.dumps(info.error)[:300]}`")


# -- Phase 5 ----------------------------------------------------------------------------------
DURABLE_APP = "qa-durable"
CRASH_HELPER = ROOT / "tests" / "crash_worker.py"
DEMO_SCRIPT = ROOT / "scripts" / "phase_demo.py"


async def write_draft(ctx: Any) -> dict[str, Any]:
    """Transform: write the approved draft test to a folder named after the pipeline run."""
    import tempfile

    out = Path(tempfile.gettempdir()) / "cam-demo-tests" / str(ctx.pipeline_run_id)
    out.mkdir(parents=True, exist_ok=True)
    draft = ctx.steps["draft"]
    name = "test_" + "".join(c if c.isalnum() else "_" for c in Path(draft["filename"]).stem.lower()).removeprefix(
        "test_") + ".py"  # fmt: skip
    invalid = []
    try:
        compile(draft["code"], name, "exec")
    except SyntaxError as exc:
        invalid.append(f"{name}: {exc.msg} (line {exc.lineno})")
    (out / name).write_text(draft["code"], encoding="utf-8")
    return {"dir": str(out), "files": [name], "invalid": invalid}


def fix_review_spec() -> Any:
    from cam.specs import PipelineSpec, RetrySpec, StepSpec

    approved = "steps.review.output.approved"
    return PipelineSpec(
        name="fix-review",
        description="Draft a regression test, have a person approve it, then write and run it",
        input_schema={"type": "object", "required": ["issue_key"], "properties": {"issue_key": {"type": "string"}}},
        steps=[
            StepSpec(
                key="draft", type="agent", agent="test-writer", output_schema=GeneratedTest.model_json_schema(),
                retry=RetrySpec(max_attempts=2, retry_on=["validation", "timeout"]),
                input_template=(
                    "Issue {{ input.issue_key }}: logging in with an empty password used to crash. Write one "
                    "pytest file that checks login('alice', '') now raises ValueError('password is required')."
                ),
            ),
            StepSpec(
                key="review", type="approval", depends_on=["draft"],
                config={"approvers": ["lead@demo"], "timeout_s": 3600, "on_timeout": "reject",
                        "message": "Add {{ steps.draft.output.filename }} to the suite?"},
            ),
            StepSpec(key="write", type="transform", depends_on=["review"], config={"fn": "write_draft"},
                     when=approved),
            StepSpec(key="check", type="transform", depends_on=["write"], config={"fn": "run_tests"}, when=approved),
        ],
        output="{'file': steps.draft.output.filename, 'approved_by': steps.review.output.by, "
        "'pytest': steps.check.output.summary if steps.check.output else none}",
    )  # fmt: skip


def durable_registries() -> tuple[ToolRegistry, Any]:
    from cam import TransformRegistry

    registry = ToolRegistry()
    registry.register(read_repo_file, description="Read a file from the application's repository")
    transforms = TransformRegistry()
    transforms.register("write_draft", write_draft)
    transforms.register("run_tests", run_tests)
    return registry, transforms


async def worker_main(dsn: str, app: str, lease: float) -> None:
    """`--worker APP`: a real worker process for the live part of the Phase 5 demo."""
    import signal

    registry, transforms = durable_registries()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    async with AgentManager(
        CamSettings(dsn=dsn, lease_s=lease), application=app, registry=registry, transforms=transforms,
    ) as am:  # fmt: skip
        await am.pipelines.worker(concurrency=2, poll_s=0.5, grace_s=1).run(stop=stop)


async def spawn(*args: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable, *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )


async def wait_until(check: Callable[[], Any], within: float, every: float = 0.2) -> Any:
    import time

    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        got = check()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return got
        await asyncio.sleep(every)
    return None


async def run_state(am: AgentManager, run_id: Any) -> Any:
    from cam.db import models as m

    async with am.db.transaction() as s:
        row = await s.get_one(m.PipelineRun, run_id, populate_existing=True)
        s.expunge(row)
        return row


async def phase5(dsn: str, r: Report) -> None:
    import json
    import signal

    sys.path.insert(0, str(ROOT))
    from cam.specs import PromptSpec
    from tests.crash_worker import setup as crash_setup

    model = os.environ.get("CAM_DEMO_MODEL", "auto")
    await migrate.upgrade(dsn)
    settings = CamSettings(dsn=dsn, lease_s=3)

    r.h("1. Kill a worker with SIGKILL in the middle of a step (scripted model, free)")
    r.p("Pipeline `crashy`: `first` → `slow` → `fan` (3 parallel sessions) → `collect` (a transform). "
        "Worker A runs in its own process and is killed with `kill -9`; worker B is started and must "
        "finish the run without redoing finished work. Lease: 3 s.")  # fmt: skip
    rows: list[list[Any]] = []
    for hang in ("slow", "fan"):
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix=f"cam-crash-{hang}-"))
        state, marker = tmp / "state", tmp / "marker"
        marker.mkdir()
        app = f"crash-demo-{hang}"
        async with AgentManager(
            settings, application=app, registry=ToolRegistry(), create_application=True
        ) as am:
            await crash_setup(am)
            run_id = await am.pipelines.start("crashy", {})
            base = [str(CRASH_HELPER), "--dsn", dsn, "--app", app, "--state", str(state), "--marker", str(marker),
                    "--lease", "3"]  # fmt: skip
            a = await spawn(*base, "--hang", hang)
            await wait_until(lambda: (marker / f"hanging-{hang}").exists() or a.returncode is not None, 60)  # noqa: B023
            if hang == "fan":
                calls_log = marker / "calls.log"
                await wait_until(lambda p=calls_log: sum(x.endswith(("FAN 0", "FAN 2")) for x in
                                                         p.read_text().splitlines()) == 2, 30)  # fmt: skip
                await asyncio.sleep(0.3)
            a.send_signal(signal.SIGKILL)
            await a.wait()
            killed = await run_state(am, run_id)
            b = await spawn(*base)
            done = await wait_until(lambda: _done(am, run_id), 60)  # noqa: B023
            b.send_signal(signal.SIGTERM)
            await b.wait()
            seen = [ln.split("\t", 1)[1] for ln in (marker / "calls.log").read_text().splitlines()]
            final = await run_state(am, run_id)
            ok = done is not None and done.ok
            rows.append([f"killed during `{hang}`", killed.status, final.status, final.claims,
                         ", ".join(f"{c}" for c in seen)])  # fmt: skip
            r.check(
                f"killed during `{hang}`: worker B finished the run", ok, done.error if done else "timed out"
            )
            r.check(f"killed during `{hang}`: `first` ran once", seen.count("FIRST") == 1)
            if hang == "slow":
                r.check("the interrupted session was reopened with resume_session, not restarted",
                        seen.count("SLOW") == 1 and seen.count("RESUME SLOW") == 1)  # fmt: skip
            else:
                r.check("finished parallel items were not run again; the hanging one was resumed",
                        seen.count("FAN 0") == 1 and seen.count("FAN 2") == 1 and "RESUME FAN 1" in seen)  # fmt: skip
            collected = (
                (marker / "collect.log").read_text().splitlines() if (marker / "collect.log").exists() else []
            )
            r.check(f"killed during `{hang}`: the transform ran exactly once", len(collected) == 1)
    r.table(["scenario", "status after kill", "final status", "claims", "model calls, in order"], rows)

    r.h("2. Approvals and cancel (scripted model, free)")
    from cam.testing.fakes import FakeCopilotClient

    registry, transforms = durable_registries()
    async with AgentManager(
        settings, application=DURABLE_APP, registry=registry, transforms=transforms, create_application=True,
        actor="demo",
    ) as am:  # fmt: skip
        await am.tools.register_builtins(["view"])
        writer = await am.prompts.new_version(PromptSpec(
            name="writer",
            template="You are test-writer. Read login.py with read_repo_file, then write one self-contained pytest "
            "file for what you are asked. The module under test is importable as `login` (`from login import "
            "login`). Reply with JSON only: a filename like test_<what>.py and the full file content in code.",
        ))  # fmt: skip
        await am.prompts.set_label("writer", "prod", version=writer.version)
        await am.agents.save_draft(AgentSpec(name="test-writer", description="Writes one pytest file", model=model,
                                             prompt="writer@prod", tools=["read_repo_file"]))  # fmt: skip
        await am.agents.publish("test-writer", label="prod")
        await am.pipelines.apply(fix_review_spec())

        async def fake(session: Any, prompt: str) -> str:
            code = (
                "import pytest\nfrom login import login\n\n\ndef test_empty_password():\n"
                "    with pytest.raises(ValueError, match='password is required'):\n        login('alice', '')\n"
            )
            return json.dumps({"filename": "test_empty_password.py", "code": code})  # fmt: skip

        real = am.clients._factory
        am.clients._factory = lambda: FakeCopilotClient(fake)
        am.clients._client = None
        first = await am.pipelines.run("fix-review", {"issue_key": "PROJ-1"})
        r.check("the run stopped at the approval step", first.status == "waiting" and first.waiting_for == ("review",),
                first.status)  # fmt: skip
        try:
            await am.pipelines.approve(first.run_id, "review", by="intern@demo")
            r.check("only the listed approver may decide", False)
        except Exception as exc:
            r.check("only the listed approver may decide", "may not decide" in str(exc), type(exc).__name__)
        await am.pipelines.approve(first.run_id, "review", by="lead@demo", note="looks right")
        done = await am.pipelines.execute(first.run_id)
        r.check("after approval the run finished and pytest passed",
                done.ok and "1 passed" in (done.output or {}).get("pytest", ""), json.dumps(done.output))  # fmt: skip
        second = await am.pipelines.run("fix-review", {"issue_key": "PROJ-2"})
        await am.pipelines.approve(second.run_id, "review", by="lead@demo", approved=False, note="wrong file")
        rejected = await am.pipelines.execute(second.run_id)
        r.check("a rejection fails the run with the reason", rejected.status == "failed"
                and "rejected by lead@demo: wrong file" in (rejected.error or ""), rejected.error or "")  # fmt: skip
        third = await am.pipelines.start("fix-review", {"issue_key": "PROJ-3"})
        r.check(
            "a queued run can be cancelled", await am.pipelines.cancel(third, by="ops@demo") == "cancelled"
        )
        am.clients._factory = real
        am.clients._client = None

        r.h("3. Live: kill a worker during a real Copilot session, approve, finish")
        if not am.clients.token:
            r.p("`COPILOT_GITHUB_TOKEN` is not set for this run, so the live part was skipped.")
            return
        r.p("Roughly 2 to 3 premium requests: the interrupted session, its resume (or a new session), "
            "and possibly a repair turn.")  # fmt: skip
        run_id = await am.pipelines.start("fix-review", {"issue_key": "PROJ-1"})
        worker_args = [str(DEMO_SCRIPT), "--worker", DURABLE_APP, "--dsn", dsn, "--lease", "4"]
        a = await spawn(*worker_args)

        async def draft_in_progress() -> Any:
            from sqlalchemy import func, select

            from cam.db import models as m

            async with am.db.transaction() as s:
                return await s.scalar(
                    select(func.count()).select_from(m.RunEvent)
                    .join(m.AgentRun, m.AgentRun.id == m.RunEvent.agent_run_id)
                    .join(m.StepRun, m.StepRun.id == m.AgentRun.step_run_id)
                    .where(m.StepRun.pipeline_run_id == run_id, m.AgentRun.status == "running",
                           m.RunEvent.type.in_(("assistant.turn_start", "tool.execution_start")))
                )  # fmt: skip

        in_flight = await wait_until(draft_in_progress, 120, every=0.1)
        a.send_signal(signal.SIGKILL)
        await a.wait()
        r.check("worker A was killed while the draft session was in progress", bool(in_flight),
                "the session had already finished" if not in_flight else "")  # fmt: skip
        b = await spawn(*worker_args)
        waiting = await wait_until(lambda: _status_in(am, run_id, ("waiting", "succeeded", "failed")), 240)
        if waiting is not None and waiting.status == "waiting":
            info = await am.pipelines.runs.get(run_id)
            review = next(st for st in info.steps if st.key == "review")
            r.p(f"Waiting for approval: _{review.input.get('message')}_")
            await am.pipelines.approve(run_id, "review", by="lead@demo", note="approved in the demo")
        done = await wait_until(lambda: _done(am, run_id), 120)
        b.send_signal(signal.SIGTERM)
        await b.wait()

        info = await am.pipelines.runs.get(run_id)
        final = await run_state(am, run_id)
        step_table(r, info)
        events: list[str] = []
        for st in info.steps:
            for ar in st.agent_runs:
                events += [
                    e["type"] for e in await am.runs.events(ar.id) if e["type"].startswith("cam.session")
                ]
        resumed = [
            x for x in info.steps if x.key == "draft" for a_ in x.agent_runs if a_.status == "succeeded"
        ]
        r.p(f"Executions (claims) of the run: **{final.claims}**; session resume attempts: **{len(events)}**. "
            + ("The killed session was reopened with `resume_session`." if events and len(resumed) == 1
               and len(next(x for x in info.steps if x.key == "draft").agent_runs) == 1
               else "The killed session could not be reopened, so the step continued in a new session."))  # fmt: skip
        r.check(
            "worker B took the run over after the lease expired", final.claims >= 2, f"claims {final.claims}"
        )
        r.check(
            "the run finished after lead@demo approved",
            done is not None and done.ok and (done.output or {}).get("approved_by") == "lead@demo",
            (done.error if done else "timed out") or "",
        )
        draft_rows = [st for st in info.steps if st.key == "draft"]
        r.check("the draft step stayed one attempt (the interruption did not use up a retry)",
                len(draft_rows) == 1 and draft_rows[0].attempt == 1, f"{len(draft_rows)} attempt rows")  # fmt: skip
        if done is not None and done.ok:
            r.p(f"pytest on the approved test: **{done.output.get('pytest')}** (informational)")


async def _done(am: AgentManager, run_id: Any) -> Any:
    res = await am.pipelines.result(run_id)
    return res if res.status in ("succeeded", "failed", "cancelled") else None


async def _status_in(am: AgentManager, run_id: Any, statuses: tuple[str, ...]) -> Any:
    res = await am.pipelines.result(run_id)
    return res if res.status in statuses else None


# -- Phase 6 ----------------------------------------------------------------------------------
def _span_tree(spans: list[Any]) -> list[list[Any]]:
    by_id = {sp.context.span_id: sp for sp in spans}
    kids: dict[Any, list[Any]] = {}
    roots = []
    for sp in sorted(spans, key=lambda x: x.start_time):
        pid = sp.parent.span_id if sp.parent else None
        if pid in by_id:
            kids.setdefault(pid, []).append(sp)
        else:
            roots.append(sp)
    rows: list[list[Any]] = []

    def walk(sp: Any, depth: int) -> None:
        a = dict(sp.attributes or {})
        label = a.get("cam.step") or a.get("cam.tool") or a.get("cam.agent") or a.get("cam.pipeline") or ""
        ms = (sp.end_time - sp.start_time) / 1e6
        rows.append([("· " * depth) + sp.name, label, sp.status.status_code.name, f"{ms:.0f}"])
        for k in kids.get(sp.context.span_id, []):
            walk(k, depth + 1)

    for r_ in roots:
        walk(r_, 0)
    return rows


async def phase6(dsn: str, r: Report) -> None:
    import json

    sys.path.insert(0, str(ROOT))
    from opentelemetry import metrics, trace
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from cam import LocalKeyring, generate_key
    from cam.manager import open_admin
    from cam.services.maintenance import MaintenanceService
    from cam.services.roles import RoleService
    from cam.specs import CredentialSpec
    from tests.load_harness import run_load

    exporter, reader = InMemorySpanExporter(), InMemoryMetricReader()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))

    await migrate.upgrade(dsn)
    admin_actor = "platform-admin@demo"
    keys = LocalKeyring.from_string(f"v1:{generate_key()}")
    from cam.db.engine import Database

    db = Database(dsn)
    await RoleService(db).grant(admin_actor, "platform_admin", None, actor="demo")

    r.h("1. Load: 32 concurrent sessions in one process, keys rotated under traffic (scripted model)")
    r.p("96 agent sessions, 32 at a time, across 4 tenants. Every session decrypts its tenant's Copilot token "
        "(secret cache off) while a loop re-wraps every credential under a new key. Then one pipeline step "
        "fans out to 32 parallel sessions. The scripted model thinks for 0.3 s per answer.")  # fmt: skip
    async with AgentManager(CamSettings(dsn=dsn, max_sessions=32), application="load-demo", registry=ToolRegistry(),
                            actor=admin_actor, key_provider=keys, create_application=True) as am:  # fmt: skip
        old_kek = am.vault.keys.current_kek_id
        rep = await run_load(am, concurrency=32, waves=3, think_s=0.3)
    r.table(
        ["sessions", "succeeded", "max at once", "wall time", "p50", "p95", "rekey passes", "credentials moved",
         "fan-out at once"],
        [[rep.sessions, rep.succeeded, rep.max_concurrent, f"{rep.wall_s:.2f} s", f"{rep.pct(0.5):.0f} ms",
          f"{rep.pct(0.95):.0f} ms", rep.rekeys, rep.rekeyed_credentials, rep.fan_out_max_concurrent]],
    )  # fmt: skip
    r.check("all 96 sessions succeeded while keys rotated", rep.succeeded == 96 and not rep.failed,
            "; ".join(rep.failed[:3]))  # fmt: skip
    r.check(
        "32 sessions ran at once in one process",
        rep.max_concurrent == 32 and rep.fan_out_max_concurrent == 32,
    )
    r.check("each tenant used its own token", len(rep.tokens_seen) == 4)
    r.check("every credential ended on the new key", rep.final_kek != old_kek and rep.rekeyed_credentials >= 4,
            f"{old_kek} -> {rep.final_kek}")  # fmt: skip
    r.check("cam's overhead is small (3 waves x 0.3 s model time)", rep.wall_s < 8, f"{rep.wall_s:.2f} s")

    r.h("2. Key rotation drills against KMS providers")
    from cam.crypto.kms import AwsKmsKeys, VaultTransitKeys
    from tests.test_hardening import FP_KEY, _drill

    drills: list[list[Any]] = []
    try:
        import boto3
        from moto import mock_aws

        with mock_aws():
            kms = boto3.client("kms", region_name="eu-west-1")
            old = kms.create_key()["KeyMetadata"]["Arn"]
            new = kms.create_key()["KeyMetadata"]["Arn"]
            await _drill(db, AwsKmsKeys([old], fingerprint_key=FP_KEY, client=kms),
                         AwsKmsKeys([new, old], fingerprint_key=FP_KEY, client=kms))  # fmt: skip
        drills.append(["AWS KMS", "moto (AWS API emulator)", "new key id, rekey", "✅"])
    except Exception as exc:
        drills.append(["AWS KMS", "moto", "new key id, rekey", f"❌ {exc}"])
    if os.environ.get("VAULT_ADDR"):
        try:
            import hvac

            client = hvac.Client(url=os.environ["VAULT_ADDR"], token=os.environ.get("VAULT_TOKEN", "root"))
            if "transit/" not in client.sys.list_mounted_secrets_engines()["data"]:
                client.sys.enable_secrets_engine("transit")
            name = "cam-demo"
            client.secrets.transit.create_key(name=name)
            before = VaultTransitKeys(name, fingerprint_key=FP_KEY, client=client)
            await before.refresh()
            after = VaultTransitKeys(name, fingerprint_key=FP_KEY, client=client)

            async def rotate() -> None:
                client.secrets.transit.rotate_key(name=name)
                await after.refresh()

            await _drill(db, before, after, rotate)
            drills.append(["HashiCorp Vault Transit", "real Vault 1.17 (dev server)", "rotate key version, rekey",
                           "✅"])  # fmt: skip
        except Exception as exc:
            drills.append(["HashiCorp Vault Transit", "real Vault", "rotate, rekey", f"❌ {exc}"])
    r.table(["provider", "against", "drill", "result"], drills)
    for row in drills:
        r.check(f"{row[0]}: store, rotate, rekey, read back", row[3] == "✅", row[3])
    r.p("Azure Key Vault is covered by the unit tests with a fake client only (no emulator exists).")

    r.h("3. Telemetry: spans and metrics of a pipeline run (scripted model)")
    import tempfile

    from cam.testing.fakes import FakeCopilotClient
    from tests.crash_worker import make_script, make_transforms
    from tests.crash_worker import setup as crash_setup

    marker = Path(tempfile.mkdtemp(prefix="cam-otel-"))
    async with AgentManager(CamSettings(dsn=dsn), application="otel-demo", registry=ToolRegistry(),
                            create_application=True, transforms=make_transforms(marker)) as am:  # fmt: skip
        await crash_setup(am)
        base = make_script(marker, None)

        async def script(session: Any, prompt: str) -> str:
            if prompt == "SLOW":
                sub = session.start_subagent("code-reader")
                session.emit("tool.execution_start", {"tool_call_id": "t1", "tool_name": "read_repo_file"},
                             agent_id=sub)  # fmt: skip
                session.emit("tool.execution_complete", {"tool_call_id": "t1", "success": True}, agent_id=sub)
                session.finish_subagent(sub, "code-reader")
            return await base(session, prompt)

        am.clients._factory = lambda: FakeCopilotClient(script)
        exporter.clear()
        res = await am.pipelines.run("crashy", {}, tenant_id="acme")
    spans = [s for s in exporter.get_finished_spans() if s.name.startswith("cam.")]
    r.table(["span", "what", "status", "ms"], _span_tree(spans))
    names = [s.name for s in spans]
    r.check("spans nest pipeline run > step > agent run > sub-agent > tool call",
            res.ok and names.count("cam.subagent") == 1 and names.count("cam.tool_call") == 1
            and names.count("cam.pipeline_run") == 1)  # fmt: skip
    points: dict[str, float] = {}
    for rm in reader.get_metrics_data().resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                for p in metric.data.data_points:
                    key = (
                        metric.name
                        + "{"
                        + ",".join(f"{k}={v}" for k, v in sorted(p.attributes.items()))
                        + "}"
                    )
                    points[key] = getattr(p, "value", None) or getattr(p, "count", 0)
    prefixes = (
        "cam_pipeline_runs_total",
        "cam_pipeline_steps_total{pipeline=crashy",
        "cam_tool_calls_total",
        "cam_subagent",
        "cam_sessions_active",
        "cam_credential_refresh",
    )
    wanted = [k for k in sorted(points) if k.startswith(prefixes)]
    r.table(["metric", "value"], [[k, v] for k, v in list(points.items()) if k in wanted][:20])
    r.check("metrics were recorded", any(k.startswith("cam_agent_runs_total") for k in points))

    r.h("4. Retention: partitions and pruning")
    svc = MaintenanceService(db)
    parts = await svc.ensure_partitions(2)
    r.p(f"Created partitions: {', '.join(parts.created) or '-'}; existing: {', '.join(parts.existing) or '-'}"
        + (f"; skipped: {json.dumps(parts.skipped)}" if parts.skipped else ""))  # fmt: skip
    r.table(["partition", "from", "to", "rows (estimate)"],
            [[p.name, p.lower or "default", p.upper or "", p.rows] for p in await svc.partitions()])  # fmt: skip
    dry = await svc.prune(30, dry_run=True)
    r.p(f"`cam db maintain --retention-days 30 --dry-run` would delete {dry.pipeline_runs} pipeline runs and "
        f"{dry.agent_runs} agent runs (nothing here is that old yet).")  # fmt: skip
    r.check("partitions exist for the coming months", len(parts.created) + len(parts.existing) >= 2)

    r.h("5. Live: a tenant's own Copilot token, read from encrypted storage")
    token = os.environ.pop("COPILOT_GITHUB_TOKEN", "")
    if not token:
        r.p("`COPILOT_GITHUB_TOKEN` is not set for this run, so the live part was skipped.")
        await db.dispose()
        return
    r.p("The token is stored as an encrypted credential and bound to tenant `acme`; it is removed from this "
        "process's environment first, so the session can only use the stored one. One premium request.")  # fmt: skip
    registry = ToolRegistry()
    registry.register(read_repo_file, description="Read a file from the application's repository")
    async with open_admin(CamSettings(dsn=dsn), actor=admin_actor, key_provider=keys) as admin:
        await admin.put_credential(
            CredentialSpec(name="copilot-acme", kind="bearer", secret={"token": token})
        )
    async with AgentManager(CamSettings(dsn=dsn), application="tenant-demo", registry=registry, actor=admin_actor,
                            key_provider=keys, create_application=True) as am:  # fmt: skip
        r.check("this process has no Copilot token of its own", am.clients.token is None)
        await am.admin.bind_copilot_token("tenant-demo", "copilot-acme", tenant_id="acme")
        from cam.specs import PromptSpec

        pv = await am.prompts.new_version(PromptSpec(
            name="reader", template="You are code-reader. Use read_repo_file to read files; never guess.",
        ))  # fmt: skip
        await am.prompts.set_label("reader", "prod", version=pv.version)
        await am.agents.save_draft(AgentSpec(name="code-reader", description="Reads login.py", model="auto",
                                             prompt="reader@prod", tools=["read_repo_file"]))  # fmt: skip
        await am.agents.publish("code-reader", label="prod")
        exporter.clear()
        live = await am.run_agent("code-reader", "Read login.py and say in one sentence what an empty password does.",
                                  tenant_id="acme", timeout_s=180)  # fmt: skip
        r.p(f"Answer: _{(live.text or live.error or '')[:300]}_")
        r.check("the acme session ran on the stored token", live.ok, live.error or "")
        events = await am.runs.events(live.run_id)
        r.check("the token appears in no stored event or output", token not in json.dumps(events, default=str)
                and token not in (live.text or ""))  # fmt: skip
        spans = [s for s in exporter.get_finished_spans() if s.name.startswith("cam.")]
        r.table(["span", "what", "status", "ms"], _span_tree(spans))
        r.check("the live session produced tool-call spans", any(s.name == "cam.tool_call" for s in spans))
    await db.dispose()


PHASES: dict[int, Callable[[str, Report], Awaitable[None]]] = {
    1: phase1, 2: phase2, 3: phase3, 4: phase4, 5: phase5, 6: phase6,
}  # fmt: skip


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", type=int, default=max(PHASES), choices=sorted(PHASES))
    ap.add_argument("--dsn", default=os.environ.get("CAM_DSN"))
    ap.add_argument("--report", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    ap.add_argument("--worker", metavar="APP", help=argparse.SUPPRESS)
    ap.add_argument("--lease", type=float, default=30.0, help=argparse.SUPPRESS)
    args = ap.parse_args()
    if not args.dsn:
        print("set CAM_DSN or pass --dsn", file=sys.stderr)
        return 2
    if args.worker:
        await worker_main(args.dsn, args.worker, args.lease)
        return 0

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
