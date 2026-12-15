"""Read side of pipeline runs: the run, every step attempt, and the agent sessions under each."""

from __future__ import annotations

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
class AgentRunRef:
    id: uuid.UUID
    agent: str
    version: int
    item: int | None
    status: str
    input_tokens: int
    output_tokens: int
    tool_calls: int
    subagent_runs: int
    duration_ms: int | None
    error: str | None


@dataclass(frozen=True, slots=True)
class StepRunInfo:
    id: uuid.UUID
    key: str
    attempt: int
    status: str
    input: Any
    output: Any
    error: dict[str, Any] | None
    started_at: datetime
    finished_at: datetime | None
    agent_runs: tuple[AgentRunRef, ...] = ()

    @property
    def duration_ms(self) -> int | None:
        if self.finished_at is None:
            return None
        return int((self.finished_at - self.started_at).total_seconds() * 1000)


@dataclass(frozen=True, slots=True)
class PipelineRunInfo:
    id: uuid.UUID
    pipeline: str
    version: int
    status: str
    input: Any
    output: Any
    error: dict[str, Any] | None
    tenant_id: str | None
    correlation_id: str | None
    requested_by: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    steps: tuple[StepRunInfo, ...] = ()

    @property
    def input_tokens(self) -> int:
        return sum(a.input_tokens for st in self.steps for a in st.agent_runs)

    @property
    def output_tokens(self) -> int:
        return sum(a.output_tokens for st in self.steps for a in st.agent_runs)


class PipelineRunService:
    def __init__(self, db: Database, application: str) -> None:
        self._db = db
        self._app = application

    async def list(self, pipeline: str | None = None, *, limit: int = 20) -> list[PipelineRunInfo]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            q = (
                select(m.PipelineRun, m.Pipeline.name, m.PipelineVersion.version)
                .join(m.PipelineVersion, m.PipelineVersion.id == m.PipelineRun.pipeline_version_id)
                .join(m.Pipeline, m.Pipeline.id == m.PipelineVersion.pipeline_id)
                .where(m.PipelineRun.application_id == app_id)
                .order_by(m.PipelineRun.created_at.desc())
                .limit(limit)
            )
            if pipeline:
                q = q.where(m.Pipeline.name == pipeline)
            return [_run_info(r, name, ver) for r, name, ver in (await s.execute(q)).all()]

    async def get(self, run_id: uuid.UUID | str) -> PipelineRunInfo:
        """A run with all its step attempts. ``"latest"`` means the most recent run of this application."""
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            q = (
                select(m.PipelineRun, m.Pipeline.name, m.PipelineVersion.version)
                .join(m.PipelineVersion, m.PipelineVersion.id == m.PipelineRun.pipeline_version_id)
                .join(m.Pipeline, m.Pipeline.id == m.PipelineVersion.pipeline_id)
                .where(m.PipelineRun.application_id == app_id)
            )
            if run_id == "latest":
                q = q.order_by(m.PipelineRun.created_at.desc()).limit(1)
            else:
                q = q.where(
                    m.PipelineRun.id == (run_id if isinstance(run_id, uuid.UUID) else uuid.UUID(run_id))
                )
            row = (await s.execute(q)).first()
            if row is None:
                raise NotFoundError("pipeline run", str(run_id))
            run, name, ver = row
            steps = (
                await s.scalars(
                    select(m.StepRun)
                    .where(m.StepRun.pipeline_run_id == run.id)
                    .order_by(m.StepRun.started_at, m.StepRun.step_key, m.StepRun.attempt)
                )
            ).all()
            agents = (
                await s.execute(
                    select(m.AgentRun, m.Agent.name, m.AgentVersion.version)
                    .join(m.AgentVersion, m.AgentVersion.id == m.AgentRun.agent_version_id)
                    .join(m.Agent, m.Agent.id == m.AgentVersion.agent_id)
                    .where(m.AgentRun.step_run_id.in_([st.id for st in steps]))
                    .order_by(m.AgentRun.started_at)
                )
            ).all()
            by_step: dict[uuid.UUID, list[AgentRunRef]] = {}
            for ar, aname, aver in agents:
                assert ar.step_run_id is not None
                by_step.setdefault(ar.step_run_id, []).append(
                    AgentRunRef(
                        id=ar.id,
                        agent=aname,
                        version=aver,
                        item=ar.step_item,
                        status=ar.status,
                        input_tokens=ar.input_tokens or 0,
                        output_tokens=ar.output_tokens or 0,
                        tool_calls=ar.total_tool_calls or 0,
                        subagent_runs=ar.subagent_runs or 0,
                        duration_ms=ar.duration_ms,
                        error=(ar.error or {}).get("error"),
                    )
                )
            infos = tuple(
                StepRunInfo(
                    id=st.id,
                    key=st.step_key,
                    attempt=st.attempt,
                    status=st.status,
                    input=st.input,
                    output=st.output,
                    error=st.error,
                    started_at=st.started_at,
                    finished_at=st.finished_at,
                    agent_runs=tuple(by_step.get(st.id, ())),
                )
                for st in steps
            )
            return _run_info(run, name, ver, infos)


def _run_info(
    r: m.PipelineRun, name: str, version: int, steps: tuple[StepRunInfo, ...] = ()
) -> PipelineRunInfo:
    return PipelineRunInfo(
        id=r.id, pipeline=name, version=version, status=r.status, input=r.input, output=r.output, error=r.error,
        tenant_id=r.tenant_id, correlation_id=r.correlation_id, requested_by=r.requested_by,
        created_at=r.created_at, started_at=r.started_at, finished_at=r.finished_at, steps=steps,
    )  # fmt: skip
