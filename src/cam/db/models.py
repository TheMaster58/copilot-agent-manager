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
from sqlalchemy.dialects.postgresql import ENUM, JSONB, UUID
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
