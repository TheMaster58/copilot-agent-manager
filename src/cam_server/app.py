"""The FastAPI app factory.

``create_app()`` builds the app without touching the database or reading ``CAM_DSN``; the
lifespan opens the database when the server starts. That keeps ``cam-server openapi`` and
tests that only need the schema free of any database.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import cam
from cam.db import migrate
from cam.db.engine import Database
from cam.settings import CamSettings
from cam_server.api import health
from cam_server.api import v1 as api_v1
from cam_server.middleware import RequestIdMiddleware
from cam_server.openapi import install_openapi, operation_id
from cam_server.problems import install_problem_handlers
from cam_server.settings import ServerSettings

log = logging.getLogger("cam_server")

DESCRIPTION = """\
REST API for copilot-agent-manager: manage agents, prompts, skills, MCP servers and pipelines,
and launch and watch runs.

Errors are `application/problem+json` (RFC 9457). Switch on `type`; quote `request_id` when
reporting a problem.
"""


def create_app(
    settings: ServerSettings | None = None,
    *,
    cam_settings: CamSettings | None = None,
    database: Database | None = None,
) -> FastAPI:
    """Build the app.

    ``cam_settings`` defaults to ``CamSettings()`` (``CAM_*`` variables), read at startup.
    Pass ``database`` to share an existing :class:`~cam.db.engine.Database`; the app then
    leaves disposing it to you.
    """
    settings = settings or ServerSettings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cs = cam_settings or CamSettings()
        app.state.cam_settings = cs
        if cs.auto_migrate:
            log.info("CAM_AUTO_MIGRATE is set: upgrading the database schema")
            await migrate.upgrade(cs.dsn)
        db = database or Database(cs.dsn, pool_size=cs.pool_size, echo=cs.echo_sql)
        app.state.db = db
        try:
            yield
        finally:
            app.state.db = None
            if database is None:
                await db.dispose()

    app = FastAPI(
        title="cam-server",
        version=cam.__version__,
        description=DESCRIPTION,
        root_path=settings.root_path,
        openapi_url="/api/openapi.json",
        docs_url="/api/docs" if settings.docs else None,
        redoc_url=None,
        generate_unique_id_function=operation_id,
        lifespan=lifespan,
        openapi_tags=[
            {"name": "health", "description": "Liveness and readiness probes"},
            {"name": "meta", "description": "Server and API version"},
        ],
    )
    app.state.server_settings = settings
    app.state.db = None

    install_problem_handlers(app, request_id_header=settings.request_id_header)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=[settings.request_id_header],
        )
    # Added last so it is outermost: CORS preflights and every error carry the id too.
    app.add_middleware(RequestIdMiddleware, header=settings.request_id_header)

    app.include_router(health.router)
    app.include_router(api_v1.router)
    install_openapi(app)
    return app
