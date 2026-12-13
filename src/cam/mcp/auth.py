"""Bind credentials to MCP servers and render them into headers or environment variables."""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass
from typing import Any

from jinja2 import StrictUndefined, TemplateError
from jinja2.sandbox import SandboxedEnvironment
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from cam.crypto.bundle import KIND_FIELDS, SecretBundle
from cam.crypto.vault import CredentialVault
from cam.db import models as m
from cam.db.engine import Database
from cam.errors import AlreadyExistsError, NotFoundError, ValidationFailedError

_JINJA = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False)


@dataclass(frozen=True, slots=True)
class Injected:
    """Secret headers / env vars for one connection, plus the values to scrub from output."""

    headers: dict[str, str]
    env: dict[str, str]
    auth_id: uuid.UUID | None
    credential_id: uuid.UUID | None
    credential_version: int | None
    fingerprint: str | None
    scrub: tuple[str, ...]

    def __repr__(self) -> str:
        return (
            f"Injected(headers={sorted(self.headers)}, env={sorted(self.env)}, "
            f"credential_id={self.credential_id}, version={self.credential_version})"
        )

    @classmethod
    def empty(cls) -> Injected:
        return cls({}, {}, None, None, None, None, ())


@dataclass(frozen=True, slots=True)
class AuthBindingInfo:
    id: uuid.UUID
    server: str
    application_id: uuid.UUID | None
    tenant_id: str | None
    credential: str
    targets: dict[str, list[str]]  # {"headers": [...names], "env": [...names]}


def _render(
    injection: dict[str, dict[str, str]], secret: dict[str, Any], public: dict[str, Any]
) -> dict[str, dict[str, str]]:
    def basic_auth() -> str:
        raw = f"{public.get('username', '')}:{secret.get('password', '')}"
        return base64.b64encode(raw.encode()).decode()

    out: dict[str, dict[str, str]] = {}
    for target, entries in injection.items():
        out[target] = {
            k: _JINJA.from_string(v).render(secret=secret, public=public, basic_auth=basic_auth)
            for k, v in entries.items()
        }
    return out


def injection_problems(
    kind: str, public_meta: dict[str, Any], injection: dict[str, dict[str, str]]
) -> list[str]:
    """Render the templates with placeholder values; anything undefined is a mistake."""
    secret_fields, _ = KIND_FIELDS[kind]
    names = public_meta.get("variables", []) if kind == "env" else sorted(secret_fields)
    fake_secret = {n: "x" for n in names}
    try:
        _render(injection, fake_secret, public_meta)
    except TemplateError as exc:
        return [
            f"injection template error: {exc} (fields available: secret.{', secret.'.join(names) or '-'})"
        ]
    used = "".join(v for entries in injection.values() for v in entries.values())
    if "secret." not in used and "basic_auth()" not in used:
        return ["injection does not use any secret field, so the credential would never be sent"]
    return []


