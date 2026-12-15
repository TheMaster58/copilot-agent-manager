"""Pipelines: drafts, validated publishing and labels. Running lives in ``cam.pipeline``."""

from __future__ import annotations

import builtins
import uuid
from datetime import UTC, datetime
from typing import Any

from jinja2 import TemplateSyntaxError
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotFoundError, ValidationFailedError
from cam.hashing import content_hash
from cam.refs import check_label, parse_ref
from cam.services._common import application_id, jinja, next_version, record_label_move
from cam.specs import PipelineSpec, StepSpec
from cam.views import LabelMove, PipelineSummary, PipelineVersionInfo, StepInfo


def expression_problems(where: str, expr: str) -> list[str]:
    try:
        jinja().compile_expression(expr)
    except TemplateSyntaxError as exc:
        return [f"{where}: invalid expression {expr!r}: {exc.message}"]
    return []


def step_problems(st: StepSpec) -> list[str]:
    """Syntax checks for one step's templates, expressions and schema."""
    problems: list[str] = []
    where = f"step {st.key!r}"
    try:
        jinja().from_string(st.input_template)
    except TemplateSyntaxError as exc:
        problems.append(f"{where}: input_template line {exc.lineno}: {exc.message}")
    for name, expr in st.vars.items():
        problems += expression_problems(f"{where} vars.{name}", expr)
    if st.when:
        problems += expression_problems(f"{where} when", st.when)
    if st.type == "parallel":
        problems += expression_problems(f"{where} config.over", st.config["over"])
        alias = st.config.get("as", "item")
        if (
            not isinstance(alias, str)
            or not alias.isidentifier()
            or alias in ("input", "steps", "run", "index")
        ):
            problems.append(f"{where}: config.as must be a plain name other than input, steps, run or index")
    if st.type == "approval" and isinstance(st.config.get("message"), str):
        try:
            jinja().from_string(st.config["message"])
        except TemplateSyntaxError as exc:
            problems.append(f"{where}: config.message line {exc.lineno}: {exc.message}")
    if st.output_schema is not None:
        try:
            Draft202012Validator.check_schema(st.output_schema)
        except SchemaError as exc:
            problems.append(f"{where}: output_schema is not a valid JSON Schema: {exc.message}")
    return problems


