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


_STEP_KEY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _schema_of(v: Any) -> Any:
    """Accept a pydantic model class wherever a JSON Schema is expected."""
    if isinstance(v, type) and issubclass(v, BaseModel):
        return v.model_json_schema()
    return v


RetryKind = Literal["error", "timeout", "validation"]
_RETRY_KINDS: tuple[RetryKind, ...] = ("error", "timeout", "validation")


class RetrySpec(_Spec):
    max_attempts: int = Field(default=1, ge=1, le=10)
    backoff_s: float = Field(default=0.0, ge=0, le=3600, description="waits backoff_s * 2^(attempt-1)")
    retry_on: list[RetryKind] = Field(default_factory=lambda: list(_RETRY_KINDS))


class StepSpec(_Spec):
    """One node of a pipeline.

    * ``agent``: runs ``agent`` once with ``input_template`` rendered.
    * ``parallel``: evaluates ``config.over`` to a list and runs ``agent`` once per item,
      with the item bound to ``config.as`` (default ``item``) and its position to ``index``.
      ``config.max_concurrency`` limits sessions; ``config.fail_fast`` (default true) cancels
      the other items when one fails.
    * ``transform``: calls the function registered as ``config.fn`` with ``@cam.transform``.
    * ``approval``: pauses the run until a person decides. ``config.message`` (a template) says what
      to decide; ``config.approvers`` limits who may (default: anyone); after ``config.timeout_s``
      the step resolves as ``config.on_timeout`` (``reject``, the default, or ``approve``). A
      rejection fails the run unless ``config.on_reject`` is ``continue``; the step's output is
      ``{approved, by, note, at}`` either way, so later steps can branch with ``when``.

    Templates and expressions are Jinja2 and see ``input``, ``steps.<key>.output`` and ``run``.
    """

    key: str
    type: Literal["agent", "parallel", "transform", "approval"]
    agent: str | None = Field(default=None, description="Agent ref for agent and parallel steps")
    entry_agent: str | None = None
    input_template: str = ""
    vars: dict[str, str] = Field(
        default_factory=dict,
        description="prompt variable -> Jinja2 expression; a variable that evaluates to none keeps the prompt default",
    )
    output_schema: dict[str, Any] | None = None
    depends_on: list[str] = Field(default_factory=list)
    when: str | None = Field(default=None, description="Jinja2 expression; false skips the step")
    config: dict[str, Any] = Field(default_factory=dict)
    retry: RetrySpec = Field(default_factory=RetrySpec)
    timeout_s: int | None = Field(default=None, gt=0)

    @field_validator("output_schema", mode="before")
    @classmethod
    def _schema(cls, v: Any) -> Any:
        return _schema_of(v)

    @field_validator("key")
    @classmethod
    def _key(cls, v: str) -> str:
        if not _STEP_KEY.match(v):
            raise ValueError(
                f"invalid step key {v!r}: use lowercase letters, digits and '_', starting with a letter"
            )
        return v

    @model_validator(mode="after")
    def _shape(self) -> StepSpec:
        if self.type in ("agent", "parallel"):
            if not self.agent:
                raise ValueError(f"step {self.key!r}: a {self.type} step needs 'agent'")
            parse_ref(self.agent)
        elif self.agent:
            raise ValueError(f"step {self.key!r}: only agent and parallel steps take 'agent'")
        if self.type == "parallel":
            if not isinstance(self.config.get("over"), str):
                raise ValueError(
                    f"step {self.key!r}: a parallel step needs config.over (a Jinja2 expression)"
                )
            unknown = set(self.config) - {"over", "as", "max_concurrency", "fail_fast"}
        elif self.type == "transform":
            if not isinstance(self.config.get("fn"), str):
                raise ValueError(f"step {self.key!r}: a transform step needs config.fn")
            unknown = set()  # the rest of config is passed to the function
        elif self.type == "approval":
            unknown = set(self.config) - {"message", "approvers", "timeout_s", "on_timeout", "on_reject"}
            approvers = self.config.get("approvers", [])
            if not isinstance(approvers, list) or not all(isinstance(a, str) and a for a in approvers):
                raise ValueError(f"step {self.key!r}: config.approvers must be a list of names")
            timeout = self.config.get("timeout_s")
            if timeout is not None and (not isinstance(timeout, int) or timeout <= 0):
                raise ValueError(f"step {self.key!r}: config.timeout_s must be a positive whole number")
            if self.config.get("on_timeout", "reject") not in ("reject", "approve"):
                raise ValueError(f"step {self.key!r}: config.on_timeout must be reject or approve")
            if self.config.get("on_reject", "fail") not in ("fail", "continue"):
                raise ValueError(f"step {self.key!r}: config.on_reject must be fail or continue")
            if self.retry.max_attempts != 1 or self.output_schema is not None or self.input_template:
                raise ValueError(
                    f"step {self.key!r}: approval steps take no retry, output_schema or input_template"
                )
        else:
            unknown = set(self.config)
        if unknown:
            raise ValueError(f"step {self.key!r}: unknown config keys {sorted(unknown)}")
        if self.key in self.depends_on:
            raise ValueError(f"step {self.key!r} depends on itself")
        return self


class PipelineSpec(_Spec):
    name: str
    description: str | None = None
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    output: str | None = Field(
        default=None, description="Jinja2 expression for the run's output; default: outputs of the last steps"
    )
    max_concurrency: int = Field(default=4, ge=1, le=64)
    steps: list[StepSpec] = Field(min_length=1)
    change_note: str | None = None

    @field_validator("input_schema", mode="before")
    @classmethod
    def _schema(cls, v: Any) -> Any:
        return _schema_of(v)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        check_name("pipeline", v)
        return v

    @model_validator(mode="after")
    def _graph(self) -> PipelineSpec:
        keys = [st.key for st in self.steps]
        dupes = sorted({k for k in keys if keys.count(k) > 1})
        if dupes:
            raise ValueError(f"duplicate step keys: {dupes}")
        for st in self.steps:
            missing = [d for d in st.depends_on if d not in keys]
            if missing:
                raise ValueError(f"step {st.key!r} depends on unknown steps {missing}")
        cycle = find_cycle({st.key: st.depends_on for st in self.steps})
        if cycle:
            raise ValueError("steps form a cycle: " + " -> ".join(cycle))
        return self


def find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """A cycle in ``node -> dependencies``, as a path, or None."""
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(n: str) -> list[str] | None:
        state[n] = 1
        stack.append(n)
        for d in graph.get(n, []):
            if state.get(d) == 1:
                return [*stack[stack.index(d) :], d]
            if d not in state and (found := visit(d)):
                return found
        stack.pop()
        state[n] = 2
        return None

    for node in graph:
        if node not in state and (found := visit(node)):
            return found
    return None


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
    "PipelineSpec",
    "PromptSpec",
    "RetrySpec",
    "SessionOptions",
    "SkillSpec",
    "StepSpec",
    "SubAgentRef",
    "ToolSpec",
]
