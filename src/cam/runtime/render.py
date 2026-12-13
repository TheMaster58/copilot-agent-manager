"""Render prompts for a run, and write skill versions to a local cache the SDK can read."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from sqlalchemy import select

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import ValidationFailedError
from cam.runtime.resolved import ResolvedAgent, ResolvedSkill
from cam.services._common import jinja


def _with_defaults(schema: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    out = dict(values)
    for name, prop in (schema.get("properties") or {}).items():
        if isinstance(prop, dict) and "default" in prop and name not in out:
            out[name] = prop["default"]
    return out


def render_prompt(agent: ResolvedAgent, variables: dict[str, Any], context: dict[str, Any]) -> str:
    values = _with_defaults(agent.variables_schema, variables)
    if agent.variables_schema:
        errors = sorted(
            Draft202012Validator(agent.variables_schema).iter_errors(values), key=lambda e: e.path
        )
        if errors:
            raise ValidationFailedError(
                f"variables for prompt {agent.prompt_name}:{agent.prompt_version}",
                [f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message}" for e in errors],
            )
    try:
        return jinja().from_string(agent.prompt_template).render(**values, run=context)
    except Exception as exc:
        raise ValidationFailedError(
            f"prompt {agent.prompt_name}:{agent.prompt_version}", [f"render failed: {exc}"]
        ) from exc


def render_all(root: ResolvedAgent, variables: dict[str, Any], context: dict[str, Any]) -> dict[str, str]:
    """``{agent name: system prompt}`` for the root and every child."""
    return {a.name: render_prompt(a, variables, context) for a in root.all_agents()}


def default_cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "cam"


class SkillMaterializer:
    """Writes each skill version once to ``<cache>/skills/<content_hash>/<name>/`` (atomic rename).

    Folders are named by content hash, so they never change and concurrent runs can share them.
    """

    def __init__(self, db: Database, cache_dir: str | Path | None = None) -> None:
        self._db = db
        self._root = Path(cache_dir) if cache_dir else default_cache_dir()

    async def directories(self, skills: list[ResolvedSkill]) -> list[str]:
        out: list[str] = []
        for skill in skills:
            parent = self._root / "skills" / skill.content_hash
            if not await asyncio.to_thread((parent / skill.name / "SKILL.md").is_file):
                async with self._db.transaction() as s:
                    sv = await s.scalar(select(m.SkillVersion).where(m.SkillVersion.id == skill.version_id))
                    assert sv is not None
                    skill_md, files = sv.skill_md, [(f.path, f.content) for f in sv.files]
                await asyncio.to_thread(_write_skill, parent, skill.name, skill_md, files)
            if str(parent) not in out:
                out.append(str(parent))
        return out


def _write_skill(parent: Path, name: str, skill_md: str, files: list[tuple[str, bytes]]) -> None:
    parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=parent))
    try:
        (tmp / "SKILL.md").write_text(skill_md, encoding="utf-8")
        for rel, data in files:
            dest = tmp / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        try:
            tmp.rename(parent / name)
        except OSError:
            pass  # another run wrote it first; identical content by construction
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
