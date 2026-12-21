"""MCP servers, discovery, grants, agent tool pins, credentials and roles, against real Postgres."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from cam import (
    AgentManager,
    CamSettings,
    CredentialError,
    DiscoveryError,
    LocalKeyring,
    NotAuthorizedError,
    ToolRegistry,
    ValidationFailedError,
    generate_key,
)
from cam.specs import AgentSpec, CredentialSpec, McpAuthBinding, McpBinding, McpServerSpec, PromptSpec

SERVER_SCRIPT = str(Path(__file__).resolve().parent.parent / "examples" / "mcp" / "issues_server.py")
TOKEN = "demo-" + "x" * 24


def server_spec(name: str, variant: str = "1") -> McpServerSpec:
    return McpServerSpec(
        name=name,
        transport="local",
        command=sys.executable,
        args=[SERVER_SCRIPT],
        env={"ISSUES_VARIANT": variant},
        timeout_ms=20_000,
    )


def uname(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


async def setup_server(am: AgentManager, *, app_scoped: bool = False) -> str:
    name = uname("issues")
    await am.admin.upsert_server(server_spec(name))
    cred = uname("cred").replace("_", "-")
    await am.admin.put_credential(
        CredentialSpec(name=cred, kind="env", secret={"ISSUES_API_TOKEN": TOKEN}),
        owner_application=am.application_name if app_scoped else None,
    )
    await am.admin.bind_auth(
        McpAuthBinding(
            server=name,
            credential=cred,
            injection={"env": {"ISSUES_API_TOKEN": "{{ secret.ISSUES_API_TOKEN }}"}},
            application=am.application_name if app_scoped else None,
        )
    )
    return name


async def test_discovery_needs_the_credential_and_tracks_changes(admin_am: AgentManager) -> None:
    am = admin_am
    name = uname("issues")
    await am.admin.upsert_server(server_spec(name))
    with pytest.raises(DiscoveryError):
        await am.admin.discover(name)  # no credential bound: the server refuses to start
    info = await am._mcp.get(name)
    assert info.last_discovery_error is not None and TOKEN not in str(info.last_discovery_error)

    await am.admin.put_credential(
        CredentialSpec(name=name.replace("_", "-"), kind="env", secret={"ISSUES_API_TOKEN": TOKEN})
    )
    await am.admin.bind_auth(
        McpAuthBinding(
            server=name,
            credential=name.replace("_", "-"),
            injection={"env": {"ISSUES_API_TOKEN": "{{ secret.ISSUES_API_TOKEN }}"}},
        )
    )
    first = await am.admin.discover(name)
    assert first.added == ("add_comment", "delete_issue", "get_issue", "search_issues")
    assert (await am.admin.discover(name)).changed_anything is False

    await am.admin.upsert_server(server_spec(name, variant="2"))
    second = await am.admin.discover(name)
    assert second.added == ("link_issues",) and second.changed == ("add_comment",) and second.removed == ()

    await am.admin.upsert_server(server_spec(name, variant="1"))
    third = await am.admin.discover(name)
    assert third.removed == ("link_issues",)
    history = await am._mcp.discovery_history(name)
    assert [h["status"] for h in history] == ["succeeded"] * 4 + ["failed"]


async def test_credentials_are_only_stored_encrypted(admin_am: AgentManager) -> None:
    am = admin_am
    info = await am.admin.put_credential(
        CredentialSpec(name=uname("c").replace("_", "-"), kind="bearer", secret={"token": "tok-" + "s" * 30})
    )
    async with am.db.transaction() as s:
        row = (
            (await s.execute(text("SELECT * FROM credentials WHERE id = :id"), {"id": info.id}))
            .mappings()
            .one()
        )
    dumped = b"".join(v if isinstance(v, bytes) else str(v).encode() for v in row.values())
    assert b"sssssssss" not in dumped
    assert row["kek_id"] == "local:v1" and row["version"] == 1

    assert (await am.vault.open(info.id))["token"].startswith("tok-")
    rotated = await am.admin.rotate_credential(info.name, {"token": "tok-new-value-123"})
    assert rotated.version == 2 and rotated.fingerprint != info.fingerprint
    assert (await am.vault.open(info.id))["token"] == "tok-new-value-123"
    await am.admin.revoke_credential(info.name)
    with pytest.raises(CredentialError):
        await am.vault.open(info.id)


async def test_secret_looking_config_is_refused() -> None:
    with pytest.raises(ValueError, match="look like secrets"):
        McpServerSpec(name="x", transport="http", url="https://x", headers={"Authorization": "Bearer abc"})


async def test_grant_modes_statuses_and_schema_review(admin_am: AgentManager) -> None:
    am = admin_am
    name = await setup_server(am)
    await am.admin.discover(name)

    statuses = {t.name: t.app_status for t in await am.mcp.list_tools(name)}
    assert set(statuses.values()) == {"not_granted"}

    await am.admin.make_available(am.application_name, name, ceiling_mode="read_only")
    await am.admin.set_mode(am.application_name, name, "read_only")
    statuses = {t.name: t.app_status for t in await am.mcp.list_tools(name)}
    assert statuses == {
        "get_issue": "allowed",
        "search_issues": "allowed",
        "add_comment": "not_allowed",
        "delete_issue": "not_allowed",
    }

    with pytest.raises(ValidationFailedError, match="ceiling"):
        await am.admin.set_mode(am.application_name, name, "all")

    await am.admin.allow_tools(am.application_name, name, ["add_comment"])
    await am.admin.deny_tools(am.application_name, name, ["get_issue"])
    statuses = {t.name: t.app_status for t in await am.mcp.list_tools(name)}
    assert statuses["add_comment"] == "allowed" and statuses["get_issue"] == "denied"

    # The server rewords add_comment: an explicit approval no longer covers it.
    await am.admin.upsert_server(server_spec(name, variant="2"))
    await am.admin.discover(name)
    statuses = {t.name: t.app_status for t in await am.mcp.list_tools(name)}
    assert statuses["add_comment"] == "needs_review" and statuses["link_issues"] == "not_allowed"
    await am.admin.approve_schema(am.application_name, name, ["add_comment"])
    assert "add_comment" in await am.mcp.allowed_tools(name)

    with pytest.raises(ValidationFailedError, match="not in the server's current catalog"):
        await am.admin.allow_tools(am.application_name, name, ["no_such_tool"])


async def _agent(am: AgentManager, name: str, binding: McpBinding) -> AgentSpec:
    if "planner" not in await am.prompts.list():
        await am.prompts.create(PromptSpec(name="planner", template="Plan tests."))
        await am.prompts.set_label("planner", "prod", version=1)
    return AgentSpec(
        name=name, description="Plans tests", model="gpt-5.4", prompt="planner@prod", mcp_servers=[binding]
    )


async def test_agent_mcp_pins_are_checked_at_publish(admin_am: AgentManager) -> None:
    am = admin_am
    name = await setup_server(am)
    await am.admin.discover(name)

    with pytest.raises(ValidationFailedError, match="not available to application"):
        await am.agents.save_draft(await _agent(am, "planner", McpBinding(server=name, tools=["get_issue"])))

    await am.admin.make_available(am.application_name, name, ceiling_mode="read_only", mode="read_only")
    await am.agents.save_draft(
        await _agent(
            am,
            "planner",
            McpBinding(server=name, tools=["get_issue", "search_issues"], required=["get_issue"]),
        )
    )
    v1 = await am.agents.publish("planner", label="prod")
    assert v1.mcp[0].tools == ("get_issue", "search_issues") and v1.mcp[0].required == ("get_issue",)

    await am.agents.save_draft(
        await _agent(am, "planner", McpBinding(server=name, tools=["get_issue", "delete_issue"]))
    )
    with pytest.raises(ValidationFailedError) as exc:
        await am.agents.publish("planner")
    assert f"{name}-delete_issue: not_allowed" in str(exc.value)

    await am.agents.save_draft(await _agent(am, "planner", McpBinding(server=name, tools=["*"])))
    star = await am.agents.publish("planner")
    assert star.mcp[0].tools == ("get_issue", "search_issues")

    # Revoking a tool after publish shows up in the agent's access report.
    await am.admin.deny_tools(am.application_name, name, ["search_issues"])
    access = await am.agents.mcp_access("planner@prod")
    assert access[name] == {"get_issue": "allowed", "search_issues": "denied"}
    used = {t.name: t.used_by for t in await am.mcp.list_tools(name)}
    assert used["get_issue"] == ("planner",) and used["delete_issue"] == ()


async def test_auth_lookup_order(admin_am: AgentManager) -> None:
    am = admin_am
    server = uname("issues")
    await am.admin.upsert_server(server_spec(server))
    for cred, token in (("default", "demo-default"), ("app", "demo-app"), ("tenant", "demo-tenant")):
        await am.admin.put_credential(
            CredentialSpec(
                name=f"{server}-{cred}".replace("_", "-"), kind="env", secret={"ISSUES_API_TOKEN": token}
            )
        )
    inj = {"env": {"ISSUES_API_TOKEN": "{{ secret.ISSUES_API_TOKEN }}"}}
    pre = server.replace("_", "-")
    await am.admin.bind_auth(McpAuthBinding(server=server, credential=f"{pre}-default", injection=inj))
    await am.admin.make_available(am.application_name, server)
    await am.admin.bind_auth(
        McpAuthBinding(server=server, credential=f"{pre}-app", injection=inj, application=am.application_name)
    )
    await am.admin.bind_auth(
        McpAuthBinding(
            server=server,
            credential=f"{pre}-tenant",
            injection=inj,
            application=am.application_name,
            tenant_id="acme",
        )
    )
    sid, aid = (await am._mcp.get(server)).id, am.application.id
    assert (await am._auth.resolve(sid)).env["ISSUES_API_TOKEN"] == "demo-default"
    assert (await am._auth.resolve(sid, aid)).env["ISSUES_API_TOKEN"] == "demo-app"
    assert (await am._auth.resolve(sid, aid, "acme")).env["ISSUES_API_TOKEN"] == "demo-tenant"
    assert (await am._auth.resolve(sid, aid, "other")).env["ISSUES_API_TOKEN"] == "demo-app"

    with pytest.raises(ValidationFailedError, match="does not use any secret"):
        await am.admin.bind_auth(
            McpAuthBinding(
                server=server,
                credential=f"{pre}-app",
                injection={"env": {"X": "1"}},
                application=am.application_name,
                tenant_id="t2",
            )
        )


async def test_roles_owner_within_ceiling(admin_am: AgentManager, dsn: str, keys: LocalKeyring) -> None:
    admin = admin_am
    server = await setup_server(admin)
    await admin.admin.discover(server)
    await admin.admin.make_available(
        admin.application_name, server, ceiling_mode="read_only", owner_can_bind_credentials=True
    )
    owner = f"owner-{uuid.uuid4().hex[:6]}@example.com"
    await admin.admin.grant_role(owner, "app_owner", admin.application_name)

    async with AgentManager(
        CamSettings(dsn=dsn),
        application=admin.application_name,
        actor=owner,
        key_provider=keys,
        registry=ToolRegistry(),
    ) as am:
        await am.admin.set_mode(am.application_name, server, "read_only")
        await am.admin.allow_tools(
            am.application_name, server, ["get_issue"]
        )  # read-only: within the ceiling
        with pytest.raises(NotAuthorizedError, match="ceiling"):  # not read-only: above it
            await am.admin.allow_tools(am.application_name, server, ["add_comment"])
        with pytest.raises(ValidationFailedError, match="ceiling"):
            await am.admin.set_mode(am.application_name, server, "all")
        with pytest.raises(NotAuthorizedError):
            await am.admin.make_available(am.application_name, server, ceiling_mode="all")
        with pytest.raises(NotAuthorizedError):
            await am.admin.put_credential(
                CredentialSpec(name=uname("p").replace("_", "-"), kind="bearer", secret={"token": "abc"})
            )
        own = await am.admin.put_credential(
            CredentialSpec(
                name=uname("own").replace("_", "-"), kind="env", secret={"ISSUES_API_TOKEN": TOKEN}
            ),
            owner_application=am.application_name,
        )
        await am.admin.bind_auth(
            McpAuthBinding(
                server=server,
                credential=own.name,
                application=am.application_name,
                injection={"env": {"ISSUES_API_TOKEN": "{{ secret.ISSUES_API_TOKEN }}"}},
            )
        )
        report = await am.admin.discover(server, application=am.application_name)
        assert report.credential_fingerprint == own.fingerprint
        with pytest.raises(NotAuthorizedError):
            await am.admin.discover(server)  # default credential needs a platform admin

    # Another application's owner cannot touch this one.
    other_app = f"test-{uuid.uuid4().hex[:10]}"
    async with AgentManager(
        CamSettings(dsn=dsn),
        application=other_app,
        actor=owner,
        key_provider=keys,
        registry=ToolRegistry(),
        create_application=True,
    ) as other:
        with pytest.raises(NotAuthorizedError):
            await other.admin.allow_tools(other_app, server, ["get_issue"])

    async with AgentManager(
        CamSettings(dsn=dsn), application=admin.application_name, registry=ToolRegistry()
    ) as anonymous:
        with pytest.raises(NotAuthorizedError, match="needs an actor"):
            await anonymous.admin.grants(anonymous.application_name)


async def test_oauth_client_credentials_refresh_once(admin_am: AgentManager) -> None:
    am = admin_am
    calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
        calls.append(form)
        return httpx.Response(200, json={"access_token": f"at-{len(calls)}-abcdef", "expires_in": 3600})

    am.vault._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    info = await am.admin.put_credential(
        CredentialSpec(
            name=uname("oauth").replace("_", "-"),
            kind="oauth2_client_credentials",
            secret={"client_secret": "cs-123456"},
            public_meta={"client_id": "cam", "token_url": "https://auth.example/token", "scopes": ["read"]},
        )
    )
    first = await am.vault.open(info.id)
    second = await am.vault.open(info.id)
    assert first["access_token"] == second["access_token"] == "at-1-abcdef"
    assert len(calls) == 1 and calls[0]["grant_type"] == "client_credentials" and calls[0]["scope"] == "read"
    stored = await am.vault.info(info.name)
    assert stored.expires_at is not None and stored.version == 2

    # Force expiry: the next open refreshes again.
    async with am.db.transaction() as s:
        await s.execute(text("UPDATE credentials SET expires_at = now() WHERE id = :id"), {"id": info.id})
    am.vault._cache.clear()
    assert (await am.vault.open(info.id))["access_token"] == "at-2-abcdef"


async def test_rekey_moves_every_credential(admin_am: AgentManager, dsn: str) -> None:
    am = admin_am
    info = await am.admin.put_credential(
        CredentialSpec(name=uname("rk").replace("_", "-"), kind="bearer", secret={"token": "rekey-me-please"})
    )
    old_key = am.vault.keys._keys["v1"]  # type: ignore[attr-defined]
    import base64

    new_b64 = generate_key()
    both = LocalKeyring.from_string(f"v2:{new_b64},v1:{base64.b64encode(old_key).decode()}")
    am.vault._keys = both
    report = await am.admin.rekey()
    assert report.moved >= 1 and report.kek_id == "local:v2"
    # Other tests' credentials use other keys; they are reported, not fatal.
    assert info.name not in report.failed
    assert (await am.vault.info(info.name)).kek_id == "local:v2"
    am.vault._keys = LocalKeyring.from_string(f"v2:{new_b64}")
    am.vault._cache.clear()
    assert (await am.vault.open(info.id))["token"] == "rekey-me-please"
