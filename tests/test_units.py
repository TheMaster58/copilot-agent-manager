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


def test_strict_schema_for_structured_output() -> None:
    from pydantic import BaseModel

    from cam.runtime.schema import strip_optional_nulls, to_strict_schema

    class Step(BaseModel):
        action: str
        note: str | None = None

    class Plan(BaseModel):
        title: str = Field(min_length=1)
        steps: list[Step]
        priority: int = 3

    original = Plan.model_json_schema()
    strict = to_strict_schema(original)
    assert strict["additionalProperties"] is False and strict["required"] == ["title", "steps", "priority"]
    assert strict["properties"]["priority"]["type"] == ["integer", "null"] and "default" not in str(strict)
    step = strict["$defs"]["Step"]
    assert step["additionalProperties"] is False and step["required"] == ["action", "note"]
    assert "minLength" not in str(strict) and "minLength" in str(original)  # input untouched

    answer = {"title": "t", "steps": [{"action": "a", "note": None}], "priority": None}
    cleaned = strip_optional_nulls(answer, original)
    assert cleaned == {"title": "t", "steps": [{"action": "a"}]}
    assert Plan.model_validate(cleaned).priority == 3


def test_sdk_event_keys_are_stored_in_snake_case() -> None:
    from cam.runtime.events import _snake_keys

    data = {
        "toolName": "issues-get_issue",
        "toolCallId": "c1",
        "inputTokens": 5,
        "nested": [{"agentName": "x"}],
    }
    assert _snake_keys(data) == {
        "tool_name": "issues-get_issue",
        "tool_call_id": "c1",
        "input_tokens": 5,
        "nested": [{"agent_name": "x"}],
    }


def test_mcp_permission_names_are_not_double_prefixed() -> None:
    from cam.sdk.builder import mcp_tool_name

    assert mcp_tool_name("issues", "get_issue") == "issues-get_issue"
    assert mcp_tool_name("issues", "issues-get_issue") == "issues-get_issue"
