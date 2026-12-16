"""Periodic jobs for the control process (and for the reconciler inside ``serve``).

A job is a name, an interval and an async function. ``JobRunner`` runs each on its own
schedule until told to stop; a job that raises is logged by exception class and tried
again at its next interval, and never takes the others down.

A later package adds its jobs (credit grants) with ``register_job_factory``: a function
from the control context to the jobs it wants run. ``fugal-gateway control`` calls every
registered factory at start-up. (The miner side's jobs, the registry's, the feedback pass
and the epoch finalizer, exist only when miner supply is switched on, so
``cli.build_control`` adds them itself from ``fugal_gateway.control``.) ::

    from fugal_gateway.handlers.jobs import PeriodicJob, register_job_factory

    @register_job_factory
    def grants(ctx):
        return [PeriodicJob("credit-grants", 60.0, lambda: grant_once(ctx.journal))]

Nothing here may spend money at start-up: a job's first run is one interval after start
unless it says ``run_at_start=True``, and a job that could make a paid call must refuse to
run without its own approval reference (CLAUDE.md rule 1).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("fugal_gateway.jobs")


@dataclass(frozen=True)
class PeriodicJob:
    name: str
    interval_s: float
    run: Callable[[], Awaitable[Any]]
    run_at_start: bool = False

    def __post_init__(self) -> None:
        if not self.name or self.interval_s <= 0:
            raise ValueError("a job needs a name and a positive interval")


@dataclass
class JobState:
    runs: int = 0
    failures: int = 0
    last_error: str | None = None  # an exception class name, never a message
    last_run_at: float | None = None
    last_duration_s: float | None = None


JobFactory = Callable[[Any], Iterable[PeriodicJob]]
_FACTORIES: list[JobFactory] = []


def register_job_factory(factory: JobFactory) -> JobFactory:
    """Register a function ``(control context) -> jobs`` for ``fugal-gateway control``.
    Usable as a decorator. Registering the same function twice is a no-op."""
    if factory not in _FACTORIES:
        _FACTORIES.append(factory)
    return factory


def job_factories() -> tuple[JobFactory, ...]:
    return tuple(_FACTORIES)


@dataclass
class JobRunner:
    jobs: list[PeriodicJob] = field(default_factory=list)
    clock: Callable[[], float] = time.time

    def __post_init__(self) -> None:
        self.state: dict[str, JobState] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._stop = asyncio.Event()
        for j in list(self.jobs):
            self._check(j)

    def _check(self, job: PeriodicJob) -> None:
        if job.name in self.state:
            raise ValueError(f"job {job.name!r} is registered twice")
        self.state[job.name] = JobState()

    def register(self, job: PeriodicJob) -> None:
        """Add a job. If the runner has started, the job starts now."""
        self._check(job)
        self.jobs.append(job)
        if self._tasks:
            self._tasks.append(asyncio.create_task(self._loop(job), name=f"job-{job.name}"))

    def start(self) -> None:
        if self._tasks:
            return
        self._stop.clear()
        self._tasks = [asyncio.create_task(self._loop(j), name=f"job-{j.name}") for j in self.jobs]

    async def stop(self) -> None:
        """Ask every job loop to end and wait for the pass that is running to finish."""
        self._stop.set()
        tasks, self._tasks = self._tasks, []
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        """Start, then wait until ``stop`` is set (or this task is cancelled), then stop."""
        self.start()
        try:
            await (stop or asyncio.Event()).wait()
        finally:
            await self.stop()

    async def run_once(self, name: str) -> bool:
        """Run one job now. True if it finished without raising."""
        job = next(j for j in self.jobs if j.name == name)
        return await self._run(job)

    def status(self) -> dict[str, dict[str, Any]]:
        now = self.clock()
        return {
            name: {
                "runs": s.runs,
                "failures": s.failures,
                "last_error": s.last_error,
                "last_run_age_s": None if s.last_run_at is None else int(now - s.last_run_at),
            }
            for name, s in self.state.items()
        }

    async def _run(self, job: PeriodicJob) -> bool:
        s = self.state[job.name]
        started = self.clock()
        try:
            await job.run()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never str(e): messages can carry a URL or a body
            s.failures += 1
            s.last_error = type(e).__name__
            log.error("job %s failed error=%s", job.name, s.last_error)
            return False
        else:
            s.last_error = None
            return True
        finally:
            s.runs += 1
            s.last_run_at = self.clock()
            s.last_duration_s = s.last_run_at - started

    async def _loop(self, job: PeriodicJob) -> None:
        if job.run_at_start and not self._stop.is_set():
            await self._run(job)
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), job.interval_s)
            except TimeoutError:
                await self._run(job)
