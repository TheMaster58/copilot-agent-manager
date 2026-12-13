"""Tools: builtin SDK tools and registered Python functions, per application."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotFoundError
from cam.registry.tools import ToolRegistry
from cam.services._common import application_id
from cam.specs import ToolSpec
from cam.views import ToolInfo


@dataclass(frozen=True, slots=True)
class RegistrySyncReport:
    upserted: tuple[str, ...]
    missing_in_registry: tuple[str, ...]
    """Custom tools stored for the application but not registered in this process."""


def _info(t: m.Tool) -> ToolInfo:
    return ToolInfo(
        name=t.name, kind=t.kind, description=t.description, enabled=t.enabled, registry_key=t.registry_key
    )


class ToolService:
    def __init__(self, db: Database, application: str) -> None:
        self._db = db
        self._app = application

    async def upsert(self, spec: ToolSpec) -> ToolInfo:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            values = {
                "application_id": app_id,
                "name": spec.name,
                "kind": spec.kind,
                "description": spec.description,
                "parameters_schema": spec.parameters_schema,
                "registry_key": spec.registry_key if spec.kind == "custom" else None,
                "skip_permission": spec.skip_permission,
                "overrides_built_in": spec.overrides_built_in,
                "defer": spec.defer,
            }
            base = insert(m.Tool).values(**values)
            stmt = base.on_conflict_do_update(
                index_elements=["application_id", "name"],
                set_={k: base.excluded[k] for k in values if k not in ("application_id", "name")}
                | {"updated_at": datetime.now(UTC)},
            ).returning(m.Tool)
            row = (await s.execute(stmt)).scalar_one()
            return _info(row)

    async def register_builtins(self, names: list[str]) -> list[ToolInfo]:
        return [await self.upsert(ToolSpec(name=n, kind="builtin")) for n in names]

    async def sync_registry(self, registry: ToolRegistry) -> RegistrySyncReport:
        upserted = [(await self.upsert(spec)).name for spec in registry.specs()]
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            stored = await s.scalars(
                select(m.Tool.registry_key).where(m.Tool.application_id == app_id, m.Tool.kind == "custom")
            )
            missing = sorted(k for k in stored if k is not None and k not in registry)
        return RegistrySyncReport(upserted=tuple(upserted), missing_in_registry=tuple(missing))

    async def list(self) -> list[ToolInfo]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            rows = await s.scalars(
                select(m.Tool).where(m.Tool.application_id == app_id).order_by(m.Tool.name)
            )
            return [_info(r) for r in rows]

    async def set_enabled(self, name: str, enabled: bool) -> None:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            row = await s.scalar(select(m.Tool).where(m.Tool.application_id == app_id, m.Tool.name == name))
            if row is None:
                raise NotFoundError("tool", name)
            row.enabled = enabled
            row.updated_at = datetime.now(UTC)
