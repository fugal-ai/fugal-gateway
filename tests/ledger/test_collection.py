"""A miner earns only on dollars actually collected.

Billing's settle applies a charge even when the credit does not cover it and reports the
balance after it, which can be negative. The journal records what was collected
(``collected_micro``) and the finalizer pays ``floor(earn * collected / bill)``; REJECTED and
ABANDONED rows pay nothing. The property test drives many concurrent requests from one
account with too little credit through the real journal, settler and aggregation, and
checks that the miners are never paid more than was collected.
"""

from __future__ import annotations

import asyncio
import random
import sqlite3
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from fugal_gateway.contracts import money
from fugal_gateway.contracts.money import MoneyError, Usage
from fugal_gateway.contracts.types import Charge, Cost, CostSource, PayTier, SettleRejected
from fugal_gateway.finalizer.artifact import aggregate, effective_earn_pico
from fugal_gateway.ledger import Settler, SqliteJournal
from fugal_gateway.ledger.journal import SCHEMA_VERSION, JournalError, collected_micro

from .helpers import amounts, make_open, new_id

FIXTURES = Path(__file__).parent / "fixtures"


# ------------------------------------------------------------------------ the formula


@pytest.mark.parametrize(
    ("bill", "balance", "stake", "want"),
    [
        (100, 500, 0, 100),  # covered
        (100, 0, 0, 100),  # exactly covered
        (100, -1, 0, 99),  # one microdollar short
        (100, -100, 0, 0),  # none of it
        (100, -5000, 0, 0),  # already in debt before this charge
        (0, -5000, 0, 0),  # nothing billed, nothing collected
        (100, -100, 40, 40),  # the stake part is always collected
        (100, -30, 40, 70),
    ],
)
def test_collected_micro(bill, balance, stake, want):
    assert collected_micro(bill, balance, stake_micro=stake) == want


def test_collected_micro_refuses_a_stake_part_above_the_bill():
    with pytest.raises(MoneyError):
        collected_micro(10, 0, stake_micro=11)


def miner_row(journal: SqliteJournal, *, earn: int, bill: int) -> str:
    rid = new_id()
    journal.open(make_open(rid, "miner"))
    journal.usage_known(
        rid,
        Usage(input_tokens=10, output_tokens=10),
        Cost(earn, CostSource.PRICED),
        Charge(cost_pico=earn, bill_pico=bill, miner_earn_pico=earn, policy="market"),
    )
    return rid


def test_settled_records_what_was_collected_and_the_miner_earns_that_fraction(journal):
    rid = miner_row(journal, earn=40_000_000, bill=50_000_000)  # 50 micro
    journal.settled(rid, -30)  # 20 of the 50 microdollars were covered
    row = journal.get(rid)
    assert (row["bill_micro"], row["collected_micro"]) == (50, 20)
    assert effective_earn_pico(row) == 40_000_000 * 20 // 50
    assert journal.get(rid)["collected_micro"] == 20  # a repeat changes nothing
    journal.settled(rid, 1_000_000)
    assert journal.get(rid)["collected_micro"] == 20


def test_a_rejected_row_collects_and_earns_nothing(journal):
    rid = miner_row(journal, earn=40_000_000, bill=50_000_000)
    journal.rejected(rid, "account deleted")
    row = journal.get(rid)
    assert row["collected_micro"] == 0
    assert effective_earn_pico(row) == 0
    agg = aggregate([row], epoch_id="e1", epoch_index=1)
    assert agg[0]["earnings_ndollars"] == 0 and agg[0]["successful_requests"] == 1


def test_an_abandoned_row_earns_nothing(journal):
    rid = new_id()
    journal.open(make_open(rid, "miner"))
    journal.abandon(rid, "x")
    assert effective_earn_pico(journal.get(rid)) == 0


def test_a_miner_earning_above_the_bill_is_refused(journal):
    rid = new_id()
    journal.open(make_open(rid, "miner"))
    with pytest.raises(JournalError, match="larger than the bill"):
        journal.usage_known(
            rid,
            Usage(input_tokens=1, output_tokens=1),
            Cost(10, CostSource.PRICED),
            Charge(cost_pico=10, bill_pico=9, miner_earn_pico=10, policy="market"),
        )


