"""Read models returned by services. Plain frozen dataclasses, safe to log and serialise."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class ApplicationInfo:
    id: uuid.UUID
    name: str
    display_name: str | None
    description: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PromptVersionInfo:
    prompt: str
    version: int
    id: uuid.UUID
    template: str
    variables_schema: dict[str, Any]
    system_message_mode: str
    content_hash: str
    created_at: datetime
    created: bool = True
    """False when an identical version already existed and was returned instead."""
    labels: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SkillVersionInfo:
    skill: str
    version: int
    id: uuid.UUID
    content_hash: str
    files: tuple[str, ...]
    created_at: datetime
    created: bool = True
    labels: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ToolInfo:
    name: str
    kind: str
    description: str | None
    enabled: bool
    registry_key: str | None


@dataclass(frozen=True, slots=True)
class SubAgentInfo:
    agent: str
    pinned_version: int | None
    label: str | None
    infer: bool
    description_override: str | None


@dataclass(frozen=True, slots=True)
class McpBindingInfo:
    server: str
    tools: tuple[str, ...]
    required: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AgentVersionInfo:
    agent: str
    version: int
    id: uuid.UUID
    status: str
    description: str
    model: str
    reasoning_effort: str | None
    prompt_ref: str
    prompt: str
    prompt_version: int
    tools: tuple[str, ...]
    skills: tuple[tuple[str, int], ...]
    subagents: tuple[SubAgentInfo, ...]
    output_schema: dict[str, Any] | None
    content_hash: str | None
    created_at: datetime
    published_at: datetime | None
    labels: tuple[str, ...] = ()
    mcp: tuple[McpBindingInfo, ...] = ()
    reused: bool = False
    """True when publish found an identical published version and returned it."""


@dataclass(frozen=True, slots=True)
class AgentSummary:
    name: str
    description: str
    latest_version: int | None
    latest_status: str | None
    labels: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LabelMove:
    entity: str
    name: str
    label: str
    from_version: int | None
    to_version: int
    moved_at: datetime
    moved_by: str | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class StepInfo:
    key: str
    type: str
    agent: str | None
    depends_on: tuple[str, ...]
    when: str | None
    input_template: str
    vars: dict[str, str]
    output_schema: dict[str, Any] | None
    config: dict[str, Any]
    retry: dict[str, Any]
    entry_agent: str | None = None
    timeout_s: int | None = None


@dataclass(frozen=True, slots=True)
class PipelineVersionInfo:
    pipeline: str
    version: int
    id: uuid.UUID
    status: str
    description: str | None
    input_schema: dict[str, Any]
    output: str | None
    max_concurrency: int
    steps: tuple[StepInfo, ...]
    content_hash: str | None
    created_at: datetime
    published_at: datetime | None
    labels: tuple[str, ...] = ()
    reused: bool = False


@dataclass(frozen=True, slots=True)
class PipelineSummary:
    name: str
    description: str | None
    latest_version: int | None
    latest_status: str | None
    labels: dict[str, int] = field(default_factory=dict)
