"""Envelope encryption without a database."""

from __future__ import annotations

import uuid
from dataclasses import replace

import pytest

from cam import LocalKeyring, generate_key
from cam.crypto.bundle import SecretBundle, kind_problems
from cam.crypto.envelope import DecryptionError, aad, open_sealed, rewrap, seal
from cam.crypto.keys import KeyError_


async def test_round_trip_and_aad_binding() -> None:
    keys = LocalKeyring.from_string(f"v1:{generate_key()}")
    cid = uuid.uuid4()
    sealed = await seal(keys, {"token": "s3cret-value"}, aad(cid, 1, "bearer"))
    assert b"s3cret-value" not in sealed.ciphertext
    assert sealed.kek_id == "local:v1" and len(sealed.nonce) == 12
    assert await open_sealed(keys, sealed, aad(cid, 1, "bearer")) == {"token": "s3cret-value"}

    # Same ciphertext under another row id, version or kind does not decrypt.
    for other in (aad(uuid.uuid4(), 1, "bearer"), aad(cid, 2, "bearer"), aad(cid, 1, "api_key")):
        with pytest.raises(DecryptionError):
            await open_sealed(keys, sealed, other)

    tampered = replace(sealed, ciphertext=bytes([sealed.ciphertext[0] ^ 1]) + sealed.ciphertext[1:])
    with pytest.raises(DecryptionError):
        await open_sealed(keys, tampered, aad(cid, 1, "bearer"))


async def test_fresh_nonce_and_key_every_time() -> None:
    keys = LocalKeyring.from_string(f"v1:{generate_key()}")
    a = await seal(keys, {"token": "same"}, b"x")
    b = await seal(keys, {"token": "same"}, b"x")
    assert a.nonce != b.nonce and a.ciphertext != b.ciphertext and a.wrapped_dek != b.wrapped_dek


async def test_wrong_key_and_rewrap() -> None:
    k1, k2 = generate_key(), generate_key()
    old = LocalKeyring.from_string(f"v1:{k1}")
    both = LocalKeyring.from_string(f"v2:{k2},v1:{k1}")
    only_new = LocalKeyring.from_string(f"v2:{k2}")
    sealed = await seal(old, {"k": "v"}, b"a")
    with pytest.raises(KeyError_):
        await open_sealed(only_new, sealed, b"a")
    moved = await rewrap(both, sealed)
    assert moved.kek_id == "local:v2" and moved.ciphertext == sealed.ciphertext
    assert await open_sealed(only_new, moved, b"a") == {"k": "v"}


def test_keyring_parsing_and_fingerprints() -> None:
    with pytest.raises(KeyError_):
        LocalKeyring.from_string("v1:not-base64!")
    with pytest.raises(KeyError_):
        LocalKeyring.from_string("v1:" + "QUJD")  # 3 bytes
    k1 = generate_key()
    a = LocalKeyring.from_string(f"v1:{k1}")
    b = LocalKeyring.from_string(f"v2:{generate_key()},v1:{k1}")
    assert a.fingerprint(b"x") == b.fingerprint(b"x")  # stable across rotation
    assert a.fingerprint(b"x") != a.fingerprint(b"y")


def test_bundle_never_shows_values() -> None:
    bundle = SecretBundle("issues", "bearer", {"token": "super-secret-token"}, {})
    assert "super-secret" not in repr(bundle) and "super-secret" not in str(bundle)
    assert bundle["token"] == "super-secret-token"


def test_kind_rules() -> None:
    assert kind_problems("bearer", {"token": "x"}, {}) == []
    assert kind_problems("bearer", {}, {}) == ["missing secret field 'token'"]
    assert "missing public field 'token_url'" in kind_problems(
        "oauth2_client_credentials", {"client_secret": "s"}, {"client_id": "c"}
    )
