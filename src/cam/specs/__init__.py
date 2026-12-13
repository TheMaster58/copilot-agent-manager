"""Public input models. Everything a caller passes to cam is one of these."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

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


class AgentSpec(_Spec):
    name: str
    description: str = Field(min_length=1, description="The SDK picks sub-agents by this text")
    model: str = Field(min_length=1)
    prompt: str = Field(description="Prompt ref: name, name@label or name:version")
    display_name: str | None = None
    reasoning_effort: str | None = None
    tools: list[str] = Field(default_factory=list)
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
    "ApplicationSpec",
    "PermissionPolicy",
    "PromptSpec",
    "SessionOptions",
    "SkillSpec",
    "SubAgentRef",
    "ToolSpec",
]
