"""FastAPI dependencies shared by the routers.

Use the ``Annotated`` aliases in route signatures::

    @router.get("/things")
    async def list_things(session: SessionDep) -> list[Thing]: ...
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db.engine import Database
from cam.settings import CamSettings
from cam_server.settings import ServerSettings


def get_server_settings(request: Request) -> ServerSettings:
    settings: ServerSettings = request.app.state.server_settings
    return settings


def get_cam_settings(request: Request) -> CamSettings:
    settings: CamSettings | None = getattr(request.app.state, "cam_settings", None)
    if settings is None:
        raise RuntimeError("cam settings are not loaded; is the app running under its lifespan?")
    return settings


def get_database(request: Request) -> Database:
    db: Database | None = getattr(request.app.state, "db", None)
    if db is None:
        raise RuntimeError("the database is not started; is the app running under its lifespan?")
    return db


async def get_session(db: Annotated[Database, Depends(get_database)]) -> AsyncIterator[AsyncSession]:
    """One session in one transaction per request: committed on success, rolled back on any error."""
    async with db.transaction() as session:
        yield session


ServerSettingsDep = Annotated[ServerSettings, Depends(get_server_settings)]
CamSettingsDep = Annotated[CamSettings, Depends(get_cam_settings)]
DatabaseDep = Annotated[Database, Depends(get_database)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
