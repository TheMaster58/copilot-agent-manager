"""OpenTelemetry tracing and metrics. Optional: ``pip install copilot-agent-manager[telemetry]``.

cam only uses the OpenTelemetry *API*; the application configures the SDK and exporters (OTLP,
Prometheus, ...). Without ``opentelemetry-api`` installed every call here is a no-op.

Spans nest as ``cam.pipeline_run > cam.step_run > cam.agent_run > cam.subagent > cam.tool_call`` with
attributes ``cam.application``, ``cam.pipeline``, ``cam.step``, ``cam.agent``, ``cam.agent.version``,
``cam.tenant``, ``gen_ai.request.model`` and token counts. No prompt, input, output or secret is
ever put on a span.

Metrics (instrument names follow the design document):

* ``cam_agent_runs_total{agent,status}`` and ``cam_agent_run_duration_seconds{agent}``
* ``cam_tokens_total{agent,model,direction}`` (direction ``input`` / ``output``)
* ``cam_tool_calls_total{tool,outcome}`` and ``cam_subagent_selected_total{parent,child}``
* ``cam_pipeline_runs_total{pipeline,status}`` and ``cam_pipeline_steps_total{pipeline,step,status}``
* ``cam_sessions_active`` (up-down counter) and ``cam_credential_refresh_total{outcome}``
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator
from typing import Any

try:  # pragma: no cover - exercised in both states by the test matrix
    from opentelemetry import metrics as _metrics
    from opentelemetry import trace as _trace
    from opentelemetry.trace import Status, StatusCode
except ImportError:  # pragma: no cover
    _metrics = _trace = None  # type: ignore[assignment]

ENABLED = _trace is not None
_VERSION = "0.6.0"


def _attrs(values: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in values.items():
        if v is None:
            continue
        out[k] = v if isinstance(v, str | bool | int | float) else str(v)
    return out


@contextlib.contextmanager
def span(name: str, **attributes: Any) -> Iterator[Any]:
    """A span that becomes the current one; exceptions mark it as an error. Yields None when disabled."""
    if _trace is None:
        yield None
        return
    tracer = _trace.get_tracer("cam", _VERSION)
    with tracer.start_as_current_span(name, attributes=_attrs(attributes)) as sp:
        yield sp


def finish(sp: Any, *, ok: bool, error: str | None = None, **attributes: Any) -> None:
    """Set final attributes and the status of a span from :func:`span`."""
    if sp is None or _trace is None:
        return
    for k, v in _attrs(attributes).items():
        sp.set_attribute(k, v)
    sp.set_status(Status(StatusCode.OK) if ok else Status(StatusCode.ERROR, (error or "failed")[:200]))


class _Metrics:
    """Instruments, created on first use (so an SDK configured after import still receives them)."""

    def __init__(self) -> None:
        self._made: dict[str, Any] = {}

    def _get(self, kind: str, name: str, unit: str, description: str) -> Any:
        if _metrics is None:
            return None
        inst = self._made.get(name)
        if inst is None:
            meter = _metrics.get_meter("cam", _VERSION)
            if kind == "histogram":
                inst = meter.create_histogram(name, unit=unit, description=description)
            elif kind == "updown":
                inst = meter.create_up_down_counter(name, unit=unit, description=description)
            else:
                inst = meter.create_counter(name, unit=unit, description=description)
            self._made[name] = inst
        return inst

    def add(self, name: str, value: float = 1, **labels: Any) -> None:
        inst = self._get("updown" if name == "cam_sessions_active" else "counter", name, "1", name)
        if inst is not None:
            inst.add(value, _attrs(labels))

    def observe(self, name: str, value: float, **labels: Any) -> None:
        inst = self._get("histogram", name, "s", name)
        if inst is not None:
            inst.record(value, _attrs(labels))


METRICS = _Metrics()


class SessionSpans:
    """Spans for sub-agents and tool calls, built from the SDK's events of one session.

    The SDK calls its event handler outside cam's span context, so parents are set explicitly:
    a tool call made by a sub-agent nests under that sub-agent's span, others under the agent run.
    """

    def __init__(self, parent: Any, agent: str) -> None:
        self._agent = agent
        self._parent_ctx = (
            _trace.set_span_in_context(parent) if (_trace is not None and parent is not None) else None
        )
        self._subagents: dict[str, Any] = {}
        self._tools: dict[str, tuple[Any, str]] = {}

    def on_event(self, etype: str, agent_id: str | None, data: dict[str, Any], agent_name: str) -> None:
        if etype == "tool.execution_complete":
            ok = bool(data.get("success", True))
            entry = self._tools.pop(str(data.get("tool_call_id")), None)
            tool = entry[1] if entry else "unknown"
            METRICS.add("cam_tool_calls_total", tool=tool, outcome="ok" if ok else "error")
            if entry is not None:
                sp = entry[0]
                sp.set_status(Status(StatusCode.OK) if ok else Status(StatusCode.ERROR, "tool failed"))
                sp.end()
            return
        if etype == "subagent.selected" and data.get("agent_name"):
            METRICS.add("cam_subagent_selected_total", parent=self._agent, child=str(data["agent_name"]))
        if _trace is None or self._parent_ctx is None:
            return
        tracer = _trace.get_tracer("cam", _VERSION)
        if etype == "subagent.started" and agent_id:
            sp = tracer.start_span(
                "cam.subagent", context=self._parent_ctx,
                attributes=_attrs({"cam.agent": data.get("agent_name"), "cam.parent_agent": self._agent,
                                   "gen_ai.request.model": data.get("model")}),
            )  # fmt: skip
            self._subagents[agent_id] = sp
        elif etype in ("subagent.completed", "subagent.failed") and agent_id in self._subagents:
            sp = self._subagents.pop(agent_id)
            failed = etype == "subagent.failed"
            sp.set_attribute("cam.tool_calls", int(data.get("total_tool_calls") or 0))
            sp.set_status(Status(StatusCode.ERROR, "sub-agent failed") if failed else Status(StatusCode.OK))
            sp.end()
        elif etype == "tool.execution_start" and data.get("tool_call_id"):
            parent = self._subagents.get(agent_id or "")
            ctx = _trace.set_span_in_context(parent) if parent is not None else self._parent_ctx
            tool = str(data.get("tool_name") or "unknown")
            sp = tracer.start_span(
                "cam.tool_call", context=ctx,
                attributes=_attrs({"cam.tool": tool, "gen_ai.tool.name": tool, "cam.agent": agent_name,
                                   "cam.mcp_server": data.get("mcp_server_name")}),
            )  # fmt: skip
            self._tools[str(data["tool_call_id"])] = (sp, tool)

    def close(self) -> None:
        """End spans the session never finished (cancelled, crashed)."""
        for sp in list(self._subagents.values()) + [t[0] for t in self._tools.values()]:
            if _trace is not None:
                sp.set_status(Status(StatusCode.ERROR, "unfinished"))
            sp.end()
        self._subagents.clear()
        self._tools.clear()


class Stopwatch:
    def __init__(self) -> None:
        self._t = time.monotonic()

    @property
    def seconds(self) -> float:
        return time.monotonic() - self._t


__all__ = ["ENABLED", "METRICS", "SessionSpans", "Stopwatch", "finish", "span"]
