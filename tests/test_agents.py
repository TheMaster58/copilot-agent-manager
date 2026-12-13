from __future__ import annotations

import pytest
from pydantic import BaseModel
from sqlalchemy import text

from cam import AgentManager, NotFoundError, ToolRegistry, ValidationFailedError
from cam.specs import AgentSpec, PromptSpec, SubAgentRef


class RepoFileParams(BaseModel):
    path: str


async def _setup(am: AgentManager) -> None:
    for name, template in [("reader", "You read code."), ("planner", "You plan tests.")]:
        p = await am.prompts.create(PromptSpec(name=name, template=template))
        await am.prompts.set_label(name, "prod", version=p.version)
    await am.tools.register_builtins(["view", "grep", "glob"])


def _reader(**kw: object) -> AgentSpec:
    base: dict[str, object] = dict(
        name="code-reader", description="Reads application source", model="gpt-5.4",
        prompt="reader@prod", tools=["view", "grep"],
    )  # fmt: skip
    base.update(kw)
    return AgentSpec.model_validate(base)


async def test_draft_publish_label_and_reuse(am: AgentManager) -> None:
    await _setup(am)
    draft = await am.agents.save_draft(_reader())
    assert (draft.version, draft.status, draft.tools) == (1, "draft", ("grep", "view"))

    v1 = await am.agents.publish("code-reader", label="prod")
    assert (v1.version, v1.status, v1.labels) == (1, "published", ("prod",))
    assert v1.content_hash and v1.prompt_version == 1

    # Same definition again: no new version.
    await am.agents.save_draft(_reader())
    again = await am.agents.publish("code-reader")
    assert again.reused and again.version == 1
    assert await am.agents.draft("code-reader") is None

    # A real change makes v2; the label moves only when asked.
    await am.agents.save_draft(_reader(model="gpt-5.4-mini"))
    v2 = await am.agents.publish("code-reader")
    assert v2.version == 2 and v2.labels == ()
    assert (await am.agents.get("code-reader")).version == 1
    await am.agents.set_label("code-reader", "prod", version=2, reason="try mini")
    assert (await am.agents.get("code-reader@prod")).version == 2

    # Roll back by moving the label.
    await am.agents.set_label("code-reader", "prod", version=1, reason="rollback")
    assert (await am.agents.get("code-reader")).version == 1
    history = await am.agents.label_history("code-reader")
    assert [(h["from_version"], h["to_version"]) for h in history] == [(2, 1), (1, 2), (None, 1)]

    assert await am.agents.diff("code-reader", 1, 2) == {"model": ("gpt-5.4", "gpt-5.4-mini")}


async def test_published_versions_are_frozen_in_the_database(am: AgentManager) -> None:
    await _setup(am)
    await am.agents.save_draft(_reader())
    v1 = await am.agents.publish("code-reader")
    with pytest.raises(Exception, match="cannot be changed"):
        async with am.db.transaction() as s:
            await s.execute(text("UPDATE agent_versions SET model = 'x' WHERE id = :id"), {"id": v1.id})
    with pytest.raises(Exception, match="cannot be changed"):
        async with am.db.transaction() as s:
            await s.execute(
                text("DELETE FROM agent_version_tools WHERE agent_version_id = :id"), {"id": v1.id}
            )


async def test_label_on_draft_is_refused(am: AgentManager) -> None:
    await _setup(am)
    await am.agents.save_draft(_reader())
    with pytest.raises(ValidationFailedError):
        await am.agents.set_label("code-reader", "prod", version=1)


async def test_draft_reports_every_problem(am: AgentManager) -> None:
    await _setup(am)
    spec = _reader(
        prompt="missing@prod",
        tools=["view", "nope"],
        skills=["ghost"],
        subagents=[SubAgentRef(agent="nobody")],
        output_schema={"type": 12},
    )
    with pytest.raises(ValidationFailedError) as exc:
        await am.agents.save_draft(spec)
    problems = "\n".join(exc.value.problems)
    for needle in ("missing@prod", "'nope'", "ghost", "nobody", "output_schema"):
        assert needle in problems


async def test_prompt_label_move_is_picked_up_at_publish(am: AgentManager) -> None:
    await _setup(am)
    await am.agents.save_draft(_reader())
    assert (await am.agents.publish("code-reader")).prompt_version == 1
    p2 = await am.prompts.new_version(PromptSpec(name="reader", template="You read code carefully."))
    await am.prompts.set_label("reader", "prod", version=p2.version)
    await am.agents.save_draft(_reader())
    v2 = await am.agents.publish("code-reader")
    assert (v2.version, v2.prompt_version) == (2, 2)


async def test_subagents_depth_one(am: AgentManager) -> None:
    await _setup(am)
    await am.agents.save_draft(_reader())
    await am.agents.publish("code-reader", label="prod")

    planner = AgentSpec(
        name="test-planner",
        description="Plans tests",
        model="gpt-5.4",
        prompt="planner@prod",
        subagents=[SubAgentRef(agent="code-reader@prod")],
    )
    await am.agents.save_draft(planner)
    v1 = await am.agents.publish("test-planner", label="prod")
    assert v1.subagents[0].agent == "code-reader" and v1.subagents[0].label == "prod"

    lead = AgentSpec(
        name="lead",
        description="Leads",
        model="gpt-5.4",
        prompt="planner@prod",
        subagents=[SubAgentRef(agent="test-planner")],
    )
    await am.agents.save_draft(lead)
    with pytest.raises(ValidationFailedError) as exc:
        await am.agents.publish("lead")
    assert "only one level" in str(exc.value)


async def test_subagent_must_be_published(am: AgentManager) -> None:
    await _setup(am)
    await am.agents.save_draft(_reader())  # draft only, no label
    planner = AgentSpec(
        name="test-planner",
        description="Plans tests",
        model="gpt-5.4",
        prompt="planner@prod",
        subagents=[SubAgentRef(agent="code-reader@prod")],
    )
    await am.agents.save_draft(planner)
    with pytest.raises(ValidationFailedError) as exc:
        await am.agents.publish("test-planner")
    assert "code-reader@prod" in str(exc.value)


async def test_custom_tool_must_be_registered(am: AgentManager, registry: ToolRegistry) -> None:
    await _setup(am)

    @registry.tool(description="Read a repo file")
    async def read_repo_file(params: RepoFileParams, ctx: object) -> str:
        return params.path

    report = await am.tools.sync_registry(registry)
    assert report.upserted == ("read_repo_file",)
    await am.agents.save_draft(_reader(tools=["read_repo_file"]))
    assert (await am.agents.publish("code-reader")).tools == ("read_repo_file",)

    # A process without the function refuses to publish agents that need it.
    other = ToolRegistry()
    am.agents._registry = other
    await am.agents.save_draft(_reader(tools=["read_repo_file", "view"]))
    with pytest.raises(ValidationFailedError, match="not registered in this process"):
        await am.agents.publish("code-reader")


async def test_model_allowlist(am: AgentManager) -> None:
    await _setup(am)
    am.agents._allowed_models = frozenset({"gpt-5.4"})
    await am.agents.save_draft(_reader(model="some-other-model"))
    with pytest.raises(ValidationFailedError, match="allowed list"):
        await am.agents.publish("code-reader")


async def test_unknown_agent(am: AgentManager) -> None:
    with pytest.raises(NotFoundError):
        await am.agents.get("ghost")
