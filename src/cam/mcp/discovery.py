"""Discovery: connect to an MCP server, list every tool, and update the catalog."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import anyio
from sqlalchemy import select

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import DiscoveryError, NotFoundError
from cam.hashing import content_hash
from cam.mcp.auth import Injected, McpAuthService
from cam.services.grants import GrantService

MAX_PAGES = 50


@dataclass(frozen=True, slots=True)
class DiscoveredTool:
    name: str
    title: str | None
    description: str | None
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    annotations: dict[str, Any]

    @property
    def schema_hash(self) -> str:
        return content_hash(
            {
                "description": self.description,
                "input_schema": self.input_schema,
                "annotations": self.annotations,
            }
        )


@dataclass(frozen=True, slots=True)
class DiscoveryReport:
    server: str
    added: tuple[str, ...]
    removed: tuple[str, ...]
    changed: tuple[str, ...]
    total_active: int
    finished_at: datetime
    credential_fingerprint: str | None = None

    @property
    def changed_anything(self) -> bool:
        return bool(self.added or self.removed or self.changed)


@dataclass(frozen=True)
class ServerConnection:
    """Everything needed to connect once (secret parts included). Never log it."""

    name: str
    transport: str
    command: str | None
    args: list[str]
    cwd: str | None
    url: str | None
    env: dict[str, str] = field(repr=False)
    headers: dict[str, str] = field(repr=False)
    timeout_s: float = 30.0


Lister = Callable[[ServerConnection], Awaitable[list[DiscoveredTool]]]


async def list_tools_over_mcp(conn: ServerConnection) -> list[DiscoveredTool]:
    """Default lister: the official ``mcp`` client over stdio or Streamable HTTP."""
    from mcp.client.client import Client
    from mcp.client.stdio import StdioServerParameters
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    target: Any
    if conn.transport == "local":
        assert conn.command is not None
        target = StdioServerParameters(
            command=conn.command, args=conn.args, env=conn.env or None, cwd=conn.cwd
        )
    else:
        assert conn.url is not None
        http = create_mcp_http_client(headers=conn.headers or None)
        target = streamable_http_client(conn.url, http_client=http)

    tools: list[DiscoveredTool] = []
    with anyio.fail_after(conn.timeout_s * 2):
        async with Client(target, read_timeout_seconds=conn.timeout_s) as client:
            cursor: str | None = None
            for _ in range(MAX_PAGES):
                page = await client.list_tools(cursor=cursor)
                for t in page.tools:
                    ann = t.annotations.model_dump(by_alias=True, exclude_none=True) if t.annotations else {}
                    tools.append(
                        DiscoveredTool(
                            name=t.name,
                            title=t.title,
                            description=t.description,
                            input_schema=dict(t.input_schema or {}),
                            output_schema=dict(t.output_schema) if t.output_schema else None,
                            annotations=ann,
                        )
                    )
                cursor = page.next_cursor
                if not cursor:
                    break
    return tools


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for value in secrets:
        text = text.replace(value, "•••")
    return text


class McpDiscoveryService:
    def __init__(self, db: Database, auth: McpAuthService, *, lister: Lister | None = None) -> None:
        self._db = db
        self._auth = auth
        self._lister = lister or list_tools_over_mcp

    async def connection(
        self, server_id: uuid.UUID, application_id: uuid.UUID | None, tenant_id: str | None
    ) -> tuple[ServerConnection, Injected]:
        async with self._db.transaction() as s:
            server = await s.get(m.McpServer, server_id)
            if server is None:
                raise NotFoundError("MCP server", str(server_id))
            base_env, base_headers = dict(server.env), dict(server.headers)
            name, transport, command, args, cwd, url = (
                server.name, server.transport, server.command, list(server.args), server.cwd, server.url,
            )  # fmt: skip
            timeout_s = server.timeout_ms / 1000
        injected = await self._auth.resolve(server_id, application_id, tenant_id)
        conn = ServerConnection(
            name=name,
            transport=transport,
            command=command,
            args=args,
            cwd=cwd,
            url=url,
            env={**base_env, **injected.env},
            headers={**base_headers, **injected.headers},
            timeout_s=timeout_s,
        )
        return conn, injected

    async def discover(
        self,
        server_name: str,
        *,
        application_id: uuid.UUID | None = None,
        tenant_id: str | None = None,
        actor: str | None = None,
    ) -> DiscoveryReport:
        async with self._db.transaction() as s:
            server = await s.scalar(select(m.McpServer).where(m.McpServer.name == server_name))
            if server is None:
                raise NotFoundError("MCP server", server_name)
            server_id = server.id
        started = datetime.now(UTC)
        injected = Injected.empty()
        try:
            conn, injected = await self.connection(server_id, application_id, tenant_id)
            found = await self._lister(conn)
        except Exception as exc:
            message = _scrub(_root_message(exc), injected.scrub)
            async with self._db.transaction() as s:
                server = await s.get_one(m.McpServer, server_id)
                server.last_discovery_error = {"error": message, "at": started.isoformat()}
                s.add(
                    m.McpDiscoveryRun(
                        mcp_server_id=server_id, auth_id=injected.auth_id, status="failed", added=[], removed=[],
                        changed=[], error={"error": message}, actor=actor, started_at=started,
                    )
                )  # fmt: skip
            raise DiscoveryError(f"discovery of {server_name!r} failed: {message}") from None
        return await self._store(server_id, server_name, found, injected, actor, started)

    async def _store(
        self,
        server_id: uuid.UUID,
        server_name: str,
        found: list[DiscoveredTool],
        injected: Injected,
        actor: str | None,
        started: datetime,
    ) -> DiscoveryReport:
        now = datetime.now(UTC)
        by_name = {t.name: t for t in found}
        added, changed, removed = [], [], []
        async with self._db.transaction() as s:
            server = await s.get_one(m.McpServer, server_id, with_for_update=True)
            existing = {t.name: t for t in await s.scalars(select(m.McpServerTool).where(
                m.McpServerTool.mcp_server_id == server_id))}  # fmt: skip
            for name, tool in by_name.items():
                row = existing.get(name)
                if row is None:
                    s.add(
                        m.McpServerTool(
                            mcp_server_id=server_id, name=name, title=tool.title, description=tool.description,
                            input_schema=tool.input_schema, output_schema=tool.output_schema,
                            annotations=tool.annotations, schema_hash=tool.schema_hash,
                        )
                    )  # fmt: skip
                    added.append(name)
                    continue
                if row.status == "removed":
                    added.append(name)
                elif row.schema_hash != tool.schema_hash:
                    changed.append(name)
                row.title, row.description = tool.title, tool.description
                row.input_schema, row.output_schema = tool.input_schema, tool.output_schema
                row.annotations, row.schema_hash = tool.annotations, tool.schema_hash
                row.status, row.removed_at, row.last_seen_at = "active", None, now
            for name, row in existing.items():
                if name not in by_name and row.status == "active":
                    row.status, row.removed_at = "removed", now
                    removed.append(name)
            server.last_discovered_at, server.last_discovery_error = now, None
            await s.flush()
            # Applications on `new_tools: auto` accept new tools as first seen; changed ones keep the
            # schema approved before, so they are held until someone approves the change.
            await GrantService.seed_reviews(s, server_id, by="auto: first seen")
            s.add(
                m.McpDiscoveryRun(
                    mcp_server_id=server_id, auth_id=injected.auth_id, status="succeeded", added=sorted(added),
                    removed=sorted(removed), changed=sorted(changed), actor=actor, started_at=started,
                )
            )  # fmt: skip
        return DiscoveryReport(
            server=server_name,
            added=tuple(sorted(added)),
            removed=tuple(sorted(removed)),
            changed=tuple(sorted(changed)),
            total_active=len(by_name),
            finished_at=now,
            credential_fingerprint=injected.fingerprint,
        )


def _root_message(exc: BaseException) -> str:
    """Unwrap exception groups (anyio task groups) to the first real error, as 'Type: message'."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    text_ = str(exc)
    if "Connection closed" in text_:
        text_ += " (the server exited or closed the connection; check its credential and command)"
    return f"{type(exc).__name__}: {text_}" if text_ else type(exc).__name__
