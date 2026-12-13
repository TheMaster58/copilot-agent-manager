"""End-to-end demo for a delivery phase. Writes a Markdown report.

    python scripts/phase_demo.py --phase 1 [--dsn postgresql://...] [--report demo.md]

In GitHub Actions the report goes to the run summary ($GITHUB_STEP_SUMMARY), so it
can be read on a phone. The script exits non-zero if any check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import traceback
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from sqlalchemy import text

from cam import AgentManager, CamSettings, ToolRegistry, ValidationFailedError
from cam.apply import ApplyReport, apply_definitions
from cam.db import migrate
from cam.specs import AgentSpec

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples" / "qa"


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.checks: list[tuple[str, bool]] = []

    def h(self, text_: str) -> None:
        self.lines += ["", f"### {text_}", ""]

    def p(self, text_: str) -> None:
        self.lines += [text_, ""]

    def table(self, header: list[str], rows: list[list[Any]]) -> None:
        self.lines.append("")
        self.lines.append("| " + " | ".join(header) + " |")
        self.lines.append("|" + "---|" * len(header))
        for r in rows:
            self.lines.append(
                "| " + " | ".join("" if v is None else str(v).replace("|", "\\|") for v in r) + " |"
            )
        self.lines.append("")

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, ok))
        self.lines.append(f"- {'✅' if ok else '❌'} {name}{f' — {detail}' if detail else ''}")

    def render(self, title: str) -> str:
        passed = sum(ok for _, ok in self.checks)
        head = [f"## {title}", "", f"**{passed}/{len(self.checks)} checks passed**", ""]
        return "\n".join(head + self.lines) + "\n"


def changes_table(r: Report, rep: ApplyReport) -> None:
    r.table(["kind", "name", "action", "version", "detail"],
            [[c.kind, c.name, c.action, c.version, c.detail] for c in rep.changes])  # fmt: skip


async def phase1(dsn: str, r: Report) -> None:
    settings = CamSettings(dsn=dsn)

    r.h("1. Install the schema")
    await migrate.upgrade(dsn)
    current = await migrate.current(dsn)
    r.check("migrations applied", current == migrate.head_revision(), f"revision `{current}`")

    r.h("2. Apply the example definitions (examples/qa/v1)")
    rep = await apply_definitions(EXAMPLES / "v1", settings=settings, actor="phase-demo")
    changes_table(r, rep)
    r.check(
        "agents created",
        {c.name for c in rep.changes if c.kind == "agent"} == {"code-reader", "test-planner"},
    )

    r.h("3. Apply the same file again")
    again = await apply_definitions(EXAMPLES / "v1", settings=settings, actor="phase-demo")
    r.check("second apply changes nothing", not again.changed)

    r.h("4. Apply the second revision (examples/qa/v2)")
    v2 = await apply_definitions(EXAMPLES / "v2", settings=settings, actor="phase-demo")
    changes_table(r, v2)

    async with AgentManager.from_settings(settings, application="qa-pipeline", registry=ToolRegistry()) as am:
        reader = await am.agents.versions("code-reader")
        planner = await am.agents.versions("test-planner")
        r.table(
            ["agent", "version", "status", "model", "prompt", "labels"],
            [
                [
                    v.agent,
                    v.version,
                    v.status,
                    v.model,
                    f"{v.prompt} v{v.prompt_version}",
                    ", ".join(v.labels),
                ]
                for v in reader + planner
            ],
        )
        r.check(
            "code-reader got v2 with the new model",
            reader[-1].version == 2 and reader[-1].model == "gpt-5.4-mini",
        )
        r.check(
            "test-planner got v2 pinned to prompt v2",
            planner[-1].version == 2 and planner[-1].prompt_version == 2,
        )
        r.check("prod label moved to v2", (await am.agents.get("code-reader@prod")).version == 2)

        r.h("5. Roll back code-reader by moving the prod label")
        await am.agents.set_label(
            "code-reader", "prod", version=1, actor="phase-demo", reason="demo rollback"
        )
        r.check("prod points at v1 again", (await am.agents.get("code-reader")).version == 1)
        hist = await am.agents.label_history("code-reader")
        r.table(["label", "from", "to", "by", "reason"],
                [[h["label"], h["from_version"], h["to_version"], h["moved_by"], h["reason"]] for h in hist])  # fmt: skip

        r.h("6. Publishing is validated")
        try:
            await am.agents.save_draft(
                AgentSpec(
                    name="broken",
                    description="x",
                    model="gpt-5.4",
                    prompt="nope@prod",
                    tools=["no_such_tool"],
                )
            )
            r.check("invalid agent refused", False, "draft was accepted")
        except ValidationFailedError as exc:
            r.p("Refused with:\n" + "\n".join(f"- {p}" for p in exc.problems))
            r.check("invalid agent refused", len(exc.problems) == 2, f"{len(exc.problems)} problems reported")

        r.h("7. Published versions are frozen by the database")
        frozen = False
        try:
            async with am.db.transaction() as s:
                await s.execute(
                    text("UPDATE agent_versions SET model = 'tampered' WHERE status = 'published'")
                )
        except Exception as exc:
            frozen = "cannot be changed" in str(exc)
            r.p(f"Postgres said: `{str(exc).splitlines()[0][:160]}`")
        r.check("direct UPDATE of a published version is refused", frozen)


PHASES: dict[int, Callable[[str, Report], Awaitable[None]]] = {1: phase1}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", type=int, default=1, choices=sorted(PHASES))
    ap.add_argument("--dsn", default=os.environ.get("CAM_DSN"))
    ap.add_argument("--report", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    args = ap.parse_args()
    if not args.dsn:
        print("set CAM_DSN or pass --dsn", file=sys.stderr)
        return 2

    r = Report()
    try:
        await PHASES[args.phase](args.dsn, r)
    except Exception:
        r.check("demo ran to the end", False)
        r.lines += ["```", traceback.format_exc()[-3000:], "```"]
    md = r.render(f"Phase {args.phase} demo")
    print(md)
    if args.report:
        with open(args.report, "a", encoding="utf-8") as fh:  # noqa: ASYNC230 - one small write at exit
            fh.write(md)
    return 0 if r.checks and all(ok for _, ok in r.checks) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
