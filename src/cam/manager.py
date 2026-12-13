"""AgentManager: the one object consuming projects use."""

from __future__ import annotations

from types import TracebackType

from cam.db import migrate
from cam.db.engine import Database
from cam.errors import CamError, SchemaOutOfDateError
from cam.registry.tools import ToolRegistry, default_registry
from cam.services.agents import AgentService
from cam.services.applications import ApplicationService
from cam.services.prompts import PromptService
from cam.services.skills import SkillService
from cam.services.tools import ToolService
from cam.settings import CamSettings
from cam.specs import ApplicationSpec
from cam.views import ApplicationInfo


class AgentManager:
    """Entry point bound to one application.

    ``async with AgentManager.from_settings(application="qa-pipeline") as am:`` checks the
    schema version, loads the application, syncs registered tools and exposes the services.
    """

    def __init__(
        self,
        settings: CamSettings,
        *,
        application: str | None = None,
        registry: ToolRegistry | None = None,
        create_application: bool = False,
    ) -> None:
        app = application or settings.application
        if not app:
            raise CamError("no application given: pass application=... or set CAM_APPLICATION")
        self.settings = settings
        self.application_name = app
        self.registry = registry if registry is not None else default_registry
        self._create_application = create_application
        self.db = Database(settings.dsn, pool_size=settings.pool_size, echo=settings.echo_sql)
        self.applications = ApplicationService(self.db)
        self.prompts = PromptService(self.db, app)
        self.skills = SkillService(self.db, app)
        self.tools = ToolService(self.db, app)
        self.agents = AgentService(
            self.db, app, registry=self.registry, allowed_models=settings.allowed_models
        )
        self._application: ApplicationInfo | None = None

    @classmethod
    def from_settings(
        cls,
        settings: CamSettings | None = None,
        *,
        application: str | None = None,
        registry: ToolRegistry | None = None,
        create_application: bool = False,
    ) -> AgentManager:
        return cls(
            settings or CamSettings(),  # dsn comes from CAM_DSN
            application=application,
            registry=registry,
            create_application=create_application,
        )

    @property
    def application(self) -> ApplicationInfo:
        if self._application is None:
            raise CamError("AgentManager is not started; use 'async with' or call start()")
        return self._application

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
        if self._create_application:
            self._application = await self.applications.ensure(ApplicationSpec(name=self.application_name))
        else:
            self._application = await self.applications.get(self.application_name)
        if self.registry.keys():
            await self.tools.sync_registry(self.registry)

    async def close(self) -> None:
        await self.db.dispose()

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
