"""Workers: processes that claim queued pipeline runs and execute them.

    async with cam.AgentManager.from_settings(application="qa-pipeline") as am:
        await am.pipelines.worker(concurrency=4).run(stop=stop_event)

A worker claims the oldest claimable run of its application with ``FOR UPDATE SKIP LOCKED``
(so any number of workers can share a queue), keeps its lease renewed while executing, and
picks up runs whose executor died once their lease expires. It wakes on Postgres ``NOTIFY``
when a run is queued, and polls as a fallback.

On shutdown it stops claiming, gives in-flight runs ``grace_s`` to finish, then interrupts
them and releases their leases so another worker continues them right away.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import Any

from cam.pipeline.engine import LeaseLostError, PipelineEngine, PipelineResult, default_owner

log = logging.getLogger("cam.worker")


class Worker:
    def __init__(
        self,
        engine: PipelineEngine,
        *,
        concurrency: int = 4,
        poll_s: float = 1.0,
        grace_s: float = 10.0,
        owner: str | None = None,
        listen_dsn: str | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        self.engine = engine
        self.concurrency = concurrency
        self.poll_s = poll_s
        self.grace_s = grace_s
        self.owner = owner or default_owner("worker")
        self._listen_dsn = listen_dsn
        self._wake = asyncio.Event()
        self.results: list[PipelineResult] = []
        self.errors: list[tuple[uuid.UUID, str]] = []

    async def run(self, *, stop: asyncio.Event | None = None, until_idle: bool = False) -> int:
        """Claim and execute runs until ``stop`` is set (or, with ``until_idle``, nothing is left).

        Returns how many runs this worker executed.
        """
        stop = stop or asyncio.Event()
        active: dict[asyncio.Task[None], uuid.UUID] = {}
        listener = await self._listen()
        stop_wait = asyncio.create_task(stop.wait())
        executed = 0
        log.info("worker %s started (concurrency %d)", self.owner, self.concurrency)
        try:
            while not stop.is_set():
                while len(active) < self.concurrency and not stop.is_set():
                    run_id = await self.engine.claim_next(self.owner)
                    if run_id is None:
                        break
                    executed += 1
                    active[asyncio.create_task(self._execute(run_id), name=f"cam-run-{run_id}")] = run_id
                if until_idle and not active:
                    return executed
                self._wake.clear()
                wake = asyncio.create_task(self._wake.wait())
                timer = asyncio.create_task(asyncio.sleep(self.poll_s))
                done, _ = await asyncio.wait(
                    {*active, wake, timer, stop_wait}, return_when=asyncio.FIRST_COMPLETED
                )
                for t in (wake, timer):
                    t.cancel()
                for task in [t for t in active if t in done]:
                    active.pop(task)
            return executed
        finally:
            stop_wait.cancel()
            await self._shutdown(active)
            if listener is not None:
                with contextlib.suppress(Exception):
                    await listener.close()
            log.info("worker %s stopped after %d runs", self.owner, executed)

    async def _execute(self, run_id: uuid.UUID) -> None:
        try:
            result = await self.engine.execute(run_id, owner=self.owner, claimed=True)
            self.results.append(result)
            log.info("run %s: %s", run_id, result.status)
        except LeaseLostError as exc:
            self.errors.append((run_id, str(exc)))
            log.warning("run %s: %s", run_id, exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # keep the worker alive; the run's lease expires and it is retried
            self.errors.append((run_id, f"{type(exc).__name__}: {exc}"))
            log.exception("run %s failed in the worker", run_id)

    async def _shutdown(self, active: dict[asyncio.Task[None], uuid.UUID]) -> None:
        if not active:
            return
        log.info("worker %s: waiting up to %.0fs for %d runs", self.owner, self.grace_s, len(active))
        _, pending = await asyncio.wait(set(active), timeout=self.grace_s)
        for task in pending:
            task.cancel()  # the engine releases the lease; another worker continues the run
        await asyncio.gather(*pending, return_exceptions=True)

    async def _listen(self) -> Any:
        """LISTEN for queued runs, so idle workers start without waiting for the next poll."""
        if not self._listen_dsn:
            return None
        try:
            import asyncpg

            conn = await asyncpg.connect(self._listen_dsn.replace("postgresql+asyncpg://", "postgresql://"))
            await conn.add_listener("cam_run_ready", lambda *_: self._wake.set())
            return conn
        except Exception:
            log.warning("LISTEN unavailable; polling every %.1fs", self.poll_s, exc_info=True)
            return None
