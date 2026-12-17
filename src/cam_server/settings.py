"""Web server settings, read from ``CAM_SERVER_*`` environment variables.

Database and Copilot settings are the library's own :class:`cam.CamSettings` (``CAM_*``).
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ServerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CAM_SERVER_", env_file=".env", extra="ignore")

    host: str = Field(default="127.0.0.1", description="Interface `cam-server api` binds to")
    port: int = Field(default=8000, ge=1, le=65535)
    root_path: str = Field(
        default="", description="Path prefix when a proxy serves the app under a sub-path, e.g. /cam"
    )
    cors_origins: list[str] = Field(
        default_factory=list,
        description='Frontend origins allowed to call the API from another origin, e.g. ["http://localhost:5173"]',
    )
    docs: bool = Field(default=True, description="Serve the interactive API docs at /api/docs")
    request_id_header: str = Field(default="X-Request-ID", description="Header that carries the request id")
    readiness_timeout_s: float = Field(
        default=3.0,
        gt=0,
        description="How long /readyz waits for the database before reporting it unreachable",
    )
