"""Roles: platform admins and application owners."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotAuthorizedError


@dataclass(frozen=True, slots=True)
class Principal:
    name: str
    platform_admin: bool
    owns: frozenset[uuid.UUID]

    def owns_app(self, app_id: uuid.UUID) -> bool:
        return self.platform_admin or app_id in self.owns


class RoleService:
    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    async def principal(s: AsyncSession, name: str | None) -> Principal:
        if not name:
            raise NotAuthorizedError(
                "this action needs an actor: open the manager with actor='you@example.com'"
            )
        rows = await s.execute(
            select(m.RoleBinding.role, m.RoleBinding.application_id).where(m.RoleBinding.principal == name)
        )
        admin, owns = False, set()
        for role, app_id in rows:
            if role == "platform_admin":
                admin = True
            elif app_id is not None:
                owns.add(app_id)
        return Principal(name, admin, frozenset(owns))

    async def bootstrap(self, principal: str) -> bool:
        """Make ``principal`` the first platform admin. Works only while no roles exist."""
        async with self._db.transaction() as s:
            await s.execute(select(func.pg_advisory_xact_lock(0x63616D)))  # 'cam'
            count = await s.scalar(select(func.count()).select_from(m.RoleBinding))
            if count:
                return False
            await s.execute(
                insert(m.RoleBinding).values(
                    principal=principal, role="platform_admin", granted_by="bootstrap"
                )
            )
            return True

    async def grant(
        self, principal: str, role: str, application_id: uuid.UUID | None, *, actor: str | None
    ) -> None:
        async with self._db.transaction() as s:
            await s.execute(
                insert(m.RoleBinding)
                .values(principal=principal, role=role, application_id=application_id, granted_by=actor)
                .on_conflict_do_nothing()
            )

    async def revoke(self, principal: str, role: str, application_id: uuid.UUID | None) -> None:
        async with self._db.transaction() as s:
            await s.execute(
                delete(m.RoleBinding).where(
                    m.RoleBinding.principal == principal,
                    m.RoleBinding.role == role,
                    m.RoleBinding.application_id.is_(None)
                    if application_id is None
                    else m.RoleBinding.application_id == application_id,
                )
            )

    async def list(self) -> list[tuple[str, str, str | None]]:
        async with self._db.transaction() as s:
            rows = await s.execute(
                select(m.RoleBinding.principal, m.RoleBinding.role, m.Application.name)
                .join(m.Application, m.Application.id == m.RoleBinding.application_id, isouter=True)
                .order_by(m.RoleBinding.principal)
            )
            return [(p, r, a) for p, r, a in rows]
