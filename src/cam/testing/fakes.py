"""A scripted stand-in for ``copilot.CopilotClient``, for tests without a model.

    async def script(session: FakeSession, prompt: str) -> str:
        child = session.start_subagent("code-reader")
        await session.call_tool("read_repo_file", {"path": "a.py"}, agent_id=child)
        session.usage(input_tokens=100, output_tokens=20)
        return '{"cases": []}'

    am = AgentManager(settings, application="x", copilot_client_factory=lambda: FakeCopilotClient(script))

``create_session`` and ``resume_session`` check their keyword arguments against the real
SDK's signatures when ``microsoft-copilot-sdk`` is installed, so option-name mistakes fail tests.

Pass ``state_dir`` to keep each session's prompts on disk, the way the in-process runtime keeps
session state under its base directory: another process with the same ``state_dir`` can then
``resume_session`` it. A resumed session has ``resumed=True`` and ``history`` (earlier prompts).
"""

from __future__ import annotations

import inspect
import itertools
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

Script = Callable[["FakeSession", str], Awaitable[str]]


@dataclass
class FakeEvent:
    type: str
    data: Any
    agent_id: str | None = None


def _camel(value: Any) -> Any:
    """The real SDK's event ``to_dict()`` uses camelCase keys; the fake matches it."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            head, *rest = k.split("_")
            out[head + "".join(p.title() for p in rest)] = _camel(v)
        return out
    if isinstance(value, list):
        return [_camel(v) for v in value]
    return value


# Named like the SDK's request classes: the permission handler goes by the class name.
@dataclass
class PermissionRequestCustomTool:
    tool_name: str
    tool_call_id: str
    tool_description: str = ""


@dataclass
class PermissionRequestMcp:
    server_name: str
    tool_name: str
    tool_call_id: str


@dataclass
class ToolCallRecord:
    name: str
    args: dict[str, Any]
    agent_id: str | None
    allowed: bool
    result: str | None


class FakeSession:
    def __init__(self, client: FakeCopilotClient, kwargs: dict[str, Any]) -> None:
        self.client = client
        self.kwargs = kwargs
        self.session_id = kwargs.get("session_id")
        self._handlers: list[Callable[[Any], None]] = []
        self.calls: list[ToolCallRecord] = []
        self.prompts: list[str] = []
        self.resumed = False
        self.history: list[str] = []
        self.disconnected = False
        self._ids = itertools.count(1)
        tools = (kwargs.get("tools") or {}).get("definitions") or []
        self._tools = {t.name: t for t in tools}
        self._hooks = ((kwargs.get("hooks") or {}).get("handlers")) or {}

    def on(self, handler: Callable[[Any], None]) -> Callable[[], None]:
        self._handlers.append(handler)
        return lambda: self._handlers.remove(handler)

    def emit(self, type_: str, data: dict[str, Any] | None = None, agent_id: str | None = None) -> None:
        ev = FakeEvent(type_, _camel(data or {}), agent_id)
        for h in list(self._handlers):
            h(ev)

    def start_subagent(self, name: str) -> str:
        agent_id = f"agent-{next(self._ids)}"
        self.emit("subagent.started", {"agent_name": name, "agent_display_name": name}, agent_id=agent_id)
        return agent_id

    def finish_subagent(self, agent_id: str, name: str, total_tokens: int = 0) -> None:
        self.emit("subagent.completed", {"agent_name": name, "total_tokens": total_tokens}, agent_id=agent_id)

    def usage(self, input_tokens: int, output_tokens: int, agent_id: str | None = None) -> None:
        self.emit("assistant.usage", {"input_tokens": input_tokens, "output_tokens": output_tokens}, agent_id)

    async def call_tool(self, name: str, args: dict[str, Any], *, agent_id: str | None = None,
                        agent_type: str | None = None) -> str | None:  # fmt: skip
        """Run the pre-tool hook, then the custom tool's handler (MCP tools return a canned result)."""
        call_id = f"call-{next(self._ids)}"
        hook = self._hooks.get("on_pre_tool_use")
        hook_input = {"toolName": name, "toolArgs": args, "toolCallId": call_id}
        if agent_id:
            hook_input["agentId"] = agent_id
        if agent_type:
            hook_input["agentType"] = agent_type
        decision = await hook(hook_input, {}) if hook else None
        if not (decision and decision.get("permissionDecision") == "deny") and not self._approved(
            name, call_id
        ):
            decision = {"permissionDecision": "deny"}
        if decision and decision.get("permissionDecision") == "deny":
            self.calls.append(ToolCallRecord(name, args, agent_id, False, None))
            self.emit("tool.execution_complete", {"tool_call_id": call_id, "success": False}, agent_id)
            return None
        self.emit(
            "tool.execution_start", {"tool_call_id": call_id, "tool_name": name, "arguments": args}, agent_id
        )
        result: str | None
        if name in self._tools:
            invocation = SimpleNamespace(
                session_id=self.session_id,
                tool_call_id=call_id,
                tool_name=name,
                arguments=args,
                agent_id=agent_id,
            )
            out = await self._tools[name].handler(invocation)
            result = out.text_result_for_llm
        else:
            result = f"{name} ok"
        post = self._hooks.get("on_post_tool_use")
        if post:
            changed = await post({"toolName": name, "toolResult": result, "toolCallId": call_id}, {})
            if changed:
                result = changed["modifiedResult"]
        self.calls.append(ToolCallRecord(name, args, agent_id, True, result))
        self.emit(
            "tool.execution_complete", {"tool_call_id": call_id, "success": True, "result": result}, agent_id
        )
        return result

    def _approved(self, name: str, call_id: str) -> bool:
        """Ask the permission handler the way the CLI does: the invocation names only the session."""
        handler = (self.kwargs.get("permissions") or {}).get("on_request")
        if handler is None:
            return True
        request: Any
        if name in self._tools:
            if getattr(self._tools[name], "skip_permission", False):
                return True
            request = PermissionRequestCustomTool(tool_name=name, tool_call_id=call_id)
        else:
            servers = ((self.kwargs.get("mcp") or {}).get("servers")) or {}
            server = next((s for s in servers if name.startswith(f"{s}-")), None)
            if server is None:
                return True  # a built-in tool; not exercised by the fake
            request = PermissionRequestMcp(server_name=server, tool_name=name, tool_call_id=call_id)
        decision = handler(request, {"session_id": self.session_id})
        return type(decision).__name__ == "PermissionDecisionApproveOnce"

    async def send_and_wait(self, prompt: str, *, response_schema: Any = None, **_: Any) -> FakeEvent:
        self.prompts.append(prompt)
        self.client._save(self)
        text = await self.client.script(self, prompt)
        self.emit("assistant.message", {"content": text})
        self.emit("session.idle", {})
        return FakeEvent("assistant.message", SimpleNamespace(content=text))

    async def disconnect(self) -> None:
        self.disconnected = True