def test_collected_is_written_once_even_by_hand(journal):
    rid = miner_row(journal, earn=1_000_000, bill=1_000_000)
    journal.settled(rid, 0)
    conn = sqlite3.connect(journal.path)
    with pytest.raises(sqlite3.DatabaseError, match="written once"):
        conn.execute("UPDATE requests SET collected_micro = 1 WHERE request_id = ?", (rid,))
    conn.close()


# ------------------------------------------------------------------------ migration


def test_a_version_1_journal_is_migrated_and_only_rows_settled_before_count_as_collected(
    tmp_path,
):
    path = tmp_path / "journal.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript((FIXTURES / "journal_v1.sql").read_text())
    conn.close()
    with SqliteJournal(path) as j:
        settled = j.get("01JC0000000000000000000001")
        debt = j.get("01JC0000000000000000000005")
        rejected = j.get("01JC0000000000000000000002")
        pending = j.get("01JC0000000000000000000003")
        # Settled under the old rule: fully collected, even the one left in debt.
        assert settled["collected_micro"] == settled["bill_micro"] > 0
        assert debt["collected_micro"] == debt["bill_micro"]
        assert effective_earn_pico(settled) == settled["miner_earn_pico"]
        # Rejected earns nothing whatever the column says.
        assert effective_earn_pico(rejected) == 0
        # Still waiting at migration time: measured under the new rule when it settles.
        assert pending["state"] == "usage_known" and pending["collected_micro"] is None
        pending_bill = money.pico_to_micro_charge(pending["bill_pico"])
        assert pending_bill > 0
        # Schema 3: a row waiting at migration time may have had a billing call whose
        # answer was lost, so it is in doubt and the next call is not believed.
        assert pending["billing_in_doubt"] == 1
        assert j.begin_billing(pending["request_id"]) is False
        j.settled(pending["request_id"], -pending_bill)  # none of it was covered
        assert j.get(pending["request_id"])["collected_micro"] == 0
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    conn.close()
    with SqliteJournal(path) as again:  # opening a migrated file again changes nothing
        assert again.get("01JC0000000000000000000001")["collected_micro"] == settled["bill_micro"]


# ------------------------------------------------------------------------ property


class DebtBilling:
    """One account, modelled on ``settle_request``: the charge is applied even past zero,
    the balance after it is returned, a replay returns the current balance and changes
    nothing. Some settlements are refused for good (a deleted account)."""

    def __init__(self, credit: int, rejects: set[str], rng: random.Random) -> None:
        self.credit = credit
        self.rejects = rejects
        self.rng = rng
        self.seen: set[str] = set()

    async def allowance(self, principal):  # pragma: no cover - not used
        raise NotImplementedError

    async def settle(self, *, ref, principal, cost_micro, bill_micro, pay_tier) -> int:
        await asyncio.sleep(self.rng.random() / 1000)  # let the requests overtake each other
        if ref in self.rejects:
            raise SettleRejected("account deleted")
        if ref not in self.seen:
            self.seen.add(ref)
            if pay_tier is PayTier.PAID:
                self.credit -= bill_micro
        return self.credit


requests_ = st.lists(
    st.tuples(
        st.integers(min_value=0, max_value=5 * 10**9),  # earning, picodollars
        st.integers(min_value=0, max_value=2 * 10**9),  # bill on top of the earning
        st.booleans(),  # refused for good
    ),
    min_size=1,
    max_size=12,
)


