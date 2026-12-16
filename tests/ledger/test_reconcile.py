"""The reconciler: replays what is owed, closes what is dead, retries what is transient
and never retries what billing refused for good."""

from __future__ import annotations

import asyncio

import pytest

from fugal_gateway.ledger import Reconciler, ReconcileReport, Settler, SqliteJournal

from .helpers import amounts
from .test_journal import opened, to_state


@pytest.fixture
def reconciler(journal, billing) -> Reconciler:
    return Reconciler(journal, Settler(journal, billing))


async def test_replays_only_rows_older_than_thirty_seconds(journal, billing, clock, reconciler):
    old = to_state(journal, "usage_known")
    clock.advance(29)
    young = to_state(journal, "usage_known", kind="free")

    assert await reconciler.run_once() == ReconcileReport()  # nothing is 30 s old yet
    assert billing.calls() == []

    clock.advance(1)
    report = await reconciler.run_once()
    assert (report.claimed, report.settled) == (1, 1)
    assert journal.get(old)["state"] == "settled" and journal.get(young)["state"] == "usage_known"

    clock.advance(29)
    assert (await reconciler.run_once()).settled == 1
    assert journal.get(young)["state"] == "settled"
    assert sorted(billing.effects()) == sorted([old, young])
    assert billing.effects()[young]["bill_micro"] == 0  # free tier: metered, not charged


async def test_the_replay_age_is_configurable(journal, billing, clock):
    rid = to_state(journal, "usage_known")
    eager = Reconciler(journal, Settler(journal, billing), replay_after_s=5)
    clock.advance(4)
    assert (await eager.run_once()).claimed == 0
    clock.advance(1)
    assert (await eager.run_once()).settled == 1
    assert journal.get(rid)["state"] == "settled"


async def test_open_rows_past_their_deadline_are_abandoned_and_never_billed(
    journal, billing, clock, reconciler
):
    dead = opened(journal)
    clock.advance(3599)
    assert (await reconciler.run_once()).abandoned == 0
    alive = opened(journal)
    clock.advance(1)
    assert (await reconciler.run_once()).abandoned == 1
    assert journal.get(dead)["state"] == "abandoned"
    assert journal.get(dead)["abandon_reason"] == "deadline"
    assert journal.get(alive)["state"] == "open"
    assert billing.calls() == []


async def test_a_transient_failure_is_retried_with_backoff(journal, billing, clock):
    reconciler = Reconciler(
        journal, Settler(journal, billing), backoff_base_s=30, backoff_max_s=100
    )
    rid = to_state(journal, "usage_known")
    clock.advance(30)

    waits = []
    for _ in range(5):  # billing is down for five replays
        billing.script.append("fail_before")
        report = await reconciler.run_once()
        assert (report.claimed, report.pending, report.settled) == (1, 1, 0)
        row = journal.get(rid)
        assert row["state"] == "usage_known" and row["last_error"] == "BillingDown"
        wait_s = (row["next_replay_at_ms"] - clock.ms) // 1000
        waits.append(wait_s)

        # Not replayed again until its backoff has passed, however often a pass runs.
        clock.advance(wait_s - 1)
        assert (await reconciler.run_once()).claimed == 0
        clock.advance(1)

    assert waits == [30, 60, 100, 100, 100]  # base, doubling, capped
    assert journal.get(rid)["replay_attempts"] == 5 and len(billing.calls()) == 5

    report = await reconciler.run_once()  # billing is back
    assert (report.claimed, report.settled) == (1, 1)
    assert journal.get(rid)["state"] == "settled"
    assert list(billing.effects()) == [rid] and len(billing.calls()) == 6


async def test_a_lost_response_is_replayed_to_one_effect(journal, billing, clock, reconciler):
    rid = opened(journal)
    billing.script.append("fail_after")  # charged, but the gateway never heard back
    await Settler(journal, billing).record_and_settle(rid, *amounts())
    assert journal.get(rid)["state"] == "usage_known" and len(billing.effects()) == 1

    clock.advance(30)
    assert (await reconciler.run_once()).settled == 1
    assert journal.get(rid)["state"] == "settled"
    assert len(billing.effects()) == 1 and len(billing.calls()) == 2 and not billing.conflicts()


async def test_settle_rejected_is_recorded_once_and_never_replayed(
    journal, billing, clock, reconciler
):
    refused = to_state(journal, "usage_known", kind="miner")
    clock.advance(1)
    transient = to_state(journal, "usage_known")
    clock.advance(30)
    billing.script.extend(["reject", "fail_before"])  # claimed oldest first, one at a time

    report = await Reconciler(journal, Settler(journal, billing), concurrency=1).run_once()
    assert (report.claimed, report.rejected, report.pending, report.settled) == (2, 1, 1, 0)
    row = journal.get(refused)
    assert row["state"] == "rejected" and row["replay_attempts"] == 1
    assert journal.get(transient)["state"] == "usage_known"

    # For as long as anyone likes: the refused row is never claimed, never sent to
    # billing again; the transient one is retried and settles.
    for _ in range(6):
        clock.advance(3600)
        await reconciler.run_once()
    assert journal.get(refused) == row
    assert journal.get(transient)["state"] == "settled"
    assert [c["ref"] for c in billing.calls()].count(refused) == 1
    assert list(billing.effects()) == [transient]

    health = await reconciler.health()
    assert health["rejected"] == 1 and health["unsettled"] == 0
    assert health["miner_rows_unassigned"] == 1  # the miner still served it


