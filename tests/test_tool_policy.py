"""Tool policy: the ceiling binds allow rules, and new or changed tools are held for review."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text

from cam import (
    AgentManager,
    CamSettings,
    LocalKeyring,
    NotAuthorizedError,
    ToolRegistry,
    ValidationFailedError,
)
from cam.specs import AgentSpec, McpBinding, PromptSpec

from .test_mcp import server_spec, setup_server


async def statuses(am: AgentManager, server: str) -> dict[str, str]:
    return {t.name: t.status_text for t in await am.mcp.list_tools(server)}


async def owner_manager(admin: AgentManager, dsn: str, keys: LocalKeyring) -> tuple[AgentManager, str]:
    owner = f"owner-{uuid.uuid4().hex[:6]}@example.com"
    await admin.admin.grant_role(owner, "app_owner", admin.application_name)
    am = AgentManager(CamSettings(dsn=dsn), application=admin.application_name, actor=owner, key_provider=keys,
                      registry=ToolRegistry())  # fmt: skip
    await am.start()
    return am, owner


async def test_owners_stay_within_the_ceiling_and_admins_can_override(
    admin_am: AgentManager, dsn: str, keys: LocalKeyring
) -> None:
    admin, app = admin_am, admin_am.application_name
    server = await setup_server(admin)
    await admin.admin.discover(server)
    await admin.admin.make_available(app, server, ceiling_mode="read_only", mode="read_only")
    owner, _ = await owner_manager(admin, dsn, keys)
    try:
        # The bug this fixes: an owner could switch on a destructive tool above a read_only ceiling.
        for tool in ("delete_issue", "add_comment"):
            with pytest.raises(NotAuthorizedError, match="above the 'read_only' ceiling"):
                await owner.admin.allow_tools(app, server, [tool])
        await owner.admin.allow_tools(app, server, ["get_issue"])  # read-only: fine
        assert (await statuses(admin, server))["delete_issue"] == "not_allowed"

        # A platform admin may go beyond the ceiling; it is shown as an override.
        await admin.admin.allow_tools(app, server, ["add_comment"])
        assert (await statuses(admin, server))["add_comment"] == "allowed (admin override)"
        await owner.admin.allow_tools(app, server, ["add_comment"])  # no-op: keeps the admin's rule
        grants = {g.server: g for g in await admin.mcp.servers()}
        assert "add_comment" in grants[server].admin_rules

        # Owners can tighten an admin's allow, but not undo an admin's deny.
        await admin.admin.deny_tools(app, server, ["search_issues"])
        with pytest.raises(NotAuthorizedError, match="denied by a platform admin"):
            await owner.admin.allow_tools(app, server, ["search_issues"])
        with pytest.raises(NotAuthorizedError, match="denied by a platform admin"):
            await owner.admin.clear_tools(app, server, ["search_issues"])
        await owner.admin.deny_tools(app, server, ["add_comment"])
        assert (await statuses(admin, server))["add_comment"] == "denied"
    finally:
        await owner.close()


async def test_an_explicit_ceiling_leaves_tool_choice_to_admins(
    admin_am: AgentManager, dsn: str, keys: LocalKeyring
) -> None:
    admin, app = admin_am, admin_am.application_name
    server = await setup_server(admin)
    await admin.admin.discover(server)
    await admin.admin.make_available(app, server)  # ceiling explicit (the default)
    owner, _ = await owner_manager(admin, dsn, keys)
    try:
        with pytest.raises(NotAuthorizedError, match="'explicit' ceiling"):
            await owner.admin.allow_tools(app, server, ["get_issue"])
        await admin.admin.allow_tools(app, server, ["get_issue"])
        assert (await statuses(admin, server))["get_issue"] == "allowed (admin override)"
        await owner.admin.deny_tools(app, server, ["get_issue"])  # tightening is always allowed
        assert (await statuses(admin, server))["get_issue"] == "denied"
    finally:
        await owner.close()


async def test_owner_allows_above_a_lowered_ceiling_stop_working(
    admin_am: AgentManager, dsn: str, keys: LocalKeyring
) -> None:
    admin, app = admin_am, admin_am.application_name
    server = await setup_server(admin)
    await admin.admin.discover(server)
    await admin.admin.make_available(app, server, ceiling_mode="all", owner_can_bind_credentials=True)
    owner, _ = await owner_manager(admin, dsn, keys)
    try:
        await owner.admin.allow_tools(app, server, ["add_comment", "get_issue"])
        assert (await statuses(admin, server))["add_comment"] == "allowed"
    finally:
        await owner.close()

    # The admin lowers the ceiling; nobody edits the owner's rules.
    await admin.admin.make_available(app, server, ceiling_mode="read_only")
    st = await statuses(admin, server)
    assert st["add_comment"] == "above_ceiling" and st["get_issue"] == "allowed"

    # A tool that stops being read-only is switched off the same way (as rediscovery would record it).
    async with admin.db.transaction() as s:
        await s.execute(
            text("UPDATE agent_manager.mcp_server_tools SET annotations = '{\"readOnlyHint\": false}' "
                 "WHERE name = 'get_issue' AND mcp_server_id = (SELECT id FROM agent_manager.mcp_servers "
                 "WHERE name = :n)"), {"n": server})  # fmt: skip
    assert (await statuses(admin, server))["get_issue"] == "above_ceiling"

    # Publishing an agent that needs it explains why.
    prompt, agent = f"p{uuid.uuid4().hex[:6]}", f"a{uuid.uuid4().hex[:6]}"
    await admin.prompts.create(PromptSpec(name=prompt, template="x"))
    await admin.prompts.set_label(prompt, "prod", version=1)
    await admin.agents.save_draft(AgentSpec(name=agent, description="x", model="m", prompt=f"{prompt}@prod",
                                            mcp_servers=[McpBinding(server=server, tools=["add_comment"])]))  # fmt: skip
    with pytest.raises(ValidationFailedError, match="above the ceiling"):
        await admin.agents.publish(agent)


async def test_a_changed_tool_is_held_however_it_was_enabled(admin_am: AgentManager) -> None:
    admin, app = admin_am, admin_am.application_name
    server = await setup_server(admin)
    await admin.admin.discover(server)
    await admin.admin.make_available(
        app, server, ceiling_mode="all", mode="all"
    )  # no rules: the mode decides
    assert set((await statuses(admin, server)).values()) == {"allowed"}

    await admin.admin.upsert_server(server_spec(server, variant="2"))  # rewords add_comment, adds link_issues
    report = await admin.admin.discover(server)
    assert report.changed == ("add_comment",) and report.added == ("link_issues",)
    st = await statuses(admin, server)
    assert st["add_comment"] == "needs_review (changed)"  # held, although only the mode enabled it
    assert st["link_issues"] == "allowed"  # new_tools: auto
    assert st["get_issue"] == "allowed"
    await admin.admin.approve_schema(app, server, ["add_comment"])
    assert (await statuses(admin, server))["add_comment"] == "allowed"


async def test_new_tools_can_be_held_for_review(admin_am: AgentManager, dsn: str, keys: LocalKeyring) -> None:
    admin, app = admin_am, admin_am.application_name
    server = await setup_server(admin)
    await admin.admin.discover(server)
    await admin.admin.make_available(
        app, server, ceiling_mode="read_only", mode="read_only", new_tools="review"
    )
    st = await statuses(admin, server)
    assert st["get_issue"] == st["search_issues"] == "needs_review (new)"
    assert st["add_comment"] == "not_allowed"  # the mode does not want it, so nothing to review

    owner, _ = await owner_manager(admin, dsn, keys)
    try:
        await owner.admin.approve_schema(app, server, ["get_issue"])
        assert (await statuses(admin, server))["get_issue"] == "allowed"
        with pytest.raises(NotAuthorizedError, match="only a platform admin"):
            await owner.admin.set_new_tools(app, server, "auto")
    finally:
        await owner.close()
    await admin.admin.set_new_tools(app, server, "auto")  # accepts the rest as they are now
    assert (await statuses(admin, server))["search_issues"] == "allowed"


async def test_grant_info_and_history_record_the_policy(admin_am: AgentManager) -> None:
    admin, app = admin_am, admin_am.application_name
    server = await setup_server(admin)
    await admin.admin.discover(server)
    await admin.admin.make_available(app, server, ceiling_mode="read_only", new_tools="review")
    g: Any = {x.server: x for x in await admin.mcp.servers()}[server]
    assert (g.ceiling_mode, g.new_tools) == ("read_only", "review")
    await admin.admin.allow_tools(app, server, ["add_comment"])
    history = await admin.admin.grant_history(app)
    assert any(h["tool"] == "add_comment" and h["change"].get("by_admin") for h in history)
