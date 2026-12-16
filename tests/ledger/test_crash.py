"""Exactly-once across crashes.

The write path runs in a child process that is killed (``os._exit``, or SIGKILL from
outside) at each point where it can die. A new process then opens the same files and
reconciles. Whatever happened, a request that produced durable usage has one billing
effect and one only, and a request that did not has none.
"""

from __future__ import annotations

import json
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fugal_gateway.contracts import money
from fugal_gateway.ledger import Reconciler, Settler, SqliteJournal

from .crash_driver import EXIT_CRASH, POINTS
from .fake_billing import FileBilling
from .helpers import BILL_MICRO, COST_MICRO, KINDS, USER, amounts, make_open, new_id

REPO = Path(__file__).resolve().parents[2]
CHILD_TIMEOUT_S = 300  # was 60: a hung child still fails, a slow one under load does not
LATER_S = 2 * 3600  # past the 30 s replay age and the one-hour OPEN deadline

# After the crash and BEFORE any recovery: (journal state, billing effects).
AFTER_CRASH = {
    "open:before_commit": (None, 0),
    "after_open": ("open", 0),
    "usage_known:before_commit": ("open", 0),
    "before_billing": ("usage_known", 0),
    "after_billing": ("usage_known", 1),
    "settled:before_commit": ("usage_known", 1),
    "none": ("settled", 1),
}
# After recovery: (journal state, billing effects).
AFTER_RECOVERY = {
    "open:before_commit": (None, 0),
    "after_open": ("abandoned", 0),
    "usage_known:before_commit": ("abandoned", 0),
    "before_billing": ("settled", 1),
    "after_billing": ("settled", 1),
    "settled:before_commit": ("settled", 1),
    "none": ("settled", 1),
}


def driver(*args: object, **kw) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "tests.ledger.crash_driver", *map(str, args)],
        cwd=REPO,
        stdout=subprocess.PIPE,
        text=True,
        **kw,
    )


def later() -> int:
    return time.time_ns() // 1_000_000 + LATER_S * 1000


async def recover(db: Path, billing: FileBilling, passes: int = 3) -> None:
    """What a restarted process does: open the same file and reconcile, more than once."""
    with SqliteJournal(db, clock=later) as journal:
        reconciler = Reconciler(journal, Settler(journal, billing))
        for _ in range(passes):
            await reconciler.run_once()


def test_the_points_cover_the_whole_write_path():
    assert set(POINTS) == set(AFTER_CRASH) == set(AFTER_RECOVERY)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("point", POINTS)
async def test_killed_at_each_point_then_restarted(tmp_path, point, kind):
    db, billing_path, rid = tmp_path / "journal.sqlite", tmp_path / "billing.sqlite", new_id()
    billing = FileBilling(billing_path)

    child = driver("one", db, billing_path, rid, kind, point, stderr=subprocess.PIPE)
    # A generous bound: a loaded machine can take long to start a Python child; the bound
    # is only there so a hung child fails the test instead of hanging it.
    _, err = child.communicate(timeout=CHILD_TIMEOUT_S)
    # The exit code proves the child really died AT the point, not before or after it.
    assert child.returncode == (0 if point == "none" else EXIT_CRASH), err[-2000:]

    state, effects = AFTER_CRASH[point]
    with SqliteJournal(db) as journal:
        row = journal.get(rid)
        assert (row and row["state"]) == state
    assert len(billing.effects()) == effects

    await recover(db, billing)

    state, effects = AFTER_RECOVERY[point]
    with SqliteJournal(db, clock=later) as journal:
        row = journal.get(rid)
        assert (row and row["state"]) == state
        assert journal.unsettled(0) == [] and journal.counts()["open"] == 0
    got = billing.effects()
    assert len(got) == effects and billing.conflicts() == []
    if effects:
        want_bill = 0 if kind == "free" else BILL_MICRO
        assert got[rid]["user_id"] == USER
        assert (got[rid]["bill_micro"], got[rid]["cost_micro"]) == (want_bill, COST_MICRO)
        assert (row["bill_micro"], row["cost_micro"]) == (want_bill, COST_MICRO)
        # However many calls it took, every one carried the same amounts.
        assert {(c["bill_micro"], c["cost_micro"]) for c in billing.calls()} == {
            (want_bill, COST_MICRO)
        }
    else:
        assert billing.calls() == []


