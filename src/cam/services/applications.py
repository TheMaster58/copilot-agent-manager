"""Applications: the unit that owns prompts, skills, tools and agents."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import AlreadyExistsError, NotFoundError
from cam.specs import ApplicationSpec
from cam.views import ApplicationInfo


def _info(row: m.Application) -> ApplicationInfo:
    return ApplicationInfo(
        id=row.id,
        name=row.name,
        display_name=row.display_name,
        description=row.description,
        created_at=row.created_at,
    )


class ApplicationService:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(self, spec: ApplicationSpec) -> ApplicationInfo:
        try:
            async with self._db.transaction() as s:
                row = m.Application(
                    name=spec.name,
                    display_name=spec.display_name,
                    description=spec.description,
                    pin_tool_schemas=spec.pin_tool_schemas,
                )
                s.add(row)
                await s.flush()
                await s.refresh(row)
                return _info(row)
        except IntegrityError as exc:
            raise AlreadyExistsError("application", spec.name) from exc

    async def ensure(self, spec: ApplicationSpec) -> ApplicationInfo:
        """Create the application if missing; return it either way."""
        existing = await self.find(spec.name)
        return existing if existing is not None else await self.create(spec)

    async def find(self, name: str) -> ApplicationInfo | None:
        async with self._db.transaction() as s:
            row = await s.scalar(
                select(m.Application).where(m.Application.name == name, m.Application.archived_at.is_(None))
            )
            return _info(row) if row else None

    async def get(self, name: str) -> ApplicationInfo:
        info = await self.find(name)
        if info is None:
            raise NotFoundError("application", name)
        return info

    async def list(self) -> list[ApplicationInfo]:
        async with self._db.transaction() as s:
            rows = await s.scalars(
                select(m.Application).where(m.Application.archived_at.is_(None)).order_by(m.Application.name)
            )
            return [_info(r) for r in rows]

    async def archive(self, name: str) -> None:
        async with self._db.transaction() as s:
            row = await s.scalar(
                select(m.Application).where(m.Application.name == name, m.Application.archived_at.is_(None))
            )
            if row is None:
                raise NotFoundError("application", name)
            row.archived_at = datetime.now(UTC)
