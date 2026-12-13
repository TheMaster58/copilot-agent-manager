"""Prompts: Jinja2 templates with immutable versions and movable labels."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import AlreadyExistsError, NotFoundError, ValidationFailedError
from cam.hashing import content_hash
from cam.refs import check_label, parse_ref
from cam.services._common import application_id, jinja, next_version, record_label_move, template_problems
from cam.specs import PromptSpec
from cam.views import PromptVersionInfo


def prompt_hash(spec: PromptSpec) -> str:
    return content_hash(
        {
            "template": spec.template,
            "variables_schema": spec.variables_schema,
            "system_message_mode": spec.system_message_mode,
        }
    )


async def resolve_prompt_version(
    s: AsyncSession, app_id: uuid.UUID, ref_text: str
) -> tuple[m.Prompt, m.PromptVersion]:
    ref = parse_ref(ref_text)
    prompt = await s.scalar(
        select(m.Prompt).where(m.Prompt.application_id == app_id, m.Prompt.name == ref.name)
    )
    if prompt is None:
        raise NotFoundError("prompt", ref.name)
    if ref.version is not None:
        pv = await s.scalar(
            select(m.PromptVersion).where(
                m.PromptVersion.prompt_id == prompt.id, m.PromptVersion.version == ref.version
            )
        )
        if pv is None:
            raise NotFoundError("prompt version", str(ref))
        return prompt, pv
    pv = await s.scalar(
        select(m.PromptVersion)
        .join(m.PromptLabel, m.PromptLabel.prompt_version_id == m.PromptVersion.id)
        .where(m.PromptLabel.prompt_id == prompt.id, m.PromptLabel.label == ref.label)
    )
    if pv is None:
        raise NotFoundError("prompt label", str(ref), f"prompt {ref.name!r} has no label {ref.label!r}")
    return prompt, pv


async def _labels_by_version(s: AsyncSession, prompt_id: uuid.UUID) -> dict[uuid.UUID, list[str]]:
    rows = await s.execute(
        select(m.PromptLabel.prompt_version_id, m.PromptLabel.label).where(
            m.PromptLabel.prompt_id == prompt_id
        )
    )
    out: dict[uuid.UUID, list[str]] = {}
    for vid, label in rows:
        out.setdefault(vid, []).append(label)
    return out


def _info(name: str, pv: m.PromptVersion, *, created: bool, labels: list[str]) -> PromptVersionInfo:
    return PromptVersionInfo(
        prompt=name,
        version=pv.version,
        id=pv.id,
        template=pv.template,
        variables_schema=pv.variables_schema,
        system_message_mode=pv.system_message_mode,
        content_hash=pv.content_hash,
        created_at=pv.created_at,
        created=created,
        labels=tuple(sorted(labels)),
    )


class PromptService:
    def __init__(self, db: Database, application: str) -> None:
        self._db = db
        self._app = application

    async def create(self, spec: PromptSpec, *, actor: str | None = None) -> PromptVersionInfo:
        """Create a new prompt with version 1. Fails if the prompt exists."""
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            exists = await s.scalar(
                select(m.Prompt.id).where(m.Prompt.application_id == app_id, m.Prompt.name == spec.name)
            )
            if exists is not None:
                raise AlreadyExistsError("prompt", spec.name)
        return await self.new_version(spec, actor=actor)

    async def new_version(self, spec: PromptSpec, *, actor: str | None = None) -> PromptVersionInfo:
        """Add a version (creating the prompt if needed). An identical version is returned unchanged."""
        problems = template_problems(spec.template, spec.variables_schema)
        if problems:
            raise ValidationFailedError(f"prompt {spec.name!r}", problems)
        digest = prompt_hash(spec)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            await s.execute(
                insert(m.Prompt)
                .values(application_id=app_id, name=spec.name, description=spec.description)
                .on_conflict_do_nothing(index_elements=["application_id", "name"])
            )
            prompt = await s.scalar(
                select(m.Prompt)
                .where(m.Prompt.application_id == app_id, m.Prompt.name == spec.name)
                .with_for_update()
            )
            assert prompt is not None
            if spec.description is not None and prompt.description != spec.description:
                prompt.description = spec.description
            same = await s.scalar(
                select(m.PromptVersion).where(
                    m.PromptVersion.prompt_id == prompt.id, m.PromptVersion.content_hash == digest
                )
            )
            labels = await _labels_by_version(s, prompt.id)
            if same is not None:
                return _info(spec.name, same, created=False, labels=labels.get(same.id, []))
            pv = m.PromptVersion(
                prompt_id=prompt.id,
                version=await next_version(s, m.PromptVersion.version, m.PromptVersion.prompt_id, prompt.id),
                template=spec.template,
                variables_schema=spec.variables_schema,
                system_message_mode=spec.system_message_mode,
                content_hash=digest,
                change_note=spec.change_note,
                created_by=actor,
            )
            s.add(pv)
            await s.flush()
            await s.refresh(pv)
            return _info(spec.name, pv, created=True, labels=[])

    async def set_label(
        self, name: str, label: str, *, version: int, actor: str | None = None, reason: str | None = None
    ) -> None:
        check_label(label)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            prompt, pv = await resolve_prompt_version(s, app_id, f"{name}:{version}")
            current = await s.scalar(
                select(m.PromptLabel)
                .where(m.PromptLabel.prompt_id == prompt.id, m.PromptLabel.label == label)
                .with_for_update()
            )
            previous = current.prompt_version_id if current else None
            if current is None:
                s.add(m.PromptLabel(prompt_id=prompt.id, label=label, prompt_version_id=pv.id))
            else:
                current.prompt_version_id = pv.id
            await record_label_move(
                s,
                entity="prompt",
                entity_id=prompt.id,
                label=label,
                from_version_id=previous,
                to_version_id=pv.id,
                actor=actor,
                reason=reason,
            )

    async def get(self, ref: str) -> PromptVersionInfo:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            prompt, pv = await resolve_prompt_version(s, app_id, ref)
            labels = await _labels_by_version(s, prompt.id)
            return _info(prompt.name, pv, created=False, labels=labels.get(pv.id, []))

    async def versions(self, name: str) -> list[PromptVersionInfo]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            prompt = await s.scalar(
                select(m.Prompt).where(m.Prompt.application_id == app_id, m.Prompt.name == name)
            )
            if prompt is None:
                raise NotFoundError("prompt", name)
            labels = await _labels_by_version(s, prompt.id)
            rows = await s.scalars(
                select(m.PromptVersion)
                .where(m.PromptVersion.prompt_id == prompt.id)
                .order_by(m.PromptVersion.version)
            )
            return [_info(name, r, created=False, labels=labels.get(r.id, [])) for r in rows]

    async def list(self) -> list[str]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            rows = await s.scalars(
                select(m.Prompt.name).where(m.Prompt.application_id == app_id).order_by(m.Prompt.name)
            )
            return list(rows)

    async def render(self, ref: str, variables: dict[str, Any] | None = None) -> str:
        info = await self.get(ref)
        return jinja().from_string(info.template).render(**(variables or {}))