async def test_a_second_crash_during_recovery_still_charges_once(tmp_path):
    """Die after usage_known, then die again in the recovering process right after
    billing answered, then recover for real."""
    db, billing_path, rid = tmp_path / "journal.sqlite", tmp_path / "billing.sqlite", new_id()
    billing = FileBilling(billing_path)
    child = driver("one", db, billing_path, rid, "paid", "before_billing")
    child.communicate(timeout=CHILD_TIMEOUT_S)
    assert child.returncode == EXIT_CRASH and billing.effects() == {}

    # The same request id through the driver again is a restart replaying it: open and
    # usage_known are no-ops, billing takes effect, and the process dies before `settled`.
    child = driver("one", db, billing_path, rid, "paid", "after_billing")
    child.communicate(timeout=CHILD_TIMEOUT_S)
    assert child.returncode == EXIT_CRASH and list(billing.effects()) == [rid]
    with SqliteJournal(db) as journal:
        assert journal.get(rid)["state"] == "usage_known"

    await recover(db, billing)
    with SqliteJournal(db) as journal:
        assert journal.get(rid)["state"] == "settled"
    assert list(billing.effects()) == [rid] and billing.conflicts() == []


def check_invariants(db: Path, billing: FileBilling) -> dict[str, int]:
    """After recovery: SETTLED if and only if exactly one effect, at the journal's
    amounts; nothing left in flight; no effect for a row without durable usage."""
    effects, tally = billing.effects(), {}
    with SqliteJournal(db, clock=later) as journal:
        rows = [dict(r) for r in journal._conn.execute("SELECT * FROM requests")]
    for row in rows:
        rid, state = row["request_id"], row["state"]
        tally[state] = tally.get(state, 0) + 1
        assert state in ("settled", "abandoned"), (rid, state)
        if state == "settled":
            effect = effects[rid]
            assert effect["bill_micro"] == money.pico_to_micro_charge(row["bill_pico"])
            assert effect["cost_micro"] == money.pico_to_micro_cost(row["cost_pico"])
            assert effect["user_id"] == row["principal_id"]
            assert effect["pay_tier"] == row["pay_tier"]
        else:
            assert rid not in effects and row["cost_pico"] is None
    assert set(effects) == {r["request_id"] for r in rows if r["state"] == "settled"}
    assert billing.conflicts() == []
    return tally


@pytest.mark.parametrize("seed", range(4))
async def test_sigkill_at_a_random_moment_under_load(tmp_path, seed):
    db, billing_path = tmp_path / "journal.sqlite", tmp_path / "billing.sqlite"
    billing = FileBilling(billing_path)
    rng = random.Random(seed)

    for round_ in range(2):  # the second round runs on top of the first one's wreckage
        child = driver("storm", db, billing_path, seed * 10 + round_, 40)
        assert child.stdout.readline().strip() == "READY"
        time.sleep(rng.uniform(0.15, 0.7))
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=60)
        assert child.returncode in (-signal.SIGKILL, 0)

    await recover(db, billing)
    tally = check_invariants(db, billing)
    assert sum(tally.values()) > 0


async def test_two_processes_reconciling_at_once(tmp_path):
    """The gateway and the control process both run a reconciler on the same file (here
    two child processes plus this one, released together). Every row is replayed, and no
    row is replayed by more than one of them."""
    db, billing_path = tmp_path / "journal.sqlite", tmp_path / "billing.sqlite"
    go = tmp_path / "go"
    billing = FileBilling(billing_path)
    n = 90
    with SqliteJournal(db) as journal:
        for i in range(n):
            row = make_open(kind=KINDS[i % 3])
            journal.open(row)
            journal.usage_known(row.request_id, *amounts(KINDS[i % 3]))

    children = [driver("reconcile", db, billing_path, LATER_S, go) for _ in range(2)]
    for child in children:
        assert child.stdout.readline().strip() == "READY"

    with SqliteJournal(db, clock=later) as journal:
        reconciler = Reconciler(journal, Settler(journal, billing), batch=5, max_batches=1000)
        go.touch()
        claimed = [(await reconciler.run_once()).claimed]
    for child in children:
        out, _ = child.communicate(timeout=120)
        assert child.returncode == 0
        claimed.append(json.loads(out)["claimed"])

    assert sum(claimed) == n, f"each row claimed by exactly one reconciler, got {claimed}"
    assert len(billing.calls()) == n and len(billing.effects()) == n
    assert check_invariants(db, billing) == {"settled": n}
    print(f"claimed per reconciler: {claimed}")
