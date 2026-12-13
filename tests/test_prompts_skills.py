from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from cam import AgentManager, NotFoundError, ValidationFailedError
from cam.specs import PromptSpec, SkillSpec

SKILL_MD = """---
name: test-design
description: How to design boundary-value tests
---
Use equivalence classes and boundaries.
"""


async def test_prompt_versions_dedupe_and_labels(am: AgentManager) -> None:
    v1 = await am.prompts.create(
        PromptSpec(
            name="planner",
            template="Plan tests for {{ product }}.",
            variables_schema={"properties": {"product": {"type": "string"}}},
        )
    )
    assert (v1.version, v1.created) == (1, True)

    same = await am.prompts.new_version(
        PromptSpec(
            name="planner",
            template="Plan tests for {{ product }}.",
            variables_schema={"properties": {"product": {"type": "string"}}},
        )
    )
    assert (same.version, same.created) == (1, False)

    v2 = await am.prompts.new_version(
        PromptSpec(
            name="planner",
            template="Plan careful tests for {{ product }}.",
            variables_schema={"properties": {"product": {"type": "string"}}},
        )
    )
    assert v2.version == 2

    await am.prompts.set_label("planner", "prod", version=1)
    assert (await am.prompts.get("planner")).version == 1
    await am.prompts.set_label("planner", "prod", version=2)
    assert (await am.prompts.get("planner@prod")).version == 2
    assert (await am.prompts.get("planner:1")).version == 1
    assert (
        await am.prompts.render("planner@prod", {"product": "checkout"}) == "Plan careful tests for checkout."
    )


async def test_prompt_with_undefined_variable_is_refused(am: AgentManager) -> None:
    with pytest.raises(ValidationFailedError) as exc:
        await am.prompts.create(PromptSpec(name="bad", template="Hello {{ who }"))
    assert "syntax" in str(exc.value)


async def test_missing_label_is_not_found(am: AgentManager) -> None:
    await am.prompts.create(PromptSpec(name="p", template="x"))
    with pytest.raises(NotFoundError):
        await am.prompts.get("p@staging")


async def test_prompt_versions_are_immutable(am: AgentManager) -> None:
    v1 = await am.prompts.create(PromptSpec(name="frozen", template="x"))
    with pytest.raises(Exception, match="immutable"):
        async with am.db.transaction() as s:
            await s.execute(text("UPDATE prompt_versions SET template = 'y' WHERE id = :id"), {"id": v1.id})


async def test_skill_from_dir_and_dedupe(am: AgentManager, tmp_path: Path) -> None:
    folder = tmp_path / "test-design"
    (folder / "examples").mkdir(parents=True)
    (folder / "SKILL.md").write_text(SKILL_MD)
    (folder / "examples" / "login.md").write_text("Boundary: empty password")
    v1 = await am.skills.new_version_from_dir(folder)
    assert (v1.skill, v1.version, v1.files) == ("test-design", 1, ("examples/login.md",))
    again = await am.skills.new_version_from_dir(folder)
    assert again.created is False

    await am.skills.set_label("test-design", "prod", version=1)
    out = await am.skills.export_dir("test-design@prod", tmp_path / "export")
    assert (out / "examples" / "login.md").read_text() == "Boundary: empty password"


async def test_skill_front_matter_is_checked(am: AgentManager) -> None:
    with pytest.raises(ValidationFailedError) as exc:
        await am.skills.new_version(SkillSpec(name="nofm", skill_md="just text"))
    assert "front matter" in str(exc.value)
    with pytest.raises(ValidationFailedError):
        await am.skills.new_version(SkillSpec(name="other", skill_md=SKILL_MD))  # name mismatch
