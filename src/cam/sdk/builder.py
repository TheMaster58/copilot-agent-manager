"""SessionConfigBuilder: ResolvedAgent -> ``CopilotClient.create_session`` keyword arguments.

This and ``cam.sdk.client`` are the only modules that import ``copilot``.
Option shapes are those of ``microsoft-copilot-sdk`` 2.0.x.
"""

from __future__ import annotations

import fnmatch
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from cam.mcp.auth import Injected
from cam.registry.tools import RegisteredTool, ToolContext
from cam.runtime.resolved import ResolvedAgent, ResolvedMcp, RunContext

log = logging.getLogger("cam.sdk")

# Builtin tools the runtime needs for delegation and skills.
DELEGATION_TOOLS = ("task", "read_agent", "list_agents")
SKILL_TOOL = "skill"

# Which builtin tool a permission request kind belongs to.
PERMISSION_KIND_TOOLS = {
    "PermissionRequestRead": ("view", "read", "grep", "glob"),
    "PermissionRequestWrite": ("edit", "create", "write"),
    "PermissionRequestShell": ("bash", "shell", "powershell"),
    "PermissionRequestUrl": ("web_fetch", "fetch"),
}


@dataclass(frozen=True)
class BuiltSession:
    kwargs: dict[str, Any]
    scrub: tuple[str, ...]
    allowed_by_agent: dict[str, frozenset[str]]
    mcp_names: dict[str, frozenset[str]]  # server -> its sdk tool names in this session


def _tool_result(value: Any) -> Any:
    from copilot import ToolResult

    if isinstance(value, ToolResult):
        return value
    if isinstance(value, BaseModel):
        text = value.model_dump_json()
    elif isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, default=str)
    return ToolResult(text_result_for_llm=text, result_type="success")


def wrap_tool(
    rt: RegisteredTool,
    *,
    ctx: RunContext,
    application: str,
    agent_names: Callable[[str | None], str],
    root_name: str,
    scrub: tuple[str, ...],
    on_call: Callable[[str, str, str, bool], None] | None = None,
) -> Any:
    """A per-session ``copilot.Tool`` around a registered function."""
    from copilot import Tool, ToolResult

    async def handler(invocation: Any) -> Any:
        agent = (
            agent_names(getattr(invocation, "agent_id", None))
            if getattr(invocation, "agent_id", None)
            else root_name
        )
        tctx = ToolContext(
            agent_run_id=ctx.run_id, application=application, agent_name=agent, tenant_id=ctx.tenant_id,
            tool_call_id=getattr(invocation, "tool_call_id", None), actor=ctx.actor,
        )  # fmt: skip
        args = getattr(invocation, "arguments", None) or {}
        try:
            params = rt.params_model.model_validate(args) if rt.params_model is not None else None
        except ValidationError as exc:
            return ToolResult(text_result_for_llm=f"invalid arguments: {exc}", result_type="failure")
        try:
            value = await (rt.fn(params, tctx) if params is not None else rt.fn(tctx))
            result = _tool_result(value)
            ok = True
        except Exception as exc:
            log.warning("tool %s failed: %s", rt.name, exc)
            result = ToolResult(
                text_result_for_llm=f"tool error: {type(exc).__name__}: {exc}", result_type="failure"
            )
            ok = False
        if scrub and isinstance(result.text_result_for_llm, str):
            for secret in scrub:
                result.text_result_for_llm = result.text_result_for_llm.replace(secret, "•••")
        if on_call is not None:
            on_call(rt.name, agent, tctx.tool_call_id or "", ok)
        return result

    return Tool(
        name=rt.name,
        description=rt.description,
        handler=handler,
        parameters=rt.parameters_schema,
        skip_permission=rt.skip_permission,
        overrides_built_in_tool=rt.overrides_built_in,
        defer=rt.defer,
    )


def _mcp_config(srv: ResolvedMcp, injected: Injected) -> dict[str, Any]:
    common = {"tools": list(srv.tools), "timeout": srv.timeout_ms}
    if srv.transport == "local":
        cfg: dict[str, Any] = {
            "type": "local", "command": srv.command, "args": list(srv.args), "env": {**srv.env, **injected.env},
        }  # fmt: skip
        if srv.cwd:
            cfg["working_directory"] = srv.cwd
    else:
        cfg = {"type": "http", "url": srv.url, "headers": {**srv.headers, **injected.headers}}
    return cfg | common


def _policy_allows(policy: dict[str, Any], name: str) -> bool:
    if any(fnmatch.fnmatchcase(name, g) for g in policy.get("deny", [])):
        return False
    return True


def mcp_tool_name(server: str, tool: str) -> str:
    """The session-wide name of an MCP tool. The CLI sends either the bare MCP tool name or one already prefixed."""
    prefix = f"{server}-"
    return tool if tool.startswith(prefix) else prefix + tool


