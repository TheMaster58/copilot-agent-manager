"""Retention and partition upkeep. Run ``cam db maintain`` daily (cron, a scheduled job, a k8s CronJob).

* ``ensure_partitions`` creates monthly ``run_events`` partitions ahead of time, so events stop
  landing in the default partition and old months can be dropped instead of deleted row by row.
* ``prune`` deletes finished pipeline runs, finished agent runs and their events older than the
  cutoff, in batches. Running and waiting runs are never touched, nor are audit tables
  (credential events, label history, grant history).
"""

from __future__ import annotations

import builtins
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from cam.db.engine import Database
from cam.services._common import application_id
from cam.settings import SCHEMA

FINISHED = ("succeeded", "failed", "cancelled")


@dataclass(frozen=True, slots=True)
class PartitionInfo:
    name: str
    lower: datetime | None  # None for the default partition
    upper: datetime | None
    rows: int


@dataclass
class PartitionReport:
    created: builtins.list[str] = field(default_factory=list)
    existing: builtins.list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)


@dataclass
class PruneReport:
    cutoff: datetime
    pipeline_runs: int = 0
    agent_runs: int = 0
    run_events: int = 0
    partitions_dropped: builtins.list[str] = field(default_factory=list)
    dry_run: bool = False


def _month_start(d: datetime) -> datetime:
    return datetime(d.year, d.month, 1, tzinfo=UTC)


def _add_months(d: datetime, n: int) -> datetime:
    y, mth = divmod(d.month - 1 + n, 12)
    return datetime(d.year + y, mth + 1, 1, tzinfo=UTC)


def partition_name(lower: datetime) -> str:
    return f"run_events_y{lower.year:04d}m{lower.month:02d}"


class MaintenanceService:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def partitions(self) -> builtins.list[PartitionInfo]:
        async with self._db.transaction() as s:
            rows = (
                await s.execute(
                    text(
                        """
                        SELECT c.relname, pg_get_expr(c.relpartbound, c.oid), coalesce(c.reltuples, 0)::bigint
                        FROM pg_inherits i
                        JOIN pg_class c ON c.oid = i.inhrelid
                        JOIN pg_class p ON p.oid = i.inhparent
                        JOIN pg_namespace n ON n.oid = p.relnamespace
                        WHERE n.nspname = :schema AND p.relname = 'run_events'
                        ORDER BY c.relname
                        """
                    ),
                    {"schema": SCHEMA},
                )
            ).all()
        out = []
        for name, bound, est in rows:
            lower = upper = None
            if bound and "FROM" in bound:
                lo, hi = bound.split("FROM ('")[1].split("') TO ('")
                lower = datetime.fromisoformat(lo.replace(" ", "T")).astimezone(UTC)
                upper = datetime.fromisoformat(hi.rstrip("')").replace(" ", "T")).astimezone(UTC)
            out.append(PartitionInfo(name, lower, upper, max(int(est), 0)))
        return out

    async def ensure_partitions(
        self, months_ahead: int = 2, *, now: datetime | None = None
    ) -> PartitionReport:
        """Create a partition for this month (when the default partition has no rows for it) and the next ones."""
        report = PartitionReport()
        have = {p.name for p in await self.partitions()}
        start = _month_start(now or datetime.now(UTC))
        for i in range(0, months_ahead + 1):
            lower, upper = _add_months(start, i), _add_months(start, i + 1)
            name = partition_name(lower)
            if name in have:
                report.existing.append(name)
                continue
            try:
                await self._create_partition(name, lower, upper)
                report.created.append(name)
            except Exception as exc:  # the default partition already holds rows for that month
                report.skipped[name] = str(getattr(exc, "orig", exc)).splitlines()[0][:200]
        return report

    async def _create_partition(self, name: str, lower: datetime, upper: datetime) -> None:
        async with self._db.transaction() as s:
            await s.execute(
                text(
                    f'CREATE TABLE {SCHEMA}."{name}" PARTITION OF {SCHEMA}.run_events '
                    f"FOR VALUES FROM ('{lower.isoformat()}') TO ('{upper.isoformat()}')"
                )
            )

    async def prune(
        self,
        older_than_days: float,
        *,
        application: str | None = None,
        dry_run: bool = False,
        batch: int = 2000,
        now: datetime | None = None,
    ) -> PruneReport:
        """Delete finished runs (and their events) that ended before ``now - older_than_days``.

        With no ``application``, monthly event partitions that end before the cutoff are dropped
        whole. ``dry_run`` only counts.
        """
        if older_than_days <= 0:
            raise ValueError("older_than_days must be positive")
        cutoff = (now or datetime.now(UTC)) - timedelta(days=older_than_days)
        report = PruneReport(cutoff=cutoff, dry_run=dry_run)
        app_filter, params = "", {"cutoff": cutoff, "batch": batch, "finished": list(FINISHED)}
        if application is not None:
            async with self._db.transaction() as s:
                params["app"] = await application_id(s, application)
            app_filter = "AND application_id = :app"

        old_pipelines = f"""
            SELECT id FROM {SCHEMA}.pipeline_runs
            WHERE status::text = ANY(:finished) AND finished_at < :cutoff {app_filter}
        """
        old_agents = f"""
            SELECT id FROM {SCHEMA}.agent_runs
            WHERE status::text = ANY(:finished) AND finished_at < :cutoff {app_filter}
        """
        if dry_run:
            async with self._db.transaction() as s:
                report.pipeline_runs = int(
                    await s.scalar(text(f"SELECT count(*) FROM ({old_pipelines}) x"), params)
                )
                report.agent_runs = int(
                    await s.scalar(text(f"SELECT count(*) FROM ({old_agents}) x"), params)
                )
                report.run_events = int(
                    await s.scalar(
                        text(
                            f"SELECT count(*) FROM {SCHEMA}.run_events WHERE agent_run_id IN ({old_agents})"
                        ),
                        params,
                    )
                )
            return report

        while True:  # pipeline runs first: their step runs go with them; agent runs keep a NULL link
            async with self._db.transaction() as s:
                n = (
                    await s.execute(
                        text(
                            f"DELETE FROM {SCHEMA}.pipeline_runs WHERE id IN ({old_pipelines} LIMIT :batch)"
                        ),
                        params,
                    )
                ).rowcount  # type: ignore[attr-defined]
            report.pipeline_runs += n
            if n < batch:
                break
        while True:
            async with self._db.transaction() as s:
                ids = [r[0] for r in (await s.execute(text(f"{old_agents} LIMIT :batch"), params)).all()]
                if not ids:
                    break
                report.run_events += (
                    await s.execute(
                        text(f"DELETE FROM {SCHEMA}.run_events WHERE agent_run_id = ANY(:ids)"), {"ids": ids}
                    )
                ).rowcount  # type: ignore[attr-defined]
                report.agent_runs += (
                    await s.execute(
                        text(f"DELETE FROM {SCHEMA}.agent_runs WHERE id = ANY(:ids)"), {"ids": ids}
                    )
                ).rowcount  # type: ignore[attr-defined]
            if len(ids) < batch:
                break

        if application is None:
            for p in await self.partitions():
                if p.upper is not None and p.upper <= cutoff:
                    async with self._db.transaction() as s:
                        await s.execute(text(f'DROP TABLE {SCHEMA}."{p.name}"'))
                    report.partitions_dropped.append(p.name)
        return report
