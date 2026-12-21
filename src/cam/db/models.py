"""SQLAlchemy ORM models. Private to ``cam.db``; the schema itself is owned by migrations."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, ENUM, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from cam.settings import SCHEMA

VERSION_STATUS = ENUM(
    "draft", "published", "deprecated", name="version_status", schema=SCHEMA, create_type=False
)
TOOL_KIND = ENUM("custom", "builtin", name="tool_kind", schema=SCHEMA, create_type=False)


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()"))


def _now() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=text("now()"))


class Base(DeclarativeBase):
    metadata = MetaData(schema=SCHEMA)


class Application(Base):
    __tablename__ = "applications"
    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(Text, unique=True)
    display_name: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    pin_tool_schemas: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = _now()
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# Prompts ---------------------------------------------------------------------
class Prompt(Base):
    __tablename__ = "prompts"
    id: Mapped[uuid.UUID] = _uuid_pk()
    application_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()


class PromptVersion(Base):
    __tablename__ = "prompt_versions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    template: Mapped[str] = mapped_column(Text)
    variables_schema: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    system_message_mode: Mapped[str] = mapped_column(Text, server_default=text("'replace'"))
    content_hash: Mapped[str] = mapped_column(String(64))
    change_note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()


class PromptLabel(Base):
    __tablename__ = "prompt_labels"
    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id"), primary_key=True)
    label: Mapped[str] = mapped_column(Text, primary_key=True)
    prompt_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    updated_at: Mapped[datetime] = _now()


# Skills ----------------------------------------------------------------------
class Skill(Base):
    __tablename__ = "skills"
    id: Mapped[uuid.UUID] = _uuid_pk()
    application_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()


class SkillVersion(Base):
    __tablename__ = "skill_versions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    skill_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("skills.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    skill_md: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    change_note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    files: Mapped[list[SkillFile]] = relationship(lazy="selectin", cascade="all, delete-orphan")


class SkillFile(Base):
    __tablename__ = "skill_files"
    skill_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("skill_versions.id", ondelete="CASCADE"), primary_key=True
    )
    path: Mapped[str] = mapped_column(Text, primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    sha256: Mapped[str] = mapped_column(String(64))


class SkillLabel(Base):
    __tablename__ = "skill_labels"
    skill_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("skills.id"), primary_key=True)
    label: Mapped[str] = mapped_column(Text, primary_key=True)
    skill_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    updated_at: Mapped[datetime] = _now()


# Tools -----------------------------------------------------------------------
class Tool(Base):
    __tablename__ = "tools"
    id: Mapped[uuid.UUID] = _uuid_pk()
    application_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(TOOL_KIND)
    description: Mapped[str | None] = mapped_column(Text)
    parameters_schema: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    registry_key: Mapped[str | None] = mapped_column(Text)
    skip_permission: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    overrides_built_in: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    defer: Mapped[str] = mapped_column(Text, server_default=text("'auto'"))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    updated_at: Mapped[datetime] = _now()


# Agents ----------------------------------------------------------------------
class Agent(Base):
    __tablename__ = "agents"
    id: Mapped[uuid.UUID] = _uuid_pk()
    application_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentVersion(Base):
    __tablename__ = "agent_versions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(VERSION_STATUS, server_default=text("'draft'"))
    description: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    reasoning_effort: Mapped[str | None] = mapped_column(Text)
    prompt_ref: Mapped[str] = mapped_column(Text)
    prompt_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompt_versions.id"))
    output_schema: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    session_options: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    permission_policy: Mapped[dict[str, Any]] = mapped_column(JSONB)
    provider_ref: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    change_note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    tools: Mapped[list[AgentVersionTool]] = relationship(lazy="selectin", cascade="all, delete-orphan")
    skills: Mapped[list[AgentVersionSkill]] = relationship(lazy="selectin", cascade="all, delete-orphan")
    subagents: Mapped[list[AgentVersionSubagent]] = relationship(
        lazy="selectin",
        cascade="all, delete-orphan",
        foreign_keys="AgentVersionSubagent.parent_version_id",
        order_by="AgentVersionSubagent.position",
    )
    mcp_servers: Mapped[list[AgentVersionMcpServer]] = relationship(
        lazy="selectin", cascade="all, delete-orphan"
    )


class AgentVersionTool(Base):
    __tablename__ = "agent_version_tools"
    agent_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_versions.id", ondelete="CASCADE"), primary_key=True
    )
    tool_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tools.id"), primary_key=True)
    tool: Mapped[Tool] = relationship(lazy="joined")


class AgentVersionSkill(Base):
    __tablename__ = "agent_version_skills"
    agent_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_versions.id", ondelete="CASCADE"), primary_key=True
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("skills.id"), primary_key=True)
    skill_ref: Mapped[str] = mapped_column(Text)
    skill_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("skill_versions.id"))
    skill: Mapped[Skill] = relationship(lazy="joined")


class AgentVersionSubagent(Base):
    __tablename__ = "agent_version_subagents"
    parent_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_versions.id", ondelete="CASCADE"), primary_key=True
    )
    child_agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agents.id"), primary_key=True)
    child_version_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_versions.id"))
    child_label: Mapped[str | None] = mapped_column(Text)
    infer: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    description_override: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    child_agent: Mapped[Agent] = relationship(lazy="joined", foreign_keys=[child_agent_id])


class AgentLabel(Base):
    __tablename__ = "agent_labels"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agent_version_id", "agent_id"], ["agent_versions.id", "agent_versions.agent_id"]
        ),
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agents.id"), primary_key=True)
    label: Mapped[str] = mapped_column(Text, primary_key=True)
    agent_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    updated_at: Mapped[datetime] = _now()


class LabelHistory(Base):
    __tablename__ = "label_history"
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    entity: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    label: Mapped[str] = mapped_column(Text)
    from_version_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    to_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    moved_by: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    moved_at: Mapped[datetime] = _now()


# Phase 2: roles, MCP, grants, credentials -------------------------------------
MCP_TRANSPORT = ENUM("local", "http", name="mcp_transport", schema=SCHEMA, create_type=False)
MCP_TOOL_STATUS = ENUM("active", "removed", name="mcp_tool_status", schema=SCHEMA, create_type=False)
GRANT_MODE = ENUM("explicit", "read_only", "all", name="grant_mode", schema=SCHEMA, create_type=False)
CREDENTIAL_KIND = ENUM(
    "bearer", "api_key", "basic", "env", "oauth2_client_credentials", "oauth2_refresh_token",
    name="credential_kind", schema=SCHEMA, create_type=False,
)  # fmt: skip
CAM_ROLE = ENUM("platform_admin", "app_owner", name="cam_role", schema=SCHEMA, create_type=False)


class RoleBinding(Base):
    __tablename__ = "role_bindings"
    __mapper_args__ = {"primary_key": ["principal", "role", "application_id"]}
    principal: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(CAM_ROLE)
    application_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE")
    )
    granted_by: Mapped[str | None] = mapped_column(Text)
    granted_at: Mapped[datetime] = _now()


class McpServer(Base):
    __tablename__ = "mcp_servers"
    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(Text, unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    transport: Mapped[str] = mapped_column(MCP_TRANSPORT)
    command: Mapped[str | None] = mapped_column(Text)
    args: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'"))
    cwd: Mapped[str | None] = mapped_column(Text)
    env: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'"))
    url: Mapped[str | None] = mapped_column(Text)
    headers: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'"))
    requires_auth: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    timeout_ms: Mapped[int] = mapped_column(Integer, server_default=text("30000"))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    config_hash: Mapped[str] = mapped_column(String(64))
    last_discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_discovery_error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class McpServerTool(Base):
    __tablename__ = "mcp_server_tools"
    id: Mapped[uuid.UUID] = _uuid_pk()
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("mcp_servers.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    input_schema: Mapped[dict[str, Any]] = mapped_column(JSONB)
    output_schema: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    annotations: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    schema_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(MCP_TOOL_STATUS, server_default=text("'active'"))
    first_seen_at: Mapped[datetime] = _now()
    last_seen_at: Mapped[datetime] = _now()
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class McpDiscoveryRun(Base):
    __tablename__ = "mcp_discovery_runs"
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("mcp_servers.id", ondelete="CASCADE"))
    auth_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    status: Mapped[str] = mapped_column(Text)
    added: Mapped[list[str]] = mapped_column(ARRAY(Text))
    removed: Mapped[list[str]] = mapped_column(ARRAY(Text))
    changed: Mapped[list[str]] = mapped_column(ARRAY(Text))
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    actor: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime] = _now()


class ApplicationMcpServer(Base):
    __tablename__ = "application_mcp_servers"
    application_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), primary_key=True
    )
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    mode: Mapped[str] = mapped_column(GRANT_MODE, server_default=text("'explicit'"))
    ceiling_mode: Mapped[str] = mapped_column(GRANT_MODE, server_default=text("'explicit'"))
    owner_can_bind_credentials: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    new_tools: Mapped[str] = mapped_column(Text, server_default=text("'auto'"))
    made_available_by: Mapped[str | None] = mapped_column(Text)
    granted_at: Mapped[datetime] = _now()


class ApplicationMcpTool(Base):
    __tablename__ = "application_mcp_tools"
    __table_args__ = (
        ForeignKeyConstraint(
            ["application_id", "mcp_server_id"],
            ["application_mcp_servers.application_id", "application_mcp_servers.mcp_server_id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tool_name: Mapped[str] = mapped_column(Text, primary_key=True)
    allowed: Mapped[bool] = mapped_column(Boolean)
    set_by_admin: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    note: Mapped[str | None] = mapped_column(Text)
    granted_by: Mapped[str | None] = mapped_column(Text)
    granted_at: Mapped[datetime] = _now()


class ApplicationToolReview(Base):
    """The schema an application approved for a tool; a tool whose schema differs is held."""

    __tablename__ = "application_tool_reviews"
    __table_args__ = (
        ForeignKeyConstraint(
            ["application_id", "mcp_server_id"],
            ["application_mcp_servers.application_id", "application_mcp_servers.mcp_server_id"],
            ondelete="CASCADE",
        ),
    )
    application_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tool_name: Mapped[str] = mapped_column(Text, primary_key=True)
    approved_schema_hash: Mapped[str] = mapped_column(String(64))
    approved_by: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[datetime] = _now()


class GrantHistory(Base):
    __tablename__ = "grant_history"
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    application_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    tool_name: Mapped[str | None] = mapped_column(Text)
    change: Mapped[dict[str, Any]] = mapped_column(JSONB)
    changed_by: Mapped[str | None] = mapped_column(Text)
    changed_at: Mapped[datetime] = _now()


class Credential(Base):
    __tablename__ = "credentials"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(CREDENTIAL_KIND)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    wrapped_dek: Mapped[bytes] = mapped_column(LargeBinary)
    kek_id: Mapped[str] = mapped_column(Text)
    enc_alg: Mapped[str] = mapped_column(Text, server_default=text("'AES-256-GCM'"))
    public_meta: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    fingerprint: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    owner_application_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE")
    )
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class McpServerAuth(Base):
    __tablename__ = "mcp_server_auth"
    id: Mapped[uuid.UUID] = _uuid_pk()
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("mcp_servers.id", ondelete="CASCADE"))
    application_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE")
    )
    tenant_id: Mapped[str | None] = mapped_column(Text)
    credential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("credentials.id"))
    injection: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()


class CopilotAuth(Base):
    __tablename__ = "copilot_auth"
    id: Mapped[uuid.UUID] = _uuid_pk()
    application_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"))
    tenant_id: Mapped[str | None] = mapped_column(Text)
    credential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("credentials.id"))
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()


class CredentialEvent(Base):
    __tablename__ = "credential_events"
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    credential_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("credentials.id", ondelete="CASCADE"))
    event: Mapped[str] = mapped_column(Text)
    actor: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    at: Mapped[datetime] = _now()


class AgentVersionMcpServer(Base):
    __tablename__ = "agent_version_mcp_servers"
    agent_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_versions.id", ondelete="CASCADE"), primary_key=True
    )
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("mcp_servers.id"), primary_key=True)
    server: Mapped[McpServer] = relationship(lazy="joined")
    tools: Mapped[list[AgentVersionMcpTool]] = relationship(
        lazy="selectin", cascade="all, delete-orphan", order_by="AgentVersionMcpTool.tool_name"
    )


class AgentVersionMcpTool(Base):
    __tablename__ = "agent_version_mcp_tools"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agent_version_id", "mcp_server_id"],
            ["agent_version_mcp_servers.agent_version_id", "agent_version_mcp_servers.mcp_server_id"],
            ondelete="CASCADE",
        ),
    )
    agent_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tool_name: Mapped[str] = mapped_column(Text, primary_key=True)
    required: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


# Phase 3: runs -------------------------------------------------------------------
RUN_STATUS = ENUM(
    "pending", "running", "waiting", "succeeded", "failed", "cancelled",
    name="run_status", schema=SCHEMA, create_type=False,
)  # fmt: skip


class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    application_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"))
    agent_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_versions.id"))
    step_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("step_runs.id", ondelete="SET NULL"))
    step_item: Mapped[int | None] = mapped_column(Integer)
    sdk_session_id: Mapped[str] = mapped_column(Text, unique=True)
    status: Mapped[str] = mapped_column(RUN_STATUS, server_default=text("'running'"))
    tenant_id: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str | None] = mapped_column(Text)
    input: Mapped[str] = mapped_column(Text)
    vars: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    resolved_spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    output_text: Mapped[str | None] = mapped_column(Text)
    output_json: Mapped[Any | None] = mapped_column(JSONB)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    total_tool_calls: Mapped[int | None] = mapped_column(Integer)
    subagent_runs: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RunEvent(Base):
    __tablename__ = "run_events"
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), primary_key=True
    )
    agent_run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    seq: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(Text)
    sdk_agent_id: Mapped[str | None] = mapped_column(Text)
    agent_name: Mapped[str | None] = mapped_column(Text)
    tool_call_id: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


STEP_TYPE = ENUM(
    "agent", "parallel", "transform", "router", "approval", name="step_type", schema=SCHEMA, create_type=False
)
STEP_STATUS = ENUM(
    "running", "waiting", "succeeded", "failed", "skipped", "cancelled",
    name="step_status", schema=SCHEMA, create_type=False,
)  # fmt: skip


class Pipeline(Base):
    __tablename__ = "pipelines"
    id: Mapped[uuid.UUID] = _uuid_pk()
    application_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PipelineVersion(Base):
    __tablename__ = "pipeline_versions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    pipeline_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pipelines.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(VERSION_STATUS, server_default=text("'draft'"))
    description: Mapped[str | None] = mapped_column(Text)
    input_schema: Mapped[dict[str, Any]] = mapped_column(JSONB)
    output_expr: Mapped[str | None] = mapped_column(Text)
    max_concurrency: Mapped[int] = mapped_column(SmallInteger, server_default=text("4"))
    content_hash: Mapped[str | None] = mapped_column(String(64))
    change_note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    steps: Mapped[list[PipelineStep]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="PipelineStep.position"
    )


class PipelineStep(Base):
    __tablename__ = "pipeline_steps"
    pipeline_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pipeline_versions.id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger)
    type: Mapped[str] = mapped_column(STEP_TYPE)
    agent_ref: Mapped[str | None] = mapped_column(Text)
    entry_agent: Mapped[str | None] = mapped_column(Text)
    input_template: Mapped[str] = mapped_column(Text, server_default=text("''"))
    vars: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'"))
    output_schema: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    depends_on: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    when_expr: Mapped[str | None] = mapped_column(Text)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    retry: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    timeout_s: Mapped[int | None] = mapped_column(Integer)


class PipelineLabel(Base):
    __tablename__ = "pipeline_labels"
    __table_args__ = (
        ForeignKeyConstraint(
            ["pipeline_version_id", "pipeline_id"], ["pipeline_versions.id", "pipeline_versions.pipeline_id"]
        ),
    )
    pipeline_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pipelines.id"), primary_key=True)
    label: Mapped[str] = mapped_column(Text, primary_key=True)
    pipeline_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    updated_at: Mapped[datetime] = _now()


class PipelineRun(Base):
    __tablename__ = "pipeline_runs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    application_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"))
    pipeline_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pipeline_versions.id"))
    status: Mapped[str] = mapped_column(RUN_STATUS, server_default=text("'pending'"))
    input: Mapped[Any] = mapped_column(JSONB)
    output: Mapped[Any | None] = mapped_column(JSONB)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    correlation_id: Mapped[str | None] = mapped_column(Text)
    tenant_id: Mapped[str | None] = mapped_column(Text)
    requested_by: Mapped[str | None] = mapped_column(Text)
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    wake_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_by: Mapped[str | None] = mapped_column(Text)
    claims: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StepRun(Base):
    __tablename__ = "step_runs"
    id: Mapped[uuid.UUID] = _uuid_pk()
    pipeline_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pipeline_runs.id", ondelete="CASCADE"))
    step_key: Mapped[str] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    status: Mapped[str] = mapped_column(STEP_STATUS)
    input: Mapped[Any | None] = mapped_column(JSONB)
    output: Mapped[Any | None] = mapped_column(JSONB)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    decided_by: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