@dataclass
class FakeCopilotClient:
    script: Script
    sessions: list[FakeSession] = field(default_factory=list)
    started: bool = False
    models_available: list[str] = field(default_factory=lambda: ["fake-model"])
    state_dir: Path | None = None

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def list_models(self) -> list[Any]:
        return [SimpleNamespace(id=m, name=m, billing=None) for m in self.models_available]

    async def create_session(self, **kwargs: Any) -> FakeSession:
        _check_against_sdk(kwargs)
        session = FakeSession(self, kwargs)
        self.sessions.append(session)
        self._save(session)
        return session

    async def resume_session(self, session_id: str, **kwargs: Any) -> FakeSession:
        _check_against_sdk(kwargs, method="resume_session")
        path = self._path(session_id)
        if path is None or not path.exists():
            raise RuntimeError(f"Session not found: {session_id}")
        session = FakeSession(self, {**kwargs, "session_id": session_id})
        session.resumed = True
        session.history = json.loads(path.read_text("utf-8"))["prompts"]
        self.sessions.append(session)
        return session

    def _path(self, session_id: str | None) -> Path | None:
        if self.state_dir is None or not session_id:
            return None
        return Path(self.state_dir) / f"{session_id}.json"

    def _save(self, session: FakeSession) -> None:
        path = self._path(session.session_id)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"prompts": [*session.history, *session.prompts]}), "utf-8")


def _check_against_sdk(kwargs: dict[str, Any], method: str = "create_session") -> None:
    try:
        from copilot import CopilotClient
    except ImportError:  # pragma: no cover
        return
    params = set(inspect.signature(getattr(CopilotClient, method)).parameters) - {"self"}
    if method == "resume_session":
        params.discard("session_id")  # positional, passed separately
    unknown = set(kwargs) - params
    if unknown:
        raise TypeError(f"{method}() got unexpected options: {sorted(unknown)}")