class PipelineService:
    def __init__(self, db: Database, application: str) -> None:
        self._db = db
        self._app = application

    # -- drafts -------------------------------------------------------------
    async def save_draft(self, spec: PipelineSpec, *, actor: str | None = None) -> PipelineVersionInfo:
        problems: list[str] = []
        for st in spec.steps:
            problems += step_problems(st)
        if spec.output:
            problems += expression_problems("output", spec.output)
        try:
            Draft202012Validator.check_schema(spec.input_schema)
        except SchemaError as exc:
            problems.append(f"input_schema is not a valid JSON Schema: {exc.message}")

        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            for st in spec.steps:
                if st.agent:
                    name = parse_ref(st.agent).name
                    exists = await s.scalar(
                        select(m.Agent.id).where(m.Agent.application_id == app_id, m.Agent.name == name)
                    )
                    if exists is None:
                        problems.append(f"step {st.key!r}: agent {name!r} does not exist in {self._app!r}")
            if problems:
                raise ValidationFailedError(f"pipeline {spec.name!r} draft", problems)

            await s.execute(
                insert(m.Pipeline)
                .values(application_id=app_id, name=spec.name, description=spec.description)
                .on_conflict_do_nothing(index_elements=["application_id", "name"])
            )
            pipe = await self._pipeline(s, app_id, spec.name, lock=True)
            pipe.description = spec.description
            draft = await s.scalar(
                select(m.PipelineVersion).where(
                    m.PipelineVersion.pipeline_id == pipe.id, m.PipelineVersion.status == "draft"
                )
            )
            if draft is not None:
                number = draft.version
                await s.delete(draft)
                await s.flush()
            else:
                number = await next_version(
                    s, m.PipelineVersion.version, m.PipelineVersion.pipeline_id, pipe.id
                )
            pv = m.PipelineVersion(
                pipeline_id=pipe.id, version=number, status="draft", description=spec.description,
                input_schema=spec.input_schema, output_expr=spec.output, max_concurrency=spec.max_concurrency,
                change_note=spec.change_note, created_by=actor,
                steps=[
                    m.PipelineStep(
                        key=st.key, position=i, type=st.type, agent_ref=st.agent, entry_agent=st.entry_agent,
                        input_template=st.input_template, vars=st.vars, output_schema=st.output_schema,
                        depends_on=list(st.depends_on), when_expr=st.when, config=st.config,
                        retry=st.retry.model_dump(), timeout_s=st.timeout_s,
                    )
                    for i, st in enumerate(spec.steps)
                ],
            )  # fmt: skip
            s.add(pv)
            await s.flush()
            return await self._info(s, pipe, pv)

    # -- publishing ---------------------------------------------------------
    async def publish(
        self,
        name: str,
        *,
        version: int | None = None,
        label: str | None = None,
        actor: str | None = None,
        reason: str | None = None,
    ) -> PipelineVersionInfo:
        """Freeze the draft (or ``version``). Every agent ref must resolve to a published version now.

        An unchanged draft is dropped and the latest published version is returned with ``reused=True``.
        """
        if label is not None:
            check_label(label)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            pipe = await self._pipeline(s, app_id, name, lock=True)
            if version is None:
                pv = await s.scalar(
                    select(m.PipelineVersion).where(
                        m.PipelineVersion.pipeline_id == pipe.id, m.PipelineVersion.status == "draft"
                    )
                )
                if pv is None:
                    raise NotFoundError("draft", name, "save a draft first")
            else:
                pv = await self._version(s, pipe, version)
            if pv.status != "draft":
                if pv.status != "published":
                    raise ValidationFailedError(f"pipeline {name}:{pv.version}", [f"version is {pv.status}"])
                if label is not None:
                    await self._move_label(s, pipe, label, pv, actor, reason)
                return await self._info(s, pipe, pv)

            problems: list[str] = []
            for st in pv.steps:
                if st.agent_ref:
                    problems += await self._agent_ref_problems(s, app_id, st.key, st.agent_ref)
            if problems:
                raise ValidationFailedError(f"pipeline {name}:{pv.version}", problems)

            digest = content_hash(_hash_input(pv))
            latest = await s.scalar(
                select(m.PipelineVersion)
                .where(m.PipelineVersion.pipeline_id == pipe.id, m.PipelineVersion.status == "published")
                .order_by(m.PipelineVersion.version.desc())
                .limit(1)
            )
            if latest is not None and latest.content_hash == digest:
                await s.delete(pv)
                await s.flush()
                if label is not None:
                    await self._move_label(s, pipe, label, latest, actor, reason)
                info = await self._info(s, pipe, latest)
                return _replace(info, reused=True)

            pv.content_hash = digest
            pv.status = "published"
            pv.published_at = datetime.now(UTC)
            await s.flush()
            if label is not None:
                await self._move_label(s, pipe, label, pv, actor, reason)
            return await self._info(s, pipe, pv)

    async def _agent_ref_problems(self, s: AsyncSession, app_id: uuid.UUID, key: str, ref: str) -> list[str]:
        r = parse_ref(ref)
        agent = await s.scalar(
            select(m.Agent).where(m.Agent.application_id == app_id, m.Agent.name == r.name)
        )
        if agent is None:
            return [f"step {key!r}: agent {r.name!r} does not exist"]
        if r.version is not None:
            status = await s.scalar(
                select(m.AgentVersion.status).where(
                    m.AgentVersion.agent_id == agent.id, m.AgentVersion.version == r.version
                )
            )
            if status != "published":
                return [f"step {key!r}: agent {ref} is {status or 'missing'}, not published"]
            return []
        lbl = await s.scalar(
            select(m.AgentLabel).where(m.AgentLabel.agent_id == agent.id, m.AgentLabel.label == r.label)
        )
        if lbl is None:
            return [f"step {key!r}: agent {r.name!r} has no label {r.label!r}"]
        return []

    # -- labels ---------------------------------------------------------------
    async def set_label(
        self, name: str, label: str, *, version: int, actor: str | None = None, reason: str | None = None
    ) -> PipelineVersionInfo:
        check_label(label)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            pipe = await self._pipeline(s, app_id, name, lock=True)
            pv = await self._version(s, pipe, version)
            if pv.status != "published":
                raise ValidationFailedError(
                    f"label {label!r} on {name}:{version}",
                    [f"version is {pv.status}; only published versions take labels"],
                )
            await self._move_label(s, pipe, label, pv, actor, reason)
            return await self._info(s, pipe, pv)

    async def label_history(self, name: str) -> builtins.list[LabelMove]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            pipe = await self._pipeline(s, app_id, name)
            versions = {
                v.id: v.version
                for v in await s.scalars(
                    select(m.PipelineVersion).where(m.PipelineVersion.pipeline_id == pipe.id)
                )
            }
            rows = await s.scalars(
                select(m.LabelHistory)
                .where(m.LabelHistory.entity == "pipeline", m.LabelHistory.entity_id == pipe.id)
                .order_by(m.LabelHistory.moved_at.desc(), m.LabelHistory.id.desc())
            )
            return [
                LabelMove(
                    entity="pipeline",
                    name=name,
                    label=r.label,
                    from_version=versions.get(r.from_version_id) if r.from_version_id else None,
                    to_version=versions[r.to_version_id],
                    moved_at=r.moved_at,
                    moved_by=r.moved_by,
                    reason=r.reason,
                )
                for r in rows
            ]

    # -- reads ----------------------------------------------------------------
    async def get(self, ref: str) -> PipelineVersionInfo:
        """``name`` (the prod label), ``name@label`` or ``name:version``."""
        async with self._db.transaction() as s:
            pipe, pv = await self.resolve(s, ref)
            return await self._info(s, pipe, pv)

    async def resolve(self, s: AsyncSession, ref: str) -> tuple[m.Pipeline, m.PipelineVersion]:
        r = parse_ref(ref)
        app_id = await application_id(s, self._app)
        pipe = await self._pipeline(s, app_id, r.name)
        if r.version is not None:
            return pipe, await self._version(s, pipe, r.version)
        lbl = await s.scalar(
            select(m.PipelineLabel).where(
                m.PipelineLabel.pipeline_id == pipe.id, m.PipelineLabel.label == r.label
            )
        )
        if lbl is None:
            raise NotFoundError("pipeline label", str(r), f"pipeline {r.name!r} has no label {r.label!r}")
        return pipe, await s.get_one(m.PipelineVersion, lbl.pipeline_version_id)

    async def versions(self, name: str) -> builtins.list[PipelineVersionInfo]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            pipe = await self._pipeline(s, app_id, name)
            rows = await s.scalars(
                select(m.PipelineVersion)
                .where(m.PipelineVersion.pipeline_id == pipe.id)
                .order_by(m.PipelineVersion.version.desc())
            )
            return [await self._info(s, pipe, pv) for pv in rows]

    async def list(self) -> builtins.list[PipelineSummary]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            pipes = await s.scalars(
                select(m.Pipeline)
                .where(m.Pipeline.application_id == app_id, m.Pipeline.archived_at.is_(None))
                .order_by(m.Pipeline.name)
            )
            out = []
            for p in pipes:
                latest = await s.scalar(
                    select(m.PipelineVersion)
                    .where(m.PipelineVersion.pipeline_id == p.id)
                    .order_by(m.PipelineVersion.version.desc())
                    .limit(1)
                )
                out.append(
                    PipelineSummary(
                        name=p.name,
                        description=p.description,
                        latest_version=latest.version if latest else None,
                        latest_status=latest.status if latest else None,
                        labels=await self._labels(s, p.id),
                    )
                )
            return out

    # -- helpers --------------------------------------------------------------
    async def _pipeline(
        self, s: AsyncSession, app_id: uuid.UUID, name: str, *, lock: bool = False
    ) -> m.Pipeline:
        q = select(m.Pipeline).where(
            m.Pipeline.application_id == app_id, m.Pipeline.name == name, m.Pipeline.archived_at.is_(None)
        )
        if lock:
            q = q.with_for_update()
        pipe = await s.scalar(q)
        if pipe is None:
            raise NotFoundError("pipeline", name)
        return pipe

    @staticmethod
    async def _version(s: AsyncSession, pipe: m.Pipeline, version: int) -> m.PipelineVersion:
        pv = await s.scalar(
            select(m.PipelineVersion).where(
                m.PipelineVersion.pipeline_id == pipe.id, m.PipelineVersion.version == version
            )
        )
        if pv is None:
            raise NotFoundError("pipeline version", f"{pipe.name}:{version}")
        return pv

    @staticmethod
    async def _labels(s: AsyncSession, pipeline_id: uuid.UUID) -> dict[str, int]:
        rows = await s.execute(
            select(m.PipelineLabel.label, m.PipelineVersion.version)
            .join(m.PipelineVersion, m.PipelineVersion.id == m.PipelineLabel.pipeline_version_id)
            .where(m.PipelineLabel.pipeline_id == pipeline_id)
        )
        return {label: version for label, version in rows.all()}

    async def _move_label(
        self,
        s: AsyncSession,
        pipe: m.Pipeline,
        label: str,
        pv: m.PipelineVersion,
        actor: str | None,
        reason: str | None,
    ) -> None:
        current = await s.scalar(
            select(m.PipelineLabel)
            .where(m.PipelineLabel.pipeline_id == pipe.id, m.PipelineLabel.label == label)
            .with_for_update()
        )
        previous = current.pipeline_version_id if current else None
        if current is None:
            s.add(m.PipelineLabel(pipeline_id=pipe.id, label=label, pipeline_version_id=pv.id))
        else:
            current.pipeline_version_id = pv.id
        await record_label_move(
            s, entity="pipeline", entity_id=pipe.id, label=label, from_version_id=previous,
            to_version_id=pv.id, actor=actor, reason=reason,
        )  # fmt: skip
        await s.flush()

    async def _info(self, s: AsyncSession, pipe: m.Pipeline, pv: m.PipelineVersion) -> PipelineVersionInfo:
        labels = await self._labels(s, pipe.id)
        return PipelineVersionInfo(
            pipeline=pipe.name, version=pv.version, id=pv.id, status=pv.status, description=pv.description,
            input_schema=pv.input_schema, output=pv.output_expr, max_concurrency=pv.max_concurrency,
            steps=tuple(step_info(st) for st in pv.steps), content_hash=pv.content_hash,
            created_at=pv.created_at, published_at=pv.published_at,
            labels=tuple(sorted(lb for lb, v in labels.items() if v == pv.version)),
        )  # fmt: skip


