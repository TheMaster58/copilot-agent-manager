"""Frozen description of everything one agent run needs. Built by the resolver, read by the builder."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from cam.registry.tools import RegisteredTool


@dataclass(frozen=True, slots=True)
class ResolvedTool:
    name: str
    kind: str  # "builtin" | "custom"
    description: str | None
    parameters_schema: dict[str, Any] | None
    registered: RegisteredTool | None
    skip_permission: bool
    overrides_built_in: bool
    defer: str


@dataclass(frozen=True, slots=True)
class ResolvedMcp:
    server_id: uuid.UUID
    name: str
    transport: str
    command: str | None
    args: tuple[str, ...]
    cwd: str | None
    url: str | None
    env: dict[str, str]  # non-secret part only
    headers: dict[str, str]  # non-secret part only
    timeout_ms: int
    requires_auth: bool
    tools: tuple[str, ...]  # effective: pinned and allowed now
    dropped: dict[str, str]  # pinned tools left out, with their status
    config_hash: str

    def sdk_tool_names(self) -> list[str]:
        return [f"{self.name}-{t}" for t in self.tools]


@dataclass(frozen=True, slots=True)
class ResolvedSkill:
    name: str
    version: int
    version_id: uuid.UUID
    content_hash: str


@dataclass(frozen=True, slots=True)
class ResolvedAgent:
    application_id: uuid.UUID
    agent_id: uuid.UUID
    version_id: uuid.UUID
    version: int
    name: str
    display_name: str
    description: str
    model: str
    reasoning_effort: str | None
    prompt_name: str
    prompt_version: int
    prompt_template: str
    prompt_mode: str
    variables_schema: dict[str, Any]
    tools: tuple[ResolvedTool, ...]
    mcp: tuple[ResolvedMcp, ...]
    skills: tuple[ResolvedSkill, ...]
    output_schema: dict[str, Any] | None
    session_options: dict[str, Any]
    permission_policy: dict[str, Any]
    provider_ref: str | None
    content_hash: str
    children: tuple[ResolvedSubAgent, ...] = ()
    infer: bool = True
    description_override: str | None = None

    def tool_names(self) -> set[str]:
        """Plain names this agent may call: builtins, custom tools and MCP tools as ``server-tool``."""
        names = {t.name for t in self.tools}
        for srv in self.mcp:
            names.update(srv.sdk_tool_names())
        return names

    def all_agents(self) -> list[ResolvedAgent]:
        return [self, *(c.agent for c in self.children)]

    def snapshot(self) -> dict[str, Any]:
        """JSON for agent_runs.resolved_spec. Holds no secret values."""
        return {
            "agent": self.name,
            "version": self.version,
            "content_hash": self.content_hash,
            "model": self.model,
            "prompt": f"{self.prompt_name}:{self.prompt_version}",
            "tools": sorted(t.name for t in self.tools),
            "mcp": {
                m.name: {"tools": list(m.tools), "dropped": m.dropped, "config_hash": m.config_hash}
                for m in self.mcp
            },
            "skills": [f"{s.name}:{s.version}" for s in self.skills],
            "children": [c.agent.snapshot() | {"infer": c.infer} for c in self.children],
        }


@dataclass(frozen=True, slots=True)
class ResolvedSubAgent:
    agent: ResolvedAgent
    infer: bool
    description: str


@dataclass(frozen=True)
class RunContext:
    run_id: uuid.UUID
    application_id: uuid.UUID
    session_id: str
    input: str
    vars: dict[str, Any] = field(default_factory=dict)
    tenant_id: str | None = None
    actor: str | None = None
    entry_agent: str | None = None
    working_directory: str | None = None
