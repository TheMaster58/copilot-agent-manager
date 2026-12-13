"""Tests that need no database."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, Field

from cam import InvalidRefError, ToolRegistry
from cam.refs import Ref, parse_ref
from cam.services._common import sample_variables, template_problems
from cam.services.skills import front_matter


def test_parse_ref() -> None:
    assert parse_ref("planner") == Ref("planner", label="prod")
    assert parse_ref("planner@staging") == Ref("planner", label="staging")
    assert parse_ref("planner:3") == Ref("planner", version=3)
    for bad in ("Planner", "planner:0", "planner@", "a b", ""):
        with pytest.raises(InvalidRefError):
            parse_ref(bad)


def test_template_problems() -> None:
    assert template_problems("Hi {{ name }}", {"properties": {"name": {"type": "string"}}}) == []
    assert template_problems("Hi {{ name }}", {}) != []
    assert template_problems("{% for %}", {}) != []
    assert sample_variables({"properties": {"n": {"type": "integer", "default": 5}, "s": {}}}) == {
        "n": 5,
        "s": "example",
    }


def test_front_matter() -> None:
    assert front_matter("---\nname: a\ndescription: b\n---\nbody") == {"name": "a", "description": "b"}
    assert front_matter("no front matter") == {}


class Params(BaseModel):
    issue: str = Field(description="Issue key")


def test_tool_registry_builds_schema() -> None:
    reg = ToolRegistry()

    @reg.tool(description="Fetch an issue")
    async def get_issue(params: Params, ctx: object) -> str:
        return params.issue

    rt = reg.get("get_issue")
    assert rt.parameters_schema["properties"]["issue"]["description"] == "Issue key"
    assert reg.specs()[0].registry_key == "get_issue"

    with pytest.raises(TypeError):

        @reg.tool(description="sync")
        def not_async(params: Params) -> str:  # type: ignore[type-var]
            return ""
