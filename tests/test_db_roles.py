"""The CAM_ADMIN_DSN split, with a real database role that cannot read credentials.

The application role (CAM_DSN) gets every table except ``credentials``. Only the code that decrypts
secrets (the vault, discovery, session building) uses the admin role (CAM_ADMIN_DSN).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from cam import AgentManager, CamSettings, LocalKeyring, ToolRegistry
from cam.specs import AgentSpec, McpBinding, PromptSpec
from cam.testing import FakeCopilotClient, FakeSession
from tests.test_mcp import TOKEN, setup_server


def plain(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql").render_as_string(hide_password=False)


@pytest.fixture
async def app_role_dsn(dsn: str) -> AsyncIterator[str]:
    role = f"cam_app_{uuid.uuid4().hex[:8]}"
    password = uuid.uuid4().hex
    conn = await asyncpg.connect(plain(dsn))
    try:
        await conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        await conn.execute(f"GRANT USAGE ON SCHEMA agent_manager TO {role}")
        await conn.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA agent_manager TO {role}"
        )
        await conn.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA agent_manager TO {role}")
        await conn.execute(f"REVOKE ALL ON agent_manager.credentials FROM {role}")
    finally:
        await conn.close()
    yield make_url(dsn).set(username=role, password=password).render_as_string(hide_password=False)
    conn = await asyncpg.connect(plain(dsn))
    try:
        await conn.execute(f"DROP OWNED BY {role}")
        await conn.execute(f"DROP ROLE {role}")
    finally:
        await conn.close()


async def prepare(am: AgentManager) -> str:
    """A server with an encrypted token, granted to the app, and an agent that uses it."""
    server = await setup_server(am)
    await am.admin.discover(server)
    await am.admin.make_available(am.application_name, server, mode="all", ceiling_mode="all")
    await am.prompts.create(PromptSpec(name="triager", template="You triage issues."))
    await am.prompts.set_label("triager", "prod", version=1)
    await am.agents.save_draft(
        AgentSpec(name="triager", description="Triage", model="gpt-5-mini", prompt="triager@prod",
                  mcp_servers=[McpBinding(server=server, tools=["get_issue"])])
    )  # fmt: skip
    await am.agents.publish("triager", label="prod")
    return server


def manager(
    am: AgentManager, settings: CamSettings, keys: LocalKeyring, registry: ToolRegistry
) -> AgentManager:
    return AgentManager(
        settings, application=am.application_name, actor=am.actor, key_provider=keys, registry=registry
    )


async def test_the_app_role_cannot_read_credentials_but_sessions_still_get_them(
    admin_am: AgentManager, dsn: str, app_role_dsn: str, keys: LocalKeyring, registry: ToolRegistry
) -> None:
    server = await prepare(admin_am)

    # The application role really is locked out of the table.
    conn = await asyncpg.connect(plain(app_role_dsn))
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetch("SELECT * FROM agent_manager.credentials")
    finally:
        await conn.close()

    captured: dict[str, Any] = {}

    async def script(session: FakeSession, prompt: str) -> str:
        captured.update(session.kwargs)
        return "done"

    # Split: registry work on the app role, secrets through the admin role. The run gets the token.
    async with manager(admin_am, CamSettings(dsn=app_role_dsn, admin_dsn=dsn), keys, registry) as split:
        fake = FakeCopilotClient(script)
        split.clients._factory = lambda: fake
        assert [a.name for a in await split.agents.list()] == ["triager"]
        await split.admin.discover(server)
        result = await split.run_agent("triager", "Look at PROJ-1")
        assert result.ok, result.error
    assert captured["mcp"]["servers"][server]["env"]["ISSUES_API_TOKEN"] == TOKEN

    # Without CAM_ADMIN_DSN the app role alone cannot build that session.
    async with manager(admin_am, CamSettings(dsn=app_role_dsn), keys, registry) as alone:
        fake = FakeCopilotClient(script)
        alone.clients._factory = lambda: fake
        try:
            result = await alone.run_agent("triager", "Look at PROJ-1")
        except Exception as exc:  # either way it is the database refusal
            error = str(exc)
        else:
            assert not result.ok
            error = str(result.error)
    assert "permission denied" in error.lower()
