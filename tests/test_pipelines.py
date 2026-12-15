"""Phase 4: pipeline definitions, publishing, and the inline DAG engine (with a scripted model)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import text

from cam import AgentManager, CamError, PipelineRunError, TransformContext, ValidationFailedError, transform
from cam.specs import AgentSpec, PipelineSpec, PromptSpec, RetrySpec, StepSpec
from cam.testing.fakes import FakeCopilotClient, FakeSession


class Requirement(BaseModel):
    id: str
    text: str


class Requirements(BaseModel):
    issue: str
    requirements: list[Requirement]


class Case(BaseModel):
    title: str
    priority: str


class Plan(BaseModel):
    cases: list[Case]


class GeneratedTest(BaseModel):
    filename: str
    code: str


WRITTEN: list[dict[str, Any]] = []


@transform("qa_collect")
async def qa_collect(ctx: TransformContext) -> dict[str, Any]:
    files = [t["filename"] for t in ctx.steps["generate"]]
    WRITTEN.append({"step_run_id": str(ctx.step_run_id), "files": files, "prefix": ctx.config.get("prefix")})
    return {"files": [f"{ctx.config.get('prefix', '')}{f}" for f in files], "issue": ctx.input["issue_key"]}


@transform("qa_notify")
def qa_notify(ctx: TransformContext) -> dict[str, Any]:
    return {"notified": ctx.input["issue_key"], "cases": len(ctx.steps["plan"]["cases"])}


async def setup_qa(am: AgentManager) -> None:
    for name, template in [
        ("analyst", "ROLE=analyst. You collect requirements."),
        ("planner", "ROLE=planner. You plan tests for {{ product }}."),
        ("writer", "ROLE=writer. You write Playwright tests."),
    ]:
        await am.prompts.create(
            PromptSpec(
                name=name,
                template=template,
                variables_schema={
                    "type": "object",
                    "properties": {"product": {"type": "string", "default": "x"}},
                },
            )
        )
        await am.prompts.set_label(name, "prod", version=1)
    for name, prompt, schema in [
        ("requirements-analyst", "analyst@prod", Requirements.model_json_schema()),
        ("test-planner", "planner@prod", Plan.model_json_schema()),
        ("playwright-writer", "writer@prod", None),
    ]:
        await am.agents.save_draft(
            AgentSpec(
                name=name, description=f"The {name}", model="gpt-5-mini", prompt=prompt, output_schema=schema
            )
        )
        await am.agents.publish(name, label="prod")


def qa_spec(**overrides: Any) -> PipelineSpec:
    steps = [
        StepSpec(
            key="context",
            type="agent",
            agent="requirements-analyst",
            input_template="Collect requirements for {{ input.issue_key }}",
        ),
        StepSpec(
            key="plan",
            type="agent",
            agent="test-planner@prod",
            depends_on=["context"],
            input_template="{{ steps.context.output | tojson }}",
            vars={"product": "input.product"},
        ),
        StepSpec(
            key="generate",
            type="parallel",
            agent="playwright-writer",
            depends_on=["plan"],
            config={"over": "steps.plan.output.cases", "as": "case", "max_concurrency": 2},
            input_template="Write test {{ index }} for: {{ case | tojson }}",
            output_schema=GeneratedTest.model_json_schema(),
            retry=RetrySpec(max_attempts=2, retry_on=["validation"]),
        ),
        StepSpec(
            key="notify",
            type="transform",
            depends_on=["plan"],
            when="input.notify | default(false)",
            config={"fn": "qa_notify"},
        ),
        StepSpec(
            key="publish",
            type="transform",
            depends_on=["generate"],
            config={"fn": "qa_collect", "prefix": "tests/"},
        ),
    ]
    data: dict[str, Any] = {
        "name": "qa-from-jira",
        "input_schema": {
            "type": "object",
            "required": ["issue_key"],
            "properties": {"issue_key": {"type": "string"}, "product": {"type": "string"}},
        },
        "max_concurrency": 4,
        "steps": steps,
        "output": "{'files': steps.publish.output.files, 'cases': steps.plan.output.cases | length}",
    }
    data.update(overrides)
    return PipelineSpec(**data)


class Model:
    """A scripted model that answers by the agent's role, tracking concurrency."""

    def __init__(self, cases: int = 3, bad_writes: int = 0, fail_item: int | None = None) -> None:
        self.cases = cases
        self.bad_writes = bad_writes
        self.fail_item = fail_item
        self.active = 0
        self.max_active = 0
        self.prompts: list[tuple[str, str]] = []
        self.writers = 0
        self.two_writers = asyncio.Event()

    async def __call__(self, session: FakeSession, prompt: str) -> str:
        role = session.kwargs["system_message"]["content"].split(".")[0].removeprefix("ROLE=")
        self.prompts.append((role, prompt))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if role == "writer":  # meet a second writer, so overlap does not depend on timing
                self.writers += 1
                if self.writers >= 2:
                    self.two_writers.set()
                try:
                    await asyncio.wait_for(self.two_writers.wait(), 2)
                except TimeoutError:
                    pass
                finally:
                    self.writers -= 1
            await asyncio.sleep(0.01)
            session.usage(100, 10)
            if role == "analyst":
                return json.dumps(
                    {"issue": "PROJ-1", "requirements": [{"id": "R1", "text": "reject empty pw"}]}
                )
            if role == "planner":
                return json.dumps(
                    {"cases": [{"title": f"case {i}", "priority": "high"} for i in range(self.cases)]}
                )
            if "Write test " in prompt:  # the first turn; a repair turn reuses the session's item
                session.item = prompt.split("Write test ")[1].split(" ")[0]  # type: ignore[attr-defined]
            n = session.item  # type: ignore[attr-defined]
            if self.fail_item is not None and n == str(self.fail_item):
                raise RuntimeError("model exploded")
            if self.bad_writes > 0 and n == "0":
                self.bad_writes -= 1
                return "this is not json"
            return json.dumps(
                {"filename": f"case_{n}.spec.ts", "code": f"test('case {n}', async () => {{}});"}
            )
        finally:
            self.active -= 1


