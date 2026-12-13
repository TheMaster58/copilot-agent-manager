"""Key-encryption keys (KEKs). They wrap per-credential data keys and never touch Postgres.

``LocalKeyring`` reads ``CAM_MASTER_KEYS="v2:<base64 32 bytes>,v1:<base64 32 bytes>"``
(newest first). Cloud KMS providers implement the same protocol (Phase 6).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from typing import Protocol

from cryptography.hazmat.primitives.keywrap import InvalidUnwrap, aes_key_unwrap, aes_key_wrap

from cam.errors import CamError


class KeyError_(CamError):
    """A key could not be found, parsed or used."""


class KeyProvider(Protocol):
    @property
    def current_kek_id(self) -> str: ...

    def kek_ids(self) -> list[str]: ...

    async def wrap(self, dek: bytes, kek_id: str | None = None) -> tuple[bytes, str]:
        """Wrap ``dek`` with ``kek_id`` (default: current). Returns (wrapped, kek_id)."""
        ...

    async def unwrap(self, wrapped: bytes, kek_id: str) -> bytes: ...

    def fingerprint(self, data: bytes) -> str:
        """16 hex chars of a keyed hash, so equal secrets can be recognised without revealing them."""
        ...


def generate_key() -> str:
    """A new random 32-byte key, base64-encoded, for ``CAM_MASTER_KEYS``."""
    return base64.b64encode(secrets.token_bytes(32)).decode()


class LocalKeyring:
    """KEKs held in process memory, loaded from an environment variable or passed directly."""

    PREFIX = "local:"

    def __init__(self, keys: dict[str, bytes], current: str | None = None) -> None:
        if not keys:
            raise KeyError_("LocalKeyring needs at least one key")
        for name, key in keys.items():
            if len(key) != 32:
                raise KeyError_(f"key {name!r} must be 32 bytes, got {len(key)}")
        self._keys = dict(keys)
        self._current = current or next(iter(keys))
        if self._current not in self._keys:
            raise KeyError_(f"current key {self._current!r} is not in the keyring")
        # Fingerprints use a key derived from the oldest key, so they stay stable across rotations.
        oldest = list(self._keys.values())[-1]
        self._fp_key = hashlib.sha256(b"cam-fingerprint-v1" + oldest).digest()

    @classmethod
    def from_string(cls, value: str) -> LocalKeyring:
        keys: dict[str, bytes] = {}
        for part in (p.strip() for p in value.split(",") if p.strip()):
            name, sep, b64 = part.partition(":")
            if not sep or not name or not b64:
                raise KeyError_("CAM_MASTER_KEYS entries look like 'v2:<base64>'")
            try:
                keys[name] = base64.b64decode(b64, validate=True)
            except ValueError as exc:
                raise KeyError_(f"key {name!r} is not valid base64") from exc
        return cls(keys)

    @classmethod
    def from_env(cls, var: str = "CAM_MASTER_KEYS") -> LocalKeyring:
        value = os.environ.get(var)
        if not value:
            raise KeyError_(f"{var} is not set; generate a key with 'cam secrets new-key'")
        return cls.from_string(value)

    @property
    def current_kek_id(self) -> str:
        return self.PREFIX + self._current

    def kek_ids(self) -> list[str]:
        return [self.PREFIX + k for k in self._keys]

    def _key(self, kek_id: str) -> bytes:
        if not kek_id.startswith(self.PREFIX) or kek_id[len(self.PREFIX) :] not in self._keys:
            raise KeyError_(f"key {kek_id!r} is not in this keyring (have: {', '.join(self.kek_ids())})")
        return self._keys[kek_id[len(self.PREFIX) :]]

    async def wrap(self, dek: bytes, kek_id: str | None = None) -> tuple[bytes, str]:
        kid = kek_id or self.current_kek_id
        return aes_key_wrap(self._key(kid), dek), kid

    async def unwrap(self, wrapped: bytes, kek_id: str) -> bytes:
        try:
            return aes_key_unwrap(self._key(kek_id), wrapped)
        except InvalidUnwrap as exc:
            raise KeyError_(f"data key does not unwrap with {kek_id!r} (wrong key or tampered row)") from exc

    def fingerprint(self, data: bytes) -> str:
        return hmac.new(self._fp_key, data, hashlib.sha256).hexdigest()[:16]
