"""A worker in its own process, for the crash-injection tests.

    python tests/crash_worker.py --dsn ... --app ... --state DIR --marker DIR --hang slow

Its scripted model hangs on the step named by ``--hang`` (after the session has started and its
state is on disk), so a test can ``kill -9`` the process exactly there. ``calls.log`` in the
marker directory records every prompt the model received, from every process.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
from typing import Any

from cam import AgentManager, CamSettings, ToolRegistry, TransformContext, TransformRegistry
from cam.runtime.runner import RESUME_PROMPT
from cam.specs import AgentSpec, PipelineSpec, PromptSpec, StepSpec
from cam.testing.fakes import FakeCopilotClient, FakeSession

PIPELINE = PipelineSpec(
    name="crashy",
    steps=[
        StepSpec(key="first", type="agent", agent="crash-agent", input_template="FIRST"),
        StepSpec(key="slow", type="agent", agent="crash-agent", depends_on=["first"], input_template="SLOW"),
        StepSpec(
            key="fan",
            type="parallel",
            agent="crash-agent",
            depends_on=["slow"],
            config={"over": "[0, 1, 2]", "as": "n", "max_concurrency": 3},
            input_template="FAN {{ n }}",
        ),
        StepSpec(key="collect", type="transform", depends_on=["fan"], config={"fn": "crash_collect"}),
    ],
    output="steps.collect.output",
)


async def setup(am: AgentManager) -> None:
    await am.prompts.create(PromptSpec(name="crash", template="You answer briefly."))
    await am.prompts.set_label("crash", "prod", version=1)
    await am.agents.save_draft(AgentSpec(name="crash-agent", description="x", model="m", prompt="crash@prod"))
    await am.agents.publish("crash-agent", label="prod")
    await am.pipelines.apply(PIPELINE)


def make_script(marker: Path, hang: str | None) -> Any:
    async def script(session: FakeSession, prompt: str) -> str:
        first = session.history[0] if session.resumed and session.history else prompt
        with (marker / "calls.log").open("a", encoding="utf-8") as f:
            f.write(f"{os.getpid()}\t{'RESUME ' + first if prompt == RESUME_PROMPT else prompt}\n")
        session.usage(10, 2)
        if prompt == RESUME_PROMPT:
            return f"resumed {first}"
        if hang and prompt.lower().startswith(hang) and prompt != "FAN 0" and prompt != "FAN 2":
            (marker / f"hanging-{hang}").write_text(str(os.getpid()), "utf-8")
            await asyncio.sleep(3600)
        return f"done {prompt}"

    return script


def make_transforms(marker: Path) -> TransformRegistry:
    reg = TransformRegistry()

    def crash_collect(ctx: TransformContext) -> dict[str, Any]:
        with (marker / "collect.log").open("a", encoding="utf-8") as f:
            f.write(f"{ctx.step_run_id}\n")
        return {"fan": ctx.steps["fan"], "slow": ctx.steps["slow"]}

    reg.register("crash_collect", crash_collect)
    return reg


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--app", required=True)
    ap.add_argument("--state", required=True, type=Path)
    ap.add_argument("--marker", required=True, type=Path)
    ap.add_argument("--hang", default=None)
    ap.add_argument("--lease", type=float, default=2.0)
    a = ap.parse_args()
    fake = FakeCopilotClient(make_script(a.marker, a.hang), state_dir=a.state)
    async with AgentManager(
        CamSettings(dsn=a.dsn, lease_s=a.lease), application=a.app, registry=ToolRegistry(),
        copilot_client_factory=lambda: fake, transforms=make_transforms(a.marker),
    ) as am:  # fmt: skip
        await am.pipelines.worker(concurrency=1, poll_s=0.2, listen=False).run()


if __name__ == "__main__":
    asyncio.run(main())
