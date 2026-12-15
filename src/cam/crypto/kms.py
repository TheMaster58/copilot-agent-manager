"""Key providers backed by a key-management service. The KEK never leaves the service.

* :class:`AwsKmsKeys` - AWS KMS symmetric keys (``pip install copilot-agent-manager[aws]``).
  ``CAM_KMS_KEY_ID="arn:...new,arn:...old"`` (newest first). AWS's automatic yearly rotation keeps
  the key id, so nothing needs rekeying; moving to a different key does (``cam secrets rekey``).
* :class:`VaultTransitKeys` - HashiCorp Vault's Transit engine (``[vault]``). The key version is
  part of the KEK id (``vault:transit/cam:v3``), so after ``vault write -f transit/keys/cam/rotate``
  ``cam secrets rekey`` re-wraps every data key with the newest version.
* :class:`AzureKeyVaultKeys` - Azure Key Vault RSA keys with RSA-OAEP-256 (``[azure]``). Give full
  key URLs including the version, newest first.

Every provider needs ``CAM_FINGERPRINT_KEY`` (32 random bytes, base64): fingerprints of secrets are
keyed hashes computed locally, and a KMS cannot provide that key without a call per fingerprint.

The SDK clients are synchronous, so calls run in a worker thread.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from collections.abc import Callable
from typing import Any

from cam.crypto.keys import KeyError_

_CONTEXT = {"purpose": "cam-credential-dek"}


class _Fingerprints:
    def __init__(self, fingerprint_key: bytes) -> None:
        if len(fingerprint_key) < 32:
            raise KeyError_("the fingerprint key must be at least 32 bytes (set CAM_FINGERPRINT_KEY)")
        self._fp_key = hashlib.sha256(b"cam-fingerprint-v1" + fingerprint_key).digest()

    def fingerprint(self, data: bytes) -> str:
        return hmac.new(self._fp_key, data, hashlib.sha256).hexdigest()[:16]


class AwsKmsKeys(_Fingerprints):
    PREFIX = "awskms:"

    def __init__(
        self, key_ids: list[str], *, fingerprint_key: bytes, client: Any = None, region: str | None = None
    ) -> None:
        super().__init__(fingerprint_key)
        if not key_ids:
            raise KeyError_("AWS KMS needs at least one key id (CAM_KMS_KEY_ID)")
        self._keys = list(key_ids)
        if client is None:
            try:
                import boto3
            except ImportError as exc:  # pragma: no cover
                raise KeyError_("AWS KMS needs boto3: pip install 'copilot-agent-manager[aws]'") from exc
            client = boto3.client("kms", region_name=region)
        self._client = client

    @property
    def current_kek_id(self) -> str:
        return self.PREFIX + self._keys[0]

    def kek_ids(self) -> list[str]:
        return [self.PREFIX + k for k in self._keys]

    def _key(self, kek_id: str) -> str:
        if not kek_id.startswith(self.PREFIX):
            raise KeyError_(f"{kek_id!r} is not an AWS KMS key id")
        return kek_id[len(self.PREFIX) :]

    async def wrap(self, dek: bytes, kek_id: str | None = None) -> tuple[bytes, str]:
        kid = self._key(kek_id or self.current_kek_id)
        try:
            res = await asyncio.to_thread(
                self._client.encrypt, KeyId=kid, Plaintext=dek, EncryptionContext=_CONTEXT
            )
        except Exception as exc:
            raise KeyError_(f"AWS KMS could not wrap with {kid!r}: {exc}") from exc
        return bytes(res["CiphertextBlob"]), self.PREFIX + kid

    async def unwrap(self, wrapped: bytes, kek_id: str) -> bytes:
        kid = self._key(kek_id)
        try:
            res = await asyncio.to_thread(
                self._client.decrypt, CiphertextBlob=wrapped, KeyId=kid, EncryptionContext=_CONTEXT
            )
        except Exception as exc:
            raise KeyError_(
                f"AWS KMS could not unwrap with {kid!r} (wrong key, no access or tampered row)"
            ) from exc
        return bytes(res["Plaintext"])


class VaultTransitKeys(_Fingerprints):
    PREFIX = "vault:"

    def __init__(
        self,
        key_name: str,
        *,
        fingerprint_key: bytes,
        client: Any = None,
        url: str | None = None,
        token: str | None = None,
        mount: str = "transit",
    ) -> None:
        super().__init__(fingerprint_key)
        if client is None:
            try:
                import hvac
            except ImportError as exc:  # pragma: no cover
                raise KeyError_("Vault needs hvac: pip install 'copilot-agent-manager[vault]'") from exc
            client = hvac.Client(url=url, token=token)
        self._client = client
        self._name = key_name
        self._mount = mount
        self._latest: int | None = None

    async def refresh(self) -> None:
        """Read the key's newest version from Vault (done at start and before a rekey)."""
        try:
            res = await asyncio.to_thread(self._client.secrets.transit.read_key, name=self._name,
                                          mount_point=self._mount)  # fmt: skip
        except Exception as exc:
            raise KeyError_(f"Vault transit key {self._mount}/{self._name} is not readable: {exc}") from exc
        self._latest = int(res["data"]["latest_version"])

    def _id(self, version: int) -> str:
        return f"{self.PREFIX}{self._mount}/{self._name}:v{version}"

    @property
    def current_kek_id(self) -> str:
        if self._latest is None:
            raise KeyError_("the Vault key provider is not ready; call refresh() (AgentManager.start does)")
        return self._id(self._latest)

    def kek_ids(self) -> list[str]:
        return [self.current_kek_id]

    def _version(self, kek_id: str) -> int:
        prefix = f"{self.PREFIX}{self._mount}/{self._name}:v"
        if not kek_id.startswith(prefix) or not kek_id[len(prefix) :].isdigit():
            raise KeyError_(f"{kek_id!r} is not a version of Vault key {self._mount}/{self._name}")
        return int(kek_id[len(prefix) :])

    async def wrap(self, dek: bytes, kek_id: str | None = None) -> tuple[bytes, str]:
        version = self._version(kek_id) if kek_id else None
        try:
            res = await asyncio.to_thread(
                self._client.secrets.transit.encrypt_data, name=self._name, mount_point=self._mount,
                plaintext=base64.b64encode(dek).decode(), key_version=version,
            )  # fmt: skip
        except Exception as exc:
            raise KeyError_(f"Vault could not wrap with {self._name}: {exc}") from exc
        ciphertext = str(res["data"]["ciphertext"])  # vault:v3:...
        used = int(ciphertext.split(":")[1].removeprefix("v"))
        if self._latest is None or used > self._latest:
            self._latest = used
        return ciphertext.encode(), self._id(used)

    async def unwrap(self, wrapped: bytes, kek_id: str) -> bytes:
        self._version(kek_id)
        try:
            res = await asyncio.to_thread(self._client.secrets.transit.decrypt_data, name=self._name,
                                          mount_point=self._mount, ciphertext=wrapped.decode())  # fmt: skip
        except Exception as exc:
            raise KeyError_(
                f"Vault could not unwrap with {kek_id!r} (wrong key, no access or tampered row)"
            ) from exc
        return base64.b64decode(res["data"]["plaintext"])


