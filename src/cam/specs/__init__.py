"""Public input models. Everything a caller passes to cam is one of these."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from cam.refs import check_label, check_name, parse_ref


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ApplicationSpec(_Spec):
    name: str
    display_name: str | None = None
    description: str | None = None
    pin_tool_schemas: bool = True

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        check_name("application", v)
        return v


class PromptSpec(_Spec):
    name: str
    template: str = Field(min_length=1, description="Jinja2 template")
    variables_schema: dict[str, Any] = Field(default_factory=dict)
    system_message_mode: Literal["append", "replace", "customize"] = "replace"
    description: str | None = None
    change_note: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        check_name("prompt", v)
        return v


class SkillSpec(_Spec):
    name: str
    skill_md: str = Field(min_length=1, description="Full SKILL.md, with YAML front matter")
    files: dict[str, bytes] = Field(default_factory=dict, description="relative path -> content")
    description: str | None = None
    change_note: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        check_name("skill", v)
        return v

    @field_validator("files")
    @classmethod
    def _paths(cls, v: dict[str, bytes]) -> dict[str, bytes]:
        for path in v:
            if path.startswith("/") or ".." in path.split("/") or path.strip() == "":
                raise ValueError(f"skill file path must be relative without '..': {path!r}")
        return v


class ToolSpec(_Spec):
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    kind: Literal["custom", "builtin"]
    description: str | None = None
    parameters_schema: dict[str, Any] | None = None
    registry_key: str | None = None
    skip_permission: bool = False
    overrides_built_in: bool = False
    defer: Literal["auto", "never"] = "auto"


class SubAgentRef(_Spec):
    agent: str = Field(description="name, name@label or name:version")
    infer: bool = True
    description_override: str | None = None

    @field_validator("agent")
    @classmethod
    def _ref(cls, v: str) -> str:
        parse_ref(v)
        return v


class PermissionPolicy(_Spec):
    default: Literal["allow", "deny"] = "deny"
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    path_globs: list[str] = Field(default_factory=list)


class SessionOptions(_Spec):
    streaming: bool = True
    infinite_sessions: bool = True
    compaction_threshold: float = Field(default=0.80, gt=0, lt=1)
    working_directory: str | None = None


_SECRETISH = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE)", re.I)


class McpServerSpec(_Spec):
    """A shared MCP server. Secrets never go here: bind a credential with McpAuthBinding."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")
    transport: Literal["local", "http"]
    description: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    env: dict[str, str] = Field(default_factory=dict, description="non-secret variables only")
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict, description="non-secret headers only")
    requires_auth: bool = True
    timeout_ms: int = Field(default=30_000, ge=1000, le=600_000)
    enabled: bool = True

    @model_validator(mode="after")
    def _check(self) -> McpServerSpec:
        if self.transport == "local" and not self.command:
            raise ValueError("a local MCP server needs 'command'")
        if self.transport == "http" and not self.url:
            raise ValueError("an http MCP server needs 'url'")
        secretish = [k for k in self.env if _SECRETISH.search(k)]
        secretish += [k for k in self.headers if k.lower() == "authorization" or _SECRETISH.search(k)]
        if secretish:
            raise ValueError(
                f"{', '.join(secretish)} look like secrets; store them encrypted with a credential "
                "and bind it to the server instead"
            )
        return self


class CredentialSpec(_Spec):
    """Input only: secrets are encrypted on write and never returned by read APIs."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    kind: Literal["bearer", "api_key", "basic", "env", "oauth2_client_credentials", "oauth2_refresh_token"]
    secret: dict[str, SecretStr]
    public_meta: dict[str, Any] = Field(default_factory=dict)

    def __repr__(self) -> str:
        return f"CredentialSpec(name={self.name!r}, kind={self.kind!r}, secret=<{len(self.secret)} fields>)"


class McpAuthBinding(_Spec):
    server: str
    credential: str
    injection: dict[str, dict[str, str]] = Field(
        description='{"headers": {...}} for http or {"env": {...}} for local; Jinja2 over secret.* and public.*'
    )
    application: str | None = None
    tenant_id: str | None = None

    @field_validator("injection")
    @classmethod
    def _keys(cls, v: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        if not v or set(v) - {"headers", "env"}:
            raise ValueError("injection needs 'headers' and/or 'env' and nothing else")
        return v


class AppMcpGrant(_Spec):
    server: str
    mode: Literal["explicit", "read_only", "all"] = "explicit"
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)


class McpBinding(_Spec):
    """Agent level: which tools of a server this agent may use."""

    server: str
    tools: list[str] = Field(
        min_length=1, description='explicit names, or ["*"] for every tool the app allows'
    )
    required: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> McpBinding:
        if "*" in self.tools and len(self.tools) > 1:
            raise ValueError("use either ['*'] or explicit tool names, not both")
        if "*" not in self.tools and set(self.required) - set(self.tools):
            raise ValueError(
                f"required tools must also be listed: {sorted(set(self.required) - set(self.tools))}"
            )
        return self


class AgentSpec(_Spec):
    name: str
    description: str = Field(min_length=1, description="The SDK picks sub-agents by this text")
    model: str = Field(min_length=1)
    prompt: str = Field(description="Prompt ref: name, name@label or name:version")
    display_name: str | None = None
    reasoning_effort: str | None = None
    tools: list[str] = Field(default_factory=list)
    mcp_servers: list[McpBinding] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list, description="Skill refs")
    subagents: list[SubAgentRef] = Field(default_factory=list)
    output_schema: dict[str, Any] | None = None
    session_options: SessionOptions = Field(default_factory=SessionOptions)
    permission_policy: PermissionPolicy = Field(default_factory=PermissionPolicy)
    provider_ref: str | None = None
    change_note: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        check_name("agent", v)
        return v

    @field_validator("prompt")
    @classmethod
    def _prompt(cls, v: str) -> str:
        parse_ref(v)
        return v

    @field_validator("skills")
    @classmethod
    def _skills(cls, v: list[str]) -> list[str]:
        for ref in v:
            parse_ref(ref)
        return v


def labels_validator(labels: list[str]) -> list[str]:
    for label in labels:
        check_label(label)
    return labels


__all__ = [
    "AgentSpec",
    "AppMcpGrant",
    "ApplicationSpec",
    "CredentialSpec",
    "McpAuthBinding",
    "McpBinding",
    "McpServerSpec",
    "PermissionPolicy",
    "PromptSpec",
    "SessionOptions",
    "SkillSpec",
    "SubAgentRef",
    "ToolSpec",
]