async def test_a_row_someone_else_finished_after_the_claim_is_skipped(
    journal, billing, clock, monkeypatch
):
    """The other process settles a row between this reconciler's claim and its replay.
    The replay finds it SETTLED and does not call billing again."""
    rid = to_state(journal, "usage_known")
    clock.advance(30)
    settler = Settler(journal, billing)
    claim = journal.claim_unsettled

    def claim_then_lose_the_race(*args, **kw):
        rows = claim(*args, **kw)
        for row in rows:
            journal.settled(row["request_id"], 777)  # "the other process" marks it first
        return rows

    monkeypatch.setattr(journal, "claim_unsettled", claim_then_lose_the_race)
    report = await Reconciler(journal, settler).run_once()
    assert (report.claimed, report.skipped, report.settled) == (1, 1, 0)
    assert billing.calls() == [] and journal.get(rid)["balance_micro"] == 777


async def test_a_backlog_larger_than_one_batch_is_drained(journal, billing, clock):
    rows = [to_state(journal, "usage_known", kind=k) for k in ("paid", "free", "miner") * 9]
    clock.advance(30)
    reconciler = Reconciler(journal, Settler(journal, billing), batch=4, concurrency=3)
    report = await reconciler.run_once()
    assert (report.claimed, report.settled) == (27, 27)
    assert sorted(billing.effects()) == sorted(rows) and len(billing.calls()) == 27


async def test_two_reconcilers_in_one_process_do_not_replay_a_row_twice(
    db_path, journal, billing, clock
):
    rows = [to_state(journal, "usage_known") for _ in range(40)]
    clock.advance(30)
    with SqliteJournal(db_path, clock=clock) as second:
        a = Reconciler(journal, Settler(journal, billing), batch=3)
        b = Reconciler(second, Settler(second, billing), batch=3)
        reports = await asyncio.gather(a.run_once(), b.run_once())
    assert sum(r.claimed for r in reports) == 40
    assert len(billing.calls()) == 40 and sorted(billing.effects()) == sorted(rows)


async def test_health_counts(journal, billing, clock, reconciler):
    empty = await reconciler.health()
    assert empty["unsettled"] == 0 and empty["reconciler"]["last_run_age_s"] is None

    stuck = to_state(journal, "usage_known")
    clock.advance(30)
    for _ in range(3):
        billing.script.append("fail_before")
        await Reconciler(
            journal, Settler(journal, billing), backoff_base_s=1, backoff_max_s=1
        ).run_once()
        clock.advance(1)
    opened(journal)
    to_state(journal, "usage_known")

    watcher = Reconciler(journal, Settler(journal, billing), stuck_after_attempts=3)
    health = await watcher.health()
    assert health["open"] == 1
    assert health["unsettled"] == 2 and health["unsettled_overdue"] == 1
    assert health["unsettled_stuck"] == 1 and health["oldest_unsettled_age_s"] == 33
    assert health["reconciler"]["runs"] == 0

    billing.script.append("fail_before")
    await watcher.run_once()
    health = await watcher.health()
    assert health["reconciler"] == {
        "runs": 1,
        "abandoned": 0,
        "replayed": 1,
        "settled": 0,
        "failed": 1,
        "rejected": 0,
        "last_run_age_s": 0,
        "last_error": None,
    }
    assert journal.get(stuck)["replay_attempts"] == 4


async def test_run_forever_keeps_going_after_a_failed_pass_and_stops_on_request(
    journal, billing, clock, monkeypatch
):
    rid = to_state(journal, "usage_known")
    clock.advance(30)
    reconciler = Reconciler(journal, Settler(journal, billing))
    real, passes = journal.expire_open, []

    def flaky():
        passes.append(1)
        if len(passes) == 1:
            raise OSError("disk hiccup")
        return real()

    monkeypatch.setattr(journal, "expire_open", flaky)
    stop = asyncio.Event()
    loop = asyncio.create_task(reconciler.run_forever(interval_s=0.01, stop=stop))
    for _ in range(500):
        if journal.get(rid)["state"] == "settled":
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(loop, 5)
    assert journal.get(rid)["state"] == "settled" and len(passes) >= 2
    assert (await reconciler.health())["reconciler"]["last_error"] is None


def test_bad_settings_are_refused(journal, billing):
    for bad in ({"batch": 0}, {"max_batches": 0}, {"concurrency": 0}):
        with pytest.raises(ValueError):
            Reconciler(journal, Settler(journal, billing), **bad)
