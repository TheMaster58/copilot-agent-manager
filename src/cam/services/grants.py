"""Application grants: which MCP servers and tools an application may use (layer 2)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotFoundError, ValidationFailedError

Mode = Literal["explicit", "read_only", "all"]
MODE_ORDER: dict[str, int] = {"explicit": 0, "read_only": 1, "all": 2}


@dataclass(frozen=True, slots=True)
class ServerGrantInfo:
    server: str
    mode: str
    ceiling_mode: str
    owner_can_bind_credentials: bool
    enabled: bool
    allowed: tuple[str, ...]
    denied: tuple[str, ...]


class GrantService:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def make_available(
        self,
        app_id: uuid.UUID,
        server_id: uuid.UUID,
        *,
        ceiling_mode: Mode = "explicit",
        mode: Mode = "explicit",
        owner_can_bind_credentials: bool = False,
        actor: str | None = None,
    ) -> None:
        if MODE_ORDER[mode] > MODE_ORDER[ceiling_mode]:
            raise ValidationFailedError("grant", [f"mode {mode!r} is above the ceiling {ceiling_mode!r}"])
        async with self._db.transaction() as s:
            row = await s.get(m.ApplicationMcpServer, (app_id, server_id), with_for_update=True)
            if row is None:
                row = m.ApplicationMcpServer(application_id=app_id, mcp_server_id=server_id)
                s.add(row)
            row.mode, row.ceiling_mode = mode, ceiling_mode
            row.owner_can_bind_credentials, row.enabled = owner_can_bind_credentials, True
            row.made_available_by = actor
            self._history(s, app_id, server_id, None, {"make_available": {
                "mode": mode, "ceiling_mode": ceiling_mode, "owner_can_bind_credentials": owner_can_bind_credentials,
            }}, actor)  # fmt: skip

    async def revoke(self, app_id: uuid.UUID, server_id: uuid.UUID, *, actor: str | None = None) -> None:
        async with self._db.transaction() as s:
            row = await self._grant(s, app_id, server_id)
            await s.delete(row)
            self._history(s, app_id, server_id, None, {"revoke_server": True}, actor)

    async def set_mode(
        self, app_id: uuid.UUID, server_id: uuid.UUID, mode: Mode, *, actor: str | None = None
    ) -> None:
        async with self._db.transaction() as s:
            row = await self._grant(s, app_id, server_id)
            if MODE_ORDER[mode] > MODE_ORDER[row.ceiling_mode]:
                raise ValidationFailedError(
                    "grant mode",
                    [f"mode {mode!r} is above the ceiling {row.ceiling_mode!r} set by a platform admin"],
                )
            before = row.mode
            row.mode = mode
            try:
                await s.flush()
            except IntegrityError as exc:  # pragma: no cover - guarded above
                raise ValidationFailedError("grant mode", ["mode exceeds ceiling"]) from exc
            self._history(s, app_id, server_id, None, {"mode": [before, mode]}, actor)

    async def set_tools(
        self,
        app_id: uuid.UUID,
        server_id: uuid.UUID,
        tools: list[str],
        *,
        allowed: bool,
        note: str | None = None,
        actor: str | None = None,
    ) -> None:
        """Allow (pinning the schema the approver sees now) or deny named tools."""
        async with self._db.transaction() as s:
            await self._grant(s, app_id, server_id)
            catalog = {
                t.name: t
                for t in await s.scalars(
                    select(m.McpServerTool).where(m.McpServerTool.mcp_server_id == server_id)
                )
            }
            if allowed:
                unknown = [t for t in tools if t not in catalog or catalog[t].status != "active"]
                if unknown:
                    raise ValidationFailedError(
                        "allow tools",
                        [
                            f"tool {t!r} is not in the server's current catalog; run discovery"
                            for t in unknown
                        ],
                    )
            for name in tools:
                row = await s.get(m.ApplicationMcpTool, (app_id, server_id, name), with_for_update=True)
                if row is None:
                    row = m.ApplicationMcpTool(application_id=app_id, mcp_server_id=server_id, tool_name=name)
                    s.add(row)
                row.allowed = allowed
                row.approved_schema_hash = catalog[name].schema_hash if allowed else None
                row.note, row.granted_by = note, actor
                self._history(s, app_id, server_id, name, {"allowed": allowed, "note": note}, actor)

    async def approve_schema(
        self, app_id: uuid.UUID, server_id: uuid.UUID, tools: list[str], *, actor: str | None = None
    ) -> None:
        """Re-approve tools whose schema changed since they were allowed."""
        async with self._db.transaction() as s:
            for name in tools:
                row = await s.get(m.ApplicationMcpTool, (app_id, server_id, name), with_for_update=True)
                tool = await s.scalar(
                    select(m.McpServerTool).where(
                        m.McpServerTool.mcp_server_id == server_id, m.McpServerTool.name == name
                    )
                )
                if row is None or not row.allowed or tool is None:
                    raise ValidationFailedError(
                        "approve", [f"tool {name!r} has no explicit allow to re-approve"]
                    )
                before = row.approved_schema_hash
                row.approved_schema_hash = tool.schema_hash
                self._history(
                    s, app_id, server_id, name, {"approve_schema": [before, tool.schema_hash]}, actor
                )

    async def clear_tools(
        self, app_id: uuid.UUID, server_id: uuid.UUID, tools: list[str], *, actor: str | None = None
    ) -> None:
        """Remove explicit allow/deny rows, so the grant mode decides again."""
        async with self._db.transaction() as s:
            for name in tools:
                row = await s.get(m.ApplicationMcpTool, (app_id, server_id, name))
                if row is not None:
                    await s.delete(row)
                    self._history(s, app_id, server_id, name, {"cleared": True}, actor)

    async def grant_row(
        self, s: AsyncSession, app_id: uuid.UUID, server_id: uuid.UUID
    ) -> m.ApplicationMcpServer | None:
        return await s.get(m.ApplicationMcpServer, (app_id, server_id))

    async def server_grants(self, app_id: uuid.UUID) -> list[ServerGrantInfo]:
        async with self._db.transaction() as s:
            rows = await s.execute(
                select(m.ApplicationMcpServer, m.McpServer.name)
                .join(m.McpServer, m.McpServer.id == m.ApplicationMcpServer.mcp_server_id)
                .where(m.ApplicationMcpServer.application_id == app_id)
                .order_by(m.McpServer.name)
            )
            out = []
            for g, name in rows:
                tools = list(
                    await s.scalars(
                        select(m.ApplicationMcpTool).where(
                            m.ApplicationMcpTool.application_id == app_id,
                            m.ApplicationMcpTool.mcp_server_id == g.mcp_server_id,
                        )
                    )
                )
                out.append(
                    ServerGrantInfo(
                        server=name, mode=g.mode, ceiling_mode=g.ceiling_mode,
                        owner_can_bind_credentials=g.owner_can_bind_credentials, enabled=g.enabled,
                        allowed=tuple(sorted(t.tool_name for t in tools if t.allowed)),
                        denied=tuple(sorted(t.tool_name for t in tools if not t.allowed)),
                    )
                )  # fmt: skip
            return out

    async def history(self, app_id: uuid.UUID, limit: int = 50) -> list[dict[str, Any]]:
        async with self._db.transaction() as s:
            rows = await s.execute(
                select(m.GrantHistory, m.McpServer.name)
                .join(m.McpServer, m.McpServer.id == m.GrantHistory.mcp_server_id, isouter=True)
                .where(m.GrantHistory.application_id == app_id)
                .order_by(m.GrantHistory.changed_at.desc(), m.GrantHistory.id.desc())
                .limit(limit)
            )
            return [
                {
                    "at": h.changed_at,
                    "server": name,
                    "tool": h.tool_name,
                    "change": h.change,
                    "by": h.changed_by,
                }
                for h, name in rows
            ]

    @staticmethod
    async def _grant(s: AsyncSession, app_id: uuid.UUID, server_id: uuid.UUID) -> m.ApplicationMcpServer:
        row = await s.get(m.ApplicationMcpServer, (app_id, server_id), with_for_update=True)
        if row is None:
            raise NotFoundError("grant", str(server_id), "the server is not available to this application")
        return row

    @staticmethod
    def _history(
        s: AsyncSession, app_id: uuid.UUID, server_id: uuid.UUID, tool: str | None, change: dict[str, Any],
        actor: str | None,
    ) -> None:  # fmt: skip
        s.add(m.GrantHistory(application_id=app_id, mcp_server_id=server_id, tool_name=tool, change=change,
                             changed_by=actor))  # fmt: skip
