"""Load harness shared by tests/test_load.py and the Phase 6 demo.

One process runs ``waves * concurrency`` agent sessions, ``concurrency`` at a time. Every session
decrypts its tenant's Copilot token (no secret cache), and a rekey loop moves every credential to
a new key-encryption key while the sessions run.
"""

from __future__ import annotations

import asyncio
import statistics
import time
from dataclasses import dataclass, field
from typing import Any

from cam import AgentManager, LocalKeyring, generate_key
from cam.specs import AgentSpec, CredentialSpec, PipelineSpec, PromptSpec, StepSpec
from cam.testing.fakes import FakeCopilotClient, FakeSession


@dataclass
class LoadReport:
    sessions: int = 0
    succeeded: int = 0
    failed: list[str] = field(default_factory=list)
    max_concurrent: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    wall_s: float = 0.0
    rekeys: int = 0
    rekeyed_credentials: int = 0
    tokens_seen: set[str] = field(default_factory=set)
    final_kek: str = ""
    fan_out_max_concurrent: int = 0

    def pct(self, q: float) -> float:
        if not self.latencies_ms:
            return 0.0
        xs = sorted(self.latencies_ms)
        return xs[min(len(xs) - 1, round(q * (len(xs) - 1)))]

    @property
    def mean_ms(self) -> float:
        return statistics.fmean(self.latencies_ms) if self.latencies_ms else 0.0


class _Model:
    def __init__(self, think_s: float) -> None:
        self.think_s = think_s
        self.active = 0
        self.max_active = 0
        self.tokens: set[str] = set()

    async def __call__(self, session: FakeSession, prompt: str) -> str:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            self.tokens.add(str((session.kwargs.get("github") or {}).get("token")))
            session.usage(200, 20)
            await asyncio.sleep(self.think_s)
            return f"ok {prompt}"
        finally:
            self.active -= 1


async def prepare(am: AgentManager, tenants: list[str]) -> None:
    """An agent, a fan-out pipeline, and one encrypted Copilot token per tenant."""
    await am.prompts.create(PromptSpec(name="load", template="You answer briefly."))
    await am.prompts.set_label("load", "prod", version=1)
    await am.agents.save_draft(AgentSpec(name="load-agent", description="x", model="m", prompt="load@prod"))
    await am.agents.publish("load-agent", label="prod")
    await am.pipelines.apply(
        PipelineSpec(
            name="fan-out",
            steps=[
                StepSpec(
                    key="fan",
                    type="parallel",
                    agent="load-agent",
                    input_template="item {{ i }}",
                    config={"over": "range(input.n) | list", "as": "i", "max_concurrency": 64},
                )
            ],
            input_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        )
    )
    for t in tenants:
        name = f"copilot-{t}-{am.application_name}"
        await am.admin.put_credential(
            CredentialSpec(name=name, kind="bearer", secret={"token": f"ghu_{t}_token"})
        )
        await am.admin.bind_copilot_token(am.application_name, name, tenant_id=t)


async def run_load(
    am: AgentManager,
    *,
    concurrency: int = 32,
    waves: int = 3,
    think_s: float = 0.3,
    tenants: list[str] | None = None,
    rekey: bool = True,
) -> LoadReport:
    tenants = tenants or ["acme", "globex", "initech", "umbrella"]
    await prepare(am, tenants)
    model = _Model(think_s)
    fake = FakeCopilotClient(model)
    am.clients._factory = lambda: fake
    am.clients._client = None
    am.vault._cache_ttl = 0  # every session decrypts its token: the worst case for the key provider
    report = LoadReport()

    old_keys = am.vault.keys
    new_keys: Any = None
    if rekey and isinstance(old_keys, LocalKeyring):
        new_keys = LocalKeyring.from_string(f"v-new:{generate_key()}")
        # Deploy the new key next to the old one first (both unwrap), then rekey under traffic.
        new_keys._keys.update(old_keys._keys)
        am.vault._keys = new_keys

    stop = asyncio.Event()

    async def rekey_loop() -> None:
        while not stop.is_set():
            r = await am.vault.rekey(actor="load-test")
            report.rekeys += 1
            report.rekeyed_credentials += r.moved
            report.final_kek = r.kek_id
            try:
                await asyncio.wait_for(stop.wait(), 0.05)
            except TimeoutError:
                pass

    async def one(i: int) -> None:
        t0 = time.monotonic()
        res = await am.run_agent("load-agent", f"request {i}", tenant_id=tenants[i % len(tenants)])
        report.latencies_ms.append((time.monotonic() - t0) * 1000)
        if res.ok:
            report.succeeded += 1
        else:
            report.failed.append(res.error or "?")

    rekeyer = asyncio.create_task(rekey_loop()) if new_keys is not None else None
    started = time.monotonic()
    sem = asyncio.Semaphore(concurrency)

    async def gated(i: int) -> None:
        async with sem:
            await one(i)

    total = concurrency * waves
    await asyncio.gather(*(gated(i) for i in range(total)))
    report.wall_s = time.monotonic() - started
    stop.set()
    if rekeyer is not None:
        await rekeyer
    report.sessions = total
    report.max_concurrent = model.max_active
    report.tokens_seen = model.tokens

    model.max_active = 0
    fan = await am.pipelines.run("fan-out", {"n": concurrency}, tenant_id=tenants[0])
    if not fan.ok:
        report.failed.append(f"fan-out: {fan.error}")
    report.fan_out_max_concurrent = model.max_active
    return report
