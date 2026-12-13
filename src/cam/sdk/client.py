"""ClientManager: one CopilotClient per process, started on first use."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cam.errors import CamError
from cam.settings import CamSettings

TOKEN_ENV_VARS = (
    "COPILOT_GITHUB_TOKEN",
)  # never GH_TOKEN or GITHUB_TOKEN: in CI those are not Copilot tokens


class CopilotUnavailableError(CamError):
    """The Copilot runtime could not be started or reached."""


def default_sdk_home() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "cam" / "copilot"


def resolve_token(settings: CamSettings) -> str | None:
    if settings.copilot_token is not None:
        return settings.copilot_token.get_secret_value()
    for var in TOKEN_ENV_VARS:
        if os.environ.get(var):
            return os.environ[var]
    return None


def _default_factory(settings: CamSettings) -> Any:
    from copilot import CopilotClient, RuntimeConnection

    home = Path(settings.sdk_home) if settings.sdk_home else default_sdk_home()
    home.mkdir(parents=True, exist_ok=True)
    runtime: Any
    if settings.sdk_runtime.startswith("tcp://"):
        host, _, port = settings.sdk_runtime[len("tcp://") :].partition(":")
        runtime = RuntimeConnection.for_tcp(host, int(port or 4000))
    else:
        runtime = RuntimeConnection.for_inprocess(base_directory=str(home))
    token = resolve_token(settings)
    github: Any = {"token": token, "use_logged_in_user": False} if token else {"use_logged_in_user": False}
    return CopilotClient(mode="empty", runtime=runtime, github=github)


class ClientManager:
    def __init__(self, settings: CamSettings, *, factory: Callable[[], Any] | None = None) -> None:
        self._settings = settings
        self._factory = factory or (lambda: _default_factory(settings))
        self._client: Any = None
        self._lock = asyncio.Lock()
        self.sessions = asyncio.Semaphore(settings.max_sessions)
        self.token = resolve_token(settings)

    async def client(self) -> Any:
        if self._client is not None:
            return self._client
        async with self._lock:
            if self._client is None:
                client = self._factory()
                try:
                    await client.start()
                except Exception as exc:
                    raise CopilotUnavailableError(f"could not start the Copilot runtime: {exc}") from exc
                self._client = client
        return self._client

    async def models(self) -> list[dict[str, Any]]:
        """Models the token can use, with their premium-request multiplier when the runtime reports it."""
        client = await self.client()
        out = []
        for mdl in await client.list_models():
            billing = getattr(mdl, "billing", None)
            out.append({"id": mdl.id, "name": mdl.name, "multiplier": getattr(billing, "multiplier", None)})
        return out

    async def stop(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            try:
                await client.stop()
            except Exception:  # pragma: no cover - best effort on shutdown
                pass
