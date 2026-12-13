"""Skills: a SKILL.md plus supporting files, versioned like prompts."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotFoundError, ValidationFailedError
from cam.hashing import bytes_hash, content_hash
from cam.refs import check_label, parse_ref
from cam.services._common import application_id, next_version, record_label_move
from cam.specs import SkillSpec
from cam.views import SkillVersionInfo

MAX_FILE_BYTES = 1_000_000


def front_matter(skill_md: str) -> dict[str, Any]:
    """Parse the YAML front matter of a SKILL.md. Empty dict when there is none."""
    text = skill_md.lstrip("﻿")
    if not text.startswith("---"):
        return {}
    parts = text.split("\n---", 1)
    if len(parts) != 2:
        return {}
    try:
        data = yaml.safe_load(parts[0][3:])
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def skill_problems(spec: SkillSpec) -> list[str]:
    meta = front_matter(spec.skill_md)
    problems = []
    if not meta:
        problems.append("SKILL.md must start with YAML front matter between '---' lines")
    else:
        if not meta.get("name"):
            problems.append("SKILL.md front matter needs 'name'")
        elif meta["name"] != spec.name:
            problems.append(f"SKILL.md name {meta['name']!r} does not match skill name {spec.name!r}")
        if not meta.get("description"):
            problems.append("SKILL.md front matter needs 'description'")
    for path, data in spec.files.items():
        if len(data) > MAX_FILE_BYTES:
            problems.append(f"file {path!r} is larger than {MAX_FILE_BYTES} bytes")
    return problems


def skill_hash(spec: SkillSpec) -> str:
    return content_hash(
        {"skill_md": spec.skill_md, "files": {p: bytes_hash(d) for p, d in sorted(spec.files.items())}}
    )


def spec_from_dir(path: str | Path, name: str | None = None) -> SkillSpec:
    """Build a SkillSpec from a folder holding SKILL.md and optional supporting files."""
    root = Path(path)
    skill_md_path = root / "SKILL.md"
    if not skill_md_path.is_file():
        raise ValidationFailedError(f"skill folder {str(root)!r}", ["SKILL.md not found"])
    skill_md = skill_md_path.read_text(encoding="utf-8")
    files: dict[str, bytes] = {}
    for f in sorted(root.rglob("*")):
        rel = f.relative_to(root).as_posix()
        if not f.is_file() or rel == "SKILL.md" or any(part.startswith(".") for part in rel.split("/")):
            continue
        files[rel] = f.read_bytes()
    meta = front_matter(skill_md)
    return SkillSpec(
        name=name or str(meta.get("name") or root.name),
        skill_md=skill_md,
        files=files,
        description=meta.get("description"),
    )


async def resolve_skill_version(
    s: AsyncSession, app_id: uuid.UUID, ref_text: str
) -> tuple[m.Skill, m.SkillVersion]:
    ref = parse_ref(ref_text)
    skill = await s.scalar(select(m.Skill).where(m.Skill.application_id == app_id, m.Skill.name == ref.name))
    if skill is None:
        raise NotFoundError("skill", ref.name)
    if ref.version is not None:
        sv = await s.scalar(
            select(m.SkillVersion).where(
                m.SkillVersion.skill_id == skill.id, m.SkillVersion.version == ref.version
            )
        )
        if sv is None:
            raise NotFoundError("skill version", str(ref))
        return skill, sv
    sv = await s.scalar(
        select(m.SkillVersion)
        .join(m.SkillLabel, m.SkillLabel.skill_version_id == m.SkillVersion.id)
        .where(m.SkillLabel.skill_id == skill.id, m.SkillLabel.label == ref.label)
    )
    if sv is None:
        raise NotFoundError("skill label", str(ref), f"skill {ref.name!r} has no label {ref.label!r}")
    return skill, sv


async def _labels(s: AsyncSession, skill_id: uuid.UUID) -> dict[uuid.UUID, list[str]]:
    rows = await s.execute(
        select(m.SkillLabel.skill_version_id, m.SkillLabel.label).where(m.SkillLabel.skill_id == skill_id)
    )
    out: dict[uuid.UUID, list[str]] = {}
    for vid, label in rows:
        out.setdefault(vid, []).append(label)
    return out


def _info(name: str, sv: m.SkillVersion, *, created: bool, labels: list[str]) -> SkillVersionInfo:
    return SkillVersionInfo(
        skill=name,
        version=sv.version,
        id=sv.id,
        content_hash=sv.content_hash,
        files=tuple(sorted(f.path for f in sv.files)),
        created_at=sv.created_at,
        created=created,
        labels=tuple(sorted(labels)),
    )


class SkillService:
    def __init__(self, db: Database, application: str) -> None:
        self._db = db
        self._app = application

    async def new_version(self, spec: SkillSpec, *, actor: str | None = None) -> SkillVersionInfo:
        problems = skill_problems(spec)
        if problems:
            raise ValidationFailedError(f"skill {spec.name!r}", problems)
        digest = skill_hash(spec)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            await s.execute(
                insert(m.Skill)
                .values(application_id=app_id, name=spec.name, description=spec.description)
                .on_conflict_do_nothing(index_elements=["application_id", "name"])
            )
            skill = await s.scalar(
                select(m.Skill)
                .where(m.Skill.application_id == app_id, m.Skill.name == spec.name)
                .with_for_update()
            )
            assert skill is not None
            if spec.description is not None and skill.description != spec.description:
                skill.description = spec.description
            labels = await _labels(s, skill.id)
            same = await s.scalar(
                select(m.SkillVersion).where(
                    m.SkillVersion.skill_id == skill.id, m.SkillVersion.content_hash == digest
                )
            )
            if same is not None:
                return _info(spec.name, same, created=False, labels=labels.get(same.id, []))
            sv = m.SkillVersion(
                skill_id=skill.id,
                version=await next_version(s, m.SkillVersion.version, m.SkillVersion.skill_id, skill.id),
                skill_md=spec.skill_md,
                content_hash=digest,
                change_note=spec.change_note,
                created_by=actor,
                files=[
                    m.SkillFile(path=p, content=d, sha256=bytes_hash(d))
                    for p, d in sorted(spec.files.items())
                ],
            )
            s.add(sv)
            await s.flush()
            return _info(spec.name, sv, created=True, labels=[])

    async def new_version_from_dir(
        self, path: str | Path, *, name: str | None = None, actor: str | None = None
    ) -> SkillVersionInfo:
        return await self.new_version(spec_from_dir(path, name), actor=actor)

    async def set_label(
        self, name: str, label: str, *, version: int, actor: str | None = None, reason: str | None = None
    ) -> None:
        check_label(label)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            skill, sv = await resolve_skill_version(s, app_id, f"{name}:{version}")
            current = await s.scalar(
                select(m.SkillLabel)
                .where(m.SkillLabel.skill_id == skill.id, m.SkillLabel.label == label)
                .with_for_update()
            )
            previous = current.skill_version_id if current else None
            if current is None:
                s.add(m.SkillLabel(skill_id=skill.id, label=label, skill_version_id=sv.id))
            else:
                current.skill_version_id = sv.id
            await record_label_move(
                s,
                entity="skill",
                entity_id=skill.id,
                label=label,
                from_version_id=previous,
                to_version_id=sv.id,
                actor=actor,
                reason=reason,
            )

    async def get(self, ref: str) -> SkillVersionInfo:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            skill, sv = await resolve_skill_version(s, app_id, ref)
            labels = await _labels(s, skill.id)
            return _info(skill.name, sv, created=False, labels=labels.get(sv.id, []))

    async def export_dir(self, ref: str, target: str | Path) -> Path:
        """Write a skill version to ``target/<name>/`` and return that folder."""
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            skill, sv = await resolve_skill_version(s, app_id, ref)
            out = Path(target) / skill.name
            out.mkdir(parents=True, exist_ok=True)
            (out / "SKILL.md").write_text(sv.skill_md, encoding="utf-8")
            for f in sv.files:
                dest = out / f.path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(f.content)
            return out

    async def list(self) -> list[str]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            rows = await s.scalars(
                select(m.Skill.name).where(m.Skill.application_id == app_id).order_by(m.Skill.name)
            )
            return list(rows)