def use_model(am: AgentManager, model: Model) -> FakeCopilotClient:
    fake = FakeCopilotClient(model)
    am.clients._factory = lambda: fake
    am.clients._client = None
    return fake


async def test_definition_rules(am: AgentManager) -> None:
    await setup_qa(am)
    with pytest.raises(PydanticValidationError, match="cycle"):
        PipelineSpec(
            name="loop",
            steps=[
                StepSpec(key="a", type="transform", config={"fn": "x"}, depends_on=["b"]),
                StepSpec(key="b", type="transform", config={"fn": "x"}, depends_on=["a"]),
            ],
        )
    with pytest.raises(PydanticValidationError, match=r"needs config\.over"):
        StepSpec(key="g", type="parallel", agent="playwright-writer")
    with pytest.raises(PydanticValidationError, match="unknown steps"):
        PipelineSpec(
            name="p", steps=[StepSpec(key="a", type="transform", config={"fn": "x"}, depends_on=["zz"])]
        )

    bad = qa_spec(
        steps=[
            StepSpec(key="a", type="agent", agent="nobody", input_template="{{ input.x "),
            StepSpec(key="b", type="transform", config={"fn": "x"}, when="input.("),
        ],
        output=None,
    )
    with pytest.raises(ValidationFailedError) as exc:
        await am.pipelines.save_draft(bad)
    joined = " | ".join(exc.value.problems)
    assert "agent 'nobody' does not exist" in joined
    assert "input_template" in joined and "when" in joined

    # A label that does not exist is caught at publish.
    await am.pipelines.save_draft(
        PipelineSpec(name="lbl", steps=[StepSpec(key="a", type="agent", agent="test-planner@staging")])
    )
    with pytest.raises(ValidationFailedError) as exc2:
        await am.pipelines.publish("lbl")
    assert any("no label 'staging'" in p for p in exc2.value.problems)

    v1 = await am.pipelines.apply(qa_spec())
    assert (v1.version, v1.status, v1.labels) == (1, "published", ("prod",))
    assert [s.key for s in v1.steps] == ["context", "plan", "generate", "notify", "publish"]
    again = await am.pipelines.apply(qa_spec())
    assert again.reused and again.version == 1
    v2 = await am.pipelines.apply(qa_spec(max_concurrency=2))
    assert v2.version == 2 and v2.labels == ("prod",)
    history = await am.pipelines.label_history("qa-from-jira")
    assert [(h.from_version, h.to_version) for h in history] == [(1, 2), (None, 1)]
    assert [p.name for p in await am.pipelines.list()] == ["lbl", "qa-from-jira"]

    # Published versions and their steps are immutable in the database itself.
    async with am.db.transaction() as s:
        with pytest.raises(Exception, match="cannot be changed"):
            await s.execute(
                text(
                    "UPDATE agent_manager.pipeline_steps SET input_template = 'x' WHERE pipeline_version_id = :v"
                ),
                {"v": v1.id},
            )


