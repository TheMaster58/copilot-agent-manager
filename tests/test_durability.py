"""Phase 5: workers, leases, crash recovery, approvals, cancellation and OAuth refresh under load."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from cam import AgentManager, CamError, NotAuthorizedError, RunBusyError, TransformContext, transform
from cam.db import models as m
from cam.specs import AgentSpec, CredentialSpec, PipelineSpec, PromptSpec, StepSpec
from cam.testing.fakes import FakeCopilotClient

from .crash_worker import PIPELINE, make_script, make_transforms, setup

HELPER = Path(__file__).with_name("crash_worker.py")


def use_fake(am: AgentManager, script: Any, state_dir: Path | None = None) -> None:
    am.clients._factory = lambda: FakeCopilotClient(script, state_dir=state_dir)
    am.clients._client = None


def use_transforms(am: AgentManager, marker: Path) -> None:
    reg = make_transforms(marker)
    am.pipelines._engine._transforms = reg
    am.transforms = reg


async def eventually(check: Callable[[], Any], within: float = 30.0, every: float = 0.1) -> Any:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        got = check()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return got
        await asyncio.sleep(every)
    raise AssertionError("condition not met in time")


def calls(marker: Path) -> list[str]:
    path = marker / "calls.log"
    return [ln.split("\t", 1)[1] for ln in path.read_text("utf-8").splitlines()] if path.exists() else []


async def agent_runs_by_step(am: AgentManager, run_id: uuid.UUID) -> dict[str, list[m.AgentRun]]:
    async with am.db.transaction() as s:
        rows = (
            await s.execute(
                select(m.StepRun.step_key, m.AgentRun)
                .join(m.AgentRun, m.AgentRun.step_run_id == m.StepRun.id)
                .where(m.StepRun.pipeline_run_id == run_id)
                .order_by(m.AgentRun.started_at)
            )
        ).all()
    out: dict[str, list[m.AgentRun]] = {}
    for key, ar in rows:
        out.setdefault(key, []).append(ar)
    return out


async def run_row(am: AgentManager, run_id: uuid.UUID) -> m.PipelineRun:
    async with am.db.transaction() as s:
        row = await s.get_one(m.PipelineRun, run_id, populate_existing=True)
        s.expunge(row)
        return row


# -- the exit check: kill -9 a worker mid-step ----------------------------------------------
@pytest.mark.parametrize("hang", ["slow", "fan"])
async def test_killed_worker_is_resumed_without_rerunning_finished_work(
    am: AgentManager, tmp_path: Path, hang: str
) -> None:
    state, marker = tmp_path / "sdk-state", tmp_path / "marker"
    marker.mkdir()
    await setup(am)
    run_id = await am.pipelines.start("crashy", {})

    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(HELPER), "--dsn", am.settings.dsn, "--app", am.application_name,
        "--state", str(state), "--marker", str(marker), "--hang", hang, "--lease", "2",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        await eventually(lambda: (marker / f"hanging-{hang}").exists() or proc.returncode is not None)
        if proc.returncode is not None:
            err = await proc.stderr.read() if proc.stderr else b""
            raise AssertionError(f"worker exited early: {err.decode()[-2000:]}")
        if hang == "fan":  # items 0 and 2 finish while item 1 hangs
            await eventually(lambda: sum(c in ("FAN 0", "FAN 2") for c in calls(marker)) == 2)
            await asyncio.sleep(0.3)  # let both sessions record their outputs
        os.kill(proc.pid, signal.SIGKILL)
    finally:
        await asyncio.wait_for(proc.wait(), 10)

    before = await run_row(am, run_id)
    assert before.status == "running" and before.claims == 1  # nobody released it: the process died

    # A second worker (in this process) reclaims the run once the lease expires.
    am.pipelines._engine.lease_s = 2.0
    use_fake(am, make_script(marker, None), state_dir=state)
    use_transforms(am, marker)
    stop = asyncio.Event()
    worker = am.pipelines.worker(concurrency=1, poll_s=0.2, listen=False)
    task = asyncio.create_task(worker.run(stop=stop))
    try:
        result = await eventually(lambda: _finished(am, run_id), within=30)
    finally:
        stop.set()
        await task

    assert result.status == "succeeded", result.error
    after = await run_row(am, run_id)
    assert after.claims == 2
    seen = calls(marker)
    assert seen.count("FIRST") == 1  # finished before the crash: not run again
    runs = await agent_runs_by_step(am, run_id)
    assert len(runs["first"]) == 1
    if hang == "slow":
        # The interrupted session was reopened with resume_session and asked to continue.
        assert seen.count("SLOW") == 1 and seen.count("RESUME SLOW") == 1
        assert [ar.status for ar in runs["slow"]] == ["succeeded"] and runs["slow"][
            0
        ].output_text == "resumed SLOW"
        assert result.steps["slow"].attempts == 1
    else:
        assert seen.count("SLOW") == 1
        assert seen.count("FAN 0") == 1 and seen.count("FAN 2") == 1  # finished items not run again
        assert seen.count("RESUME FAN 1") == 1
        assert result.steps["fan"].output == ["done FAN 0", "resumed FAN 1", "done FAN 2"]
        assert result.steps["fan"].attempts == 1
    assert len((marker / "collect.log").read_text().splitlines()) == 1


async def _finished(am: AgentManager, run_id: uuid.UUID) -> Any:
    r = await am.pipelines.result(run_id)
    return r if r.status in ("succeeded", "failed", "cancelled") else None


async def test_graceful_shutdown_hands_the_run_to_another_executor(am: AgentManager, tmp_path: Path) -> None:
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    use_fake(am, make_script(marker, "slow"))
    use_transforms(am, marker)
    run_id = await am.pipelines.start("crashy", {})
    worker = am.pipelines.worker(concurrency=1, poll_s=0.1, grace_s=0.1, listen=False)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop=stop))
    await eventually(lambda: (marker / "hanging-slow").exists())
    stop.set()
    await task
    row = await run_row(am, run_id)
    assert row.status == "running" and row.lease_owner is None  # released at once, not left to expire

    use_fake(am, make_script(marker, None))
    result = await am.pipelines.execute(run_id)  # inline, right away
    assert result.ok, result.error
    assert calls(marker).count("FIRST") == 1
    assert [ar.status for ar in (await agent_runs_by_step(am, run_id))["slow"]] == ["failed", "succeeded"]


async def test_two_workers_share_a_queue(am: AgentManager, tmp_path: Path) -> None:
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    use_fake(am, make_script(marker, None))
    use_transforms(am, marker)
    ids = [await am.pipelines.start("crashy", {"n": i}) for i in range(6)]
    w1 = am.pipelines.worker(concurrency=2, poll_s=0.05, listen=False)
    w2 = am.pipelines.worker(concurrency=2, poll_s=0.05, listen=False)
    done = await asyncio.gather(w1.run(until_idle=True), w2.run(until_idle=True))
    assert sum(done) == 6 and not w1.errors and not w2.errors
    for rid in ids:
        row = await run_row(am, rid)
        assert row.status == "succeeded" and row.claims == 1
    assert calls(marker).count("FIRST") == 6


async def test_a_busy_run_cannot_be_executed_twice(am: AgentManager, tmp_path: Path) -> None:
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    use_fake(am, make_script(marker, "slow"))
    use_transforms(am, marker)
    run_id = await am.pipelines.start("crashy", {})
    task = asyncio.create_task(am.pipelines.execute(run_id))
    await eventually(lambda: (marker / "hanging-slow").exists())
    with pytest.raises(RunBusyError, match="held by another executor"):
        await am.pipelines.execute(run_id)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# -- cancel ------------------------------------------------------------------------------------
async def test_cancel_running_and_queued_runs(am: AgentManager, tmp_path: Path) -> None:
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    am.pipelines._engine.lease_s = 0.6
    use_fake(am, make_script(marker, "slow"))
    use_transforms(am, marker)

    queued = await am.pipelines.start("crashy", {})
    assert await am.pipelines.cancel(queued, by="ops@example.com") == "cancelled"

    run_id = await am.pipelines.start("crashy", {})
    task = asyncio.create_task(am.pipelines.execute(run_id))
    await eventually(lambda: (marker / "hanging-slow").exists())
    assert await am.pipelines.cancel(run_id, by="ops@example.com") == "running"  # the executor stops it
    result = await asyncio.wait_for(task, 10)
    assert result.status == "cancelled" and result.error == "cancelled by ops@example.com"
    assert result.steps["slow"].status == "cancelled" and "fan" not in result.steps
    assert await am.pipelines.cancel(run_id, by="x") == "cancelled"  # idempotent
    runs = await agent_runs_by_step(am, run_id)
    assert all(ar.status != "running" for ars in runs.values() for ar in ars)


# -- approvals ---------------------------------------------------------------------------------
PUBLISHED: list[str] = []


@transform("durability_echo")
def durability_echo(ctx: TransformContext) -> dict[str, Any]:
    return {"echo": ctx.input["what"]}


@transform("durability_publish")
def durability_publish(ctx: TransformContext) -> dict[str, Any]:
    PUBLISHED.append(ctx.input["what"])
    return {"published": ctx.input["what"], "approval": ctx.steps["review"]}


def approval_spec(name: str, **review: Any) -> PipelineSpec:
    return PipelineSpec(
        name=name,
        input_schema={"type": "object", "required": ["what"]},
        steps=[
            StepSpec(key="draft", type="agent", agent="crash-agent", input_template="DRAFT {{ input.what }}"),
            StepSpec(
                key="review",
                type="approval",
                depends_on=["draft"],
                config={"message": "Publish {{ input.what }}? Draft: {{ steps.draft.output }}", **review},
            ),
            StepSpec(
                key="publish",
                type="transform",
                depends_on=["review"],
                config={"fn": "durability_publish"},
                when="steps.review.output.approved",
            ),
        ],
    )


async def test_approval_pauses_and_resumes(am: AgentManager, tmp_path: Path) -> None:
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    use_fake(am, make_script(marker, None))
    await am.pipelines.apply(approval_spec("release", approvers=["lead@example.com"]))

    first = await am.pipelines.run("release", {"what": "v1"})
    assert first.status == "waiting" and first.waiting_for == ("review",)
    review = first.steps["review"]
    assert review.status == "waiting"
    row = await run_row(am, first.run_id)
    assert row.lease_owner is None and row.wake_at is None
    with pytest.raises(RunBusyError, match="waiting for review"):
        await am.pipelines.execute(first.run_id)
    with pytest.raises(NotAuthorizedError):
        await am.pipelines.approve(first.run_id, "review", by="intern@example.com")
    assert (
        await am.pipelines.approve(first.run_id, "review", by="lead@example.com", note="ship it")
        == "succeeded"
    )
    assert (await run_row(am, first.run_id)).status == "pending"  # queued again
    with pytest.raises(CamError, match="not waiting"):
        await am.pipelines.approve(first.run_id, "review", by="lead@example.com")

    done = await am.pipelines.execute(first.run_id)
    assert done.ok, done.error
    assert done.output["publish"]["approval"]["by"] == "lead@example.com"
    assert PUBLISHED[-1] == "v1" and calls(marker).count("DRAFT v1") == 1  # the draft was not redone
    info = await am.pipelines.runs.get(done.run_id)
    rv = next(s for s in info.steps if s.key == "review")
    assert rv.input["message"] == "Publish v1? Draft: done DRAFT v1"


async def test_rejection_fails_or_continues(am: AgentManager, tmp_path: Path) -> None:
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    use_fake(am, make_script(marker, None))
    await am.pipelines.apply(approval_spec("strict"))
    await am.pipelines.apply(approval_spec("lenient", on_reject="continue"))

    r1 = await am.pipelines.run("strict", {"what": "a"})
    await am.pipelines.approve(r1.run_id, "review", by="bob", approved=False, note="not yet")
    out1 = await am.pipelines.execute(r1.run_id)
    assert out1.status == "failed" and "rejected by bob: not yet" in (out1.error or "")

    r2 = await am.pipelines.run("lenient", {"what": "b"})
    await am.pipelines.approve(r2.run_id, "review", by="bob", approved=False)
    out2 = await am.pipelines.execute(r2.run_id)
    assert out2.ok and out2.steps["publish"].status == "skipped" and "b" not in PUBLISHED


async def test_approval_timeout_wakes_a_worker(am: AgentManager, tmp_path: Path) -> None:
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    use_fake(am, make_script(marker, None))
    await am.pipelines.apply(approval_spec("timed", timeout_s=1, on_timeout="approve"))
    r = await am.pipelines.run("timed", {"what": "t"})
    row = await run_row(am, r.run_id)
    assert r.status == "waiting" and row.wake_at is not None
    worker = am.pipelines.worker(poll_s=0.1, listen=False)
    assert await worker.run(until_idle=True) == 0  # not due yet
    await asyncio.sleep(1.2)
    assert await worker.run(until_idle=True) == 1
    done = await am.pipelines.result(r.run_id)
    assert done.ok and done.steps["review"].output["by"] == "timeout"


async def test_decision_while_other_steps_run(am: AgentManager, tmp_path: Path) -> None:
    """An approval decided while a parallel branch is still running is picked up without parking."""
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    am.pipelines._engine.approval_poll_s = 0.1
    gate = asyncio.Event()

    async def script(session: Any, prompt: str) -> str:
        if prompt == "SLOW BRANCH":
            await gate.wait()
        return f"done {prompt}"

    use_fake(am, script)
    await am.pipelines.apply(
        PipelineSpec(
            name="branches",
            steps=[
                StepSpec(key="ok", type="approval"),
                StepSpec(key="slow", type="agent", agent="crash-agent", input_template="SLOW BRANCH"),
                StepSpec(
                    key="after",
                    type="agent",
                    agent="crash-agent",
                    depends_on=["ok", "slow"],
                    input_template="AFTER",
                ),
            ],
        )
    )
    task = asyncio.create_task(am.pipelines.run("branches", {}))
    rid = await eventually(lambda: _waiting_step(am, "branches"))
    await am.pipelines.approve(rid, "ok", by="lead")
    await asyncio.sleep(0.3)
    gate.set()
    result = await asyncio.wait_for(task, 10)
    assert result.ok and result.steps["after"].output == "done AFTER"


async def _waiting_step(am: AgentManager, pipeline: str) -> uuid.UUID | None:
    runs = await am.pipelines.runs.list(pipeline)
    if not runs:
        return None
    info = await am.pipelines.runs.get(runs[0].id)
    return runs[0].id if any(s.status == "waiting" for s in info.steps) else None


# -- OAuth refresh under load ----------------------------------------------------------------
async def test_oauth_refresh_under_load_happens_once(admin_am: AgentManager, keys: Any, dsn: str) -> None:
    from cam import CamSettings, ToolRegistry

    calls_: list[int] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls_.append(1)
        await asyncio.sleep(0.3)  # a slow token endpoint widens the race
        return httpx.Response(200, json={"access_token": f"at-{len(calls_)}-xyzxyz", "expires_in": 3600})

    am = admin_am
    info = await am.admin.put_credential(
        CredentialSpec(
            name=f"load-{uuid.uuid4().hex[:8]}", kind="oauth2_client_credentials",
            secret={"client_secret": "cs-123456"},
            public_meta={"client_id": "cam", "token_url": "https://auth.example/token"},
        )
    )  # fmt: skip
    # A second "process": its own manager, vault cache, locks and a small connection pool.
    async with AgentManager(
        CamSettings(dsn=dsn, pool_size=2), application=am.application_name, registry=ToolRegistry(),
        actor=am.actor, key_provider=keys,
    ) as other:  # fmt: skip
        for v in (am.vault, other.vault):
            v._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        opened = await asyncio.wait_for(
            asyncio.gather(*[v.open(info.id) for v in (am.vault, other.vault) for _ in range(15)]), 20
        )
    assert len(calls_) == 1
    assert {b["access_token"] for b in opened} == {"at-1-xyzxyz"}
    async with am.db.transaction() as s:
        refreshed = await s.scalar(
            select(func.count())
            .select_from(m.CredentialEvent)
            .where(m.CredentialEvent.credential_id == info.id, m.CredentialEvent.event == "token_refreshed")
        )
    assert refreshed == 1


def test_crash_pipeline_is_valid() -> None:
    assert [s.key for s in PIPELINE.steps] == ["first", "slow", "fan", "collect"]
    assert AgentSpec and PromptSpec  # imported for the helper's setup


async def test_a_worker_leaves_runs_it_cannot_handle_to_one_that_can(
    am: AgentManager, tmp_path: Path
) -> None:
    from cam import TransformRegistry, TransformsMissingError

    await am.pipelines.apply(
        PipelineSpec(
            name="needs-fn", steps=[StepSpec(key="a", type="transform", config={"fn": "durability_echo"})]
        )
    )
    run_id = await am.pipelines.start("needs-fn", {"what": "x"})

    # A process that did not import the transform: its worker does not touch the run.
    am.pipelines._engine._transforms = TransformRegistry()
    without = am.pipelines.worker(poll_s=0.05, listen=False)
    assert await without.run(until_idle=True) == 0
    row = await run_row(am, run_id)
    assert row.status == "pending" and row.claims == 0
    with pytest.raises(TransformsMissingError, match="durability_echo"):
        await am.pipelines.execute(run_id)
    assert (await run_row(am, run_id)).claims == 0  # refusing is not counted as a crash

    # A process that has it runs it, once.
    from cam.registry.transforms import default_transforms

    am.pipelines._engine._transforms = default_transforms
    with_fn = am.pipelines.worker(poll_s=0.05, listen=False)
    assert await with_fn.run(until_idle=True) == 1
    row = await run_row(am, run_id)
    assert row.status == "succeeded" and row.claims == 1