@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(credit=st.integers(min_value=-2_000, max_value=6_000), reqs=requests_, seed=st.integers())
def test_effective_earnings_never_exceed_what_was_collected(credit, reqs, seed):
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as d:
        journal = SqliteJournal(Path(d) / "j.sqlite")
        try:
            ids = [new_id() for _ in reqs]
            rejects = {rid for rid, (_, _, rej) in zip(ids, reqs, strict=True) if rej}
            billing = DebtBilling(credit, rejects, rng)
            settler = Settler(journal, billing)
            for rid in ids:
                journal.open(make_open(rid, "miner"))

            async def one(rid: str, earn: int, extra: int) -> None:
                await asyncio.sleep(rng.random() / 1000)
                usage, _, _ = amounts("miner")
                charge = Charge(
                    cost_pico=earn, bill_pico=earn + extra, miner_earn_pico=earn, policy="market"
                )
                await settler.record_and_settle(rid, usage, Cost(earn, CostSource.PRICED), charge)

            async def run_all() -> None:
                order = list(zip(ids, reqs, strict=True))
                rng.shuffle(order)
                await asyncio.gather(*(one(rid, e, x) for rid, (e, x, _) in order))
                # A replay of everything (the reconciler) changes nothing.
                await asyncio.gather(*(settler.settle(rid) for rid in ids))

            asyncio.run(run_all())
            rows = [journal.get(rid) for rid in ids]
        finally:
            journal.close()

    collected_pico = sum(money.micro_to_pico(r["collected_micro"] or 0) for r in rows)
    earned_pico = sum(effective_earn_pico(r) for r in rows)
    assert earned_pico <= collected_pico
    # What was collected is at most the credit the account had to begin with.
    assert collected_pico <= money.micro_to_pico(max(credit, 0))
    # And the artifact, rounded per request, pays no more than that either.
    agg = aggregate(rows, epoch_id="e1", epoch_index=1)
    assert sum(a["earnings_ndollars"] for a in agg) * 1000 <= collected_pico
    for r in rows:
        if r["state"] == "rejected":
            assert effective_earn_pico(r) == 0


# ------------------------------------------------------------------- replays (schema 3)


class LostAnswerBilling(DebtBilling):
    """``DebtBilling`` whose first answer for the refs in ``lose`` is lost after the charge
    was applied (a timeout), and whose account is topped up by ``top_up`` right after: a
    replay then reports a balance higher than the one right after the charge."""

    def __init__(self, credit, lose, top_up, rng, fail=None) -> None:
        super().__init__(credit, set(), rng)
        self.lose, self.top_up, self.fail = set(lose), top_up, fail

    async def settle(self, *, ref, principal, cost_micro, bill_micro, pay_tier) -> int:
        if self.fail is not None and ref in self.lose:
            self.lose.discard(ref)
            raise self.fail  # refused before the ledger changed: nothing applied
        balance = await super().settle(
            ref=ref,
            principal=principal,
            cost_micro=cost_micro,
            bill_micro=bill_micro,
            pay_tier=pay_tier,
        )
        if ref in self.lose:
            self.lose.discard(ref)
            self.credit += self.top_up
            raise TimeoutError("answer lost")
        return balance


def _miner_charge(earn: int, bill: int) -> tuple[Usage, Cost, Charge]:
    usage, _, _ = amounts("miner")
    charge = Charge(cost_pico=earn, bill_pico=bill, miner_earn_pico=earn, policy="market")
    return usage, Cost(earn, CostSource.PRICED), charge


async def test_a_replay_after_a_lost_answer_never_records_more_than_was_collected(tmp_path):
    """Credit 1000 micro, a bill of 3000: 1000 was collected (the rest is a debt). The
    answer is lost and the buyer tops up 10_000 before the replay, which reports +8000.
    Believing it would record the whole bill as collected; the row records 0 instead."""
    with SqliteJournal(tmp_path / "j.sqlite") as journal:
        rid = new_id()
        journal.open(make_open(rid, "miner"))
        billing = LostAnswerBilling(1000, {rid}, 10_000, random.Random(1))
        settler = Settler(journal, billing)
        first = await settler.record_and_settle(rid, *_miner_charge(2 * 10**9, 3 * 10**9))
        assert first.status.value == "pending"
        assert journal.get(rid)["billing_in_doubt"] == 1
        second = await settler.settle(rid)
        assert second.status.value == "settled" and second.balance_micro == 8000
        row = journal.get(rid)
        assert row["collected_micro"] == 0 and effective_earn_pico(row) == 0
        assert journal.counts()["anomalies"] == 1


@pytest.mark.parametrize("how", ["http_refusal", "never_connected"])
async def test_a_call_that_certainly_changed_nothing_keeps_the_replay_exact(tmp_path, how):
    import httpx

    from fugal_gateway.billing.supabase import LedgerError

    if how == "http_refusal":
        fail = LedgerError("supabase POST /rpc/settle_request: HTTP 429", status=429)
    else:
        try:
            raise LedgerError("supabase POST /rpc/settle_request: ConnectError") from (
                httpx.ConnectError("refused")
            )
        except LedgerError as e:
            fail = e
    assert fail.not_applied
    with SqliteJournal(tmp_path / "j.sqlite") as journal:
        rid = new_id()
        journal.open(make_open(rid, "miner"))
        billing = LostAnswerBilling(1000, {rid}, 0, random.Random(1), fail=fail)
        settler = Settler(journal, billing)
        first = await settler.record_and_settle(rid, *_miner_charge(2 * 10**9, 3 * 10**9))
        assert first.status.value == "pending" and journal.get(rid)["billing_in_doubt"] == 0
        assert (await settler.settle(rid)).status.value == "settled"
        row = journal.get(rid)
        assert row["collected_micro"] == 1000  # the clamp rule, measured
        assert effective_earn_pico(row) == 2 * 10**9 * 1000 // 3000


