"""AES-256-GCM envelope encryption with associated data (AAD).

Every write uses a fresh 32-byte data key (DEK) and a fresh 12-byte nonce. The DEK
is wrapped by a key-encryption key (KEK) from a :class:`KeyProvider`. The AAD binds
the ciphertext to its row (id, version, kind), so ciphertext copied into another
row fails to decrypt.
"""

from __future__ import annotations

import json
import secrets
import uuid
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from cam.crypto.keys import KeyProvider
from cam.errors import CamError

ALG = "AES-256-GCM"


class DecryptionError(CamError):
    """Ciphertext failed authentication: wrong key, wrong row or tampered data."""


@dataclass(frozen=True, slots=True)
class Sealed:
    ciphertext: bytes
    nonce: bytes
    wrapped_dek: bytes
    kek_id: str


def aad(credential_id: uuid.UUID, version: int, kind: str) -> bytes:
    return f"cam|credential|{credential_id}|v{version}|{kind}".encode()


def _zero(buf: bytearray) -> None:
    for i in range(len(buf)):
        buf[i] = 0


async def seal(keys: KeyProvider, payload: dict[str, Any], associated: bytes) -> Sealed:
    dek = bytearray(secrets.token_bytes(32))
    try:
        nonce = secrets.token_bytes(12)
        plaintext = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ct = AESGCM(bytes(dek)).encrypt(nonce, plaintext, associated)
        wrapped, kek_id = await keys.wrap(bytes(dek))
        return Sealed(ciphertext=ct, nonce=nonce, wrapped_dek=wrapped, kek_id=kek_id)
    finally:
        _zero(dek)


async def open_sealed(keys: KeyProvider, sealed: Sealed, associated: bytes) -> dict[str, Any]:
    dek = bytearray(await keys.unwrap(sealed.wrapped_dek, sealed.kek_id))
    try:
        plaintext = AESGCM(bytes(dek)).decrypt(sealed.nonce, sealed.ciphertext, associated)
    except InvalidTag as exc:
        raise DecryptionError("credential ciphertext failed authentication") from exc
    finally:
        _zero(dek)
    data = json.loads(plaintext)
    if not isinstance(data, dict):  # pragma: no cover
        raise DecryptionError("unexpected credential payload")
    return data


async def rewrap(keys: KeyProvider, sealed: Sealed, to_kek_id: str | None = None) -> Sealed:
    """Re-wrap the data key under another KEK. The ciphertext is not touched."""
    dek = bytearray(await keys.unwrap(sealed.wrapped_dek, sealed.kek_id))
    try:
        wrapped, kek_id = await keys.wrap(bytes(dek), to_kek_id)
    finally:
        _zero(dek)
    return Sealed(ciphertext=sealed.ciphertext, nonce=sealed.nonce, wrapped_dek=wrapped, kek_id=kek_id)
