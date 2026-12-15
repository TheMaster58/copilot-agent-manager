"""Which Copilot token a session uses.

A Copilot token (a fine-grained PAT with "Copilot Requests", or an OAuth user token) is stored as an
encrypted ``bearer`` credential and bound to an application, optionally for one tenant. Lookup order
for a session: (application, tenant) -> (application) -> the process's ``COPILOT_GITHUB_TOKEN``.
The token goes into the session's ``github`` option, so each tenant's sessions run on its own
Copilot seat and premium requests, and it is scrubbed from every stored event.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cam.crypto.vault import CredentialVault
from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotFoundError, ValidationFailedError


@dataclass(frozen=True, slots=True)
class CopilotToken:
    token: str
    credential_id: uuid.UUID
    credential_version: int
    fingerprint: str | None
    scope: str  # "application" or "tenant"


@dataclass(frozen=True, slots=True)
class CopilotBindingInfo:
    id: uuid.UUID
    application: str
    tenant_id: str | None
    credential: str
    created_by: str | None
    created_at: datetime


class CopilotAuthService:
    def __init__(self, db: Database, vault: CredentialVault) -> None:
        self._db = db
        self._vault = vault

    async def bind(
        self,
        application_id: uuid.UUID,
        credential: str,
        *,
        tenant_id: str | None = None,
        actor: str | None = None,
    ) -> CopilotBindingInfo:
        async with self._db.transaction() as s:
            cred = await s.scalar(select(m.Credential).where(m.Credential.name == credential))
            if cred is None:
                raise NotFoundError("credential", credential)
            if cred.kind != "bearer":
                raise ValidationFailedError(
                    f"Copilot token {credential!r}",
                    [f"must be a 'bearer' credential (a token), not {cred.kind!r}"],
                )
            if cred.revoked_at is not None:
                raise ValidationFailedError(f"Copilot token {credential!r}", ["the credential is revoked"])
            row = await self._find_exact(s, application_id, tenant_id)
            if row is None:
                row = m.CopilotAuth(application_id=application_id, tenant_id=tenant_id, credential_id=cred.id,
                                    created_by=actor)  # fmt: skip
                s.add(row)
            else:
                row.credential_id, row.created_by = cred.id, actor
            await s.flush()
            app = await s.get_one(m.Application, application_id)
            return CopilotBindingInfo(row.id, app.name, tenant_id, credential, actor, row.created_at)

    async def unbind(self, application_id: uuid.UUID, tenant_id: str | None = None) -> bool:
        async with self._db.transaction() as s:
            row = await self._find_exact(s, application_id, tenant_id)
            if row is None:
                return False
            await s.delete(row)
            return True

    async def list(self, application_id: uuid.UUID | None = None) -> list[CopilotBindingInfo]:
        async with self._db.transaction() as s:
            q = (
                select(m.CopilotAuth, m.Application.name, m.Credential.name)
                .join(m.Application, m.Application.id == m.CopilotAuth.application_id)
                .join(m.Credential, m.Credential.id == m.CopilotAuth.credential_id)
                .order_by(m.Application.name, m.CopilotAuth.tenant_id.nulls_first())
            )
            if application_id is not None:
                q = q.where(m.CopilotAuth.application_id == application_id)
            return [
                CopilotBindingInfo(r.id, app, r.tenant_id, cred, r.created_by, r.created_at)
                for r, app, cred in (await s.execute(q)).all()
            ]

    async def resolve(self, application_id: uuid.UUID, tenant_id: str | None) -> CopilotToken | None:
        """The token for a session of ``application_id`` / ``tenant_id``, or None to use the process token."""
        async with self._db.transaction() as s:
            row, scope = None, "application"
            if tenant_id is not None:
                row, scope = await self._find_exact(s, application_id, tenant_id), "tenant"
            if row is None:
                row, scope = await self._find_exact(s, application_id, None), "application"
            if row is None:
                return None
            credential_id = row.credential_id
        bundle = await self._vault.open(credential_id)
        info = await self._vault.info_by_id(credential_id)
        return CopilotToken(str(bundle["token"]), credential_id, info.version, info.fingerprint, scope)

    @staticmethod
    async def _find_exact(
        s: AsyncSession, application_id: uuid.UUID, tenant_id: str | None
    ) -> m.CopilotAuth | None:
        return await s.scalar(
            select(m.CopilotAuth).where(
                m.CopilotAuth.application_id == application_id,
                m.CopilotAuth.tenant_id.is_(None)
                if tenant_id is None
                else m.CopilotAuth.tenant_id == tenant_id,
            )
        )
