"""The settler: one billing effect per request, in the right order, at the right amounts."""

from __future__ import annotations

import asyncio

import pytest

from fugal_gateway.contracts.money import MoneyError
from fugal_gateway.contracts.types import Charge, Cost, CostSource, PayTier, PrincipalKind
from fugal_gateway.ledger import Settler, SettleStatus, SqliteJournal, UnknownRequest

from .fake_billing import START_BALANCE_MICRO, FileBilling
from .helpers import (
    BILL_MICRO,
    COST_MICRO,
    COST_PICO,
    KINDS,
    USAGE,
    USER,
    amounts,
    make_open,
    new_id,
)
from .test_journal import opened, to_state


@pytest.fixture
def settler(journal, billing) -> Settler:
    return Settler(journal, billing)


@pytest.mark.parametrize("kind", KINDS)
async def test_one_call_at_the_journal_amounts_rounded_up(journal, billing, settler, kind):
    rid = opened(journal, kind)
    result = await settler.record_and_settle(rid, *amounts(kind))

    bill_micro = 0 if kind == "free" else BILL_MICRO
    assert result.status is SettleStatus.SETTLED
    assert (result.bill_micro, result.cost_micro) == (bill_micro, COST_MICRO)
    assert result.balance_micro == START_BALANCE_MICRO - bill_micro

    (call,) = billing.calls()
    assert call["ref"] == rid and call["user_id"] == USER
    assert (call["bill_micro"], call["cost_micro"]) == (bill_micro, COST_MICRO)
    assert call["pay_tier"] == ("free" if kind == "free" else "paid")
    assert list(billing.effects()) == [rid]

    row = journal.get(rid)
    assert row["state"] == "settled" and row["balance_micro"] == result.balance_micro
    assert (row["bill_micro"], row["cost_micro"]) == (bill_micro, COST_MICRO)


async def test_free_tier_requests_are_settled_too(journal, billing, settler):
    rid = opened(journal, "free")
    result = await settler.record_and_settle(rid, *amounts("free"))
    assert result.status is SettleStatus.SETTLED and result.bill_micro == 0
    effect = billing.effects()[rid]
    assert effect["bill_micro"] == 0 and effect["cost_micro"] == COST_MICRO  # metered
    assert journal.get(rid)["state"] == "settled"


async def test_the_principal_is_rebuilt_exactly(journal, db_path):
    seen = []

    class Recorder(FileBilling):
        async def settle(self, *, principal, pay_tier, **kw):
            seen.append((principal, pay_tier))
            return await super().settle(principal=principal, pay_tier=pay_tier, **kw)

    row = make_open(kind="paid")
    journal.open(row)
    await Settler(journal, Recorder(db_path.with_name("b.sqlite"))).record_and_settle(
        row.request_id, *amounts()
    )
    assert seen == [(row.principal, PayTier.PAID)]
    assert seen[0][0].kind is PrincipalKind.API_KEY


async def test_usage_is_durable_before_billing_is_called(journal, db_path, tmp_path):
    """At the moment billing is called, a separate connection (which sees only committed
    data) must already find the row USAGE_KNOWN with its amounts."""
    seen = []

    class Witness(FileBilling):
        async def settle(self, *, ref, **kw):
            with SqliteJournal(db_path) as other:
                row = other.get(ref)
            seen.append((row["state"], row["bill_pico"], row["cost_pico"]))
            return await super().settle(ref=ref, **kw)

    rid = opened(journal)
    await Settler(journal, Witness(tmp_path / "b.sqlite")).record_and_settle(rid, *amounts())
    usage, cost, charge = amounts()
    assert seen == [("usage_known", charge.bill_pico, cost.pico)]


@pytest.mark.parametrize("mode", ["fail_before", "fail_after"])
async def test_a_billing_failure_raises_nothing_and_leaves_usage_known(
    journal, billing, settler, mode
):
    rid = opened(journal)
    billing.script.append(mode)
    result = await settler.record_and_settle(rid, *amounts())  # does not raise

    assert result.status is SettleStatus.PENDING and result.error == "BillingDown"
    row = journal.get(rid)
    assert row["state"] == "usage_known" and row["last_error"] == "BillingDown"
    assert row["balance_micro"] is None
    assert len(billing.effects()) == (1 if mode == "fail_after" else 0)

    # The replay finishes it: a second call, still one effect.
    again = await settler.settle(rid)
    assert again.status is SettleStatus.SETTLED
    assert journal.get(rid)["state"] == "settled"
    assert len(billing.calls()) == 2 and list(billing.effects()) == [rid]
    assert billing.conflicts() == []


async def test_a_slow_billing_call_times_out_as_pending(journal, tmp_path):
    class Slow(FileBilling):
        async def settle(self, **kw):
            await asyncio.sleep(30)

    rid = opened(journal)
    settler = Settler(journal, Slow(tmp_path / "b.sqlite"), billing_timeout_s=0.05)
    result = await settler.record_and_settle(rid, *amounts())
    assert result.status is SettleStatus.PENDING and result.error == "TimeoutError"
    assert journal.get(rid)["state"] == "usage_known"


