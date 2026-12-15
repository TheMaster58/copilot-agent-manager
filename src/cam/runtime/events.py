"""EventRecorder: persist SDK events of one run, track sub-agents, sum usage, and fan out to consumers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from sqlalchemy.dialects.postgresql import insert

from cam.db import models as m
from cam.db.engine import Database

log = logging.getLogger("cam.events")

# High-volume streaming events go to subscribers only.
NOT_PERSISTED = frozenset(
    {"assistant.message_delta", "assistant.reasoning_delta", "tool.execution_progress", "session.usage_info"}
)
MAX_PAYLOAD_CHARS = 20_000


@dataclass(frozen=True, slots=True)
class CamEvent:
    agent_run_id: uuid.UUID
    seq: int
    type: str
    agent_name: str
    sdk_agent_id: str | None
    tool_call_id: str | None
    data: dict[str, Any]
    at: datetime


@dataclass
class RunTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: int = 0
    subagent_runs: int = 0
    subagents_used: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [_jsonable(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    if hasattr(value, "to_dict"):
        return _jsonable(value.to_dict())
    return str(value)


_CAMEL = re.compile(r"(?<!^)(?=[A-Z])")


def _snake_keys(value: Any) -> Any:
    """SDK event data uses camelCase keys (toolName, inputTokens); cam stores snake_case."""
    if isinstance(value, dict):
        return {
            (_CAMEL.sub("_", k).lower() if isinstance(k, str) else k): _snake_keys(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_snake_keys(v) for v in value]
    return value


def scrub(value: Any, secrets: tuple[str, ...]) -> Any:
    """Replace every secret value inside ``value`` (strings, dicts, lists) with a placeholder."""
    return _scrub(value, secrets)


def _scrub(value: Any, secrets: tuple[str, ...]) -> Any:
    if not secrets:
        return value
    if isinstance(value, str):
        for s in secrets:
            value = value.replace(s, "•••")
        return value
    if isinstance(value, dict):
        return {k: _scrub(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, secrets) for v in value]
    return value


class EventBus:
    """In-process pub/sub. Handlers that raise are logged and never break a run."""

    def __init__(self) -> None:
        self._subs: list[tuple[Callable[[CamEvent], Any], Callable[[CamEvent], bool] | None]] = []
        self._queues: dict[uuid.UUID, list[asyncio.Queue[CamEvent | None]]] = {}

    def subscribe(
        self, handler: Callable[[CamEvent], Any], *, filter: Callable[[CamEvent], bool] | None = None
    ) -> Callable[[], None]:
        entry = (handler, filter)
        self._subs.append(entry)
        return lambda: self._subs.remove(entry) if entry in self._subs else None

    async def stream(self, run_id: uuid.UUID) -> AsyncIterator[CamEvent]:
        q: asyncio.Queue[CamEvent | None] = asyncio.Queue()
        self._queues.setdefault(run_id, []).append(q)
        try:
            while (ev := await q.get()) is not None:
                yield ev
        finally:
            self._queues.get(run_id, []).remove(q)

    def publish(self, ev: CamEvent) -> None:
        for handler, flt in list(self._subs):
            if flt is not None and not flt(ev):
                continue
            try:
                result = handler(ev)
                if asyncio.iscoroutine(result):
                    asyncio.get_running_loop().create_task(result)
            except Exception:
                log.exception("event handler failed")
        for q in self._queues.get(ev.agent_run_id, []):
            q.put_nowait(ev)

    def close_run(self, run_id: uuid.UUID) -> None:
        for q in self._queues.get(run_id, []):
            q.put_nowait(None)


class EventRecorder:
    """Called synchronously for every SDK event; writes in batches off the event path."""

    def __init__(
        self,
        db: Database,
        run_id: uuid.UUID,
        root_name: str,
        *,
        bus: EventBus | None = None,
        scrub: tuple[str, ...] = (),
        flush_every: int = 200,
        flush_interval_s: float = 0.25,
        start_seq: int = 0,
        observer: Callable[[str, str | None, dict[str, Any], str], None] | None = None,
    ) -> None:
        self._db = db
        self.run_id = run_id
        self._root = root_name
        self._bus = bus
        self._scrub = scrub
        self.secrets = scrub
        self._seq = start_seq  # a resumed session appends after the events already stored
        self._observer = observer
        self._buffer: list[dict[str, Any]] = []
        self._flush_every = flush_every
        self._interval = flush_interval_s
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self.agent_names: dict[str, str] = {}
        self.totals = RunTotals()
        self.last_assistant_text: str | None = None

    # SDK event handler (sync) ------------------------------------------------------
    def handle(self, event: Any) -> None:
        etype = event.type.value if isinstance(event.type, Enum) else str(event.type)
        agent_id = getattr(event, "agent_id", None) or None
        data_obj = getattr(event, "data", None)
        data = _jsonable(data_obj) if data_obj is not None else {}
        if not isinstance(data, dict):
            data = {"value": data}
        data = _scrub(_snake_keys(data), self._scrub)
        self._track(etype, agent_id, data)
        if self._observer is not None:
            try:
                self._observer(etype, agent_id, data, self.agent_names.get(agent_id or "", self._root))
            except Exception:  # telemetry must never break a run
                log.debug("event observer failed", exc_info=True)
        self.record(etype, data, sdk_agent_id=agent_id)

    def record(self, etype: str, data: dict[str, Any], *, sdk_agent_id: str | None = None) -> None:
        """Record an event (SDK or cam's own, such as ``mcp.tool_unavailable``)."""
        self._seq += 1
        name = self.agent_names.get(sdk_agent_id or "", self._root) if sdk_agent_id else self._root
        tool_call_id = data.get("tool_call_id") or data.get("toolCallId")
        ev = CamEvent(
            self.run_id, self._seq, etype, name, sdk_agent_id, tool_call_id, data, datetime.now(UTC)
        )
        if self._bus is not None:
            self._bus.publish(ev)
        if etype in NOT_PERSISTED:
            return
        payload = data
        text_ = json.dumps(payload, default=str)
        if len(text_) > MAX_PAYLOAD_CHARS:
            payload = {"truncated": True, "preview": text_[:MAX_PAYLOAD_CHARS]}
        self._buffer.append(
            {
                "agent_run_id": self.run_id, "seq": ev.seq, "type": etype, "sdk_agent_id": sdk_agent_id,
                "agent_name": name, "tool_call_id": tool_call_id, "payload": payload,
            }
        )  # fmt: skip
        if len(self._buffer) >= self._flush_every:
            self._schedule(0)
        elif self._task is None or self._task.done():
            self._schedule(self._interval)

    def _track(self, etype: str, agent_id: str | None, data: dict[str, Any]) -> None:
        t = self.totals
        if etype == "subagent.started":
            name = data.get("agent_name")
            if name:
                t.subagents_used.add(str(name))
                t.subagent_runs += 1
        if etype in ("subagent.started", "subagent.selected") and agent_id and data.get("agent_name"):
            self.agent_names[agent_id] = str(data["agent_name"])
        if agent_id and agent_id not in self.agent_names and data.get("agent_name"):
            self.agent_names[agent_id] = str(data["agent_name"])
        if etype == "assistant.usage":
            t.input_tokens += int(data.get("input_tokens") or 0)
            t.output_tokens += int(data.get("output_tokens") or 0)
        elif etype == "tool.execution_complete":
            t.tool_calls += 1
        elif etype == "session.error":
            t.errors.append(str(data.get("message") or data))
        elif etype == "assistant.message" and not agent_id and data.get("content"):
            self.last_assistant_text = str(data["content"])

    def _schedule(self, delay: float) -> None:
        async def later() -> None:
            if delay:
                await asyncio.sleep(delay)
            await self.flush()

        try:
            self._task = asyncio.get_running_loop().create_task(later())
        except RuntimeError:  # pragma: no cover - no loop (sync context)
            pass

    async def flush(self) -> None:
        async with self._lock:
            if not self._buffer:
                return
            rows, self._buffer = self._buffer, []
            try:
                async with self._db.transaction() as s:
                    await s.execute(insert(m.RunEvent), rows)
            except Exception:
                log.exception("could not store %d run events", len(rows))

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self.flush()
        if self._bus is not None:
            self._bus.close_run(self.run_id)
