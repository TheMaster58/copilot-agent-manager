"""ToolScope: which MCP tools an application, and an agent version, may use right now."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db.engine import Database

AppStatus = Literal[
    "allowed", "denied", "not_allowed", "needs_review", "above_ceiling", "not_granted", "removed"
]


@dataclass(frozen=True, slots=True)
class AppToolView:
    server: str
    name: str
    description: str | None
    read_only: bool | None
    destructive: bool | None
    tool_status: str
    app_status: AppStatus
    used_by: tuple[str, ...]
    first_seen_at: datetime
    last_seen_at: datetime
    review_reason: str | None = None
    """For ``needs_review``: ``new`` (never approved) or ``changed`` (schema differs from the approved one)."""
    admin_override: bool = False
    """Allowed by a platform admin although it is above the application's ceiling."""

    @property
    def status_text(self) -> str:
        if self.app_status == "needs_review" and self.review_reason:
            return f"needs_review ({self.review_reason})"
        if self.app_status == "allowed" and self.admin_override:
            return "allowed (admin override)"
        return self.app_status

    @property
    def sdk_name(self) -> str:
        return f"{self.server}-{self.name}"


_TOOLS_SQL = text(
    """
    SELECT s.name AS server, t.name AS tool, t.description, t.annotations, t.status AS tool_status,
           t.first_seen_at, t.last_seen_at,
           g.mcp_server_id IS NOT NULL AS granted,
           v.allowed, v.needs_review, v.explicit_allowed, v.above_ceiling, v.admin_override, v.review_reason,
           COALESCE((
             SELECT array_agg(DISTINCT ag.name ORDER BY ag.name)
               FROM agent_version_mcp_tools amt
               JOIN agent_versions av ON av.id = amt.agent_version_id AND av.status = 'published'
               JOIN agents ag ON ag.id = av.agent_id AND ag.application_id = :app
              WHERE amt.mcp_server_id = s.id AND amt.tool_name = t.name
           ), '{}') AS used_by
      FROM mcp_servers s
      JOIN mcp_server_tools t ON t.mcp_server_id = s.id
      LEFT JOIN application_mcp_servers g ON g.mcp_server_id = s.id AND g.application_id = :app
      LEFT JOIN v_app_mcp_tools v ON v.application_id = :app AND v.mcp_server_id = s.id AND v.tool = t.name
     WHERE (CAST(:server AS text) IS NULL OR s.name = CAST(:server AS text))
       AND (:include_removed OR t.status = 'active')
     ORDER BY s.name, t.name
    """
)


def _status(r: Row[tuple[object, ...]]) -> AppStatus:
    if r.tool_status == "removed":
        return "removed"
    if not r.granted:
        return "not_granted"
    if r.explicit_allowed is False:
        return "denied"
    if r.above_ceiling:
        return "above_ceiling"
    if r.needs_review:
        return "needs_review"
    return "allowed" if r.allowed else "not_allowed"


class ToolScope:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def app_tools(
        self, application_id: uuid.UUID, server: str | None = None, *, include_removed: bool = False
    ) -> list[AppToolView]:
        async with self._db.transaction() as s:
            rows = await s.execute(
                _TOOLS_SQL, {"app": application_id, "server": server, "include_removed": include_removed}
            )
            return [
                AppToolView(
                    server=r.server,
                    name=r.tool,
                    description=r.description,
                    read_only=r.annotations.get("readOnlyHint"),
                    destructive=r.annotations.get("destructiveHint"),
                    tool_status=r.tool_status,
                    app_status=_status(r),
                    used_by=tuple(r.used_by),
                    first_seen_at=r.first_seen_at,
                    last_seen_at=r.last_seen_at,
                    review_reason=r.review_reason if r.needs_review else None,
                    admin_override=bool(r.admin_override),
                )
                for r in rows
            ]

    @staticmethod
    async def allowed_names(
        s: AsyncSession, application_id: uuid.UUID, server_id: uuid.UUID
    ) -> dict[str, str]:
        """``{tool: status}`` for one server and application, where status is the app status."""
        rows = await s.execute(
            text(
                """
                SELECT t.name, t.status AS tool_status, v.allowed, v.needs_review, v.explicit_allowed,
                       v.above_ceiling, g.mcp_server_id IS NOT NULL AS granted
                  FROM mcp_server_tools t
                  LEFT JOIN application_mcp_servers g
                         ON g.mcp_server_id = t.mcp_server_id AND g.application_id = :app
                  LEFT JOIN v_app_mcp_tools v
                         ON v.application_id = :app AND v.mcp_server_id = t.mcp_server_id AND v.tool = t.name
                 WHERE t.mcp_server_id = :server
                """
            ),
            {"app": application_id, "server": server_id},
        )
        out: dict[str, str] = {}
        for r in rows:
            out[r.name] = _status(r) if r.tool_status != "removed" else "removed"
        return out

    async def effective(
        self, agent_version_id: uuid.UUID, application_id: uuid.UUID
    ) -> dict[str, dict[str, str]]:
        """For each server an agent version binds: ``{tool: app_status}`` of its pinned tools.

        The effective set for a session is the tools whose status is ``allowed``.
        """
        async with self._db.transaction() as s:
            rows = await s.execute(
                text(
                    """
                    SELECT s.id AS server_id, s.name AS server, amt.tool_name
                      FROM agent_version_mcp_tools amt
                      JOIN mcp_servers s ON s.id = amt.mcp_server_id
                     WHERE amt.agent_version_id = :av
                     ORDER BY s.name, amt.tool_name
                    """
                ),
                {"av": agent_version_id},
            )
            result: dict[str, dict[str, str]] = {}
            cache: dict[uuid.UUID, dict[str, str]] = {}
            for r in rows:
                if r.server_id not in cache:
                    cache[r.server_id] = await self.allowed_names(s, application_id, r.server_id)
                result.setdefault(r.server, {})[r.tool_name] = cache[r.server_id].get(r.tool_name, "removed")
            return result