async def test_a_slow_billing_call_is_left_to_finish_never_cancelled(journal, tmp_path):
    """Load test 2026-12-07: ``asyncio.wait_for`` cancelled the Supabase call at the timeout,
    and a call cancelled while it waits for a connection locks the HTTP pool for good. Past
    the timeout the call now carries on; its charge lands once, and the replay of the row
    (in doubt) settles it without a second effect."""
    finished = asyncio.Event()

    class Slow(FileBilling):  # the first call is slow; the replay is not
        async def settle(self, **kw):
            if finished.is_set():
                return await super().settle(**kw)
            try:
                await asyncio.sleep(0.2)
                return await super().settle(**kw)
            finally:
                finished.set()

    billing = Slow(tmp_path / "b.sqlite")
    rid = opened(journal)
    settler = Settler(journal, billing, billing_timeout_s=0.05)
    result = await settler.record_and_settle(rid, *amounts())
    assert result.status is SettleStatus.PENDING and result.error == "TimeoutError"
    await asyncio.wait_for(finished.wait(), 5)
    assert list(billing.effects()) == [rid]  # it was not cancelled: the charge landed

    again = await settler.settle(rid)
    assert again.status is SettleStatus.SETTLED
    assert list(billing.effects()) == [rid] and billing.conflicts() == []
    row = journal.get(rid)
    assert row["state"] == "settled" and row["collected_micro"] == 0  # in doubt: none counted


@pytest.mark.parametrize("bad", [1.5, 100.0, None, True, "100"])
async def test_a_balance_that_is_not_an_integer_is_a_failure(journal, tmp_path, bad):
    class Broken(FileBilling):
        async def settle(self, **kw):
            await super().settle(**kw)
            return bad

    rid = opened(journal)
    billing = Broken(tmp_path / "b.sqlite")
    result = await Settler(journal, billing).record_and_settle(rid, *amounts())
    assert result.status is SettleStatus.PENDING and result.error == "BadBalance"
    row = journal.get(rid)
    assert row["state"] == "usage_known" and row["balance_micro"] is None


async def test_a_failed_settled_mark_is_pending_and_the_replay_fixes_it(
    journal, billing, settler, monkeypatch
):
    rid = opened(journal)
    real = journal.settled
    calls = []

    def flaky(request_id, balance_micro, **kw):
        calls.append((request_id, kw.get("exact")))
        if len(calls) == 1:
            raise OSError("disk full")
        return real(request_id, balance_micro, **kw)

    monkeypatch.setattr(journal, "settled", flaky)
    first = await settler.record_and_settle(rid, *amounts())
    assert first.status is SettleStatus.PENDING and first.error == "OSError"
    assert journal.get(rid)["state"] == "usage_known" and len(billing.effects()) == 1

    second = await settler.settle(rid)
    assert second.status is SettleStatus.SETTLED
    assert len(billing.effects()) == 1 and len(billing.calls()) == 2
    # The first call was applied but its balance never written: the replay's balance is
    # the account's current one, so the collection is recorded conservatively (nothing).
    assert [exact for _, exact in calls] == [True, False]
    row = journal.get(rid)
    assert row["collected_micro"] == 0 and journal.counts()["anomalies"] == 1


@pytest.mark.parametrize("state", ["open", "abandoned", "never opened"])
async def test_no_billing_call_without_durable_usage(journal, billing, settler, state):
    rid = new_id() if state == "never opened" else to_state(journal, state)
    result = await settler.settle(rid)
    assert result.status is SettleStatus.NOT_BILLABLE
    assert billing.calls() == []


async def test_settling_twice_calls_billing_once(journal, billing, settler):
    rid = opened(journal)
    first = await settler.record_and_settle(rid, *amounts())
    again = await settler.settle(rid)
    repeat = await settler.record_and_settle(rid, *amounts())
    assert again.status is repeat.status is SettleStatus.ALREADY_SETTLED
    assert again.balance_micro == first.balance_micro
    assert len(billing.calls()) == 1


async def test_concurrent_settles_share_one_attempt(journal, tmp_path):
    gate = asyncio.Event()

    class Gated(FileBilling):
        async def settle(self, **kw):
            await gate.wait()
            return await super().settle(**kw)

    billing = Gated(tmp_path / "b.sqlite")
    settler = Settler(journal, billing)
    rid = to_state(journal, "usage_known")
    tasks = [asyncio.create_task(settler.settle(rid)) for _ in range(10)]
    await asyncio.sleep(0.05)
    gate.set()
    results = await asyncio.gather(*tasks)
    assert {r.status for r in results} == {SettleStatus.SETTLED}
    assert len(billing.calls()) == 1


