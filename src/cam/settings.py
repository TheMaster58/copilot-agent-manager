"""Runtime settings, read from ``CAM_*`` environment variables."""

from __future__ import annotations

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
    pool_size: int = 5
    echo_sql: bool = False


def normalise_dsn(dsn: str) -> str:
    """Accept plain ``postgresql://`` DSNs and switch them to the asyncpg driver."""
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://") :]
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn[len("postgresql://") :]
    return dsn
