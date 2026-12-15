"""``cam apply``: bring the database in line with a YAML definition file.

Applying the same file twice changes nothing. Prompts and skills get a new version
only when their content changed; agents get a new version only when their
published definition would differ.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cam.errors import ValidationFailedError
from cam.manager import AgentManager
from cam.refs import check_label, parse_ref
from cam.registry.tools import ToolRegistry
from cam.services.skills import spec_from_dir
from cam.settings import CamSettings
from cam.specs import AgentSpec, ApplicationSpec, PipelineSpec, PromptSpec


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _labels(v: list[str]) -> list[str]:
    for label in v:
        check_label(label)
    return v


class PromptEntry(_Model):
    name: str
    template: str | None = None
    template_file: str | None = None
    variables_schema: dict[str, Any] = Field(default_factory=dict)
    system_message_mode: Literal["append", "replace", "customize"] = "replace"
    description: str | None = None
    labels: list[str] = Field(default_factory=list)

    @field_validator("labels")
    @classmethod
    def _check_labels(cls, v: list[str]) -> list[str]:
        return _labels(v)

    @model_validator(mode="after")
    def _one_source(self) -> PromptEntry:
        if (self.template is None) == (self.template_file is None):
            raise ValueError(f"prompt {self.name!r}: give exactly one of 'template' or 'template_file'")
        return self


class SkillEntry(_Model):
    path: str
    name: str | None = None
    labels: list[str] = Field(default_factory=list)

    @field_validator("labels")
    @classmethod
    def _check_labels(cls, v: list[str]) -> list[str]:
        return _labels(v)


class ToolsEntry(_Model):
    builtin: list[str] = Field(default_factory=list)


class AgentEntry(AgentSpec):
    labels: list[str] = Field(default_factory=list)

    @field_validator("labels")
    @classmethod
    def _check_labels(cls, v: list[str]) -> list[str]:
        return _labels(v)

    def spec(self) -> AgentSpec:
        return AgentSpec.model_validate(self.model_dump(exclude={"labels"}))


class PipelineEntry(PipelineSpec):
    labels: list[str] = Field(default_factory=lambda: ["prod"])

    @field_validator("labels")
    @classmethod
    def _check_labels(cls, v: list[str]) -> list[str]:
        return _labels(v)

    def spec(self) -> PipelineSpec:
        return PipelineSpec.model_validate(self.model_dump(exclude={"labels"}))


class CamFile(_Model):
    application: str
    display_name: str | None = None
    description: str | None = None
    tools: ToolsEntry = Field(default_factory=ToolsEntry)
    prompts: list[PromptEntry] = Field(default_factory=list)
    skills: list[SkillEntry] = Field(default_factory=list)
    agents: list[AgentEntry] = Field(default_factory=list)
    pipelines: list[PipelineEntry] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ApplyChange:
    kind: str
    name: str
    action: Literal["created", "new version", "unchanged", "label moved", "registered"]
    version: int | None = None
    detail: str = ""


@dataclass
class ApplyReport:
    application: str
    changes: list[ApplyChange] = field(default_factory=list)

    def add(self, *args: Any, **kwargs: Any) -> None:
        self.changes.append(ApplyChange(*args, **kwargs))

    @property
    def changed(self) -> bool:
        return any(c.action != "unchanged" for c in self.changes)


def load_file(path: str | Path) -> tuple[CamFile, Path]:
    p = Path(path)
    if p.is_dir():
        p = p / "cam.yaml"
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return CamFile.model_validate(data), p.parent


def _agent_order(agents: list[AgentEntry]) -> list[AgentEntry]:
    """Children before parents, so sub-agents are published first."""
    by_name = {a.name: a for a in agents}
    ordered: list[AgentEntry] = []
    state: dict[str, str] = {}

    def visit(a: AgentEntry, path: tuple[str, ...]) -> None:
        if state.get(a.name) == "done":
            return
        if state.get(a.name) == "visiting":
            raise ValidationFailedError("cam.yaml", [f"sub-agent cycle: {' -> '.join((*path, a.name))}"])
        state[a.name] = "visiting"
        for sub in a.subagents:
            child = by_name.get(parse_ref(sub.agent).name)
            if child is not None:
                visit(child, (*path, a.name))
        state[a.name] = "done"
        ordered.append(a)

    for a in agents:
        visit(a, ())
    return ordered


async def apply_definitions(
    path: str | Path,
    *,
    settings: CamSettings | None = None,
    registry: ToolRegistry | None = None,
    actor: str | None = None,
) -> ApplyReport:
    doc, base = load_file(path)
    report = ApplyReport(application=doc.application)
    async with AgentManager.from_settings(
        settings, application=doc.application, registry=registry or ToolRegistry(), create_application=True
    ) as am:
        if doc.display_name or doc.description:
            await am.applications.ensure(
                ApplicationSpec(
                    name=doc.application, display_name=doc.display_name, description=doc.description
                )
            )

        existing_tools = {t.name for t in await am.tools.list()}
        for t in await am.tools.register_builtins(doc.tools.builtin):
            if t.name not in existing_tools:
                report.add("tool", t.name, "registered", detail="builtin")

        for pe in doc.prompts:
            template = (
                pe.template if pe.template is not None else (base / str(pe.template_file)).read_text("utf-8")
            )
            info = await am.prompts.new_version(
                PromptSpec(
                    name=pe.name,
                    template=template,
                    variables_schema=pe.variables_schema,
                    system_message_mode=pe.system_message_mode,
                    description=pe.description,
                ),
                actor=actor,
            )
            report.add("prompt", pe.name, "new version" if info.created else "unchanged", info.version)
            for label in pe.labels:
                if label not in info.labels:
                    await am.prompts.set_label(
                        pe.name, label, version=info.version, actor=actor, reason="cam apply"
                    )
                    report.add("prompt", pe.name, "label moved", info.version, label)

        for se in doc.skills:
            sinfo = await am.skills.new_version(spec_from_dir(base / se.path, se.name), actor=actor)
            report.add("skill", sinfo.skill, "new version" if sinfo.created else "unchanged", sinfo.version)
            for label in se.labels:
                if label not in sinfo.labels:
                    await am.skills.set_label(
                        sinfo.skill, label, version=sinfo.version, actor=actor, reason="cam apply"
                    )
                    report.add("skill", sinfo.skill, "label moved", sinfo.version, label)

        for ae in _agent_order(doc.agents):
            await am.agents.save_draft(ae.spec(), actor=actor)
            published = await am.agents.publish(ae.name, actor=actor)
            report.add(
                "agent", ae.name, "unchanged" if published.reused else "new version", published.version
            )
            for label in ae.labels:
                if label not in published.labels:
                    await am.agents.set_label(
                        ae.name, label, version=published.version, actor=actor, reason="cam apply"
                    )
                    report.add("agent", ae.name, "label moved", published.version, label)

        for pl in doc.pipelines:
            await am.pipelines.save_draft(pl.spec())
            pinfo = await am.pipelines.publish(pl.name)
            report.add("pipeline", pl.name, "unchanged" if pinfo.reused else "new version", pinfo.version)
            for label in pl.labels:
                if label not in pinfo.labels:
                    await am.pipelines.set_label(pl.name, label, version=pinfo.version, reason="cam apply")
                    report.add("pipeline", pl.name, "label moved", pinfo.version, label)
    return report
