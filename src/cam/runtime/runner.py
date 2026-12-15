"""AgentRunner: one SDK session = one agent run (root agent plus its sub-agents)."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import CamError
from cam.mcp.auth import Injected, McpAuthService
from cam.registry.tools import ToolRegistry
from cam.runtime.events import EventBus, EventRecorder
from cam.runtime.render import SkillMaterializer, render_all
from cam.runtime.resolved import ResolvedAgent, RunContext
from cam.runtime.resolver import AgentResolver
from cam.runtime.schema import strip_optional_nulls, to_strict_schema
from cam.sdk.builder import SessionConfigBuilder
from cam.sdk.client import ClientManager

_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.S)


class AgentRunError(CamError):
    def __init__(self, message: str, result: AgentResult) -> None:
        super().__init__(message)
        self.result = result


@dataclass(frozen=True)
class AgentResult:
    run_id: uuid.UUID
    agent: str
    version: int
    status: str  # succeeded | failed
    text: str | None
    data: Any = None
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: int = 0
    subagents_used: tuple[str, ...] = ()
    duration_ms: int = 0
    session_id: str = ""
    dropped_tools: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"


def _parse_json(text: str) -> Any:
    raw = text.strip()
    fenced = _FENCE.match(raw)
    if fenced:
        raw = fenced.group(1)
    return json.loads(raw)


def _validate(
    data: Any, output: type[BaseModel] | None, schema: dict[str, Any] | None
) -> tuple[Any, list[str]]:
    if output is not None:
        try:
            return output.model_validate(data), []
        except ValidationError as exc:
            return None, [f"{'/'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
    if schema is not None:
        errors = list(Draft202012Validator(schema).iter_errors(data))
        return (data, []) if not errors else (None, [e.message for e in errors[:10]])
    return data, []


class AgentRunner:
    def __init__(
        self,
        db: Database,
        application: str,
        *,
        registry: ToolRegistry,
        clients: ClientManager,
        auth: McpAuthService,
        skills: SkillMaterializer,
        bus: EventBus,
        default_timeout_s: float = 300.0,
    ) -> None:
        self._db = db
        self._app = application
        self._resolver = AgentResolver(db, application, registry)
        self._clients = clients
        self._auth = auth
        self._skills = skills
        self._bus = bus
        self._timeout = default_timeout_s

    async def run(
        self,
        ref: str,
        input: str,
        *,
        vars: dict[str, Any] | None = None,
        tenant_id: str | None = None,
        actor: str | None = None,
        entry_agent: str | None = None,
        output: type[BaseModel] | None = None,
        timeout_s: float | None = None,
        working_directory: str | None = None,
        step_run_id: uuid.UUID | None = None,
        step_item: int | None = None,
        output_schema: dict[str, Any] | None = None,
        raise_on_failure: bool = False,
    ) -> AgentResult:
        """Run ``ref`` in one SDK session. ``output_schema`` overrides the agent's own schema."""
        root = await self._resolver.resolve(ref)
        run_id = uuid.uuid4()
        ctx = RunContext(
            run_id=run_id, application_id=root.application_id, session_id=f"cam-{run_id}", input=input,
            vars=dict(vars or {}), tenant_id=tenant_id, actor=actor, entry_agent=entry_agent,
            working_directory=working_directory,
        )  # fmt: skip
        schema = output.model_json_schema() if output is not None else output_schema or root.output_schema
        result = await self._drive(
            root, ctx, prompt=input, output=output, schema=schema, timeout_s=timeout_s,
            new_row={"step_run_id": step_run_id, "step_item": step_item},
        )  # fmt: skip
        if raise_on_failure and not result.ok:
            raise AgentRunError(f"agent run {run_id} failed: {result.error}", result)
        return result

    async def resume(
        self,
        agent_run_id: uuid.UUID,
        *,
        output_schema: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> AgentResult:
        """Reopen the SDK session of an interrupted run (status ``running``) and ask it to finish.

        Tools, hooks and the permission handler are rebuilt, since the SDK does not persist handlers,
        and MCP credentials are decrypted again, so a rotated secret is picked up. If the session
        cannot be reopened (for example, its state lived on another machine), the run is marked
        failed with an error starting with ``interrupted:`` and the caller should start a new one.
        """
        async with self._db.transaction() as s:
            row = await s.get_one(m.AgentRun, agent_run_id)
            if row.status != "running":
                raise CamError(f"agent run {agent_run_id} is {row.status}, not running")
            av = await s.get_one(m.AgentVersion, row.agent_version_id)
            agent = await s.get_one(m.Agent, av.agent_id)
            next_seq = await s.scalar(
                select(func.coalesce(func.max(m.RunEvent.seq), -1)).where(m.RunEvent.agent_run_id == row.id)
            )
            ctx = RunContext(
                run_id=row.id, application_id=row.application_id, session_id=row.sdk_session_id, input=row.input,
                vars=dict(row.vars or {}), tenant_id=row.tenant_id, actor=row.actor,
            )  # fmt: skip
            ref = f"{agent.name}:{av.version}"
        root = await self._resolver.resolve(ref)
        return await self._drive(
            root, ctx, prompt=RESUME_PROMPT, output=None, schema=output_schema or root.output_schema,
            timeout_s=timeout_s, start_seq=int(next_seq or 0) + 1,
        )  # fmt: skip

    async def _drive(
        self,
        root: ResolvedAgent,
        ctx: RunContext,
        *,
        prompt: str,
        output: type[BaseModel] | None,
        schema: dict[str, Any] | None,
        timeout_s: float | None,
        new_row: dict[str, Any] | None = None,
        start_seq: int = 0,
    ) -> AgentResult:
        """Open (``new_row``) or reopen a session for ``ctx``, converse, and record the outcome."""
        resuming = new_row is None
        prompts = render_all(
            root, ctx.vars, {"id": str(ctx.run_id), "tenant": ctx.tenant_id, "input": ctx.input}
        )

        # Credentials for every MCP server in the tree (decrypted here, never stored).
        injected: dict[str, Injected] = {}
        for agent in root.all_agents():
            for srv in agent.mcp:
                if srv.name not in injected:
                    injected[srv.name] = await self._auth.resolve(
                        srv.server_id, root.application_id, ctx.tenant_id
                    )
        fingerprints = {k: v.fingerprint for k, v in injected.items() if v.fingerprint}
        skill_dirs = await self._skills.directories([s for a in root.all_agents() for s in a.skills])

        if new_row is not None:
            snapshot = root.snapshot() | {"credentials": fingerprints}
            async with self._db.transaction() as s:
                s.add(
                    m.AgentRun(
                        id=ctx.run_id, application_id=root.application_id, agent_version_id=root.version_id,
                        sdk_session_id=ctx.session_id, status="running", tenant_id=ctx.tenant_id, actor=ctx.actor,
                        input=ctx.input, vars=ctx.vars, resolved_spec=snapshot, **new_row,
                    )
                )  # fmt: skip

        scrub = tuple(sorted({x for inj in injected.values() for x in inj.scrub}, key=len, reverse=True))
        recorder = EventRecorder(
            self._db, ctx.run_id, root.name, bus=self._bus, scrub=scrub, start_seq=start_seq
        )
        dropped = {
            a.name: {f"{s.name}-{t}": st for s in a.mcp for t, st in s.dropped.items()}
            for a in root.all_agents()
        }
        for agent_name, tools in dropped.items():
            if tools:
                recorder.record("mcp.tool_unavailable", {"agent": agent_name, "tools": tools})

        built = SessionConfigBuilder(github_token=self._clients.token).build(
            root, prompts, ctx, application=self._app, injected=injected, skill_dirs=skill_dirs,
            agent_names=lambda aid: recorder.agent_names.get(aid or "", root.name),
            on_scope_denied=lambda agent, tool: recorder.record("cam.mcp_scope_denied", {"agent": agent, "tool": tool}),
            on_permission=lambda d: recorder.record("cam.permission", d),
        )  # fmt: skip

        started = time.monotonic()
        text: str | None = None
        data: Any = None
        error: str | None = None
        async with self._clients.sessions:
            session = None
            try:
                client = await self._clients.client()
                if resuming:
                    recorder.record("cam.session_resume", {"session_id": ctx.session_id})
                    try:
                        session = await client.resume_session(ctx.session_id, **_resume_kwargs(built.kwargs))
                    except Exception as exc:
                        raise _ResumeFailed(f"interrupted: the session could not be resumed: {exc}") from exc
                else:
                    session = await client.create_session(**built.kwargs)
                session.on(recorder.handle)
                text, data, error = await self._converse(
                    session, recorder, prompt, output, schema, timeout_s or self._timeout
                )
            except asyncio.CancelledError:
                error = "cancelled"
                raise
            except _ResumeFailed as exc:
                error = str(exc)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                if recorder.totals.errors:
                    error += f" (session errors: {'; '.join(recorder.totals.errors[:3])})"
            finally:
                if session is not None:
                    try:
                        await session.disconnect()
                    except Exception:  # pragma: no cover
                        pass
                await recorder.close()
                result = await self._finish(root, ctx, recorder, text, data, error, started, dropped)
        return result

    async def _converse(
        self,
        session: Any,
        recorder: EventRecorder,
        prompt: str,
        output: type[BaseModel] | None,
        schema: dict[str, Any] | None,
        timeout_s: float,
    ) -> tuple[str | None, Any, str | None]:
        if schema is None:
            reply = await session.send_and_wait(prompt, timeout=timeout_s)
            text = _content(reply) or recorder.last_assistant_text
            if text is None and recorder.totals.errors:
                return None, None, f"session error: {recorder.totals.errors[-1]}"
            return text, None, None

        strict = to_strict_schema(schema)
        use_schema: dict[str, Any] | None = strict

        async def ask(message: str) -> str | None:
            nonlocal use_schema
            if use_schema is None:
                message += "\n\nReply with only a JSON value matching this JSON Schema:\n" + json.dumps(
                    schema
                )
            try:
                reply = await session.send_and_wait(message, response_schema=use_schema, timeout=timeout_s)
            except Exception as exc:
                if use_schema is None or not _schema_rejected(exc):
                    raise
                # The provider refused the response schema: fall back to asking for JSON in the prompt.
                recorder.record("cam.structured_output_fallback", {"reason": str(exc)[:500]})
                use_schema = None
                return await ask(message)
            return _content(reply) or recorder.last_assistant_text

        def check(text: str | None) -> tuple[Any, list[str]]:
            try:
                parsed = strip_optional_nulls(_parse_json(text or ""), schema)
            except (json.JSONDecodeError, TypeError) as exc:
                return None, [f"not valid JSON: {exc}"]
            return _validate(parsed, output, schema)

        text = await ask(prompt)
        data, problems = check(text)
        if not problems:
            return text, data, None
        recorder.record("cam.output_repair", {"problems": problems})
        text = await ask(
            "Your last answer failed validation:\n- " + "\n- ".join(problems)
            + "\nReply again with only the corrected JSON."
        )  # fmt: skip
        data, problems = check(text)
        if problems:
            return text, None, "output did not match the schema: " + "; ".join(problems)
        return text, data, None

    async def _finish(
        self,
        root: ResolvedAgent,
        ctx: RunContext,
        recorder: EventRecorder,
        text: str | None,
        data: Any,
        error: str | None,
        started: float,
        dropped: dict[str, dict[str, str]],
    ) -> AgentResult:
        t = recorder.totals
        duration = int((time.monotonic() - started) * 1000)
        status = "failed" if error else "succeeded"
        async with self._db.transaction() as s:
            row = await s.get_one(m.AgentRun, ctx.run_id)
            row.status = status
            row.output_text = text
            row.output_json = data if not isinstance(data, BaseModel) else data.model_dump(mode="json")
            row.error = {"error": error} if error else None
            row.input_tokens, row.output_tokens = t.input_tokens, t.output_tokens
            row.total_tool_calls, row.subagent_runs = t.tool_calls, t.subagent_runs
            row.duration_ms, row.finished_at = duration, datetime.now(UTC)
        return AgentResult(
            run_id=ctx.run_id, agent=root.name, version=root.version, status=status, text=text, data=data,
            error=error, input_tokens=t.input_tokens, output_tokens=t.output_tokens, tool_calls=t.tool_calls,
            subagents_used=tuple(sorted(t.subagents_used)), duration_ms=duration, session_id=ctx.session_id,
            dropped_tools={k: v for k, v in dropped.items() if v},
        )  # fmt: skip


RESUME_PROMPT = (
    "Your work was interrupted. Continue from where you stopped. "
    "If you had already finished, give your final answer again."
)


class _ResumeFailed(Exception):
    pass


def _resume_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """create_session options that resume_session also takes (everything but the session id)."""
    from copilot import CopilotClient

    accepted = set(inspect.signature(CopilotClient.resume_session).parameters) - {"self", "session_id"}
    return {k: v for k, v in kwargs.items() if k in accepted}


def _schema_rejected(exc: Exception) -> bool:
    text = str(exc)
    return "response_format" in text or "Invalid schema" in text or "response_schema" in text


def _content(reply: Any) -> str | None:
    if reply is None:
        return None
    data = getattr(reply, "data", None)
    content = getattr(data, "content", None)
    return str(content) if content else None
