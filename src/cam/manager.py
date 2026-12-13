"""AgentManager: the one object consuming projects use."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import TracebackType

from cam.crypto.keys import KeyProvider, LocalKeyring
from cam.crypto.vault import CredentialVault
from cam.db import migrate
from cam.db.engine import Database
from cam.errors import CamError, NotFoundError, SchemaOutOfDateError
from cam.mcp.auth import McpAuthService
from cam.mcp.discovery import Lister, McpDiscoveryService
from cam.mcp.scoping import AppToolView, ToolScope
from cam.registry.tools import ToolRegistry, default_registry
from cam.services.admin import AdminFacade
from cam.services.agents import AgentService
from cam.services.applications import ApplicationService
from cam.services.grants import GrantService, ServerGrantInfo
from cam.services.mcp import McpService
from cam.services.prompts import PromptService
from cam.services.roles import RoleService
from cam.services.skills import SkillService
from cam.services.tools import ToolService
from cam.settings import CamSettings
from cam.specs import ApplicationSpec
from cam.views import ApplicationInfo


class McpReadFacade:
    """Read-only view of the MCP tools this application can see. No secrets, no changes."""

    def __init__(self, manager: AgentManager) -> None:
        self._am = manager

    async def servers(self) -> list[ServerGrantInfo]:
        return await self._am._grants.server_grants(self._am.application.id)

    async def list_tools(
        self, server: str | None = None, *, include_removed: bool = False
    ) -> list[AppToolView]:
        """Every tool the server(s) expose, with this application's status for each.

        ``server=None`` lists all servers, including ones not granted (status ``not_granted``).
        """
        if server is not None:
            await self._am._mcp.get(server)  # NotFoundError for unknown names
        return await self._am._scope.app_tools(
            self._am.application.id, server, include_removed=include_removed
        )

    async def allowed_tools(self, server: str) -> list[str]:
        return [t.name for t in await self.list_tools(server) if t.app_status == "allowed"]


class AgentManager:
    """Entry point bound to one application.

    ``async with AgentManager.from_settings(application="qa-pipeline") as am:`` checks the
    schema version, loads the application, syncs registered tools and exposes the services.
    Pass ``actor=`` to use ``am.admin`` (grants, credentials, MCP servers).
    """

    def __init__(
        self,
        settings: CamSettings,
        *,
        application: str | None = None,
        registry: ToolRegistry | None = None,
        create_application: bool = False,
        actor: str | None = None,
        key_provider: KeyProvider | None = None,
        mcp_lister: Lister | None = None,
    ) -> None:
        app = application or settings.application
        if not app:
            raise CamError("no application given: pass application=... or set CAM_APPLICATION")
        self.settings = settings
        self.application_name = app
        self.actor = actor
        self.registry = registry if registry is not None else default_registry
        self._create_application = create_application
        self.db = Database(settings.dsn, pool_size=settings.pool_size, echo=settings.echo_sql)
        self._admin_db = (
            Database(settings.admin_dsn, pool_size=settings.pool_size, echo=settings.echo_sql)
            if settings.admin_dsn
            else self.db
        )
        if key_provider is None and settings.master_keys is not None:
            key_provider = LocalKeyring.from_string(settings.master_keys.get_secret_value())

        self.applications = ApplicationService(self.db)
        self.prompts = PromptService(self.db, app)
        self.skills = SkillService(self.db, app)
        self.tools = ToolService(self.db, app)
        self.agents = AgentService(
            self.db, app, registry=self.registry, allowed_models=settings.allowed_models
        )

        self._mcp = McpService(self.db)
        self._grants = GrantService(self.db)
        self._roles = RoleService(self.db)
        self._scope = ToolScope(self.db)
        self.vault = CredentialVault(self._admin_db, key_provider, cache_ttl_s=settings.secret_cache_ttl)
        self._auth = McpAuthService(self._admin_db, self.vault)
        self._discovery = McpDiscoveryService(self._admin_db, self._auth, lister=mcp_lister)
        self.mcp = McpReadFacade(self)
        self._application: ApplicationInfo | None = None

    @classmethod
    def from_settings(
        cls,
        settings: CamSettings | None = None,
        *,
        application: str | None = None,
        registry: ToolRegistry | None = None,
        create_application: bool = False,
        actor: str | None = None,
        key_provider: KeyProvider | None = None,
    ) -> AgentManager:
        return cls(
            settings or CamSettings(),  # dsn comes from CAM_DSN
            application=application,
            registry=registry,
            create_application=create_application,
            actor=actor,
            key_provider=key_provider,
        )

    @property
    def application(self) -> ApplicationInfo:
        if self._application is None:
            raise CamError("AgentManager is not started; use 'async with' or call start()")
        return self._application

    @property
    def admin(self) -> AdminFacade:
        """Grants, credentials, MCP servers and roles. Every call checks the actor's role."""
        return AdminFacade(
            self._admin_db,
            self.actor,
            mcp=self._mcp,
            grants=self._grants,
            roles=self._roles,
            vault=self.vault,
            auth=self._auth,
            discovery=self._discovery,
        )

    async def start(self) -> None:
        head = migrate.head_revision()
        current = await migrate.current(self.settings.dsn)
        if current != head:
            if not self.settings.auto_migrate:
                raise SchemaOutOfDateError(
                    f"database is at revision {current!r}, this package needs {head!r}; "
                    "run 'cam db upgrade' or set CAM_AUTO_MIGRATE=true"
                )
            await migrate.upgrade(self.settings.dsn)
        try:
            self._application = await self.applications.get(self.application_name)
        except NotFoundError:
            if not self._create_application:
                raise
            self._application = await self.applications.ensure(ApplicationSpec(name=self.application_name))
        if self.registry.keys():
            await self.tools.sync_registry(self.registry)

    async def close(self) -> None:
        await self.db.dispose()
        if self._admin_db is not self.db:
            await self._admin_db.dispose()

    async def __aenter__(self) -> AgentManager:
        try:
            await self.start()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.close()


@asynccontextmanager
async def open_admin(
    settings: CamSettings,
    *,
    actor: str | None,
    key_provider: KeyProvider | None = None,
    mcp_lister: Lister | None = None,
) -> AsyncIterator[AdminFacade]:
    """Admin tools without binding to one application (MCP servers, credentials, roles, grants)."""
    head = migrate.head_revision()
    current = await migrate.current(settings.dsn)
    if current != head:
        raise SchemaOutOfDateError(f"database is at revision {current!r}, this package needs {head!r}")
    db = Database(settings.admin_dsn or settings.dsn, pool_size=settings.pool_size, echo=settings.echo_sql)
    if key_provider is None and settings.master_keys is not None:
        key_provider = LocalKeyring.from_string(settings.master_keys.get_secret_value())
    vault = CredentialVault(db, key_provider, cache_ttl_s=settings.secret_cache_ttl)
    auth = McpAuthService(db, vault)
    try:
        yield AdminFacade(
            db,
            actor,
            mcp=McpService(db),
            grants=GrantService(db),
            roles=RoleService(db),
            vault=vault,
            auth=auth,
            discovery=McpDiscoveryService(db, auth, lister=mcp_lister),
        )
    finally:
        await db.dispose()
