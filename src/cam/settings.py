"""Runtime settings, read from ``CAM_*`` environment variables."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

SCHEMA = "agent_manager"
"""Postgres schema that holds every cam table. Fixed so migrations stay simple."""


class CamSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CAM_", env_file=".env", extra="ignore")

    dsn: str = Field(description="SQLAlchemy async DSN, e.g. postgresql+asyncpg://user:pw@host/db")
    application: str | None = Field(default=None, description="Application the manager is bound to")
    auto_migrate: bool = Field(default=False, description="Run migrations in AgentManager.start()")
    allowed_models: list[str] = Field(default_factory=list, description="Publish-time model allowlist")
    admin_dsn: str | None = Field(
        default=None, description="DSN for a role that may read credentials; defaults to dsn"
    )
    master_keys: SecretStr | None = Field(
        default=None, description="Local keyring 'v2:<base64>,v1:<base64>', newest first"
    )
    secret_cache_ttl: float = 300.0
    key_provider: Literal["local", "awskms", "azurekv", "vault"] = Field(
        default="local", description="Where key-encryption keys live"
    )
    kms_key_id: str | None = Field(
        default=None,
        description="KMS key ids or Azure key URLs (newest first, comma separated), or the Vault key",
    )
    kms_region: str | None = Field(default=None, description="AWS region for KMS (default: the SDK's)")
    fingerprint_key: SecretStr | None = Field(
        default=None, description="32 random bytes, base64: keys fingerprints when a KMS holds the KEKs"
    )
    vault_addr: str | None = Field(default=None, description="Vault address for CAM_KEY_PROVIDER=vault")
    vault_token: SecretStr | None = None
    vault_mount: str = "transit"
    copilot_token: SecretStr | None = Field(
        default=None,
        description="Fine-grained PAT with Copilot Requests permission; falls back to $COPILOT_GITHUB_TOKEN",
    )
    sdk_home: str | None = Field(
        default=None, description="Copilot runtime storage (default ~/.cache/cam/copilot)"
    )
    sdk_runtime: str = Field(default="inprocess", description="'inprocess' or 'tcp://host:port'")
    cache_dir: str | None = Field(default=None, description="Materialised skills (default ~/.cache/cam)")
    max_sessions: int = Field(default=32, ge=1)
    run_timeout_s: float = Field(default=300.0, gt=0)
    lease_s: float = Field(default=30.0, gt=0, description="pipeline run lease; renewed every third of it")
    approval_poll_s: float = Field(default=2.0, gt=0, description="how often a busy run checks for decisions")
    pool_size: int = 5
    echo_sql: bool = False


def normalise_dsn(dsn: str) -> str:
    """Accept plain ``postgresql://`` DSNs and switch them to the asyncpg driver."""
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://") :]
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn[len("postgresql://") :]
    return dsn