class PolicyPermissionHandler:
    """Approves a permission request only for a tool the calling agent was given."""

    def __init__(
        self,
        root: ResolvedAgent,
        allowed: dict[str, frozenset[str]],
        agent_of: Callable[[Any], str],
        on_decision: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._root = root
        self._on_decision = on_decision
        self._allowed = allowed
        self._agent_of = agent_of
        self._policies = {a.name: a.permission_policy for a in root.all_agents()}
        self.decisions: list[tuple[str, str, bool]] = []

    def _decide(self, agent: str, tool: str) -> bool:
        allowed = self._allowed.get(agent, self._allowed[self._root.name])
        return tool in allowed and _policy_allows(self._policies.get(agent, {}), tool)

    def __call__(self, request: Any, invocation: Any) -> Any:
        from copilot.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject

        kind = type(request).__name__
        union = set().union(*self._allowed.values())
        # The request carries the tool call id that the pre-tool hook already tied to an agent;
        # the invocation alone only names the session.
        agent = self._agent_of(request)
        if agent == self._root.name:
            agent = self._agent_of(invocation)
        if kind == "PermissionRequestMcp":
            names = [mcp_tool_name(request.server_name, request.tool_name)]
        elif kind == "PermissionRequestCustomTool":
            names = [request.tool_name]
        else:
            names = [t for t in PERMISSION_KIND_TOOLS.get(kind, ()) if t in union]
        ok = any(self._decide(agent, n) for n in names)
        self.decisions.append((agent, names[0] if names else kind, ok))
        if self._on_decision is not None:
            detail = {"agent": agent, "request": kind, "tool": names[0] if names else None, "approved": ok}
            if kind == "PermissionRequestMcp":
                detail["server_name"], detail["tool_name"] = request.server_name, request.tool_name
            self._on_decision(detail)
        if ok:
            return PermissionDecisionApproveOnce()
        return PermissionDecisionReject(
            feedback=f"cam: {agent} is not allowed to use {names[0] if names else kind}"
        )


class SessionConfigBuilder:
    def __init__(self, *, github_token: str | None = None) -> None:
        self._token = github_token

    def build(
        self,
        root: ResolvedAgent,
        prompts: dict[str, str],
        ctx: RunContext,
        *,
        application: str,
        injected: dict[str, Injected],
        skill_dirs: list[str],
        agent_names: Callable[[str | None], str],
        on_tool_call: Callable[[str, str, str, bool], None] | None = None,
        on_scope_denied: Callable[[str, str], None] | None = None,
        on_permission: Callable[[dict[str, Any]], None] | None = None,
    ) -> BuiltSession:
        scrub = tuple(sorted({s for inj in injected.values() for s in inj.scrub}, key=len, reverse=True))
        agents = root.all_agents()

        # Custom tools of root and children, wrapped once each.
        definitions: dict[str, Any] = {}
        for a in agents:
            for t in a.tools:
                if t.kind == "custom" and t.registered is not None and t.name not in definitions:
                    definitions[t.name] = wrap_tool(
                        t.registered, ctx=ctx, application=application, agent_names=agent_names,
                        root_name=root.name, scrub=scrub, on_call=on_tool_call,
                    )  # fmt: skip

        allowed = {a.name: frozenset(a.tool_names()) for a in agents}
        available: list[str] = []
        for a in agents:
            for t in a.tools:
                available.append(f"{'builtin' if t.kind == 'builtin' else 'custom'}:{t.name}")
            for srv in a.mcp:
                available += [f"mcp:{n}" for n in srv.sdk_tool_names()]
        if root.children:
            available += [f"builtin:{n}" for n in DELEGATION_TOOLS]
        if any(a.skills for a in agents):
            available.append(f"builtin:{SKILL_TOOL}")
        available = list(dict.fromkeys(available))

        mode = root.prompt_mode if root.prompt_mode in ("append", "replace") else "append"
        kwargs: dict[str, Any] = {
            "model": root.model,
            "session_id": ctx.session_id,
            "system_message": {"mode": mode, "content": prompts[root.name]},
            "tools": {"definitions": list(definitions.values()), "available_tools": available},
            "events": {"streaming": bool(root.session_options.get("streaming", True))},
            "state": {
                "infinite_sessions": {
                    "enabled": bool(root.session_options.get("infinite_sessions", True)),
                    "background_compaction_threshold": float(
                        root.session_options.get("compaction_threshold", 0.8)
                    ),
                }
            },
        }
        if root.reasoning_effort:
            kwargs["inference"] = {"reasoning_effort": root.reasoning_effort}
        if ctx.working_directory:
            kwargs["working_directory"] = ctx.working_directory
        if self._token:
            kwargs["github"] = {"token": self._token}

        if root.mcp:
            kwargs["mcp"] = {"servers": {s.name: _mcp_config(s, injected[s.name]) for s in root.mcp}}

        if root.children:
            root_tools = allowed[root.name]
            child_tools = set().union(*(allowed[c.agent.name] for c in root.children))
            definitions_ = []
            for c in root.children:
                a = c.agent
                d: dict[str, Any] = {
                    "name": a.name,
                    "display_name": a.display_name,
                    "description": c.description,
                    "prompt": prompts[a.name],
                    "tools": sorted(allowed[a.name]),  # never None: None would grant every session tool
                    "infer": c.infer,
                }
                # "auto" is a session-level router choice; sub-agents inherit the session model instead.
                if a.model and a.model != "auto":
                    d["model"] = a.model
                if a.reasoning_effort:
                    d["reasoning_effort"] = a.reasoning_effort
                if a.skills:
                    d["skills"] = [s.name for s in a.skills]
                if a.mcp:
                    d["mcp_servers"] = {s.name: _mcp_config(s, injected[s.name]) for s in a.mcp}
                definitions_.append(d)
            agents_opt: dict[str, Any] = {"definitions": definitions_}
            hidden = sorted(child_tools - root_tools)
            if hidden:
                agents_opt["default"] = {"excluded_tools": hidden}
            if ctx.entry_agent:
                agents_opt["selected"] = ctx.entry_agent
            kwargs["agents"] = agents_opt

        if skill_dirs:
            kwargs["skills"] = {"enabled": True, "directories": skill_dirs}

        mcp_names = {
            s.name: frozenset(f"{s.name}-{t}" for t in (*s.tools, *s.dropped)) for a in agents for s in a.mcp
        }
        all_mcp_prefixes = tuple(f"{s.name}-" for a in agents for s in a.mcp)

        call_agents: dict[str, str] = {}

        def agent_of(obj: Any) -> str:
            call_id = obj.get("toolCallId") if isinstance(obj, dict) else getattr(obj, "tool_call_id", None)
            if call_id and call_id in call_agents:
                return call_agents[call_id]
            if isinstance(obj, dict):
                for key in ("agentType", "agentName"):
                    if obj.get(key) in allowed:
                        return str(obj[key])
                return agent_names(obj.get("agentId")) if obj.get("agentId") else root.name
            aid = getattr(obj, "agent_id", None)
            return agent_names(aid) if aid else root.name

        async def pre_tool_use(hook_input: dict[str, Any], _ctx: dict[str, str]) -> dict[str, Any] | None:
            name = str(hook_input.get("toolName", ""))
            agent = agent_of(hook_input)
            if hook_input.get("toolCallId"):
                call_agents[str(hook_input["toolCallId"])] = agent
            if name.startswith(all_mcp_prefixes) and name not in allowed.get(agent, allowed[root.name]):
                if on_scope_denied is not None:
                    on_scope_denied(agent, name)
                return {
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"cam: {name} is not in {agent}'s allowed MCP tools",
                }
            return None

        async def post_tool_use(hook_input: dict[str, Any], _ctx: dict[str, str]) -> dict[str, Any] | None:
            if not scrub:
                return None
            result = hook_input.get("toolResult")
            cleaned = _scrub_any(result, scrub)
            return {"modifiedResult": cleaned} if cleaned != result else None

        handlers: dict[str, Callable[..., Awaitable[Any]]] = {"on_pre_tool_use": pre_tool_use}
        if scrub:
            handlers["on_post_tool_use"] = post_tool_use
        kwargs["hooks"] = {"handlers": handlers}
        kwargs["permissions"] = {
            "on_request": PolicyPermissionHandler(root, allowed, agent_of, on_permission)
        }

        return BuiltSession(kwargs=kwargs, scrub=scrub, allowed_by_agent=allowed, mcp_names=mcp_names)


def _scrub_any(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        for s in secrets:
            value = value.replace(s, "•••")
        return value
    if isinstance(value, dict):
        return {k: _scrub_any(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_any(v, secrets) for v in value]
    return value


def describe(kwargs: dict[str, Any]) -> dict[str, Any]:
    """A loggable view of session kwargs: secrets and callables removed. Used by golden tests."""

    def clean(v: Any, key: str = "") -> Any:
        if key in ("env", "headers") and isinstance(v, dict):
            return sorted(v)
        if key == "github" and isinstance(v, dict):
            return {"token": "•••" if v.get("token") else None}
        if callable(v) and not isinstance(v, type):
            return f"<{type(v).__name__}>"
        if isinstance(v, dict):
            return {k: clean(x, k) for k, x in v.items()}
        if isinstance(v, list):
            return [clean(x) for x in v]
        if hasattr(v, "name") and hasattr(v, "handler"):
            return f"<tool {v.name}>"
        return v

    return clean(kwargs)  # type: ignore[no-any-return]
