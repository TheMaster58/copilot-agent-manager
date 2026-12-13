"""PipelineEngine: runs a published pipeline version as a DAG of steps, inline in the caller's loop.

Inside a step the model chooses (SDK sub-agents); across steps the code chooses (this engine).
Every attempt of every step is a ``step_runs`` row; every agent session is an ``agent_runs``
row linked to its step run. Phase 5 adds workers, leases, resume and approvals on top of the
same tables.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment
from jsonschema import Draft202012Validator
from sqlalchemy import func, select

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import CamError, ValidationFailedError
from cam.registry.transforms import TransformContext, TransformRegistry
from cam.runtime.runner import AgentResult, AgentRunner
from cam.services.pipelines import PipelineService

log = logging.getLogger("cam.pipeline")


def _tojson(value: Any, indent: int | None = None) -> str:
    return json.dumps(value, indent=indent, ensure_ascii=False, default=str)


_ENV = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False, keep_trailing_newline=True)
_ENV.filters["tojson"] = _tojson  # plain JSON: Jinja's default escapes <, > and & for HTML


class PipelineRunError(CamError):
    def __init__(self, message: str, result: PipelineResult) -> None:
        super().__init__(message)
        self.result = result


class _StepFailed(Exception):
    def __init__(self, kind: str, message: str, output: Any = None) -> None:
        super().__init__(message)
        self.kind = kind  # error | timeout | validation
        self.output = output


@dataclass(frozen=True)
class StepResult:
    key: str
    type: str
    status: str  # succeeded | failed | skipped | cancelled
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
    status: str  # succeeded | failed | cancelled
    output: Any = None
    error: str | None = None
    steps: dict[str, StepResult] = field(default_factory=dict)
    duration_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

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


def _classify(result: AgentResult) -> str:
    err = result.error or ""
    if err.startswith("output did not match the schema") or "not valid JSON" in err:
        return "validation"
    if "TimeoutError" in err or "timed out" in err.lower():
        return "timeout"
    return "error"


class _Run:
    """State of one pipeline run while it executes."""

    def __init__(self, run_id: uuid.UUID, input: Any, tenant_id: str | None) -> None:
        self.id = run_id
        self.input = input
        self.tenant_id = tenant_id
        self.outputs: dict[str, Any] = {}
        self.status: dict[str, str] = {}
        self.results: dict[str, StepResult] = {}

    def context(self, **extra: Any) -> dict[str, Any]:
        steps = {k: {"output": self.outputs.get(k), "status": st} for k, st in self.status.items()}
        return {
            "input": self.input,
            "steps": steps,
            "run": {"id": str(self.id), "tenant": self.tenant_id},
            **extra,
        }


class PipelineEngine:
    def __init__(
        self,
        db: Database,
        application: str,
        *,
        pipelines: PipelineService,
        runner: AgentRunner,
        transforms: TransformRegistry,
    ) -> None:
        self._db = db
        self._app = application
        self._pipelines = pipelines
        self._runner = runner
        self._transforms = transforms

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
        """Start a run of ``ref`` and execute it to the end in this event loop."""
        async with self._db.transaction() as s:
            pipe, pv = await self._pipelines.resolve(s, ref)
            if pv.status != "published":
                raise ValidationFailedError(
                    f"run {ref}", [f"version {pv.version} is {pv.status}; publish it first"]
                )
            steps = [_step(st) for st in pv.steps]
            name, version, max_conc, output_expr = pipe.name, pv.version, pv.max_concurrency, pv.output_expr
            problems = [
                f"input: {e.message}" for e in Draft202012Validator(pv.input_schema).iter_errors(input)
            ]
            if problems:
                raise ValidationFailedError(f"pipeline {name} input", problems[:10])
            missing = [
                st.config["fn"]
                for st in steps
                if st.type == "transform" and st.config["fn"] not in self._transforms
            ]
            if missing:
                raise CamError(f"transforms not registered in this process: {sorted(set(missing))}")
            run_id = uuid.uuid4()
            s.add(
                m.PipelineRun(
                    id=run_id, application_id=pipe.application_id, pipeline_version_id=pv.id, status="running",
                    input=input, correlation_id=correlation_id, tenant_id=tenant_id, requested_by=actor,
                    started_at=datetime.now(UTC),
                )
            )  # fmt: skip

        run = _Run(run_id, input, tenant_id)
        started = time.monotonic()
        status, error, output = "succeeded", None, None
        try:
            failed = await self._schedule(run, steps, max_conc, actor)
            if failed:
                status, error = "failed", f"step {failed!r} failed: {run.results[failed].error}"
            else:
                output = self._output(run, steps, output_expr)
        except asyncio.CancelledError:
            status, error = "cancelled", "cancelled"
            raise
        except Exception as exc:
            status, error = "failed", f"{type(exc).__name__}: {exc}"
        finally:
            duration = int((time.monotonic() - started) * 1000)
            result = await asyncio.shield(self._finish(run, name, version, status, output, error, duration))
        if raise_on_failure and not result.ok:
            raise PipelineRunError(f"pipeline run {run_id} {result.status}: {result.error}", result)
        return result

    # -- scheduling -----------------------------------------------------------
    async def _schedule(self, run: _Run, steps: list[_Step], max_conc: int, actor: str | None) -> str | None:
        """Run every step once its dependencies finished. Returns the key of the step that failed, if any."""
        sem = asyncio.Semaphore(max_conc)
        by_key = {st.key: st for st in steps}
        pending = [st.key for st in steps]
        running: dict[asyncio.Task[StepResult], str] = {}

        async def guarded(st: _Step) -> StepResult:
            async with sem:
                try:
                    return await self._step(run, st, actor)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # a bug in cam itself; fail the step rather than the scheduler
                    log.exception("step %s crashed", st.key)
                    return StepResult(st.key, st.type, "failed", error=f"{type(exc).__name__}: {exc}")

        while pending or running:
            for key in list(pending):
                if all(run.status.get(d) in ("succeeded", "skipped") for d in by_key[key].depends_on):
                    pending.remove(key)
                    run.status[key] = "running"
                    running[asyncio.create_task(guarded(by_key[key]), name=f"cam-step-{key}")] = key
            if not running:
                break  # nothing can start: only possible with a dependency cycle, refused at save
            done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            failed: str | None = None
            for task in done:
                key = running.pop(task)
                res = task.result()
                run.results[key] = res
                run.status[key] = res.status
                run.outputs[key] = res.output if res.status == "succeeded" else None
                if res.status == "failed" and failed is None:
                    failed = key
            if failed:
                for task in running:
                    task.cancel()
                for task, key in running.items():
                    try:
                        run.results[key] = await task
                    except asyncio.CancelledError:
                        run.results[key] = StepResult(key, by_key[key].type, "cancelled", error="cancelled")
                    run.status[key] = run.results[key].status
                return failed
        return None

    async def _step(self, run: _Run, st: _Step, actor: str | None) -> StepResult:
        started = time.monotonic()

        def done(status: str, **kw: Any) -> StepResult:
            return StepResult(
                st.key, st.type, status, duration_ms=int((time.monotonic() - started) * 1000), **kw
            )

        if st.when:
            try:
                go = bool(_ENV.compile_expression(st.when)(**run.context()))
            except Exception as exc:
                await self._record(run.id, st.key, 1, "failed", None, error=f"when: {exc}")
                return done("failed", error=f"when: {exc}", attempts=1)
            if not go:
                await self._record(run.id, st.key, 1, "skipped", None)
                return done("skipped")

        if st.type == "parallel":
            return await self._parallel(run, st, actor, done)

        last = "unknown error"
        agent_runs: list[uuid.UUID] = []
        for attempt in range(1, st.max_attempts + 1):
            step_run_id = await self._record(run.id, st.key, attempt, "running", None)
            try:
                if st.type == "transform":
                    out = await self._transform(run, st, step_run_id, actor)
                else:
                    prompt, vars_ = self._render(run, st)
                    await self._update(step_run_id, input={"prompt": prompt, "vars": vars_})
                    out, aid = await self._agent(run, st, prompt, vars_, step_run_id, None, actor)
                    agent_runs.append(aid)
            except asyncio.CancelledError:
                await asyncio.shield(
                    self._update(step_run_id, status="cancelled", error={"error": "cancelled"})
                )
                raise
            except _StepFailed as exc:
                last = str(exc)
                await self._update(step_run_id, status="failed", error={"kind": exc.kind, "error": last})
                if attempt < st.max_attempts and exc.kind in st.retry_on:
                    await asyncio.sleep(st.backoff_s * 2 ** (attempt - 1))
                    continue
                return done("failed", error=last, attempts=attempt, agent_run_ids=tuple(agent_runs))
            except Exception as exc:  # a template or transform bug: retrying will not help
                last = f"{type(exc).__name__}: {exc}"
                await self._update(step_run_id, status="failed", error={"kind": "error", "error": last})
                if attempt < st.max_attempts and "error" in st.retry_on and st.type == "transform":
                    await asyncio.sleep(st.backoff_s * 2 ** (attempt - 1))
                    continue
                return done("failed", error=last, attempts=attempt, agent_run_ids=tuple(agent_runs))
            await self._update(step_run_id, status="succeeded", output=out)
            return done("succeeded", output=out, attempts=attempt, agent_run_ids=tuple(agent_runs))
        return done("failed", error=last, attempts=st.max_attempts, agent_run_ids=tuple(agent_runs))

    async def _parallel(
        self, run: _Run, st: _Step, actor: str | None, done: Callable[..., StepResult]
    ) -> StepResult:
        alias = st.config.get("as", "item")
        step_run_id = await self._record(run.id, st.key, 1, "running", None)
        try:
            items = _ENV.compile_expression(st.config["over"])(**run.context())
        except Exception as exc:
            await self._update(step_run_id, status="failed", error={"kind": "error", "error": f"over: {exc}"})
            return done("failed", error=f"over: {exc}", attempts=1)
        if not isinstance(items, list | tuple):
            msg = f"over: expected a list, got {type(items).__name__}"
            await self._update(step_run_id, status="failed", error={"kind": "error", "error": msg})
            return done("failed", error=msg, attempts=1)
        items = list(items)
        await self._update(step_run_id, input={"items": len(items)})
        sem = asyncio.Semaphore(int(st.config.get("max_concurrency", 4)))
        fail_fast = bool(st.config.get("fail_fast", True))
        agent_runs: list[uuid.UUID] = []
        errors: dict[int, str] = {}

        async def one(i: int, item: Any) -> Any:
            async with sem:
                try:
                    prompt, vars_ = self._render(run, st, **{alias: item, "index": i})
                except Exception as exc:
                    errors[i] = f"{type(exc).__name__}: {exc}"
                    raise _StepFailed("error", errors[i]) from exc
                for attempt in range(1, st.max_attempts + 1):
                    try:
                        out, aid = await self._agent(run, st, prompt, vars_, step_run_id, i, actor)
                        agent_runs.append(aid)
                        return out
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
        try:
            if fail_fast:
                outputs = await asyncio.gather(*tasks)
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
            await asyncio.shield(self._update(step_run_id, status="cancelled", error={"error": "cancelled"}))
            raise
        if errors:
            msg = "; ".join(f"item {i}: {e}" for i, e in sorted(errors.items()))
            await self._update(
                step_run_id,
                status="failed",
                output=outputs,
                error={"kind": "items", "items": errors, "error": msg},
            )
            return done("failed", error=msg, attempts=1, agent_run_ids=tuple(agent_runs))
        await self._update(step_run_id, status="succeeded", output=outputs)
        return done("succeeded", output=outputs, attempts=1, agent_run_ids=tuple(agent_runs))

    # -- step bodies ----------------------------------------------------------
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
    ) -> tuple[Any, uuid.UUID]:
        assert st.agent is not None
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
        return (data if data is not None else res.text), res.run_id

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

    # -- persistence ----------------------------------------------------------
    async def _record(
        self, run_id: uuid.UUID, key: str, attempt: int, status: str, input: Any, *, error: str | None = None
    ) -> uuid.UUID:
        async with self._db.transaction() as s:
            row = m.StepRun(
                pipeline_run_id=run_id, step_key=key, attempt=attempt, status=status, input=input,
                error={"error": error} if error else None,
                finished_at=datetime.now(UTC) if status != "running" else None,
            )  # fmt: skip
            s.add(row)
            await s.flush()
            return row.id

    async def _update(self, step_run_id: uuid.UUID, **changes: Any) -> None:
        async with self._db.transaction() as s:
            row = await s.get_one(m.StepRun, step_run_id)
            for k, v in changes.items():
                setattr(row, k, v)
            if changes.get("status") not in (None, "running"):
                row.finished_at = datetime.now(UTC)

    async def _finish(
        self, run: _Run, name: str, version: int, status: str, output: Any, error: str | None, duration: int
    ) -> PipelineResult:
        async with self._db.transaction() as s:
            row = await s.get_one(m.PipelineRun, run.id)
            row.status, row.output, row.finished_at = status, output, datetime.now(UTC)
            row.error = {"error": error} if error else None
            tokens = (
                await s.execute(
                    select(
                        func.coalesce(func.sum(m.AgentRun.input_tokens), 0),
                        func.coalesce(func.sum(m.AgentRun.output_tokens), 0),
                    )
                    .join(m.StepRun, m.StepRun.id == m.AgentRun.step_run_id)
                    .where(m.StepRun.pipeline_run_id == run.id)
                )
            ).one()
        log.info("pipeline run %s (%s v%s) %s in %d ms", run.id, name, version, status, duration)
        return PipelineResult(
            run_id=run.id, pipeline=name, version=version, status=status, output=output, error=error,
            steps=dict(run.results), duration_ms=duration, input_tokens=int(tokens[0]), output_tokens=int(tokens[1]),
        )  # fmt: skip


def _step(st: m.PipelineStep) -> _Step:
    retry = st.retry or {}
    return _Step(
        key=st.key, type=st.type, agent=st.agent_ref, entry_agent=st.entry_agent, input_template=st.input_template,
        vars=dict(st.vars), output_schema=st.output_schema, depends_on=tuple(st.depends_on), when=st.when_expr,
        config=dict(st.config), max_attempts=int(retry.get("max_attempts", 1)),
        backoff_s=float(retry.get("backoff_s", 0.0)),
        retry_on=frozenset(retry.get("retry_on", ("error", "timeout", "validation"))), timeout_s=st.timeout_s,
    )  # fmt: skip