async def test_qa_pipeline_runs_inline(am: AgentManager) -> None:
    await setup_qa(am)
    await am.pipelines.apply(qa_spec())
    model = Model(cases=3)
    use_model(am, model)
    WRITTEN.clear()

    result = await am.pipelines.run(
        "qa-from-jira", {"issue_key": "PROJ-1", "product": "checkout"}, tenant_id="acme"
    )

    assert result.ok, result.error
    assert result.output == {
        "files": ["tests/case_0.spec.ts", "tests/case_1.spec.ts", "tests/case_2.spec.ts"],
        "cases": 3,
    }
    assert {k: s.status for k, s in result.steps.items()} == {
        "context": "succeeded",
        "plan": "succeeded",
        "generate": "succeeded",
        "notify": "skipped",
        "publish": "succeeded",
    }
    assert [t["filename"] for t in result.steps["generate"].output] == [f"case_{i}.spec.ts" for i in range(3)]
    assert len(result.steps["generate"].agent_run_ids) == 3
    assert model.max_active == 2  # config.max_concurrency of the parallel step
    assert (result.input_tokens, result.output_tokens) == (500, 50)  # 5 sessions x 100/10

    # Templates saw earlier outputs and prompt variables came from expressions.
    plan_prompt = next(p for r, p in model.prompts if r == "planner")
    assert json.loads(plan_prompt)["requirements"][0]["id"] == "R1"
    planner_session = next(
        s for s in am.clients._factory().sessions if "planner" in s.kwargs["system_message"]["content"]
    )
    assert "plan tests for checkout" in planner_session.kwargs["system_message"]["content"]
    assert WRITTEN[-1]["prefix"] == "tests/" and len(WRITTEN) == 1

    info = await am.pipelines.run_info(result.run_id)
    assert info.status == "succeeded" and info.tenant_id == "acme"
    assert info.pipeline == "qa-from-jira" and info.version == 1
    gen = next(s for s in info.steps if s.key == "generate")
    assert sorted(a.item for a in gen.agent_runs) == [0, 1, 2]
    assert all(a.agent == "playwright-writer" for a in gen.agent_runs)
    assert info.input_tokens == 500
    latest = await am.pipelines.runs.get("latest")
    assert latest.id == result.run_id
    assert [r.id for r in await am.pipelines.runs.list("qa-from-jira")] == [result.run_id]

    # The transform got the step run id as an idempotency key.
    publish = next(s for s in info.steps if s.key == "publish")
    assert WRITTEN[-1]["step_run_id"] == str(publish.id)


async def test_validation_retry_then_success(am: AgentManager) -> None:
    await setup_qa(am)
    await am.pipelines.apply(qa_spec())
    # Item 0 answers garbage twice (first turn and the repair turn), so attempt 1 fails validation.
    use_model(am, Model(cases=2, bad_writes=2))
    result = await am.pipelines.run("qa-from-jira", {"issue_key": "PROJ-2"})
    assert result.ok, result.error
    info = await am.pipelines.run_info(result.run_id)
    gen = next(s for s in info.steps if s.key == "generate")
    item0 = [a for a in gen.agent_runs if a.item == 0]
    assert [a.status for a in item0] == ["failed", "succeeded"]
    assert "did not match the schema" in (item0[0].error or "")


async def test_failing_item_fails_the_run_and_stops_downstream(am: AgentManager) -> None:
    await setup_qa(am)
    await am.pipelines.apply(qa_spec())
    use_model(am, Model(cases=3, fail_item=1))
    result = await am.pipelines.run("qa-from-jira", {"issue_key": "PROJ-3", "notify": True})
    assert result.status == "failed"
    assert "step 'generate' failed" in (result.error or "") and "item 1" in (result.error or "")
    assert result.steps["notify"].status == "succeeded"  # ran in parallel with generate, before the failure
    assert "publish" not in result.steps
    info = await am.pipelines.run_info(result.run_id)
    assert info.status == "failed" and info.output is None
    assert "model exploded" in json.dumps(next(s.error for s in info.steps if s.key == "generate"))

    with pytest.raises(PipelineRunError) as exc:
        await am.pipelines.run("qa-from-jira", {"issue_key": "PROJ-3"}, raise_on_failure=True)
    assert exc.value.result.status == "failed"


async def test_preconditions_refuse_before_running(am: AgentManager) -> None:
    await setup_qa(am)
    await am.pipelines.apply(qa_spec())
    use_model(am, Model())
    with pytest.raises(ValidationFailedError, match="input"):
        await am.pipelines.run("qa-from-jira", {"wrong": 1})
    await am.pipelines.apply(
        PipelineSpec(
            name="needs-fn", steps=[StepSpec(key="a", type="transform", config={"fn": "not_registered"})]
        )
    )
    with pytest.raises(CamError, match="not_registered"):
        await am.pipelines.run("needs-fn", {})
    assert await am.pipelines.runs.list() == []  # nothing was started


async def test_pipelines_in_cam_yaml(am: AgentManager, tmp_path: Any) -> None:
    from cam.apply import apply_definitions

    (tmp_path / "cam.yaml").write_text(
        f"""
application: {am.application_name}
prompts:
  - name: summariser
    template: "ROLE=analyst. Summarise."
    labels: [prod]
agents:
  - name: summary-agent
    description: Summarises an issue
    model: gpt-5-mini
    prompt: summariser@prod
    labels: [prod]
pipelines:
  - name: summarise
    input_schema: {{type: object, required: [issue_key]}}
    steps:
      - {{key: read, type: agent, agent: summary-agent, input_template: "Summarise {{{{ input.issue_key }}}}"}}
      - {{key: notify, type: transform, depends_on: [read], config: {{fn: qa_notify}}, when: "false"}}
""",
        encoding="utf-8",
    )
    settings = am.settings
    first = await apply_definitions(tmp_path, settings=settings)
    assert ("pipeline", "summarise", "new version") in {(c.kind, c.name, c.action) for c in first.changes}
    assert ("pipeline", "summarise", "label moved") in {(c.kind, c.name, c.action) for c in first.changes}
    second = await apply_definitions(tmp_path, settings=settings)
    assert not second.changed
    info = await am.pipelines.get("summarise")
    assert [s.key for s in info.steps] == ["read", "notify"] and info.labels == ("prod",)
