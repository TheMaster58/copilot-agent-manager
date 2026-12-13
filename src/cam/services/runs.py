"""Read access to agent runs and their events."""

from __future__ import annotations

import builtins
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotFoundError
from cam.services._common import application_id


@dataclass(frozen=True, slots=True)
class AgentRunInfo:
    id: uuid.UUID
    agent: str
    version: int
    status: str
    input: str
    output_text: str | None
    output_json: Any
    error: str | None
    input_tokens: int | None
    output_tokens: int | None
    tool_calls: int | None
    subagent_runs: int | None
    duration_ms: int | None
    tenant_id: str | None
    started_at: datetime
    finished_at: datetime | None
    resolved_spec: dict[str, Any]


class RunService:
    def __init__(self, db: Database, application: str) -> None:
        self._db = db
        self._app = application

    async def get(self, run_id: uuid.UUID) -> AgentRunInfo:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            row = await s.execute(
                select(m.AgentRun, m.Agent.name, m.AgentVersion.version)
                .join(m.AgentVersion, m.AgentVersion.id == m.AgentRun.agent_version_id)
                .join(m.Agent, m.Agent.id == m.AgentVersion.agent_id)
                .where(m.AgentRun.id == run_id, m.AgentRun.application_id == app_id)
            )
            hit = row.first()
            if hit is None:
                raise NotFoundError("agent run", str(run_id))
            return _info(*hit)

    async def list(self, *, agent: str | None = None, limit: int = 20) -> builtins.list[AgentRunInfo]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            q = (
                select(m.AgentRun, m.Agent.name, m.AgentVersion.version)
                .join(m.AgentVersion, m.AgentVersion.id == m.AgentRun.agent_version_id)
                .join(m.Agent, m.Agent.id == m.AgentVersion.agent_id)
                .where(m.AgentRun.application_id == app_id)
                .order_by(m.AgentRun.started_at.desc())
                .limit(limit)
            )
            if agent is not None:
                q = q.where(m.Agent.name == agent)
            return [_info(*r) for r in await s.execute(q)]

    async def events(
        self, run_id: uuid.UUID, *, types: builtins.list[str] | None = None
    ) -> builtins.list[dict[str, Any]]:
        await self.get(run_id)  # scope check
        async with self._db.transaction() as s:
            q = select(m.RunEvent).where(m.RunEvent.agent_run_id == run_id).order_by(m.RunEvent.seq)
            if types:
                q = q.where(m.RunEvent.type.in_(types))
            return [
                {"seq": e.seq, "type": e.type, "agent": e.agent_name, "tool_call_id": e.tool_call_id,
                 "data": e.payload, "at": e.created_at}
                for e in await s.scalars(q)
            ]  # fmt: skip


def _info(r: m.AgentRun, agent: str, version: int) -> AgentRunInfo:
    return AgentRunInfo(
        id=r.id, agent=agent, version=version, status=r.status, input=r.input, output_text=r.output_text,
        output_json=r.output_json, error=(r.error or {}).get("error"), input_tokens=r.input_tokens,
        output_tokens=r.output_tokens, tool_calls=r.total_tool_calls, subagent_runs=r.subagent_runs,
        duration_ms=r.duration_ms, tenant_id=r.tenant_id, started_at=r.started_at, finished_at=r.finished_at,
        resolved_spec=r.resolved_spec,
    )  # fmt: skip