def test_a_5xx_or_a_timeout_may_have_been_applied():
    import httpx

    from fugal_gateway.billing.supabase import LedgerError
    from fugal_gateway.ledger.settle import BadBalance, not_applied

    assert not LedgerError("x", status=504).not_applied
    assert not LedgerError("x", status=408).not_applied
    try:
        raise LedgerError("x") from httpx.ReadTimeout("slow")
    except LedgerError as e:
        assert not not_applied(e)
    assert not not_applied(TimeoutError())
    assert not not_applied(BadBalance("str"))
    assert not_applied(ValueError("bad argument"))


def test_a_miner_earning_above_the_bill_is_refused_by_the_file_too(tmp_path):
    """Schema 3 adds the earning rule as a trigger, whatever the pay tier."""
    with SqliteJournal(tmp_path / "j.sqlite") as journal:
        rid = new_id()
        journal.open(make_open(rid, "miner"))
        conn = sqlite3.connect(tmp_path / "j.sqlite")
        try:
            with pytest.raises(sqlite3.DatabaseError, match="earning larger than the bill"):
                conn.execute(
                    "UPDATE requests SET state='usage_known', usage_known_at_ms=1, "
                    "input_tokens=1, output_tokens=1, cached_tokens=0, cost_pico=5, "
                    "cost_source='priced', bill_pico=4, miner_earn_pico=5, "
                    "pricing_policy='market', estimated=0 WHERE request_id=?",
                    (rid,),
                )
        finally:
            conn.close()


class TruthBilling(LostAnswerBilling):
    """Remembers the true balance right after each ref's charge."""

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.after: dict[str, int] = {}

    async def settle(self, *, ref, principal, cost_micro, bill_micro, pay_tier) -> int:
        await asyncio.sleep(self.rng.random() / 1000)  # let the requests overtake each other
        if ref not in self.seen:  # applied now, atomically with the reading below
            self.seen.add(ref)
            self.credit -= bill_micro
            self.after[ref] = self.credit
        balance = self.credit
        if ref in self.lose:
            self.lose.discard(ref)
            self.credit += self.top_up
            raise TimeoutError("answer lost")
        return balance


@settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(
    credit=st.integers(min_value=-2_000, max_value=6_000),
    reqs=requests_,
    top_up=st.integers(min_value=0, max_value=20_000),
    seed=st.integers(),
)
def test_with_lost_answers_and_top_ups_no_row_records_more_than_its_charge_collected(
    credit, reqs, top_up, seed
):
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as d:
        journal = SqliteJournal(Path(d) / "j.sqlite")
        try:
            ids = [new_id() for _ in reqs]
            lose = {rid for rid, (_, _, flag) in zip(ids, reqs, strict=True) if flag}
            billing = TruthBilling(credit, lose, top_up, rng)
            settler = Settler(journal, billing)
            for rid in ids:
                journal.open(make_open(rid, "miner"))

            async def run_all() -> None:
                await asyncio.gather(
                    *(
                        settler.record_and_settle(rid, *_miner_charge(e, e + x))
                        for rid, (e, x, _) in zip(ids, reqs, strict=True)
                    )
                )
                await asyncio.gather(*(settler.settle(rid) for rid in ids))

            asyncio.run(run_all())
            rows = {rid: journal.get(rid) for rid in ids}
        finally:
            journal.close()
    for rid, row in rows.items():
        assert row["state"] == "settled"
        truth = collected_micro(row["bill_micro"], billing.after[rid])
        assert row["collected_micro"] <= truth
        assert effective_earn_pico(row) <= row["miner_earn_pico"] <= row["bill_pico"]
        if rid not in lose:
            assert row["collected_micro"] == truth  # a first answer received is measured
