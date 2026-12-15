"""Phase 6 exit check: 32 concurrent sessions in one process, with credentials rekeyed under traffic."""

from __future__ import annotations

from sqlalchemy import func, select

from cam import AgentManager
from cam.db import models as m

from .load_harness import run_load


async def test_32_concurrent_sessions_with_rekey_under_traffic(admin_am: AgentManager) -> None:
    am = admin_am
    old_kek = am.vault.keys.current_kek_id
    report = await run_load(am, concurrency=32, waves=3, think_s=0.3)

    assert report.failed == []
    assert report.succeeded == report.sessions == 96
    assert report.max_concurrent == 32  # the process ran 32 sessions at once, never more
    assert report.fan_out_max_concurrent == 32
    # Three waves of 0.3 s model time: anything near 3 x 0.3 s means cam itself adds little.
    assert report.wall_s < 8, report.wall_s
    assert report.pct(0.95) < 4000

    # Each tenant's sessions used that tenant's own token, decrypted while the keys were rotating.
    assert report.tokens_seen == {
        "ghu_acme_token",
        "ghu_globex_token",
        "ghu_initech_token",
        "ghu_umbrella_token",
    }
    assert report.rekeys >= 1 and report.rekeyed_credentials >= 4
    assert report.final_kek != old_kek
    async with am.db.transaction() as s:
        names = [f"copilot-{t}-{am.application_name}" for t in ("acme", "globex", "initech", "umbrella")]
        left = await s.scalar(
            select(func.count()).select_from(m.Credential).where(m.Credential.name.in_(names),
                                                                  m.Credential.kek_id != report.final_kek)
        )  # fmt: skip
        runs = await s.scalar(
            select(func.count())
            .select_from(m.AgentRun)
            .where(m.AgentRun.application_id == am.application.id, m.AgentRun.status == "succeeded")
        )
    assert left == 0
    assert runs == 96 + 32
