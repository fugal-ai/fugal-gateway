"""Run by the crash tests in a child process: `python -m tests.ledger.crash_driver ...`.

Three modes.

``one DB BILLING REQUEST_ID KIND POINT``
    Take one request through the whole write path (open, usage_known, Billing.settle,
    settled) and kill the process with ``os._exit`` when it reaches POINT. No cleanup
    runs, no buffer is flushed, no transaction is rolled back by Python: what the next
    process finds is what a crash leaves.

``storm DB BILLING SEED N``
    Run N requests at once with random billing failures until the parent kills this
    process with SIGKILL at a moment of its choosing.

``reconcile DB BILLING CLOCK_OFFSET_S GO_FILE``
    Print READY, wait for GO_FILE to exist, then run one reconciler pass in small batches,
    as the gateway or the control process would. The wait lets a test start several at
    the same instant.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import time

from fugal_gateway.ledger import Reconciler, Settler, SqliteJournal

from .fake_billing import FileBilling
from .helpers import amounts, make_open, new_id

EXIT_CRASH = 70

# Every place the write path can die, in order.
POINTS = (
    "open:before_commit",  # the open transaction never commits
    "after_open",  # OPEN is durable; the supplier call would be in flight
    "usage_known:before_commit",  # usage arrived but was never made durable
    "before_billing",  # USAGE_KNOWN is durable; billing has not been reached
    "after_billing",  # Billing.settle returned (the effect exists); settled not yet run
    "settled:before_commit",  # the settled transaction never commits
    "none",  # no crash
)


def run_one(db: str, billing_path: str, request_id: str, kind: str, point: str) -> None:
    def crash_at(here: str) -> None:
        if here == point:
            os._exit(EXIT_CRASH)

    class CrashingBilling(FileBilling):
        async def settle(self, **kw):
            crash_at("before_billing")
            balance = await super().settle(**kw)
            crash_at("after_billing")
            return balance

    journal = SqliteJournal(db, _fault=crash_at)
    settler = Settler(journal, CrashingBilling(billing_path))
    journal.open(make_open(request_id, kind))
    crash_at("after_open")
    result = asyncio.run(settler.record_and_settle(request_id, *amounts(kind)))
    print(result.status.value, flush=True)


def run_storm(db: str, billing_path: str, seed: int, n: int) -> None:
    rng = random.Random(seed)

    class FlakyBilling(FileBilling):
        async def settle(self, **kw):
            self.script.append(rng.choice(["ok", "ok", "fail_before", "fail_after"]))
            await asyncio.sleep(rng.random() * 0.01)
            return await super().settle(**kw)

    journal = SqliteJournal(db)
    settler = Settler(journal, FlakyBilling(billing_path))

    async def one() -> None:
        kind = rng.choice(["paid", "free", "miner"])
        row = make_open(new_id(), kind)
        await asyncio.sleep(rng.random() * 0.05)
        await asyncio.to_thread(journal.open, row)
        await asyncio.sleep(rng.random() * 0.05)  # the upstream call
        if rng.random() < 0.15:
            await asyncio.to_thread(journal.abandon, row.request_id, "upstream failed")
            return
        cost = rng.randrange(1, 10**10)
        await settler.record_and_settle(
            row.request_id, *amounts(kind, cost_pico=cost, bill_pico=cost + rng.randrange(10**9))
        )

    async def main() -> None:
        print("READY", flush=True)
        await asyncio.gather(*(one() for _ in range(n)))

    asyncio.run(main())
    print("DONE", flush=True)


def run_reconcile(db: str, billing_path: str, offset_s: float, go_file: str) -> None:
    journal = SqliteJournal(db, clock=lambda: time.time_ns() // 1_000_000 + int(offset_s * 1000))
    reconciler = Reconciler(
        journal, Settler(journal, FileBilling(billing_path)), batch=5, max_batches=1000
    )
    print("READY", flush=True)
    while not os.path.exists(go_file):
        time.sleep(0.001)
    report = asyncio.run(reconciler.run_once())
    print(json.dumps({"claimed": report.claimed, "settled": report.settled}), flush=True)


if __name__ == "__main__":
    mode, args = sys.argv[1], sys.argv[2:]
    if mode == "one":
        run_one(*args)
    elif mode == "storm":
        run_storm(args[0], args[1], int(args[2]), int(args[3]))
    elif mode == "reconcile":
        run_reconcile(args[0], args[1], float(args[2]), args[3])
    else:
        raise SystemExit(f"unknown mode {mode!r}")