async def test_a_cancelled_request_task_still_settles(journal, tmp_path):
    """The old server skipped the charge when the client went away. Here the request
    task is cancelled while billing is in flight, and the charge still completes."""
    entered, gate = asyncio.Event(), asyncio.Event()

    class Gated(FileBilling):
        async def settle(self, **kw):
            entered.set()
            await gate.wait()
            return await super().settle(**kw)

    billing = Gated(tmp_path / "b.sqlite")
    settler = Settler(journal, billing)
    rid = opened(journal)
    request = asyncio.create_task(settler.record_and_settle(rid, *amounts()))
    await entered.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert settler.in_flight > 0 and journal.get(rid)["state"] == "usage_known"

    gate.set()
    assert await settler.drain(timeout_s=5) is True
    assert journal.get(rid)["state"] == "settled" and list(billing.effects()) == [rid]
    assert settler.in_flight == 0


async def test_drain_reports_what_did_not_finish(journal, tmp_path):
    class Stuck(FileBilling):
        async def settle(self, **kw):
            await asyncio.sleep(30)

    settler = Settler(journal, Stuck(tmp_path / "b.sqlite"))
    rid = opened(journal)
    request = asyncio.create_task(settler.record_and_settle(rid, *amounts()))
    await asyncio.sleep(0.05)
    assert await settler.drain(timeout_s=0.05) is False
    request.cancel()
    assert journal.get(rid)["state"] == "usage_known"  # the reconciler's job now
    for task in asyncio.all_tasks() - {asyncio.current_task()}:
        task.cancel()


# ------------------------------------------------------------------ rejection


async def test_settle_rejected_moves_the_row_to_rejected_exactly_once(journal, billing, settler):
    rid = opened(journal, "miner")
    billing.script.append("reject")
    result = await settler.record_and_settle(rid, *amounts("miner"))  # does not raise

    assert result.status is SettleStatus.REJECTED and result.error == "SettleRejected"
    row = journal.get(rid)
    assert row["state"] == "rejected"
    assert row["rejected_reason"] == "scripted refusal: account deleted"
    assert row["cost_pico"] == COST_PICO and row["miner_earn_pico"] == COST_PICO  # kept
    assert (row["bill_micro"], row["cost_micro"]) == (BILL_MICRO, COST_MICRO)
    assert row["balance_micro"] is None and row["settled_at_ms"] is None
    assert billing.effects() == {}

    # Never sent to billing again, whoever asks.
    for _ in range(3):
        again = await settler.settle(rid)
        assert again.status is SettleStatus.REJECTED
    repeat = await settler.record_and_settle(rid, *amounts("miner"))
    assert repeat.status is SettleStatus.REJECTED
    assert len(billing.calls()) == 1
    assert journal.get(rid) == row


async def test_a_replay_that_does_not_match_is_rejected_not_charged_twice(journal, billing):
    """If billing already holds different amounts for this request id, the replay is
    refused for good: one effect, the row REJECTED, and it shows in the conflict log."""
    rid = to_state(journal, "usage_known")
    row = make_open(request_id=rid)
    await billing.settle(
        ref=rid, principal=row.principal, cost_micro=1, bill_micro=2, pay_tier=PayTier.PAID
    )
    result = await Settler(journal, billing).settle(rid)
    assert result.status is SettleStatus.REJECTED
    assert journal.get(rid)["state"] == "rejected"
    assert billing.effects()[rid]["bill_micro"] == 2 and billing.conflicts() == [rid]


async def test_a_failed_rejected_mark_stays_pending(journal, billing, settler, monkeypatch):
    rid = to_state(journal, "usage_known")
    real = journal.rejected
    monkeypatch.setattr(journal, "rejected", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    billing.script.append("reject")
    result = await settler.settle(rid)
    assert result.status is SettleStatus.PENDING
    assert journal.get(rid)["state"] == "usage_known"

    monkeypatch.setattr(journal, "rejected", real)
    billing.script.append("reject")
    assert (await settler.settle(rid)).status is SettleStatus.REJECTED
    assert journal.get(rid)["state"] == "rejected"


# ----------------------------------------------------- usage that is not durable


@pytest.mark.parametrize("bad", [0.5, 1728395048.0, True, None])
async def test_a_float_amount_raises_and_bills_nothing(journal, billing, settler, bad):
    rid = opened(journal)
    with pytest.raises(MoneyError):
        await settler.record_and_settle(
            rid,
            USAGE,
            Cost(COST_PICO, CostSource.REPORTED),
            Charge(cost_pico=COST_PICO, bill_pico=bad, policy="legacy_margin"),
        )
    assert journal.get(rid)["state"] == "open" and billing.calls() == []


async def test_usage_for_a_request_never_opened_raises_and_bills_nothing(billing, settler):
    with pytest.raises(UnknownRequest):
        await settler.record_and_settle(new_id(), *amounts())
    assert billing.calls() == []


async def test_usage_after_abandon_is_not_billed(journal, billing, settler):
    rid = to_state(journal, "abandoned")
    result = await settler.record_and_settle(rid, *amounts())
    assert result.status is SettleStatus.NOT_BILLABLE
    assert billing.calls() == [] and journal.counts()["anomalies"] == 1
