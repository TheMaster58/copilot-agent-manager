"""Liveness and readiness probes, outside the versioned API.

- ``GET /healthz``: the process is up. Never touches the database, so a slow database does
  not get healthy pods restarted.
- ``GET /readyz``: the database answers and its schema is at this package's migration head.
  Returns 503 until both hold, so a load balancer only sends traffic to instances that can
  serve it. The body never includes connection details.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import text

from cam.db import migrate
from cam_server.deps import DatabaseDep, ServerSettingsDep

log = logging.getLogger("cam_server")

router = APIRouter(tags=["health"])


class Liveness(BaseModel):
    status: Literal["ok"] = "ok"


class MigrationStatus(BaseModel):
    current: str | None = Field(description="Revision the database is at; null before the first migration")
    head: str = Field(description="Revision this server needs")
    up_to_date: bool


class Readiness(BaseModel):
    status: Literal["ready", "not_ready"]
    database: Literal["ok", "unreachable"]
    migrations: MigrationStatus | None = Field(default=None, description="Present when the database answered")


@router.get("/healthz", summary="Liveness probe")
async def liveness() -> Liveness:
    return Liveness()


@router.get(
    "/readyz",
    summary="Readiness probe",
    responses={503: {"model": Readiness, "description": "Database unreachable or schema not at head"}},
)
async def readiness(db: DatabaseDep, settings: ServerSettingsDep, response: Response) -> Readiness:
    head = migrate.head_revision()
    try:
        async with asyncio.timeout(settings.readiness_timeout_s), db.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            current = await conn.run_sync(migrate.current_revision)
    except Exception as exc:
        log.warning("readiness: database unreachable: %s", type(exc).__name__)
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return Readiness(status="not_ready", database="unreachable")
    migrations = MigrationStatus(current=current, head=head, up_to_date=current == head)
    if not migrations.up_to_date:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return Readiness(
        status="ready" if migrations.up_to_date else "not_ready", database="ok", migrations=migrations
    )
