"""CredentialVault: encrypted credentials in Postgres.

Only this module and the key provider ever see plaintext. Read APIs return
:class:`CredentialInfo`, which carries no secret material.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from cam.crypto.bundle import SecretBundle, kind_problems
from cam.crypto.envelope import ALG, Sealed, aad, open_sealed, rewrap, seal
from cam.crypto.keys import KeyProvider
from cam.db import models as m
from cam.db.engine import Database
from cam.errors import AlreadyExistsError, CamError, CredentialError, NotFoundError, ValidationFailedError
from cam.hashing import canonical_json
from cam.observability import METRICS
from cam.specs import CredentialSpec

OAUTH_KINDS = frozenset({"oauth2_client_credentials", "oauth2_refresh_token"})
REFRESH_MARGIN = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class CredentialInfo:
    id: uuid.UUID
    name: str
    kind: str
    fingerprint: str
    kek_id: str
    version: int
    public_meta: dict[str, Any]
    expires_at: datetime | None
    owner_application_id: uuid.UUID | None
    created_by: str | None
    created_at: datetime
    rotated_at: datetime | None
    revoked_at: datetime | None


@dataclass(frozen=True, slots=True)
class RekeyReport:
    moved: int
    failed: tuple[str, ...]
    """Names of credentials whose data key could not be unwrapped with the current keyring."""
    kek_id: str


def _info(row: m.Credential) -> CredentialInfo:
    return CredentialInfo(
        id=row.id,
        name=row.name,
        kind=row.kind,
        fingerprint=row.fingerprint,
        kek_id=row.kek_id,
        version=row.version,
        public_meta=row.public_meta,
        expires_at=row.expires_at,
        owner_application_id=row.owner_application_id,
        created_by=row.created_by,
        created_at=row.created_at,
        rotated_at=row.rotated_at,
        revoked_at=row.revoked_at,
    )


def _sealed(row: m.Credential) -> Sealed:
    return Sealed(ciphertext=row.ciphertext, nonce=row.nonce, wrapped_dek=row.wrapped_dek, kek_id=row.kek_id)


class CredentialVault:
    def __init__(
        self,
        db: Database,
        keys: KeyProvider | None,
        *,
        http: httpx.AsyncClient | None = None,
        cache_ttl_s: float = 300.0,
    ) -> None:
        self._db = db
        self._keys = keys
        self._http = http
        self._cache_ttl = cache_ttl_s
        self._cache: dict[uuid.UUID, tuple[float, int, SecretBundle]] = {}
        self._refresh_locks: dict[uuid.UUID, asyncio.Lock] = {}

    @property
    def keys(self) -> KeyProvider:
        if self._keys is None:
            raise CredentialError(
                "no key provider configured: set CAM_MASTER_KEYS (see 'cam secrets new-key'), choose a KMS with "
                "CAM_KEY_PROVIDER, or pass key_provider="
            )
        return self._keys

    # -- writes -------------------------------------------------------------
    async def put(
        self, spec: CredentialSpec, *, owner_application_id: uuid.UUID | None = None, actor: str | None = None
    ) -> CredentialInfo:
        secret = {k: v.get_secret_value() for k, v in spec.secret.items()}
        public = dict(spec.public_meta)
        if spec.kind == "env":
            public["variables"] = sorted(secret)
        problems = kind_problems(spec.kind, secret, public)
        if problems:
            raise ValidationFailedError(f"credential {spec.name!r}", problems)
        cid = uuid.uuid4()
        sealed = await seal(self.keys, secret, aad(cid, 1, spec.kind))
        row = m.Credential(
            id=cid,
            name=spec.name,
            kind=spec.kind,
            ciphertext=sealed.ciphertext,
            nonce=sealed.nonce,
            wrapped_dek=sealed.wrapped_dek,
            kek_id=sealed.kek_id,
            enc_alg=ALG,
            public_meta=public,
            fingerprint=self.keys.fingerprint(canonical_json(secret).encode()),
            version=1,
            owner_application_id=owner_application_id,
            created_by=actor,
        )
        try:
            async with self._db.transaction() as s:
                s.add(row)
                await s.flush()
                s.add(
                    m.CredentialEvent(
                        credential_id=cid, event="created", actor=actor, detail={"kind": spec.kind}
                    )
                )
                await s.flush()
                await s.refresh(row)
                return _info(row)
        except IntegrityError as exc:
            raise AlreadyExistsError("credential", spec.name) from exc

    async def rotate(
        self,
        name: str,
        secret: dict[str, str],
        *,
        public_meta: dict[str, Any] | None = None,
        actor: str | None = None,
    ) -> CredentialInfo:
        async with self._db.transaction() as s:
            row = await self._row(s, name, lock=True)
            public = dict(row.public_meta if public_meta is None else public_meta)
            if row.kind == "env":
                public["variables"] = sorted(secret)
            problems = kind_problems(row.kind, secret, public)
            if problems:
                raise ValidationFailedError(f"credential {name!r}", problems)
            await self._reseal(s, row, secret)
            row.public_meta = public
            row.fingerprint = self.keys.fingerprint(canonical_json(secret).encode())
            row.rotated_at = datetime.now(UTC)
            row.revoked_at = None
            row.expires_at = None
            s.add(
                m.CredentialEvent(
                    credential_id=row.id, event="rotated", actor=actor, detail={"version": row.version}
                )
            )
            await s.flush()
            self._cache.pop(row.id, None)
            return _info(row)

    async def revoke(self, name: str, *, actor: str | None = None) -> CredentialInfo:
        async with self._db.transaction() as s:
            row = await self._row(s, name, lock=True)
            row.revoked_at = datetime.now(UTC)
            s.add(m.CredentialEvent(credential_id=row.id, event="revoked", actor=actor))
            await s.flush()
            self._cache.pop(row.id, None)
            return _info(row)

    async def rekey(
        self, *, to_kek_id: str | None = None, batch: int = 500, actor: str | None = None
    ) -> RekeyReport:
        """Re-wrap every data key under ``to_kek_id`` (default: the current KEK). Ciphertext is untouched.

        Credentials whose data key cannot be unwrapped (for example, the old key is missing
        from the keyring) are skipped and listed in the report instead of stopping the run.
        """
        refresh = getattr(self.keys, "refresh", None)
        if refresh is not None:
            await refresh()  # e.g. Vault: pick up a key version rotated since start
        target = to_kek_id or self.keys.current_kek_id
        moved = 0
        failed: dict[uuid.UUID, str] = {}
        while True:
            async with self._db.transaction() as s:
                q = select(m.Credential).where(m.Credential.kek_id != target)
                if failed:
                    q = q.where(m.Credential.id.not_in(list(failed)))
                rows = list(await s.scalars(q.limit(batch).with_for_update(skip_locked=True)))
                if not rows:
                    return RekeyReport(moved=moved, failed=tuple(sorted(failed.values())), kek_id=target)
                for row in rows:
                    try:
                        new = await rewrap(self.keys, _sealed(row), target)
                    except CamError:
                        failed[row.id] = row.name
                        continue
                    old_kek = row.kek_id
                    row.wrapped_dek, row.kek_id = new.wrapped_dek, new.kek_id
                    s.add(
                        m.CredentialEvent(
                            credential_id=row.id,
                            event="rekeyed",
                            actor=actor,
                            detail={"from": old_kek, "to": target},
                        )
                    )
                    moved += 1

    # -- reads --------------------------------------------------------------
    async def info(self, name: str) -> CredentialInfo:
        async with self._db.transaction() as s:
            return _info(await self._row(s, name))

    async def info_by_id(self, credential_id: uuid.UUID) -> CredentialInfo:
        async with self._db.transaction() as s:
            row = await s.get(m.Credential, credential_id)
            if row is None:
                raise NotFoundError("credential", str(credential_id))
            return _info(row)

    async def list(self, *, owner_application_id: uuid.UUID | None = None) -> list[CredentialInfo]:
        async with self._db.transaction() as s:
            q = select(m.Credential).order_by(m.Credential.name)
            if owner_application_id is not None:
                q = q.where(m.Credential.owner_application_id == owner_application_id)
            return [_info(r) for r in await s.scalars(q)]

    async def open(self, credential_id: uuid.UUID) -> SecretBundle:
        """Decrypt a credential for use, refreshing an OAuth access token when it is about to expire.

        Under load: the read transaction ends before any refresh (a refresh never waits for a second
        pooled connection while holding one), concurrent callers in this process share one refresh,
        and the row lock in ``_refresh`` makes other processes wait for it instead of refreshing again.
        """
        hit = self._cache.get(credential_id)
        if hit is not None and hit[0] > time.monotonic():
            return hit[2]
        row, secret = await self._read(credential_id)
        if row.kind in OAUTH_KINDS and _needs_refresh(row, secret):
            lock = self._refresh_locks.setdefault(credential_id, asyncio.Lock())
            async with lock:
                hit = self._cache.get(credential_id)
                if hit is not None and hit[0] > time.monotonic():
                    return hit[2]  # another caller in this process refreshed while we waited
                await self._refresh(credential_id)
                row, secret = await self._read(credential_id)
                return self._remember(row, secret)
        return self._remember(row, secret)

    async def _read(self, credential_id: uuid.UUID) -> tuple[m.Credential, dict[str, Any]]:
        async with self._db.transaction() as s:
            row = await s.get(m.Credential, credential_id, populate_existing=True)
            if row is None:
                raise NotFoundError("credential", str(credential_id))
            if row.revoked_at is not None:
                raise CredentialError(f"credential {row.name!r} was revoked")
            secret = await open_sealed(self.keys, _sealed(row), aad(row.id, row.version, row.kind))
            s.expunge(row)
            return row, secret

    def _remember(self, row: m.Credential, secret: dict[str, Any]) -> SecretBundle:
        bundle = SecretBundle(row.name, row.kind, secret, row.public_meta)
        ttl = self._cache_ttl
        if row.expires_at is not None:
            ttl = min(ttl, (row.expires_at - datetime.now(UTC) - REFRESH_MARGIN).total_seconds())
        if ttl > 0:
            self._cache[row.id] = (time.monotonic() + ttl, row.version, bundle)
        return bundle

    # -- internals ------------------------------------------------------------
    async def _row(self, s: AsyncSession, name: str, *, lock: bool = False) -> m.Credential:
        q = select(m.Credential).where(m.Credential.name == name)
        row = await s.scalar(q.with_for_update() if lock else q)
        if row is None:
            raise NotFoundError("credential", name)
        return row

    async def _reseal(self, s: AsyncSession, row: m.Credential, secret: dict[str, Any]) -> None:
        version = row.version + 1
        sealed = await seal(self.keys, secret, aad(row.id, version, row.kind))
        row.ciphertext, row.nonce, row.wrapped_dek, row.kek_id = (
            sealed.ciphertext,
            sealed.nonce,
            sealed.wrapped_dek,
            sealed.kek_id,
        )
        row.version = version

    async def _refresh(self, credential_id: uuid.UUID) -> dict[str, Any]:
        """Fetch a new access token under a row lock, so concurrent sessions refresh once."""
        error: str | None = None
        async with self._db.transaction() as s:
            row = await s.get_one(m.Credential, credential_id, with_for_update=True, populate_existing=True)
            secret = await open_sealed(self.keys, _sealed(row), aad(row.id, row.version, row.kind))
            if not _needs_refresh(row, secret):
                return secret  # another session refreshed it first
            try:
                token = await self._token_request(row, secret)
            except CredentialError as exc:
                error = str(exc)
            else:
                secret["access_token"] = token["access_token"]
                if token.get("refresh_token"):
                    secret["refresh_token"] = token["refresh_token"]
                await self._reseal(s, row, secret)
                expires_in = int(token.get("expires_in") or 3600)
                row.expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
                s.add(
                    m.CredentialEvent(
                        credential_id=row.id, event="token_refreshed", detail={"expires_in": expires_in}
                    )
                )
                METRICS.add("cam_credential_refresh_total", outcome="ok")
                return secret
        async with self._db.transaction() as s:
            s.add(
                m.CredentialEvent(
                    credential_id=credential_id, event="refresh_failed", detail={"error": error}
                )
            )
        METRICS.add("cam_credential_refresh_total", outcome="error")
        raise CredentialError(f"token refresh failed: {error}")

    async def _token_request(self, row: m.Credential, secret: dict[str, Any]) -> dict[str, Any]:
        meta = row.public_meta
        form: dict[str, str] = {"client_id": str(meta["client_id"])}
        if secret.get("client_secret"):
            form["client_secret"] = str(secret["client_secret"])
        if row.kind == "oauth2_client_credentials":
            form["grant_type"] = "client_credentials"
            if meta.get("audience"):
                form["audience"] = str(meta["audience"])
        else:
            form["grant_type"] = "refresh_token"
            form["refresh_token"] = str(secret["refresh_token"])
        scopes = meta.get("scopes")
        if scopes:
            form["scope"] = " ".join(scopes) if isinstance(scopes, list) else str(scopes)
        client = self._http or httpx.AsyncClient(timeout=20)
        try:
            resp = await client.post(
                str(meta["token_url"]), data=form, headers={"Accept": "application/json"}
            )
        except httpx.HTTPError as exc:
            raise CredentialError(f"token endpoint unreachable: {type(exc).__name__}") from exc
        finally:
            if self._http is None:
                await client.aclose()
        if resp.status_code >= 400:
            raise CredentialError(f"token endpoint returned HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as exc:
            raise CredentialError("token endpoint did not return JSON") from exc
        if not isinstance(body, dict) or not body.get("access_token"):
            raise CredentialError("token endpoint response has no access_token")
        return body


def _needs_refresh(row: m.Credential, secret: dict[str, Any]) -> bool:
    if not secret.get("access_token") or row.expires_at is None:
        return True
    return row.expires_at - datetime.now(UTC) < REFRESH_MARGIN
