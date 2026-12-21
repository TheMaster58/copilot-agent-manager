"""AdminFacade: every grant, credential and MCP server change goes through here.

Each method checks the acting principal's role first:

* platform admins may do anything;
* application owners may manage their own application, within the ceiling a
  platform admin set for each server.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from cam.crypto.vault import CredentialInfo, CredentialVault, RekeyReport
from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotAuthorizedError, NotFoundError
from cam.mcp.auth import AuthBindingInfo, McpAuthService
from cam.mcp.discovery import DiscoveryReport, McpDiscoveryService
from cam.sdk.copilot_auth import CopilotAuthService, CopilotBindingInfo
from cam.services._common import application_id
from cam.services.grants import GrantService, Mode, NewTools, ServerGrantInfo
from cam.services.mcp import McpServerInfo, McpService
from cam.services.roles import Principal, RoleService
from cam.specs import AppMcpGrant, CredentialSpec, McpAuthBinding, McpServerSpec


class AdminFacade:
    def __init__(
        self,
        db: Database,
        actor: str | None,
        *,
        mcp: McpService,
        grants: GrantService,
        roles: RoleService,
        vault: CredentialVault,
        auth: McpAuthService,
        discovery: McpDiscoveryService,
    ) -> None:
        self._db = db
        self.actor = actor
        self._mcp = mcp
        self._grants = grants
        self._roles = roles
        self._vault = vault
        self._auth = auth
        self._discovery = discovery
        self._copilot = CopilotAuthService(db, vault)

    # -- helpers -------------------------------------------------------------------
    async def _principal(self) -> Principal:
        async with self._db.transaction() as s:
            return await RoleService.principal(s, self.actor)

    async def _require_admin(self, what: str) -> Principal:
        p = await self._principal()
        if not p.platform_admin:
            raise NotAuthorizedError(f"{p.name!r} needs the platform_admin role to {what}")
        return p

    async def _ids(self, app: str, server: str) -> tuple[uuid.UUID, uuid.UUID]:
        async with self._db.transaction() as s:
            return await application_id(s, app), (await McpService.row(s, server)).id

    async def _require_app(
        self, app: str, what: str, server: str | None = None
    ) -> tuple[Principal, uuid.UUID]:
        p = await self._principal()
        async with self._db.transaction() as s:
            app_id = await application_id(s, app)
            if not p.owns_app(app_id):
                raise NotAuthorizedError(f"{p.name!r} needs platform_admin or app_owner of {app!r} to {what}")
            if server is not None and not p.platform_admin:
                srv = await McpService.row(s, server)
                if await s.get(m.ApplicationMcpServer, (app_id, srv.id)) is None:
                    raise NotAuthorizedError(
                        f"MCP server {server!r} is not available to {app!r}; a platform admin must make it available"
                    )
        return p, app_id

    # -- roles -----------------------------------------------------------------------
    async def bootstrap(self, principal: str | None = None) -> bool:
        """First platform admin (defaults to the actor). Only works on an empty role table."""
        name = principal or self.actor
        if not name:
            raise NotAuthorizedError("bootstrap needs a principal")
        return await self._roles.bootstrap(name)

    async def grant_role(self, principal: str, role: str, application: str | None = None) -> None:
        await self._require_admin("grant roles")
        app_id = None
        if application is not None:
            async with self._db.transaction() as s:
                app_id = await application_id(s, application)
        await self._roles.grant(principal, role, app_id, actor=self.actor)

    async def revoke_role(self, principal: str, role: str, application: str | None = None) -> None:
        await self._require_admin("revoke roles")
        app_id = None
        if application is not None:
            async with self._db.transaction() as s:
                app_id = await application_id(s, application)
        await self._roles.revoke(principal, role, app_id)

    async def roles(self) -> list[tuple[str, str, str | None]]:
        await self._require_admin("list roles")
        return await self._roles.list()

    # -- MCP servers --------------------------------------------------------------------
    async def upsert_server(self, spec: McpServerSpec, *, discover: bool = False) -> McpServerInfo:
        await self._require_admin("register MCP servers")
        info, changed = await self._mcp.upsert(spec)
        if discover and changed:
            await self._discovery.discover(spec.name, actor=self.actor)
            info = await self._mcp.get(spec.name)
        return info

    async def discover(
        self, server: str, *, application: str | None = None, tenant_id: str | None = None
    ) -> DiscoveryReport:
        if application is None:
            await self._require_admin("run discovery with the server's default credential")
            app_id = None
        else:
            _, app_id = await self._require_app(application, "run discovery", server)
        return await self._discovery.discover(
            server, application_id=app_id, tenant_id=tenant_id, actor=self.actor
        )

    async def sync_all(self) -> dict[str, DiscoveryReport | str]:
        await self._require_admin("sync every MCP server")
        out: dict[str, DiscoveryReport | str] = {}
        for srv in await self._mcp.list():
            if not srv.enabled:
                continue
            try:
                out[srv.name] = await self._discovery.discover(srv.name, actor=self.actor)
            except Exception as exc:
                out[srv.name] = str(exc)
        return out

    # -- grants -------------------------------------------------------------------------
    async def make_available(
        self,
        application: str,
        server: str,
        *,
        ceiling_mode: Mode = "explicit",
        mode: Mode = "explicit",
        owner_can_bind_credentials: bool = False,
        new_tools: NewTools = "auto",
    ) -> None:
        """Let ``application`` use ``server``. Owners then choose tools within ``ceiling_mode``:
        ``all`` any tool, ``read_only`` read-only tools, ``explicit`` only tools an admin allows."""
        await self._require_admin("make MCP servers available to applications")
        app_id, server_id = await self._ids(application, server)
        await self._grants.make_available(
            app_id, server_id, ceiling_mode=ceiling_mode, mode=mode,
            owner_can_bind_credentials=owner_can_bind_credentials, new_tools=new_tools, actor=self.actor,
        )  # fmt: skip

    async def set_new_tools(self, application: str, server: str, value: NewTools) -> None:
        """``review``: hold every newly discovered tool until approved; ``auto``: let the mode decide."""
        p, _ = await self._require_app(application, "change how new tools are handled", server)
        app_id, server_id = await self._ids(application, server)
        await self._grants.set_new_tools(
            app_id, server_id, value, by_admin=p.platform_admin, actor=self.actor
        )

    async def revoke_server(self, application: str, server: str) -> None:
        await self._require_admin("remove an MCP server from an application")
        app_id, server_id = await self._ids(application, server)
        await self._grants.revoke(app_id, server_id, actor=self.actor)

    async def set_mode(self, application: str, server: str, mode: Mode) -> None:
        await self._require_app(application, "change the grant mode", server)
        app_id, server_id = await self._ids(application, server)
        await self._grants.set_mode(app_id, server_id, mode, actor=self.actor)

    async def allow_tools(
        self, application: str, server: str, tools: list[str], *, note: str | None = None
    ) -> None:
        p, _ = await self._require_app(application, "allow tools", server)
        app_id, server_id = await self._ids(application, server)
        await self._grants.set_tools(
            app_id, server_id, tools, allowed=True, by_admin=p.platform_admin, note=note, actor=self.actor
        )

    async def deny_tools(
        self, application: str, server: str, tools: list[str], *, note: str | None = None
    ) -> None:
        p, _ = await self._require_app(application, "deny tools", server)
        app_id, server_id = await self._ids(application, server)
        await self._grants.set_tools(
            app_id, server_id, tools, allowed=False, by_admin=p.platform_admin, note=note, actor=self.actor
        )

    async def approve_schema(self, application: str, server: str, tools: list[str]) -> None:
        """Approve tools as they are now (new tools under ``new_tools: review``, or changed schemas)."""
        await self._require_app(application, "approve tools", server)
        app_id, server_id = await self._ids(application, server)
        await self._grants.approve_schema(app_id, server_id, tools, actor=self.actor)

    async def clear_tools(self, application: str, server: str, tools: list[str]) -> None:
        p, _ = await self._require_app(application, "clear tool rules", server)
        app_id, server_id = await self._ids(application, server)
        await self._grants.clear_tools(app_id, server_id, tools, by_admin=p.platform_admin, actor=self.actor)

    async def grant(self, application: str, grant: AppMcpGrant) -> None:
        """Convenience: set the mode, then allow and deny tools, in one call."""
        await self.set_mode(application, grant.server, grant.mode)
        if grant.allow:
            await self.allow_tools(application, grant.server, grant.allow)
        if grant.deny:
            await self.deny_tools(application, grant.server, grant.deny)

    async def grants(self, application: str) -> list[ServerGrantInfo]:
        _, app_id = await self._require_app(application, "view grants")
        return await self._grants.server_grants(app_id)

    async def grant_history(self, application: str) -> list[dict[str, Any]]:
        _, app_id = await self._require_app(application, "view grant history")
        return await self._grants.history(app_id)

    # -- credentials ----------------------------------------------------------------------
    async def put_credential(
        self, spec: CredentialSpec, *, owner_application: str | None = None
    ) -> CredentialInfo:
        if owner_application is None:
            await self._require_admin("store platform credentials")
            owner_id = None
        else:
            p, owner_id = await self._require_app(owner_application, "store application credentials")
            if not p.platform_admin and not await self._owner_may_bind_any(owner_id):
                raise NotAuthorizedError(
                    f"no MCP server lets the owner of {owner_application!r} bind credentials; ask a platform admin"
                )
        return await self._vault.put(spec, owner_application_id=owner_id, actor=self.actor)

    async def rotate_credential(self, name: str, secret: dict[str, str]) -> CredentialInfo:
        await self._require_credential(name, "rotate")
        return await self._vault.rotate(name, secret, actor=self.actor)

    async def revoke_credential(self, name: str) -> CredentialInfo:
        await self._require_credential(name, "revoke")
        return await self._vault.revoke(name, actor=self.actor)

    async def credentials(self, *, owner_application: str | None = None) -> list[CredentialInfo]:
        if owner_application is None:
            await self._require_admin("list all credentials")
            return await self._vault.list()
        _, app_id = await self._require_app(owner_application, "list credentials")
        return await self._vault.list(owner_application_id=app_id)

    async def rekey(self, *, to_kek_id: str | None = None) -> RekeyReport:
        await self._require_admin("re-wrap credentials under a new master key")
        return await self._vault.rekey(to_kek_id=to_kek_id, actor=self.actor)

    async def bind_auth(self, binding: McpAuthBinding) -> AuthBindingInfo:
        async with self._db.transaction() as s:
            server = await McpService.row(s, binding.server)
            cred = await s.scalar(select(m.Credential).where(m.Credential.name == binding.credential))
            if cred is None:
                raise NotFoundError("credential", binding.credential)
            server_id, cred_owner = server.id, cred.owner_application_id
        if binding.application is None:
            await self._require_admin("set a server's default credential")
            app_id = None
        else:
            p, app_id = await self._require_app(binding.application, "bind credentials", binding.server)
            if not p.platform_admin:
                async with self._db.transaction() as s:
                    g = await s.get(m.ApplicationMcpServer, (app_id, server_id))
                if g is None or not g.owner_can_bind_credentials:
                    raise NotAuthorizedError(
                        f"a platform admin has not allowed owners of {binding.application!r} to bind credentials "
                        f"for {binding.server!r}"
                    )
                if cred_owner != app_id:
                    raise NotAuthorizedError(
                        "application owners can only bind credentials their application owns"
                    )
        return await self._auth.bind(
            server_id, binding.credential, binding.injection, application_id=app_id, tenant_id=binding.tenant_id,
            actor=self.actor,
        )  # fmt: skip

    async def unbind_auth(self, auth_id: uuid.UUID) -> None:
        async with self._db.transaction() as s:
            row = await s.get(m.McpServerAuth, auth_id)
            if row is None:
                raise NotFoundError("auth binding", str(auth_id))
            app_id = row.application_id
            app_name = (await s.get_one(m.Application, app_id)).name if app_id else None
        if app_name is None:
            await self._require_admin("remove a server's default credential")
        else:
            await self._require_app(app_name, "remove credential bindings")
        await self._auth.unbind(auth_id, actor=self.actor)

    async def auth_bindings(self, server: str | None = None) -> list[AuthBindingInfo]:
        await self._require_admin("list credential bindings")
        server_id = None
        if server is not None:
            server_id = (await self._mcp.get(server)).id
        return await self._auth.list(server_id)

    # -- Copilot tokens --------------------------------------------------------------
    async def bind_copilot_token(
        self, application: str, credential: str, *, tenant_id: str | None = None
    ) -> CopilotBindingInfo:
        """Use ``credential`` (a 'bearer' token) as the Copilot token of ``application`` (or one tenant of it).

        Platform admins may bind any credential; application owners only one their application owns.
        """
        p, app_id = await self._require_app(application, "bind its Copilot token")
        if not p.platform_admin:
            info = await self._vault.info(credential)
            if info.owner_application_id != app_id:
                raise NotAuthorizedError(
                    "application owners can only bind credentials their application owns"
                )
        return await self._copilot.bind(app_id, credential, tenant_id=tenant_id, actor=self.actor)

    async def unbind_copilot_token(self, application: str, *, tenant_id: str | None = None) -> bool:
        _, app_id = await self._require_app(application, "remove its Copilot token")
        return await self._copilot.unbind(app_id, tenant_id)

    async def copilot_tokens(self, application: str | None = None) -> list[CopilotBindingInfo]:
        if application is None:
            await self._require_admin("list Copilot token bindings")
            return await self._copilot.list()
        _, app_id = await self._require_app(application, "list its Copilot tokens")
        return await self._copilot.list(app_id)

    async def _require_credential(self, name: str, what: str) -> None:
        p = await self._principal()
        if p.platform_admin:
            return
        info = await self._vault.info(name)
        if info.owner_application_id is None or info.owner_application_id not in p.owns:
            raise NotAuthorizedError(
                f"{p.name!r} cannot {what} credential {name!r}: it is not owned by their app"
            )

    async def _owner_may_bind_any(self, app_id: uuid.UUID) -> bool:
        async with self._db.transaction() as s:
            row = await s.scalar(
                select(m.ApplicationMcpServer.mcp_server_id).where(
                    m.ApplicationMcpServer.application_id == app_id,
                    m.ApplicationMcpServer.owner_can_bind_credentials.is_(True),
                )
            )
            return row is not None
