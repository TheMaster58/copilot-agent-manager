"""MCP servers: shared definitions (no secrets) and their discovered tool catalog."""

from __future__ import annotations

import builtins
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotFoundError
from cam.hashing import content_hash
from cam.specs import McpServerSpec


@dataclass(frozen=True, slots=True)
class McpServerInfo:
    id: uuid.UUID
    name: str
    description: str | None
    transport: str
    command: str | None
    args: list[str]
    url: str | None
    env_names: list[str]
    header_names: list[str]
    requires_auth: bool
    enabled: bool
    active_tools: int
    last_discovered_at: datetime | None
    last_discovery_error: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class CatalogTool:
    server: str
    name: str
    title: str | None
    description: str | None
    input_schema: dict[str, Any]
    annotations: dict[str, Any]
    schema_hash: str
    status: str
    first_seen_at: datetime
    last_seen_at: datetime


def config_hash(spec: McpServerSpec) -> str:
    return content_hash(spec.model_dump(exclude={"description", "enabled"}))


class McpService:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, spec: McpServerSpec) -> tuple[McpServerInfo, bool]:
        """Create or update a server. Returns (info, config_changed)."""
        digest = config_hash(spec)
        async with self._db.transaction() as s:
            row = await s.scalar(select(m.McpServer).where(m.McpServer.name == spec.name).with_for_update())
            changed = row is None or row.config_hash != digest
            if row is None:
                row = m.McpServer(name=spec.name)
                s.add(row)
            row.description = spec.description
            row.transport = spec.transport
            row.command, row.args, row.cwd, row.env = spec.command, spec.args, spec.cwd, spec.env
            row.url, row.headers = spec.url, spec.headers
            row.requires_auth, row.timeout_ms, row.enabled = spec.requires_auth, spec.timeout_ms, spec.enabled
            row.config_hash = digest
            row.updated_at = datetime.now(UTC)
            await s.flush()
            return await self._info(s, row), changed

    async def get(self, name: str) -> McpServerInfo:
        async with self._db.transaction() as s:
            return await self._info(s, await self.row(s, name))

    async def list(self) -> list[McpServerInfo]:
        async with self._db.transaction() as s:
            return [
                await self._info(s, r)
                for r in await s.scalars(select(m.McpServer).order_by(m.McpServer.name))
            ]

    async def catalog(self, name: str, *, include_removed: bool = False) -> builtins.list[CatalogTool]:
        async with self._db.transaction() as s:
            server = await self.row(s, name)
            q = select(m.McpServerTool).where(m.McpServerTool.mcp_server_id == server.id)
            if not include_removed:
                q = q.where(m.McpServerTool.status == "active")
            return [
                CatalogTool(
                    server=name, name=t.name, title=t.title, description=t.description,
                    input_schema=t.input_schema, annotations=t.annotations, schema_hash=t.schema_hash,
                    status=t.status, first_seen_at=t.first_seen_at, last_seen_at=t.last_seen_at,
                )
                for t in await s.scalars(q.order_by(m.McpServerTool.name))
            ]  # fmt: skip

    async def discovery_history(self, name: str, limit: int = 20) -> builtins.list[dict[str, Any]]:
        async with self._db.transaction() as s:
            server = await self.row(s, name)
            rows = await s.scalars(
                select(m.McpDiscoveryRun)
                .where(m.McpDiscoveryRun.mcp_server_id == server.id)
                .order_by(m.McpDiscoveryRun.started_at.desc())
                .limit(limit)
            )
            return [
                {"at": r.finished_at, "status": r.status, "added": r.added, "removed": r.removed,
                 "changed": r.changed, "error": (r.error or {}).get("error"), "actor": r.actor}
                for r in rows
            ]  # fmt: skip

    @staticmethod
    async def row(s: Any, name: str) -> m.McpServer:
        row = await s.scalar(select(m.McpServer).where(m.McpServer.name == name))
        if row is None:
            raise NotFoundError("MCP server", name)
        return row  # type: ignore[no-any-return]

    @staticmethod
    async def _info(s: Any, row: m.McpServer) -> McpServerInfo:
        from sqlalchemy import func

        active = await s.scalar(
            select(func.count())
            .select_from(m.McpServerTool)
            .where(m.McpServerTool.mcp_server_id == row.id, m.McpServerTool.status == "active")
        )
        return McpServerInfo(
            id=row.id, name=row.name, description=row.description, transport=row.transport, command=row.command,
            args=list(row.args), url=row.url, env_names=sorted(row.env), header_names=sorted(row.headers),
            requires_auth=row.requires_auth, enabled=row.enabled, active_tools=int(active or 0),
            last_discovered_at=row.last_discovered_at, last_discovery_error=row.last_discovery_error,
        )  # fmt: skip
