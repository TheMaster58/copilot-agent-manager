"""Application grants: which MCP servers and tools an application may use (layer 2)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotAuthorizedError, NotFoundError, ValidationFailedError

Mode = Literal["explicit", "read_only", "all"]
NewTools = Literal["auto", "review"]
MODE_ORDER: dict[str, int] = {"explicit": 0, "read_only": 1, "all": 2}


def within_ceiling(ceiling: str, annotations: dict[str, Any] | None) -> bool:
    """Whether an application owner may enable a tool by name under ``ceiling``.

    ``all``: any tool. ``read_only``: tools the server marks read-only. ``explicit``: none; only a
    platform admin enables tools by name. (The database view applies the same rule at session time.)
    """
    if ceiling == "all":
        return True
    if ceiling == "read_only":
        return bool((annotations or {}).get("readOnlyHint"))
    return False


@dataclass(frozen=True, slots=True)
class ServerGrantInfo:
    server: str
    mode: str
    ceiling_mode: str
    owner_can_bind_credentials: bool
    enabled: bool
    allowed: tuple[str, ...]
    denied: tuple[str, ...]
    new_tools: str = "auto"
    admin_rules: tuple[str, ...] = ()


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
        new_tools: NewTools = "auto",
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
            row.new_tools = new_tools
            row.made_available_by = actor
            await s.flush()
            if new_tools == "auto":
                await self.seed_reviews(s, server_id, app_id=app_id, by="auto: made available")
            self._history(s, app_id, server_id, None, {"make_available": {
                "mode": mode, "ceiling_mode": ceiling_mode, "owner_can_bind_credentials": owner_can_bind_credentials,
                "new_tools": new_tools,
            }}, actor)  # fmt: skip

    async def set_new_tools(
        self,
        app_id: uuid.UUID,
        server_id: uuid.UUID,
        value: NewTools,
        *,
        by_admin: bool,
        actor: str | None = None,
    ) -> None:
        """``review``: every new tool waits for approval. ``auto``: tools the mode covers are enabled
        when first discovered. Owners may tighten to ``review``; only a platform admin loosens it."""
        async with self._db.transaction() as s:
            row = await self._grant(s, app_id, server_id)
            if value == "auto" and row.new_tools == "review" and not by_admin:
                raise NotAuthorizedError("only a platform admin can switch new tools from review to auto")
            before, row.new_tools = row.new_tools, value
            if value == "auto":
                # Tools nobody has reviewed yet are accepted as they are now, so later changes are held.
                await self.seed_reviews(s, server_id, app_id=app_id, by="auto: switched to auto")
            self._history(s, app_id, server_id, None, {"new_tools": [before, value]}, actor)

    @staticmethod
    async def seed_reviews(
        s: AsyncSession, server_id: uuid.UUID, *, app_id: uuid.UUID | None = None, by: str
    ) -> None:
        """Record today's schema as approved for tools no one reviewed, in applications on ``new_tools: auto``.

        Called when a server is made available and after each discovery, so a tool is held when its
        schema later changes. A changed tool keeps its old approved schema (insert only, no update).
        """
        await s.execute(
            text(
                """
                INSERT INTO application_tool_reviews
                       (application_id, mcp_server_id, tool_name, approved_schema_hash, approved_by)
                SELECT g.application_id, t.mcp_server_id, t.name, t.schema_hash, :by
                  FROM application_mcp_servers g
                  JOIN mcp_server_tools t ON t.mcp_server_id = g.mcp_server_id
                 WHERE g.mcp_server_id = :server AND g.new_tools = 'auto' AND t.status = 'active'
                   AND (CAST(:app AS uuid) IS NULL OR g.application_id = CAST(:app AS uuid))
                ON CONFLICT DO NOTHING
                """
            ),
            {"server": server_id, "app": app_id, "by": by},
        )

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
        by_admin: bool = False,
        note: str | None = None,
        actor: str | None = None,
    ) -> None:
        """Allow (approving the schema the approver sees now) or deny named tools.

        An application owner may only allow tools within the ceiling, and may not undo a platform
        admin's deny. A platform admin may allow beyond the ceiling (shown as an admin override).
        """
        async with self._db.transaction() as s:
            grant = await self._grant(s, app_id, server_id)
            catalog = {
                t.name: t
                for t in await s.scalars(
                    select(m.McpServerTool).where(m.McpServerTool.mcp_server_id == server_id)
                )
            }
            rules = {
                r.tool_name: r
                for r in await s.scalars(
                    select(m.ApplicationMcpTool)
                    .where(m.ApplicationMcpTool.application_id == app_id,
                           m.ApplicationMcpTool.mcp_server_id == server_id,
                           m.ApplicationMcpTool.tool_name.in_(tools))
                    .with_for_update()
                )
            }  # fmt: skip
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
            refused: list[str] = []
            if not by_admin:
                for t in tools:
                    rule = rules.get(t)
                    if rule is not None and rule.set_by_admin and not rule.allowed and allowed:
                        refused.append(
                            f"tool {t!r} was denied by a platform admin; only an admin can allow it"
                        )
                    elif (
                        allowed
                        and not within_ceiling(grant.ceiling_mode, catalog[t].annotations)
                        and not (rule is not None and rule.set_by_admin and rule.allowed)
                    ):
                        refused.append(
                            f"tool {t!r} is above the {grant.ceiling_mode!r} ceiling a platform admin set for this "
                            "application; ask a platform admin to allow it or raise the ceiling"
                        )
            if refused:
                raise NotAuthorizedError("; ".join(refused))
            for name in tools:
                row = rules.get(name)
                if row is not None and row.set_by_admin and row.allowed and allowed and not by_admin:
                    continue  # already allowed by an admin: keep the admin's rule
                if row is None:
                    row = m.ApplicationMcpTool(application_id=app_id, mcp_server_id=server_id, tool_name=name)
                    s.add(row)
                row.allowed, row.set_by_admin = allowed, by_admin
                row.note, row.granted_by = note, actor
                if allowed:
                    await self._approve(s, app_id, server_id, name, catalog[name].schema_hash, actor)
                self._history(s, app_id, server_id, name,
                              {"allowed": allowed, "note": note, "by_admin": by_admin}, actor)  # fmt: skip

    async def approve_schema(
        self, app_id: uuid.UUID, server_id: uuid.UUID, tools: list[str], *, actor: str | None = None
    ) -> None:
        """Approve tools as they are now: new tools held by ``new_tools: review``, or changed schemas."""
        async with self._db.transaction() as s:
            await self._grant(s, app_id, server_id)
            for name in tools:
                tool = await s.scalar(
                    select(m.McpServerTool).where(
                        m.McpServerTool.mcp_server_id == server_id, m.McpServerTool.name == name,
                        m.McpServerTool.status == "active",
                    )
                )  # fmt: skip
                if tool is None:
                    raise ValidationFailedError(
                        "approve", [f"tool {name!r} is not in the server's current catalog"]
                    )
                before = await s.get(m.ApplicationToolReview, (app_id, server_id, name))
                await self._approve(s, app_id, server_id, name, tool.schema_hash, actor)
                self._history(s, app_id, server_id, name, {
                    "approve_schema": [before.approved_schema_hash if before else None, tool.schema_hash],
                }, actor)  # fmt: skip

    @staticmethod
    async def _approve(
        s: AsyncSession,
        app_id: uuid.UUID,
        server_id: uuid.UUID,
        name: str,
        schema_hash: str,
        actor: str | None,
    ) -> None:
        row = await s.get(m.ApplicationToolReview, (app_id, server_id, name), with_for_update=True)
        if row is None:
            s.add(m.ApplicationToolReview(application_id=app_id, mcp_server_id=server_id, tool_name=name,
                                          approved_schema_hash=schema_hash, approved_by=actor))  # fmt: skip
        else:
            row.approved_schema_hash, row.approved_by, row.approved_at = schema_hash, actor, datetime.now(UTC)

    async def clear_tools(
        self, app_id: uuid.UUID, server_id: uuid.UUID, tools: list[str], *, by_admin: bool = False,
        actor: str | None = None,
    ) -> None:  # fmt: skip
        """Remove explicit allow/deny rows, so the grant mode decides again.

        An application owner may not clear a platform admin's deny (that would loosen it).
        """
        async with self._db.transaction() as s:
            for name in tools:
                row = await s.get(m.ApplicationMcpTool, (app_id, server_id, name))
                if row is None:
                    continue
                if row.set_by_admin and not row.allowed and not by_admin:
                    raise NotAuthorizedError(
                        f"tool {name!r} was denied by a platform admin; only an admin can clear it"
                    )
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
                        new_tools=g.new_tools,
                        admin_rules=tuple(sorted(t.tool_name for t in tools if t.set_by_admin)),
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