class McpAuthService:
    def __init__(self, db: Database, vault: CredentialVault) -> None:
        self._db = db
        self._vault = vault

    async def bind(
        self,
        server_id: uuid.UUID,
        credential_name: str,
        injection: dict[str, dict[str, str]],
        *,
        application_id: uuid.UUID | None = None,
        tenant_id: str | None = None,
        actor: str | None = None,
    ) -> AuthBindingInfo:
        async with self._db.transaction() as s:
            server = await s.get(m.McpServer, server_id)
            if server is None:
                raise NotFoundError("MCP server", str(server_id))
            cred = await s.scalar(select(m.Credential).where(m.Credential.name == credential_name))
            if cred is None:
                raise NotFoundError("credential", credential_name)
            problems = injection_problems(cred.kind, cred.public_meta, injection)
            if server.transport == "http" and "env" in injection:
                problems.append("an http server takes credentials in 'headers', not 'env'")
            if server.transport == "local" and "headers" in injection:
                problems.append("a local server takes credentials in 'env', not 'headers'")
            if problems:
                raise ValidationFailedError(f"auth binding for {server.name!r}", problems)
            row = m.McpServerAuth(
                mcp_server_id=server.id,
                application_id=application_id,
                tenant_id=tenant_id,
                credential_id=cred.id,
                injection=injection,
                created_by=actor,
            )
            s.add(row)
            try:
                await s.flush()
            except IntegrityError as exc:
                scope = f"application={application_id}, tenant={tenant_id}"
                raise AlreadyExistsError("auth binding", f"{server.name} ({scope})") from exc
            s.add(m.CredentialEvent(credential_id=cred.id, event="bound", actor=actor,
                                    detail={"server": server.name, "application_id": str(application_id),
                                            "tenant_id": tenant_id}))  # fmt: skip
            return self._info(row, server.name, cred.name)

    async def unbind(self, auth_id: uuid.UUID, *, actor: str | None = None) -> None:
        async with self._db.transaction() as s:
            row = await s.get(m.McpServerAuth, auth_id)
            if row is None:
                raise NotFoundError("auth binding", str(auth_id))
            s.add(m.CredentialEvent(credential_id=row.credential_id, event="unbound", actor=actor))
            await s.delete(row)

    async def find(
        self, s: AsyncSession, server_id: uuid.UUID, application_id: uuid.UUID | None, tenant_id: str | None
    ) -> m.McpServerAuth | None:
        """Lookup order: (server, app, tenant) -> (server, app) -> (server default)."""
        candidates: list[tuple[uuid.UUID | None, str | None]] = []
        if application_id is not None and tenant_id is not None:
            candidates.append((application_id, tenant_id))
        if application_id is not None:
            candidates.append((application_id, None))
        candidates.append((None, None))
        for app_id, tenant in candidates:
            row = await s.scalar(
                select(m.McpServerAuth).where(
                    m.McpServerAuth.mcp_server_id == server_id,
                    m.McpServerAuth.application_id.is_(None)
                    if app_id is None
                    else m.McpServerAuth.application_id == app_id,
                    m.McpServerAuth.tenant_id.is_(None)
                    if tenant is None
                    else m.McpServerAuth.tenant_id == tenant,
                )
            )
            if row is not None:
                return row
        return None

    async def resolve(
        self, server_id: uuid.UUID, application_id: uuid.UUID | None = None, tenant_id: str | None = None
    ) -> Injected:
        """Decrypt and render the credential for one connection. Empty when nothing is bound."""
        async with self._db.transaction() as s:
            row = await self.find(s, server_id, application_id, tenant_id)
            if row is None:
                return Injected.empty()
            auth_id, credential_id, injection = row.id, row.credential_id, row.injection
        bundle: SecretBundle = await self._vault.open(credential_id)
        rendered = _render(injection, dict(bundle), bundle.public)
        info = await self._vault.info_by_id(credential_id)
        return Injected(
            headers=rendered.get("headers", {}),
            env=rendered.get("env", {}),
            auth_id=auth_id,
            credential_id=credential_id,
            credential_version=info.version,
            fingerprint=info.fingerprint,
            scrub=tuple(bundle.secret_values()),
        )

    async def list(self, server_id: uuid.UUID | None = None) -> list[AuthBindingInfo]:
        async with self._db.transaction() as s:
            q = (
                select(m.McpServerAuth, m.McpServer.name, m.Credential.name)
                .join(m.McpServer, m.McpServer.id == m.McpServerAuth.mcp_server_id)
                .join(m.Credential, m.Credential.id == m.McpServerAuth.credential_id)
                .order_by(m.McpServer.name)
            )
            if server_id is not None:
                q = q.where(m.McpServerAuth.mcp_server_id == server_id)
            return [self._info(row, sname, cname) for row, sname, cname in await s.execute(q)]

    @staticmethod
    def _info(row: m.McpServerAuth, server: str, credential: str) -> AuthBindingInfo:
        return AuthBindingInfo(
            id=row.id,
            server=server,
            application_id=row.application_id,
            tenant_id=row.tenant_id,
            credential=credential,
            targets={k: sorted(v) for k, v in row.injection.items()},
        )