class AzureKeyVaultKeys(_Fingerprints):
    PREFIX = "azurekv:"

    def __init__(
        self,
        key_ids: list[str],
        *,
        fingerprint_key: bytes,
        credential: Any = None,
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(fingerprint_key)
        if not key_ids:
            raise KeyError_("Azure Key Vault needs at least one key URL (CAM_KMS_KEY_ID)")
        self._keys = list(key_ids)
        if client_factory is None:
            try:
                from azure.identity import DefaultAzureCredential
                from azure.keyvault.keys.crypto import CryptographyClient
            except ImportError as exc:  # pragma: no cover
                raise KeyError_(
                    "Azure needs azure-keyvault-keys: pip install 'copilot-agent-manager[azure]'"
                ) from exc
            cred = credential or DefaultAzureCredential()

            def client_factory(kid: str) -> Any:
                return CryptographyClient(kid, cred)

        self._factory = client_factory
        self._clients: dict[str, Any] = {}

    @property
    def current_kek_id(self) -> str:
        return self.PREFIX + self._keys[0]

    def kek_ids(self) -> list[str]:
        return [self.PREFIX + k for k in self._keys]

    def _client(self, kek_id: str) -> Any:
        if not kek_id.startswith(self.PREFIX):
            raise KeyError_(f"{kek_id!r} is not an Azure Key Vault key")
        kid = kek_id[len(self.PREFIX) :]
        if kid not in self._clients:
            self._clients[kid] = self._factory(kid)
        return self._clients[kid]

    @staticmethod
    def _algorithm() -> Any:
        try:
            from azure.keyvault.keys.crypto import KeyWrapAlgorithm

            return KeyWrapAlgorithm.rsa_oaep_256
        except ImportError:  # pragma: no cover - fakes in tests
            return "RSA-OAEP-256"

    async def wrap(self, dek: bytes, kek_id: str | None = None) -> tuple[bytes, str]:
        kid = kek_id or self.current_kek_id
        try:
            res = await asyncio.to_thread(self._client(kid).wrap_key, self._algorithm(), dek)
        except KeyError_:
            raise
        except Exception as exc:
            raise KeyError_(f"Azure Key Vault could not wrap with {kid!r}: {exc}") from exc
        return bytes(res.encrypted_key), kid

    async def unwrap(self, wrapped: bytes, kek_id: str) -> bytes:
        try:
            res = await asyncio.to_thread(self._client(kek_id).unwrap_key, self._algorithm(), wrapped)
        except KeyError_:
            raise
        except Exception as exc:
            raise KeyError_(f"Azure Key Vault could not unwrap with {kek_id!r}: {exc}") from exc
        return bytes(res.key)


def key_provider_from_settings(settings: Any) -> Any:
    """The key provider that ``CAM_KEY_PROVIDER`` selects, or None when no keys are configured."""
    from cam.crypto.keys import LocalKeyring

    kind = settings.key_provider
    if kind == "local":
        return (
            LocalKeyring.from_string(settings.master_keys.get_secret_value())
            if settings.master_keys
            else None
        )
    if settings.fingerprint_key is None:
        raise KeyError_(f"CAM_KEY_PROVIDER={kind} needs CAM_FINGERPRINT_KEY (32 random bytes, base64)")
    fp = base64.b64decode(settings.fingerprint_key.get_secret_value())
    ids = [k.strip() for k in (settings.kms_key_id or "").split(",") if k.strip()]
    if kind == "awskms":
        return AwsKmsKeys(ids, fingerprint_key=fp, region=settings.kms_region)
    if kind == "azurekv":
        return AzureKeyVaultKeys(ids, fingerprint_key=fp)
    if kind == "vault":
        if len(ids) != 1:
            raise KeyError_("CAM_KMS_KEY_ID must name one Vault transit key")
        token = settings.vault_token.get_secret_value() if settings.vault_token else None
        return VaultTransitKeys(ids[0], fingerprint_key=fp, url=settings.vault_addr, token=token,
                                mount=settings.vault_mount)  # fmt: skip
    raise KeyError_(f"unknown CAM_KEY_PROVIDER {kind!r}: use local, awskms, azurekv or vault")
