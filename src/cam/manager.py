"""AgentManager: the one object consuming projects use."""

from __future__ import annotations

import asyncio
import builtins
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any

from pydantic import BaseModel

from cam.crypto.keys import KeyProvider
from cam.crypto.kms import key_provider_from_settings
from cam.crypto.vault import CredentialVault
from cam.db import migrate
from cam.db.engine import Database
from cam.errors import CamError, NotFoundError, SchemaOutOfDateError
from cam.mcp.auth import McpAuthService
from cam.mcp.discovery import Lister, McpDiscoveryService
from cam.mcp.scoping import AppToolView, ToolScope
from cam.pipeline.engine import PipelineEngine, PipelineResult
from cam.pipeline.runs import PipelineRunInfo, PipelineRunService
from cam.pipeline.worker import Worker
from cam.registry.tools import ToolRegistry, default_registry
from cam.registry.transforms import TransformRegistry, default_transforms
from cam.runtime.events import CamEvent, EventBus
from cam.runtime.render import SkillMaterializer
from cam.runtime.runner import AgentResult, AgentRunner
from cam.sdk.client import ClientManager
from cam.sdk.copilot_auth import CopilotAuthService
from cam.services.admin import AdminFacade
from cam.services.agents import AgentService
from cam.services.applications import ApplicationService
from cam.services.grants import GrantService, ServerGrantInfo
from cam.services.maintenance import MaintenanceService
from cam.services.mcp import McpService
from cam.services.pipelines import PipelineService
from cam.services.prompts import PromptService
from cam.services.roles import RoleService
from cam.services.runs import RunService
from cam.services.skills import SkillService
from cam.services.tools import ToolService
from cam.settings import CamSettings
from cam.specs import ApplicationSpec, PipelineSpec
from cam.views import ApplicationInfo, LabelMove, PipelineSummary, PipelineVersionInfo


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


