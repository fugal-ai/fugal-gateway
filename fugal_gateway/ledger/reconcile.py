"""The reconciler: finishes what a crash, a disconnect or a billing outage left behind.

Each pass does two things:

1. Closes OPEN rows whose deadline has passed as ABANDONED. They never produced usage, so
   nothing is billed for them.
2. Replays USAGE_KNOWN rows whose usage has been durable for longer than `replay_after_s`
   (30 s by default; younger rows still belong to the request path's own attempt). Each
   replay is `Settler.settle`: the same billing call with the same request id, which
   billing answers idempotently.

Rows are taken with `claim_unsettled`, which pushes a row's next replay out by its backoff
in the same transaction that selects it. The backoff state therefore lives in the journal
file, not in this object: it survives a restart, and it is shared by every reconciler on
the file. That is what makes it safe to run one in the gateway process and one in the
control process at once: they cannot both take a row, and if they somehow did, billing
would still record one effect.

A row that keeps failing with a transient error is never dropped or abandoned (usage that
is known is owed). It is retried at the capped interval for ever and shows up in
`health()` as `unsettled_stuck`. A row billing refuses for good (`SettleRejected`) becomes
REJECTED on that replay and is never claimed again: only USAGE_KNOWN rows are.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from .journal import LedgerJournal, _now_ms
from .settle import Settler, SettleStatus

log = logging.getLogger("fugal_gateway.ledger")

DEFAULT_REPLAY_AFTER_S = 30.0
# A failing replay waits at most this long before the next one (its backoff's cap).
DEFAULT_BACKOFF_MAX_S = 900.0


@dataclass(frozen=True)
class ReconcileReport:
    abandoned: int = 0  # OPEN rows closed at their deadline
    claimed: int = 0  # USAGE_KNOWN rows replayed
    settled: int = 0  # ... of which billing is now confirmed
    pending: int = 0  # ... of which failed again and wait for their backoff
    rejected: int = 0  # ... of which billing refused for good (now REJECTED, never retried)
    skipped: int = 0  # ... of which someone else finished first


class Reconciler:
    def __init__(
        self,
        journal: LedgerJournal,
        settler: Settler,
        *,
        replay_after_s: float = DEFAULT_REPLAY_AFTER_S,
        backoff_base_s: float = 30.0,
        backoff_max_s: float = DEFAULT_BACKOFF_MAX_S,
        batch: int = 100,
        max_batches: int = 20,
        concurrency: int = 8,
        stuck_after_attempts: int = 10,
    ) -> None:
        if batch < 1 or max_batches < 1 or concurrency < 1:
            raise ValueError("batch, max_batches and concurrency must be at least 1")
        self._journal = journal
        self._settler = settler
        self._replay_after_s = replay_after_s
        self._backoff_base_s = backoff_base_s
        self._backoff_max_s = backoff_max_s
        self._batch = batch
        self._max_batches = max_batches
        self._concurrency = concurrency
        self._stuck_after = stuck_after_attempts
        self._totals = {
            "runs": 0,
            "abandoned": 0,
            "replayed": 0,
            "settled": 0,
            "failed": 0,
            "rejected": 0,
        }
        self._last_run_at_ms: int | None = None
        self._last_error: str | None = None

    async def run_once(self) -> ReconcileReport:
        """One pass. Raises only if the journal itself cannot be read or written."""
        abandoned = len(await asyncio.to_thread(self._journal.expire_open))
        claimed = settled = pending = rejected = skipped = 0
        gate = asyncio.Semaphore(self._concurrency)

        async def replay(request_id: str) -> SettleStatus:
            async with gate:
                return (await self._settler.settle(request_id)).status

        for _ in range(self._max_batches):
            rows = await asyncio.to_thread(
                self._journal.claim_unsettled,
                self._replay_after_s,
                limit=self._batch,
                backoff_base_s=self._backoff_base_s,
                backoff_max_s=self._backoff_max_s,
            )
            statuses = await asyncio.gather(*(replay(r["request_id"]) for r in rows))
            claimed += len(rows)
            settled += sum(s is SettleStatus.SETTLED for s in statuses)
            pending += sum(s is SettleStatus.PENDING for s in statuses)
            rejected += sum(s is SettleStatus.REJECTED for s in statuses)
            skipped += sum(
                s in (SettleStatus.ALREADY_SETTLED, SettleStatus.NOT_BILLABLE) for s in statuses
            )
            if len(rows) < self._batch:
                break

        t = self._totals
        t["runs"] += 1
        t["abandoned"] += abandoned
        t["replayed"] += claimed
        t["settled"] += settled
        t["failed"] += pending
        t["rejected"] += rejected
        self._last_run_at_ms = _now_ms()
        report = ReconcileReport(abandoned, claimed, settled, pending, rejected, skipped)
        if abandoned or claimed:
            log.info("reconcile %s", report)
        return report

    async def run_forever(
        self, *, interval_s: float = 5.0, stop: asyncio.Event | None = None
    ) -> None:
        """Run passes until ``stop`` is set (or the task is cancelled). A pass that fails
        is logged and the loop carries on; `health()` shows the failure."""
        stop = stop or asyncio.Event()
        while not stop.is_set():
            try:
                await self.run_once()
                self._last_error = None
            except Exception as e:
                self._last_error = type(e).__name__
                log.error("reconcile pass failed error=%s", self._last_error)
            try:
                await asyncio.wait_for(stop.wait(), interval_s)
            except TimeoutError:
                pass

    async def health(self) -> dict[str, Any]:
        """Counts for a health endpoint: what is outstanding in the journal (shared by
        both processes) and what this reconciler has done since it started."""
        counts = dict(
            await asyncio.to_thread(
                self._journal.counts,
                overdue_after_s=self._replay_after_s,
                stuck_after_attempts=self._stuck_after,
            )
        )
        last = self._last_run_at_ms
        counts["reconciler"] = {
            **self._totals,
            "last_run_age_s": None if last is None else max(0, _now_ms() - last) // 1000,
            "last_error": self._last_error,
        }
        return counts
