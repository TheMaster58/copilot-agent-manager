"""Helpers shared by the services."""

from __future__ import annotations

import uuid
from typing import Any

from jinja2 import StrictUndefined, TemplateSyntaxError, UndefinedError
from jinja2.sandbox import SandboxedEnvironment
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db import models as m
from cam.errors import NotFoundError

_JINJA = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False, keep_trailing_newline=True)


def jinja() -> SandboxedEnvironment:
    return _JINJA


def template_problems(template: str, variables_schema: dict[str, Any]) -> list[str]:
    """Compile the template and render it with schema defaults. Returns problems found."""
    try:
        compiled = _JINJA.from_string(template)
    except TemplateSyntaxError as exc:
        return [f"template syntax error on line {exc.lineno}: {exc.message}"]
    try:
        compiled.render(**sample_variables(variables_schema), run=RUN_CONTEXT_SAMPLE)
    except UndefinedError as exc:
        return [f"template uses a variable with no default in variables_schema: {exc.message}"]
    except Exception as exc:  # the sandbox may raise SecurityError or TypeError
        return [f"template failed to render: {exc}"]
    return []


RUN_CONTEXT_SAMPLE = {"id": "00000000-0000-0000-0000-000000000000", "tenant": None, "input": "example input"}
"""Prompts may use ``{{ run.id }}``, ``{{ run.tenant }}`` and ``{{ run.input }}``."""


def sample_variables(schema: dict[str, Any]) -> dict[str, Any]:
    """Defaults from a JSON Schema's top-level properties, or a placeholder per type."""
    placeholder = {
        "string": "example",
        "integer": 1,
        "number": 1.0,
        "boolean": True,
        "array": [],
        "object": {},
    }
    out: dict[str, Any] = {}
    for name, prop in (schema.get("properties") or {}).items():
        if not isinstance(prop, dict):
            continue
        if "default" in prop:
            out[name] = prop["default"]
        else:
            out[name] = placeholder.get(str(prop.get("type", "string")), "example")
    return out


async def application_id(session: AsyncSession, name: str) -> uuid.UUID:
    app_id = await session.scalar(
        select(m.Application.id).where(m.Application.name == name, m.Application.archived_at.is_(None))
    )
    if app_id is None:
        raise NotFoundError("application", name)
    return app_id


async def next_version(session: AsyncSession, column: Any, parent_col: Any, parent_id: uuid.UUID) -> int:
    current = await session.scalar(select(func.max(column)).where(parent_col == parent_id))
    return int(current or 0) + 1


async def record_label_move(
    session: AsyncSession,
    *,
    entity: str,
    entity_id: uuid.UUID,
    label: str,
    from_version_id: uuid.UUID | None,
    to_version_id: uuid.UUID,
    actor: str | None,
    reason: str | None,
) -> None:
    if from_version_id == to_version_id:
        return
    session.add(
        m.LabelHistory(
            entity=entity,
            entity_id=entity_id,
            label=label,
            from_version_id=from_version_id,
            to_version_id=to_version_id,
            moved_by=actor,
            reason=reason,
        )
    )