def step_info(st: m.PipelineStep) -> StepInfo:
    return StepInfo(
        key=st.key, type=st.type, agent=st.agent_ref, depends_on=tuple(st.depends_on), when=st.when_expr,
        input_template=st.input_template, vars=dict(st.vars), output_schema=st.output_schema,
        config=dict(st.config), retry=dict(st.retry), entry_agent=st.entry_agent, timeout_s=st.timeout_s,
    )  # fmt: skip


def _hash_input(pv: m.PipelineVersion) -> dict[str, Any]:
    return {
        "description": pv.description,
        "input_schema": pv.input_schema,
        "output": pv.output_expr,
        "max_concurrency": pv.max_concurrency,
        "steps": [
            {
                "key": st.key,
                "type": st.type,
                "agent": st.agent_ref,
                "entry_agent": st.entry_agent,
                "input_template": st.input_template,
                "vars": st.vars,
                "output_schema": st.output_schema,
                "depends_on": list(st.depends_on),
                "when": st.when_expr,
                "config": st.config,
                "retry": st.retry,
                "timeout_s": st.timeout_s,
            }
            for st in pv.steps
        ],
    }


def _replace(info: PipelineVersionInfo, **changes: Any) -> PipelineVersionInfo:
    from dataclasses import replace

    return replace(info, **changes)


__all__ = ["PipelineService", "expression_problems", "step_info", "step_problems"]