class PipelineFacade:
    """Define, publish and run pipelines of agents. ``run`` executes inline in the caller's event loop."""

    def __init__(self, manager: AgentManager, service: PipelineService, engine: PipelineEngine,
                 runs: PipelineRunService) -> None:  # fmt: skip
        self._am = manager
        self._service = service
        self._engine = engine
        self.runs = runs

    async def save_draft(self, spec: PipelineSpec) -> PipelineVersionInfo:
        return await self._service.save_draft(spec, actor=self._am.actor)

    async def publish(self, name: str, *, version: int | None = None, label: str | None = None,
                      reason: str | None = None) -> PipelineVersionInfo:  # fmt: skip
        return await self._service.publish(
            name, version=version, label=label, actor=self._am.actor, reason=reason
        )

    async def apply(self, spec: PipelineSpec, *, label: str | None = "prod") -> PipelineVersionInfo:
        """Save ``spec`` as a draft and publish it (reusing an identical version), moving ``label``."""
        await self.save_draft(spec)
        return await self.publish(spec.name, label=label)

    async def set_label(
        self, name: str, label: str, *, version: int, reason: str | None = None
    ) -> PipelineVersionInfo:
        return await self._service.set_label(
            name, label, version=version, actor=self._am.actor, reason=reason
        )

    async def get(self, ref: str) -> PipelineVersionInfo:
        return await self._service.get(ref)

    async def versions(self, name: str) -> builtins.list[PipelineVersionInfo]:
        return await self._service.versions(name)

    async def list(self) -> builtins.list[PipelineSummary]:
        return await self._service.list()

    async def label_history(self, name: str) -> builtins.list[LabelMove]:
        return await self._service.label_history(name)

    async def start(self, ref: str, input: Any, *, tenant_id: str | None = None,
                    correlation_id: str | None = None) -> uuid.UUID:  # fmt: skip
        """Queue a run for a worker (``cam worker``) and return its id at once."""
        return await self._engine.start(
            ref, input, tenant_id=tenant_id, correlation_id=correlation_id, actor=self._am.actor
        )

    async def execute(self, run_id: uuid.UUID) -> PipelineResult:
        """Execute a queued, approved or abandoned run here, until it finishes or waits again."""
        return await self._engine.execute(run_id, actor=self._am.actor)

    async def approve(self, run_id: uuid.UUID, step: str, *, approved: bool = True, note: str | None = None,
                      by: str | None = None) -> str:  # fmt: skip
        """Decide a waiting approval step (as ``by``, default the manager's actor) and queue the run again."""
        who = by or self._am.actor
        if not who:
            raise CamError("approve needs an actor: pass by= or create the manager with actor=")
        return await self._engine.approve(run_id, step, by=who, approved=approved, note=note)

    async def cancel(self, run_id: uuid.UUID, *, by: str | None = None) -> str:
        return await self._engine.cancel(run_id, by=by or self._am.actor or "unknown")

    async def result(self, run_id: uuid.UUID) -> PipelineResult:
        return await self._engine.result(run_id)

    def worker(self, *, concurrency: int = 4, poll_s: float = 1.0, grace_s: float = 10.0,
               listen: bool = True) -> Worker:  # fmt: skip
        """A worker that executes this application's queued runs; ``await worker.run(stop=event)``."""
        return Worker(self._engine, concurrency=concurrency, poll_s=poll_s, grace_s=grace_s,
                      listen_dsn=self._am.settings.dsn if listen else None)  # fmt: skip

    async def run(self, ref: str, input: Any, *, tenant_id: str | None = None, correlation_id: str | None = None,
                  raise_on_failure: bool = False) -> PipelineResult:  # fmt: skip
        """Run a pipeline here until it finishes, or until it waits for an approval (status ``waiting``)."""
        return await self._engine.run(
            ref, input, tenant_id=tenant_id, correlation_id=correlation_id, actor=self._am.actor,
            raise_on_failure=raise_on_failure,
        )  # fmt: skip

    async def run_info(self, run_id: Any) -> PipelineRunInfo:
        return await self.runs.get(run_id)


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
        copilot_client_factory: Any = None,
        transforms: TransformRegistry | None = None,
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
        if key_provider is None:
            key_provider = key_provider_from_settings(settings)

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
        self.runs = RunService(self.db, app)
        self.events = EventBus()
        self.clients = ClientManager(settings, factory=copilot_client_factory)
        self._runner = AgentRunner(
            self.db, app, registry=self.registry, clients=self.clients, auth=self._auth,
            skills=SkillMaterializer(self.db, settings.cache_dir), bus=self.events,
            default_timeout_s=settings.run_timeout_s, copilot=CopilotAuthService(self._admin_db, self.vault),
        )  # fmt: skip
        self.maintenance = MaintenanceService(self._admin_db)
        self.transforms = transforms if transforms is not None else default_transforms
        self.pipelines = PipelineFacade(
            self,
            PipelineService(self.db, app),
            PipelineEngine(self.db, app, pipelines=PipelineService(self.db, app), runner=self._runner,
                           transforms=self.transforms, lease_s=self.settings.lease_s,
                           approval_poll_s=self.settings.approval_poll_s),
            PipelineRunService(self.db, app),
        )  # fmt: skip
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
        refresh = getattr(self.vault._keys, "refresh", None)
        if refresh is not None:
            await refresh()  # a KMS provider that must read its current key version first (Vault)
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

    async def run_agent(
        self,
        ref: str,
        input: str,
        *,
        vars: dict[str, Any] | None = None,
        tenant_id: str | None = None,
        entry_agent: str | None = None,
        output: type[BaseModel] | None = None,
        timeout_s: float | None = None,
        working_directory: str | None = None,
        raise_on_failure: bool = False,
    ) -> AgentResult:
        """Run an agent (and its sub-agents) in one Copilot SDK session and record the run."""
        return await self._runner.run(
            ref, input, vars=vars, tenant_id=tenant_id, actor=self.actor, entry_agent=entry_agent, output=output,
            timeout_s=timeout_s, working_directory=working_directory, raise_on_failure=raise_on_failure,
        )  # fmt: skip

    async def stream_agent(self, ref: str, input: str, **kwargs: Any) -> AsyncIterator[CamEvent]:
        """Run an agent and yield its events as they happen. The last event is ``cam.run_finished``."""
        queue: asyncio.Queue[CamEvent | None] = asyncio.Queue()
        unsubscribe = self.events.subscribe(queue.put_nowait)
        task = asyncio.create_task(self.run_agent(ref, input, **kwargs))
        task.add_done_callback(lambda _: queue.put_nowait(None))
        run_id = None
        try:
            while (ev := await queue.get()) is not None:
                if run_id is None:
                    run_id = ev.agent_run_id
                if ev.agent_run_id == run_id:
                    yield ev
            result = await task
            from datetime import UTC, datetime

            yield CamEvent(result.run_id, -1, "cam.run_finished", result.agent, None, None,
                           {"status": result.status, "error": result.error}, datetime.now(UTC))  # fmt: skip
        finally:
            unsubscribe()

    async def close(self) -> None:
        await self.clients.stop()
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
    if key_provider is None:
        key_provider = key_provider_from_settings(settings)
    if hasattr(key_provider, "refresh"):
        await key_provider.refresh()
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
