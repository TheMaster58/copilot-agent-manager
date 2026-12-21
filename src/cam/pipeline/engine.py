"""PipelineEngine: runs a published pipeline version as a DAG of steps.

Inside a step the model chooses (SDK sub-agents); across steps the code chooses (this engine).

Every execution of a run holds a lease on its ``pipeline_runs`` row (renewed in the background), and
all progress is in Postgres: one ``step_runs`` row per attempt, one ``agent_runs`` row per SDK
session. So a run can be executed inline (``run``), queued for workers (``start`` + ``Worker``), and
picked up again after a crash: finished steps are not run again, an interrupted step continues in
the same step-run row (it does not use up a retry, and a transform keeps its idempotency key), and
an interrupted agent session is reopened with ``resume_session``.

Approval steps park the run (status ``waiting``, lease released) until ``approve`` or their timeout.
``cancel`` is cooperative: the executor notices within a third of the lease.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment
from jsonschema import Draft202012Validator
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from cam import observability as obs
from cam.db import models as m
from cam.db.engine import Database
from cam.errors import CamError, NotAuthorizedError, NotFoundError, ValidationFailedError
from cam.registry.transforms import TransformContext, TransformRegistry
from cam.runtime.runner import AgentResult, AgentRunner
from cam.services._common import application_id
from cam.services.pipelines import PipelineService

log = logging.getLogger("cam.pipeline")

FINISHED = ("succeeded", "failed", "cancelled")


def _tojson(value: Any, indent: int | None = None) -> str:
    return json.dumps(value, indent=indent, ensure_ascii=False, default=str)


_ENV = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False, keep_trailing_newline=True)
_ENV.filters["tojson"] = _tojson  # plain JSON: Jinja's default escapes <, > and & for HTML


class PipelineRunError(CamError):
    def __init__(self, message: str, result: PipelineResult) -> None:
        super().__init__(message)
        self.result = result


class RunBusyError(CamError):
    """The run is being executed elsewhere, or is waiting for an approval."""


class TransformsMissingError(CamError):
    """The run needs transforms that are not registered in this process."""


class LeaseLostError(CamError):
    """Another executor took the run over (this one stopped renewing its lease in time)."""


class _StepFailed(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind  # error | timeout | validation | rejected


@dataclass(frozen=True)
class StepResult:
    key: str
    type: str
    status: str  # succeeded | failed | skipped | cancelled | waiting | running
    output: Any = None
    error: str | None = None
    attempts: int = 0
    duration_ms: int = 0
    agent_run_ids: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True)
class PipelineResult:
    run_id: uuid.UUID
    pipeline: str
    version: int
    status: str  # pending | running | waiting | succeeded | failed | cancelled
    output: Any = None
    error: str | None = None
    steps: dict[str, StepResult] = field(default_factory=dict)
    duration_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    waiting_for: tuple[str, ...] = ()
    """Approval steps the run is waiting on."""

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"


@dataclass(frozen=True)
class _Step:
    key: str
    type: str
    agent: str | None
    entry_agent: str | None
    input_template: str
    vars: dict[str, str]
    output_schema: dict[str, Any] | None
    depends_on: tuple[str, ...]
    when: str | None
    config: dict[str, Any]
    max_attempts: int
    backoff_s: float
    retry_on: frozenset[str]
    timeout_s: int | None


@dataclass
class _Prior:
    """An agent session that a previous executor started for an attempt."""

    id: uuid.UUID
    status: str
    output: Any


@dataclass
class _Resume:
    """An attempt that a previous executor left unfinished; it continues in the same step-run row."""

    step_run_id: uuid.UUID
    attempt: int
    agent: _Prior | None = None
    items: dict[int, _Prior] = field(default_factory=dict)


def _classify(result: AgentResult) -> str:
    err = result.error or ""
    if err.startswith("output did not match the schema") or "not valid JSON" in err:
        return "validation"
    if "TimeoutError" in err or "timed out" in err.lower():
        return "timeout"
    return "error"


class _Run:
    """State of one pipeline run while an executor holds it."""

    def __init__(self, run_id: uuid.UUID, input: Any, tenant_id: str | None, owner: str) -> None:
        self.id = run_id
        self.input = input
        self.tenant_id = tenant_id
        self.owner = owner
        self.outputs: dict[str, Any] = {}
        self.status: dict[str, str] = {}
        self.errors: dict[str, str] = {}
        self.resume: dict[str, _Resume] = {}
        self.next_attempt: dict[str, int] = {}
        self.stop_reason: str | None = None  # cancel | lease_lost | shutdown | failure
        self.stopped = asyncio.Event()
        self.pipeline = ""
        self.version = 0

    def stop(self, reason: str) -> None:
        if self.stop_reason is None:
            self.stop_reason = reason
        self.stopped.set()

    def context(self, **extra: Any) -> dict[str, Any]:
        steps = {k: {"output": self.outputs.get(k), "status": st} for k, st in self.status.items()}
        return {
            "input": self.input,
            "steps": steps,
            "run": {"id": str(self.id), "tenant": self.tenant_id},
            **extra,
        }


def default_owner(kind: str = "inline") -> str:
    return f"{kind}:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


class PipelineEngine:
    def __init__(
        self,
        db: Database,
        application: str,
        *,
        pipelines: PipelineService,
        runner: AgentRunner,
        transforms: TransformRegistry,
        lease_s: float = 30.0,
        approval_poll_s: float = 2.0,
        max_claims: int = 10,
    ) -> None:
        self._db = db
        self._app = application
        self._pipelines = pipelines
        self._runner = runner
        self._transforms = transforms
        self.lease_s = lease_s
        self.approval_poll_s = approval_poll_s
        self.max_claims = max_claims

    # -- starting ------------------------------------------------------------------
    async def start(
        self,
        ref: str,
        input: Any,
        *,
        tenant_id: str | None = None,
        correlation_id: str | None = None,
        actor: str | None = None,
    ) -> uuid.UUID:
        """Queue a run of ``ref`` (status ``pending``) for a worker, or for ``execute``."""
        async with self._db.transaction() as s:
            pipe, pv = await self._pipelines.resolve(s, ref)
            if pv.status != "published":
                raise ValidationFailedError(
                    f"run {ref}", [f"version {pv.version} is {pv.status}; publish it first"]
                )
            problems = [
                f"input: {e.message}" for e in Draft202012Validator(pv.input_schema).iter_errors(input)
            ]
            if problems:
                raise ValidationFailedError(f"pipeline {pipe.name} input", problems[:10])
            run_id = uuid.uuid4()
            s.add(
                m.PipelineRun(
                    id=run_id, application_id=pipe.application_id, pipeline_version_id=pv.id, status="pending",
                    input=input, correlation_id=correlation_id, tenant_id=tenant_id, requested_by=actor,
                )
            )  # fmt: skip
        return run_id

    async def run(
        self,
        ref: str,
        input: Any,
        *,
        tenant_id: str | None = None,
        correlation_id: str | None = None,
        actor: str | None = None,
        raise_on_failure: bool = False,
    ) -> PipelineResult:
        """Start a run and execute it in this event loop until it finishes or waits for an approval."""
        self._check_transforms(await self._steps_of(ref))
        run_id = await self.start(ref, input, tenant_id=tenant_id, correlation_id=correlation_id, actor=actor)
        result = await self.execute(run_id, actor=actor)
        if raise_on_failure and result.status in ("failed", "cancelled"):
            raise PipelineRunError(f"pipeline run {run_id} {result.status}: {result.error}", result)
        return result

    # -- claiming ------------------------------------------------------------------
    def _claimable(self) -> Any:
        now = func.now()
        return or_(
            m.PipelineRun.status == "pending",
            and_(
                m.PipelineRun.status == "running",
                or_(m.PipelineRun.lease_expires_at.is_(None), m.PipelineRun.lease_expires_at < now),
            ),
            and_(m.PipelineRun.status == "waiting", m.PipelineRun.wake_at <= now),
        )

    def _lease_values(self, owner: str) -> dict[str, Any]:
        return {
            "status": "running",
            "lease_owner": owner,
            "lease_expires_at": func.now() + timedelta(seconds=self.lease_s),
            "heartbeat_at": func.now(),
            "started_at": func.coalesce(m.PipelineRun.started_at, func.now()),
            "claims": m.PipelineRun.claims + 1,
            "wake_at": None,
        }

    def _runnable_here(self) -> Any:
        """Runs whose transform steps are all registered in this process; others are left to workers that have them."""
        needs_missing = (
            select(m.PipelineStep.key)
            .where(
                m.PipelineStep.pipeline_version_id == m.PipelineRun.pipeline_version_id,
                m.PipelineStep.type == "transform",
                m.PipelineStep.config["fn"].astext.not_in(self._transforms.keys()),
            )
            .exists()
        )
        return ~needs_missing

    async def claim_next(self, owner: str) -> uuid.UUID | None:
        """Take the oldest claimable run of this application (``FOR UPDATE SKIP LOCKED``).

        Runs that need a transform this process has not registered are skipped, not claimed.
        """
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            pick = (
                select(m.PipelineRun.id)
                .where(m.PipelineRun.application_id == app_id, self._claimable(), self._runnable_here())
                .order_by(m.PipelineRun.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
                .scalar_subquery()
            )
            return await s.scalar(
                update(m.PipelineRun)
                .where(m.PipelineRun.id == pick)
                .values(**self._lease_values(owner))
                .returning(m.PipelineRun.id)
            )

    async def _claim(self, run_id: uuid.UUID, owner: str) -> bool:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            got = await s.scalar(
                update(m.PipelineRun)
                .where(m.PipelineRun.id == run_id, m.PipelineRun.application_id == app_id, self._claimable())
                .values(**self._lease_values(owner))
                .returning(m.PipelineRun.id)
            )
            return got is not None

    async def _release(self, run_id: uuid.UUID, owner: str) -> None:
        async with self._db.transaction() as s:
            await s.execute(
                update(m.PipelineRun)
                .where(m.PipelineRun.id == run_id, m.PipelineRun.lease_owner == owner)
                .values(lease_owner=None, lease_expires_at=None)
            )

    # -- executing -------------------------------------------------------------------
    async def execute(
        self, run_id: uuid.UUID, *, owner: str | None = None, claimed: bool = False, actor: str | None = None
    ) -> PipelineResult:
        """Execute ``run_id`` until it finishes, waits for an approval, or is cancelled.

        Claims the run first unless ``claimed`` (a worker that took it with ``claim_next``).
        A run that already finished returns its result; one held by a live executor, or still
        waiting for a decision, raises :class:`RunBusyError`.
        """
        owner = owner or default_owner()
        if not claimed:
            missing = await self._missing_transforms(run_id)
            if missing:
                raise TransformsMissingError(
                    f"pipeline run {run_id} needs transforms {missing} that are not registered in this process; "
                    "import the module that registers them (cam worker --import MODULE)"
                )
        if not claimed and not await self._claim(run_id, owner):
            result = await self.result(run_id)
            if result.status in FINISHED:
                return result
            raise RunBusyError(
                f"pipeline run {run_id} is {result.status}"
                + (f" (waiting for {', '.join(result.waiting_for)})" if result.waiting_for else "")
                + (" and held by another executor" if result.status == "running" else "")
            )

        try:
            async with self._db.transaction() as s:
                row = await s.get_one(m.PipelineRun, run_id)
                pv = await s.get_one(m.PipelineVersion, row.pipeline_version_id)
                steps = [_step(st) for st in pv.steps]
                max_conc, output_expr = pv.max_concurrency, pv.output_expr
                run = _Run(run_id, row.input, row.tenant_id, owner)
                run.pipeline = (await s.get_one(m.Pipeline, pv.pipeline_id)).name
                run.version = pv.version
                actor = actor or row.requested_by
                if row.claims > self.max_claims:
                    await self._close(
                        s, row, "failed", None, f"gave up after {row.claims - 1} interrupted executions"
                    )
                    stop_now = True
                elif row.cancel_requested_at is not None:
                    await self._close(s, row, "cancelled", None, f"cancelled by {row.cancel_requested_by}")
                    stop_now = True
                else:
                    self._check_transforms(steps)
                    await self._restore(s, run, steps)
                    stop_now = False
        except BaseException:
            await asyncio.shield(self._release(run_id, owner))
            raise
        if stop_now:
            return await self.result(run_id)

        attrs = {"cam.application": self._app, "cam.pipeline": run.pipeline, "cam.pipeline.version": run.version,
                 "cam.pipeline_run_id": str(run_id), "cam.tenant": run.tenant_id, "cam.executor": owner}  # fmt: skip
        with obs.span("cam.pipeline_run", **attrs) as sp:
            keeper = asyncio.create_task(self._keep_lease(run), name=f"cam-lease-{run_id}")
            try:
                outcome, failed = await self._schedule(run, steps, max_conc, actor)
            except asyncio.CancelledError:
                run.stop("shutdown")
                obs.finish(sp, ok=False, error="interrupted", **{"cam.status": "interrupted"})
                await asyncio.shield(self._release(run_id, owner))
                raise
            except (
                Exception
            ) as exc:  # a bug in cam itself: fail the run instead of leaving it to be reclaimed
                log.exception("pipeline run %s crashed", run_id)
                outcome, failed = "crashed", f"{type(exc).__name__}: {exc}"
            finally:
                keeper.cancel()
                await asyncio.gather(keeper, return_exceptions=True)

            if run.stop_reason == "lease_lost":
                obs.finish(sp, ok=False, error="lease lost", **{"cam.status": "lease_lost"})
                raise LeaseLostError(f"pipeline run {run_id}: another executor took over")
            if outcome != "waiting":
                await asyncio.shield(self._end(run, steps, outcome, failed, output_expr))
            result = await self.result(run_id)
            obs.finish(sp, ok=result.status in ("succeeded", "waiting"), error=result.error,
                       **{"cam.status": result.status})  # fmt: skip
            obs.METRICS.add("cam_pipeline_runs_total", pipeline=run.pipeline, status=result.status)
            return result

    async def _end(
        self, run: _Run, steps: list[_Step], outcome: str, failed: str | None, output_expr: str | None
    ) -> None:
        status, output, error = "succeeded", None, None
        if outcome == "stopped" and run.stop_reason == "cancel":
            status = "cancelled"
        elif outcome == "failed" and failed is not None:
            status, error = "failed", f"step {failed!r} failed: {run.errors.get(failed, 'unknown error')}"
        elif outcome == "crashed":
            status, error = "failed", failed
        else:
            try:
                output = self._output(run, steps, output_expr)
            except Exception as exc:
                status, error = "failed", f"output: {type(exc).__name__}: {exc}"
        async with self._db.transaction() as s:
            row = await s.get_one(m.PipelineRun, run.id, with_for_update=True)
            if row.lease_owner != run.owner:
                raise LeaseLostError(f"pipeline run {run.id}: another executor took over")
            if status == "cancelled":
                error = f"cancelled by {row.cancel_requested_by or 'unknown'}"
            await self._close(s, row, status, output, error)
        log.info("pipeline run %s %s", run.id, status)

    async def _close(
        self, s: AsyncSession, row: m.PipelineRun, status: str, output: Any, error: str | None
    ) -> None:
        row.status, row.output, row.finished_at = status, output, datetime.now(UTC)
        row.error = {"error": error} if error else None
        row.lease_owner, row.lease_expires_at, row.wake_at = None, None, None
        if status != "succeeded":
            await s.execute(
                update(m.StepRun)
                .where(m.StepRun.pipeline_run_id == row.id, m.StepRun.status.in_(("running", "waiting")))
                .values(status="cancelled", finished_at=func.now(), error={"error": error or status})
            )

    async def _keep_lease(self, run: _Run) -> None:
        """Renew the lease every third of its length; notice cancel requests and lost leases."""
        interval = max(self.lease_s / 3, 0.05)
        while True:
            await asyncio.sleep(interval)
            try:
                async with self._db.transaction() as s:
                    res = (
                        await s.execute(
                            update(m.PipelineRun)
                            .where(m.PipelineRun.id == run.id, m.PipelineRun.lease_owner == run.owner)
                            .values(
                                lease_expires_at=func.now() + timedelta(seconds=self.lease_s),
                                heartbeat_at=func.now(),
                            )
                            .returning(m.PipelineRun.cancel_requested_at)
                        )
                    ).first()
            except Exception:  # the database blipped: try again next tick; the lease has slack
                log.warning("could not renew the lease of pipeline run %s", run.id, exc_info=True)
                continue
            if res is None:
                run.stop("lease_lost")
                return
            if res[0] is not None:
                run.stop("cancel")
                return

    # -- restoring --------------------------------------------------------------------
    async def _restore(self, s: AsyncSession, run: _Run, steps: list[_Step]) -> None:
        """Rebuild the run's state from the rows that earlier executions wrote."""
        rows = (
            await s.scalars(
                select(m.StepRun).where(m.StepRun.pipeline_run_id == run.id).order_by(m.StepRun.attempt)
            )
        ).all()
        latest: dict[str, m.StepRun] = {}
        for r in rows:
            latest[r.step_key] = r
        open_ids = [r.id for r in latest.values() if r.status == "running"]
        priors: dict[tuple[uuid.UUID, int | None], _Prior] = {}
        if open_ids:
            for ar in await s.scalars(
                select(m.AgentRun).where(m.AgentRun.step_run_id.in_(open_ids)).order_by(m.AgentRun.started_at)
            ):
                assert ar.step_run_id is not None
                out = ar.output_json if ar.output_json is not None else ar.output_text
                priors[(ar.step_run_id, ar.step_item)] = _Prior(ar.id, ar.status, out)

        by_key = {st.key: st for st in steps}
        for st in steps:
            found = latest.get(st.key)
            if found is None:
                run.status[st.key] = "pending"
                continue
            r = found
            run.next_attempt[st.key] = r.attempt + 1
            if r.status in ("succeeded", "skipped"):
                run.status[st.key] = r.status
                run.outputs[st.key] = r.output if r.status == "succeeded" else None
            elif r.status == "waiting":
                run.status[st.key] = "waiting"
                await self._maybe_time_out(r, by_key[st.key], run)
            elif r.status == "running":
                run.status[st.key] = "pending"
                res = _Resume(step_run_id=r.id, attempt=r.attempt)
                if st.type == "agent":
                    res.agent = priors.get((r.id, None))
                elif st.type == "parallel":
                    res.items = {i: p for (sid, i), p in priors.items() if sid == r.id and i is not None}
                run.resume[st.key] = res
                log.info("pipeline run %s: step %s attempt %d was interrupted; continuing it", run.id, st.key,
                         r.attempt)  # fmt: skip
            else:  # failed or cancelled: retry if attempts are left
                kind = (r.error or {}).get("kind", "error")
                if r.status == "failed" and (r.attempt >= st.max_attempts or kind not in st.retry_on):
                    run.status[st.key] = "failed"
                    run.errors[st.key] = (r.error or {}).get("error", "failed")
                else:
                    run.status[st.key] = "pending"

    # -- scheduling -----------------------------------------------------------------
    async def _schedule(
        self, run: _Run, steps: list[_Step], max_conc: int, actor: str | None
    ) -> tuple[str, str | None]:
        """Run steps as their dependencies finish.

        Returns ``(outcome, failed_step)`` with outcome ``succeeded``, ``failed``, ``waiting`` or ``stopped``.
        """
        sem = asyncio.Semaphore(max_conc)
        by_key = {st.key: st for st in steps}
        order = [st.key for st in steps]
        running: dict[asyncio.Task[None], str] = {}
        stop_wait = asyncio.create_task(run.stopped.wait())

        async def guarded(st: _Step) -> None:
            async with sem:
                with obs.span("cam.step_run", **{"cam.pipeline": run.pipeline, "cam.step": st.key,
                                                 "cam.step.type": st.type, "cam.agent": st.agent}) as sp:  # fmt: skip
                    try:
                        await self._step(run, st, actor)
                    except asyncio.CancelledError:
                        obs.finish(sp, ok=False, error="cancelled", **{"cam.status": "cancelled"})
                        raise
                    except Exception as exc:  # a bug in cam itself; fail the step rather than the scheduler
                        log.exception("step %s crashed", st.key)
                        run.status[st.key], run.errors[st.key] = "failed", f"{type(exc).__name__}: {exc}"
                    status = run.status[st.key]
                    obs.finish(
                        sp, ok=status != "failed", error=run.errors.get(st.key), **{"cam.status": status}
                    )
                    obs.METRICS.add(
                        "cam_pipeline_steps_total", pipeline=run.pipeline, step=st.key, status=status
                    )

        try:
            while True:
                if run.stop_reason:
                    return "stopped", None
                failed = next((k for k in order if run.status[k] == "failed"), None)
                if failed is not None:
                    return "failed", failed
                for key in order:
                    st = by_key[key]
                    if run.status[key] == "pending" and all(
                        run.status[d] in ("succeeded", "skipped") for d in st.depends_on
                    ):
                        run.status[key] = "running"
                        running[asyncio.create_task(guarded(st), name=f"cam-step-{key}")] = key
                waiting = [k for k in order if run.status[k] == "waiting"]
                if not running:
                    if not waiting:
                        return "succeeded", None
                    if await self._poll_approvals(run, by_key, waiting, park=True):
                        continue
                    return "waiting", None
                tick = asyncio.create_task(asyncio.sleep(self.approval_poll_s)) if waiting else None
                waits: set[asyncio.Future[Any]] = {*running, stop_wait}
                if tick is not None:
                    waits.add(tick)
                done, _ = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                if tick is not None and not tick.done():
                    tick.cancel()
                for task in [t for t in running if t in done]:
                    running.pop(task)
                if tick is not None and tick in done:
                    await self._poll_approvals(run, by_key, waiting, park=False)
        finally:
            stop_wait.cancel()
            if running:
                if run.stop_reason is None:
                    run.stop_reason = "failure"
                for task in running:
                    task.cancel()
                await asyncio.gather(*running, return_exceptions=True)

    async def _step(self, run: _Run, st: _Step, actor: str | None) -> None:
        resume = run.resume.pop(st.key, None)
        if st.when and resume is None:
            try:
                go = bool(_ENV.compile_expression(st.when)(**run.context()))
            except Exception as exc:
                await self._record(
                    run, st.key, "failed", None, error={"kind": "error", "error": f"when: {exc}"}
                )
                run.status[st.key], run.errors[st.key] = "failed", f"when: {exc}"
                return
            if not go:
                await self._record(run, st.key, "skipped", None)
                run.status[st.key] = "skipped"
                return
        if st.type == "approval":
            await self._open_approval(run, st)
            return
        if st.type == "parallel":
            await self._parallel(run, st, actor, resume)
            return

        while True:
            prior: _Prior | None = None
            if resume is not None:
                step_run_id, prior, attempt = resume.step_run_id, resume.agent, resume.attempt
                resume = None
            else:
                attempt = run.next_attempt.get(st.key, 1)
                step_run_id = await self._record(run, st.key, "running", None)
            try:
                if st.type == "transform":
                    out = await self._transform(run, st, step_run_id, actor)
                else:
                    prompt, vars_ = self._render(run, st)
                    if prior is None:
                        await self._update(step_run_id, input={"prompt": prompt, "vars": vars_})
                    out = await self._agent(run, st, prompt, vars_, step_run_id, None, actor, prior)
            except asyncio.CancelledError:
                if run.stop_reason in ("cancel", "failure"):
                    await asyncio.shield(
                        self._update(step_run_id, status="cancelled", error={"error": "cancelled"})
                    )
                raise
            except _StepFailed as exc:
                await self._update(step_run_id, status="failed", error={"kind": exc.kind, "error": str(exc)})
                if attempt < st.max_attempts and exc.kind in st.retry_on:
                    await asyncio.sleep(st.backoff_s * 2 ** (attempt - 1))
                    continue
                run.status[st.key], run.errors[st.key] = "failed", str(exc)
                return
            except Exception as exc:  # a template or transform bug
                msg = f"{type(exc).__name__}: {exc}"
                await self._update(step_run_id, status="failed", error={"kind": "error", "error": msg})
                if attempt < st.max_attempts and "error" in st.retry_on and st.type == "transform":
                    await asyncio.sleep(st.backoff_s * 2 ** (attempt - 1))
                    continue
                run.status[st.key], run.errors[st.key] = "failed", msg
                return
            await self._update(step_run_id, status="succeeded", output=out)
            run.status[st.key], run.outputs[st.key] = "succeeded", out
            return

    async def _parallel(self, run: _Run, st: _Step, actor: str | None, resume: _Resume | None) -> None:
        alias = st.config.get("as", "item")

        async def fail(step_run_id: uuid.UUID, msg: str) -> None:
            await self._update(step_run_id, status="failed", error={"kind": "error", "error": msg})
            run.status[st.key], run.errors[st.key] = "failed", msg

        step_run_id = resume.step_run_id if resume else await self._record(run, st.key, "running", None)
        priors = resume.items if resume else {}
        try:
            items = _ENV.compile_expression(st.config["over"])(**run.context())
        except Exception as exc:
            await fail(step_run_id, f"over: {exc}")
            return
        if not isinstance(items, list | tuple):
            await fail(step_run_id, f"over: expected a list, got {type(items).__name__}")
            return
        items = list(items)
        if resume is None:
            await self._update(step_run_id, input={"items": len(items)})
        sem = asyncio.Semaphore(int(st.config.get("max_concurrency", 4)))
        fail_fast = bool(st.config.get("fail_fast", True))
        errors: dict[int, str] = {}

        async def one(i: int, item: Any) -> Any:
            prior = priors.get(i)
            if prior is not None and prior.status == "succeeded":
                return prior.output  # finished before the interruption: not run again
            async with sem:
                try:
                    prompt, vars_ = self._render(run, st, **{alias: item, "index": i})
                except Exception as exc:
                    errors[i] = f"{type(exc).__name__}: {exc}"
                    raise _StepFailed("error", errors[i]) from exc
                for attempt in range(1, st.max_attempts + 1):
                    try:
                        return await self._agent(run, st, prompt, vars_, step_run_id, i, actor,
                                                 prior if attempt == 1 else None)  # fmt: skip
                    except _StepFailed as exc:
                        if attempt < st.max_attempts and exc.kind in st.retry_on:
                            await asyncio.sleep(st.backoff_s * 2 ** (attempt - 1))
                            continue
                        errors[i] = str(exc)
                        raise
                    except Exception as exc:  # the agent could not start (missing label, revoked tool, ...)
                        errors[i] = f"{type(exc).__name__}: {exc}"
                        raise _StepFailed("error", errors[i]) from exc
                raise AssertionError("unreachable")

        tasks = [
            asyncio.create_task(one(i, item), name=f"cam-step-{st.key}-{i}") for i, item in enumerate(items)
        ]
        outputs: list[Any] | None
        try:
            if fail_fast:
                outputs = list(await asyncio.gather(*tasks))
            else:
                gathered = await asyncio.gather(*tasks, return_exceptions=True)
                outputs = [None if isinstance(g, BaseException) else g for g in gathered]
        except _StepFailed:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            outputs = None
        except asyncio.CancelledError:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if run.stop_reason in ("cancel", "failure"):
                await asyncio.shield(
                    self._update(step_run_id, status="cancelled", error={"error": "cancelled"})
                )
            raise
        if errors:
            msg = "; ".join(f"item {i}: {e}" for i, e in sorted(errors.items()))
            await self._update(step_run_id, status="failed", output=outputs,
                               error={"kind": "items", "items": errors, "error": msg})  # fmt: skip
            run.status[st.key], run.errors[st.key] = "failed", msg
            return
        await self._update(step_run_id, status="succeeded", output=outputs)
        run.status[st.key], run.outputs[st.key] = "succeeded", outputs

    # -- approvals ---------------------------------------------------------------------
    async def _open_approval(self, run: _Run, st: _Step) -> None:
        message = st.config.get("message") or f"Approve step {st.key!r}?"
        try:
            message = _ENV.from_string(message).render(**run.context())
        except Exception as exc:
            message = f"{message} (could not render: {exc})"
        timeout = st.config.get("timeout_s")
        deadline = datetime.now(UTC) + timedelta(seconds=timeout) if timeout else None
        info = {
            "message": message, "approvers": st.config.get("approvers", []),
            "deadline": deadline.isoformat() if deadline else None,
            "on_timeout": st.config.get("on_timeout", "reject"), "on_reject": st.config.get("on_reject", "fail"),
        }  # fmt: skip
        await self._record(run, st.key, "waiting", info)
        run.status[st.key] = "waiting"
        log.info("pipeline run %s waits for approval of %s", run.id, st.key)

    async def _maybe_time_out(self, row: m.StepRun, st: _Step, run: _Run) -> bool:
        deadline = (row.input or {}).get("deadline")
        if not deadline or datetime.fromisoformat(deadline) > datetime.now(UTC):
            return False
        approved = st.config.get("on_timeout", "reject") == "approve"
        _decide(row, approved=approved, by="timeout", note="no decision before the deadline",
                on_reject=st.config.get("on_reject", "fail"))  # fmt: skip
        self._apply_decision(run, row)
        return True

    def _apply_decision(self, run: _Run, row: m.StepRun) -> None:
        run.status[row.step_key] = row.status
        run.outputs[row.step_key] = row.output if row.status == "succeeded" else None
        if row.status == "failed":
            run.errors[row.step_key] = (row.error or {}).get("error", "rejected")

    async def _poll_approvals(
        self, run: _Run, by_key: dict[str, _Step], keys: list[str], *, park: bool
    ) -> bool:
        """Pick up decisions and timeouts. With ``park``, set the run to waiting if nothing changed.

        Parking and ``approve`` both lock the run row first, so a decision is never lost between them.
        """
        async with self._db.transaction() as s:
            row = await s.get_one(m.PipelineRun, run.id, with_for_update=True)
            changed = False
            deadlines: list[datetime] = []
            for key in keys:
                sr = await s.scalar(
                    select(m.StepRun)
                    .where(m.StepRun.pipeline_run_id == run.id, m.StepRun.step_key == key)
                    .order_by(m.StepRun.attempt.desc())
                    .limit(1)
                )
                if sr is None:
                    continue
                if sr.status != "waiting":
                    self._apply_decision(run, sr)
                    changed = True
                elif await self._maybe_time_out(sr, by_key[key], run):
                    changed = True
                elif deadline := (sr.input or {}).get("deadline"):
                    deadlines.append(datetime.fromisoformat(deadline))
            if park and not changed and row.lease_owner == run.owner:
                row.status, row.lease_owner, row.lease_expires_at = "waiting", None, None
                row.wake_at = min(deadlines) if deadlines else None
            return changed

    async def approve(
        self, run_id: uuid.UUID, step_key: str, *, by: str, approved: bool = True, note: str | None = None
    ) -> str:
        """Record a decision on a waiting approval step and queue the run again. Returns the step's new status."""
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            row = await s.get(m.PipelineRun, run_id, with_for_update=True)
            if row is None or row.application_id != app_id:
                raise NotFoundError("pipeline run", str(run_id))
            if row.status in FINISHED:
                raise CamError(f"pipeline run {run_id} is already {row.status}")
            sr = await s.scalar(
                select(m.StepRun)
                .where(m.StepRun.pipeline_run_id == run_id, m.StepRun.step_key == step_key)
                .order_by(m.StepRun.attempt.desc())
                .limit(1)
            )
            if sr is None or sr.status != "waiting":
                raise CamError(f"step {step_key!r} of run {run_id} is not waiting for a decision")
            approvers = (sr.input or {}).get("approvers") or []
            if approvers and by not in approvers:
                raise NotAuthorizedError(
                    f"{by!r} may not decide {step_key!r}; approvers: {', '.join(approvers)}"
                )
            _decide(
                sr, approved=approved, by=by, note=note, on_reject=(sr.input or {}).get("on_reject", "fail")
            )
            if row.status == "waiting":
                row.status, row.wake_at = "pending", None
            return sr.status

    async def cancel(self, run_id: uuid.UUID, *, by: str) -> str:
        """Ask for the run to stop. A run nobody executes stops at once; a running one within a third
        of its lease. Returns the run's status after the call."""
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            row = await s.get(m.PipelineRun, run_id, with_for_update=True)
            if row is None or row.application_id != app_id:
                raise NotFoundError("pipeline run", str(run_id))
            if row.status in FINISHED:
                return row.status
            row.cancel_requested_at, row.cancel_requested_by = datetime.now(UTC), by
            idle = row.status in ("pending", "waiting") or (
                row.status == "running"
                and (row.lease_expires_at is None or row.lease_expires_at < datetime.now(UTC))
            )
            if idle:
                await self._close(s, row, "cancelled", None, f"cancelled by {by}")
            return row.status

    # -- step bodies --------------------------------------------------------------------
    def _render(self, run: _Run, st: _Step, **extra: Any) -> tuple[str, dict[str, Any]]:
        ctx = run.context(**extra)
        if st.input_template:
            prompt = _ENV.from_string(st.input_template).render(**ctx)
        elif st.depends_on:
            prompt = _tojson({d: run.outputs.get(d) for d in st.depends_on}, indent=2)
        else:
            prompt = _tojson(run.input, indent=2)
        # A variable whose expression gives nothing (a missing input field) is left out,
        # so the prompt's own default applies.
        vars_ = {
            k: v for k, expr in st.vars.items() if (v := _ENV.compile_expression(expr)(**ctx)) is not None
        }
        return prompt, vars_

    async def _agent(
        self,
        run: _Run,
        st: _Step,
        prompt: str,
        vars_: dict[str, Any],
        step_run_id: uuid.UUID,
        item: int | None,
        actor: str | None,
        prior: _Prior | None = None,
    ) -> Any:
        assert st.agent is not None
        res: AgentResult | None = None
        if prior is not None:
            if prior.status == "succeeded":
                return prior.output  # the session finished just before the interruption
            if prior.status == "running":
                res = await self._runner.resume(
                    prior.id, output_schema=st.output_schema, timeout_s=st.timeout_s
                )
                if not res.ok and (res.error or "").startswith("interrupted:"):
                    log.info("step %s: %s; starting a new session", st.key, res.error)
                    res = None
        if res is None:
            res = await self._runner.run(
                st.agent, prompt, vars=vars_, tenant_id=run.tenant_id, actor=actor, entry_agent=st.entry_agent,
                timeout_s=st.timeout_s, step_run_id=step_run_id, step_item=item, output_schema=st.output_schema,
            )  # fmt: skip
        if not res.ok:
            raise _StepFailed(_classify(res), f"agent run {res.run_id}: {res.error}")
        data = res.data
        dump = getattr(data, "model_dump", None)
        if callable(dump):
            data = dump(mode="json")
        return data if data is not None else res.text

    async def _transform(self, run: _Run, st: _Step, step_run_id: uuid.UUID, actor: str | None) -> Any:
        ctx = TransformContext(
            pipeline_run_id=run.id, step_run_id=step_run_id, step_key=st.key, application=self._app,
            input=run.input, steps=dict(run.outputs), config={k: v for k, v in st.config.items() if k != "fn"},
            tenant_id=run.tenant_id, actor=actor,
        )  # fmt: skip
        out = await self._transforms.call(st.config["fn"], ctx)
        json.dumps(out)  # must be storable; raises TypeError otherwise
        if st.output_schema is not None:
            errors = list(Draft202012Validator(st.output_schema).iter_errors(out))
            if errors:
                raise _StepFailed(
                    "validation", "transform output did not match the schema: " + errors[0].message
                )
        return out

    def _output(self, run: _Run, steps: list[_Step], expr: str | None) -> Any:
        if expr:
            return _ENV.compile_expression(expr)(**run.context())
        needed = {d for st in steps for d in st.depends_on}
        return {st.key: run.outputs.get(st.key) for st in steps if st.key not in needed}

    async def _missing_transforms(self, run_id: uuid.UUID) -> list[str]:
        async with self._db.transaction() as s:
            row = await s.get(m.PipelineRun, run_id)
            if row is None:
                raise NotFoundError("pipeline run", str(run_id))
            pv = await s.get_one(m.PipelineVersion, row.pipeline_version_id)
            fns = {st.config.get("fn") for st in pv.steps if st.type == "transform"}
        return sorted(str(f) for f in fns - set(self._transforms.keys()))

    def _check_transforms(self, steps: list[_Step]) -> None:
        missing = sorted(
            {st.config["fn"] for st in steps if st.type == "transform"} - set(self._transforms.keys())
        )
        if missing:
            raise TransformsMissingError(f"transforms not registered in this process: {missing}")

    async def _steps_of(self, ref: str) -> list[_Step]:
        async with self._db.transaction() as s:
            _, pv = await self._pipelines.resolve(s, ref)
            return [_step(st) for st in pv.steps]

    # -- persistence -----------------------------------------------------------------------
    async def _record(
        self, run: _Run, key: str, status: str, input: Any, *, error: dict[str, Any] | None = None
    ) -> uuid.UUID:
        attempt = run.next_attempt.get(key, 1)
        run.next_attempt[key] = attempt + 1
        async with self._db.transaction() as s:
            row = m.StepRun(
                pipeline_run_id=run.id, step_key=key, attempt=attempt, status=status, input=input, error=error,
                finished_at=datetime.now(UTC) if status not in ("running", "waiting") else None,
            )  # fmt: skip
            s.add(row)
            await s.flush()
            return row.id

    async def _update(self, step_run_id: uuid.UUID, **changes: Any) -> None:
        async with self._db.transaction() as s:
            row = await s.get_one(m.StepRun, step_run_id)
            for k, v in changes.items():
                setattr(row, k, v)
            if changes.get("status") not in (None, "running", "waiting"):
                row.finished_at = datetime.now(UTC)

    async def result(self, run_id: uuid.UUID) -> PipelineResult:
        """The run as stored: status, output, and the latest attempt of every step."""
        async with self._db.transaction() as s:
            row = await s.get(m.PipelineRun, run_id)
            if row is None:
                raise NotFoundError("pipeline run", str(run_id))
            pv = await s.get_one(m.PipelineVersion, row.pipeline_version_id)
            pipe = await s.get_one(m.Pipeline, pv.pipeline_id)
            types = {st.key: st.type for st in pv.steps}
            srs = (
                await s.scalars(
                    select(m.StepRun).where(m.StepRun.pipeline_run_id == run_id).order_by(m.StepRun.attempt)
                )
            ).all()
            ars = (
                await s.execute(
                    select(
                        m.AgentRun.id,
                        m.AgentRun.step_run_id,
                        m.AgentRun.input_tokens,
                        m.AgentRun.output_tokens,
                    )
                    .where(m.AgentRun.step_run_id.in_([r.id for r in srs]))
                    .order_by(m.AgentRun.started_at)
                )
            ).all()
        by_step: dict[uuid.UUID, list[uuid.UUID]] = {}
        for aid, sid, _, _ in ars:
            if sid is not None:
                by_step.setdefault(sid, []).append(aid)
        steps: dict[str, StepResult] = {}
        for r in srs:
            prev = steps.get(r.step_key)
            ended = r.finished_at or datetime.now(UTC)
            steps[r.step_key] = StepResult(
                key=r.step_key, type=types.get(r.step_key, "?"), status=r.status,
                output=r.output if r.status == "succeeded" or types.get(r.step_key) == "approval" else None,
                error=(r.error or {}).get("error"), attempts=r.attempt,
                duration_ms=(prev.duration_ms if prev else 0) + int((ended - r.started_at).total_seconds() * 1000),
                agent_run_ids=(prev.agent_run_ids if prev else ()) + tuple(by_step.get(r.id, ())),
            )  # fmt: skip
        started = row.started_at or row.created_at
        ended = row.finished_at or datetime.now(UTC)
        return PipelineResult(
            run_id=row.id, pipeline=pipe.name, version=pv.version, status=row.status, output=row.output,
            error=(row.error or {}).get("error"), steps=steps,
            duration_ms=int((ended - started).total_seconds() * 1000),
            input_tokens=sum(int(t or 0) for _, _, t, _ in ars), output_tokens=sum(int(t or 0) for _, _, _, t in ars),
            waiting_for=tuple(k for k, st in steps.items() if st.status == "waiting"),
        )  # fmt: skip


def _decide(row: m.StepRun, *, approved: bool, by: str, note: str | None, on_reject: str) -> None:
    now = datetime.now(UTC)
    row.output = {"approved": approved, "by": by, "note": note, "at": now.isoformat()}
    row.decided_by, row.decided_at, row.finished_at = by, now, now
    if approved or on_reject == "continue":
        row.status, row.error = "succeeded", None
    else:
        row.status = "failed"
        row.error = {"kind": "rejected", "error": f"rejected by {by}" + (f": {note}" if note else "")}


def _step(st: m.PipelineStep) -> _Step:
    retry = st.retry or {}
    return _Step(
        key=st.key, type=st.type, agent=st.agent_ref, entry_agent=st.entry_agent, input_template=st.input_template,
        vars=dict(st.vars), output_schema=st.output_schema, depends_on=tuple(st.depends_on), when=st.when_expr,
        config=dict(st.config), max_attempts=int(retry.get("max_attempts", 1)),
        backoff_s=float(retry.get("backoff_s", 0.0)),
        retry_on=frozenset(retry.get("retry_on", ("error", "timeout", "validation"))), timeout_s=st.timeout_s,
    )  # fmt: skip
