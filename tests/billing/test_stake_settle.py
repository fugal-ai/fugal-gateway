"""Tokenomics v8, G2b: settling the stake tier.

- ``collected = stake + clamp(balance + paid_charged, 0, paid_charged)`` (docs/CONTRACTS.md
  section 5), with ``paid_charged`` threaded from the billing through the settler to the
  journal, never inferred: an allowance-only settlement whose allowance covered ``s <
  bill`` collects ``s`` and the miner is paid ``earn x s / bill``.
- ``SupabaseBilling._settle_stake``: allowance-only requests never touch credit (a short
  allowance settles what it covers; the retry never goes on credit); a purchaser keeps
  the split and the retry on credit; ``bad_key`` is retried without the key; an in-doubt
  settlement reads back the split the database stored.
- The stake tier's bill is the miner's base bill (one price per request).
- The exposure's allowance-only room: the allowance alone, every hold of the account
  against it."""

from __future__ import annotations

import dataclasses

import pytest

from fugal_gateway.billing.allowance import (
    AccountState,
    FreeTierLimits,
    LedgerReadings,
    SettleOutcome,
    StakeSettle,
)
from fugal_gateway.billing.exposure import Exposure, ExposureRefused
from fugal_gateway.billing.pricing import PricingConfig, PricingError, compute_charge
from fugal_gateway.billing.supabase import SettleInfo, SupabaseBilling
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import MoneyError, Usage, apply_markup, price
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    Principal,
    PrincipalKind,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.finalizer.artifact import effective_earn_pico
from fugal_gateway.ledger import Settler, SettleStatus, SqliteJournal
from fugal_gateway.ledger.journal import collected_micro
from tests.fakes.supabase import GATEWAY_SETTLEMENTS, SETTLE_REQUEST, FakeSupabase
from tests.ledger.helpers import amounts, make_open

UID = "00000000-0000-0000-0000-0000000057a6"
ME = Principal(user_id=UID, kind=PrincipalKind.SUPABASE)
BILL = 1000


# --------------------------------------------------------------------------- the formula


def test_collected_with_paid_charged():
    # Normal settlement: paid_charged = bill - stake (None means that).
    assert collected_micro(BILL, 5_000, stake_micro=300) == BILL
    assert collected_micro(BILL, 5_000, stake_micro=300, paid_charged_micro=700) == BILL
    assert collected_micro(BILL, -200, stake_micro=300) == BILL - 200
    # Allowance-only and short: only the stake part was collected, whatever the balance.
    for balance in (-5, 0, 10**9):
        assert collected_micro(BILL, balance, stake_micro=300, paid_charged_micro=0) == 300
    assert collected_micro(BILL, 0, stake_micro=0, paid_charged_micro=0) == 0
    with pytest.raises(MoneyError):
        collected_micro(BILL, 0, stake_micro=600, paid_charged_micro=500)


def _settled_row(tmp_path, *, stake, paid, exact=True):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        row = dataclasses.replace(make_open(kind="miner"), pay_tier=PayTier.STAKE)
        j.open(row)
        j.usage_known(row.request_id, *amounts("miner"))
        j.begin_billing(row.request_id)
        j.settled(row.request_id, 10_000, stake_micro=stake, paid_charged_micro=paid, exact=exact)
        return j.get(row.request_id)


def test_an_allowance_only_settlement_pays_the_miner_for_the_covered_part(tmp_path):
    got = _settled_row(tmp_path, stake=400, paid=0)
    bill = got["bill_micro"]
    assert 400 < bill and (got["stake_micro"], got["collected_micro"]) == (400, 400)
    assert effective_earn_pico(got) == got["miner_earn_pico"] * 400 // bill
    assert effective_earn_pico(got) < got["miner_earn_pico"]


def test_in_doubt_still_records_nothing_collected(tmp_path):
    """docs/CONTRACTS.md section 5's in-doubt rule is unchanged."""
    got = _settled_row(tmp_path, stake=400, paid=0, exact=False)
    assert (got["stake_micro"], got["collected_micro"]) == (400, 0)


class ThreeBilling:
    """A billing whose ``settle_detail`` reports the part charged to credit and takes the
    stake tier's flags."""

    takes_settle_info = False
    takes_stake_settle = True

    def __init__(self, outcome) -> None:
        self.outcome, self.calls = outcome, []

    async def settle_detail(self, **kw):
        self.calls.append(kw)
        return self.outcome(kw["bill_micro"])

    async def settle(self, **kw):  # pragma: no cover
        raise AssertionError


@pytest.mark.parametrize("purchased, only", [(False, True), (None, True), (True, False)])
async def test_the_settler_passes_the_flags_and_the_credit_part(tmp_path, purchased, only):
    billing = ThreeBilling(lambda bill: SettleOutcome(9_999, 7, 0 if only else bill - 7))
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        row = dataclasses.replace(
            make_open(kind="miner"), pay_tier=PayTier.STAKE, purchased_ever=purchased
        )
        j.open(row)
        result = await Settler(j, billing).record_and_settle(row.request_id, *amounts("miner"))
        assert result.status is SettleStatus.SETTLED
        (call,) = billing.calls
        assert call["stake"] == StakeSettle(allowance_only=only, in_doubt=False)
        got = j.get(row.request_id)
        assert got["stake_micro"] == 7
        assert got["collected_micro"] == (7 if only else got["bill_micro"])


async def test_the_settler_refuses_a_credit_part_outside_the_bill(tmp_path):
    billing = ThreeBilling(lambda bill: SettleOutcome(0, 7, bill))  # 7 + bill > bill
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        row = dataclasses.replace(make_open(kind="miner"), pay_tier=PayTier.STAKE)
        j.open(row)
        result = await Settler(j, billing).record_and_settle(row.request_id, *amounts("miner"))
        assert result.status is SettleStatus.PENDING
        assert j.get(row.request_id)["state"] == "usage_known"


async def test_the_flags_go_only_to_a_billing_that_takes_them(tmp_path):
    class Old(ThreeBilling):
        takes_stake_settle = False

    billing = Old(lambda bill: (9_999, 7))
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        row = dataclasses.replace(make_open(kind="miner"), pay_tier=PayTier.STAKE)
        j.open(row)
        await Settler(j, billing).record_and_settle(row.request_id, *amounts("miner"))
        assert "stake" not in billing.calls[0]
        assert j.get(row.request_id)["collected_micro"] == j.get(row.request_id)["bill_micro"]


# --------------------------------------------------------------------------- the billing


@pytest.fixture
def sb() -> FakeSupabase:
    s = FakeSupabase()
    s.set_credit(UID, 5_000)
    return s


@pytest.fixture
async def billing(sb):
    async with sb.client() as client:
        yield SupabaseBilling(client, sb.config(), stake=True, settle_detail=True)


async def stake_settle(billing, ref, *, only=False, doubt=False, info=None, bill=BILL):
    return await billing.settle_detail(
        ref=ref,
        principal=ME,
        cost_micro=bill // 2,
        bill_micro=bill,
        pay_tier=PayTier.STAKE,
        info=info,
        stake=StakeSettle(allowance_only=only, in_doubt=doubt),
    )


async def test_billing_takes_the_flags_only_with_the_stake_tier_on(sb):
    async with sb.client() as client:
        assert SupabaseBilling(client, sb.config(), stake=True).takes_stake_settle
        assert not SupabaseBilling(client, sb.config()).takes_stake_settle


async def test_allowance_only_short_settles_what_is_left_and_never_credit(billing, sb):
    sb.set_allowance(UID, 300)
    out = await stake_settle(billing, "r1", only=True)
    assert out == SettleOutcome(5_000, 300, 0)
    s = sb.settlements["gw:r1"]
    assert (s.stake_micro, s.bill_micro) == (300, 0) and sb.balance(UID) == 5_000


async def test_allowance_only_with_nothing_left_settles_zero(billing, sb):
    out = await stake_settle(billing, "r1", only=True)
    assert out == SettleOutcome(5_000, 0, 0)
    assert sb.balance(UID) == 5_000


async def test_allowance_only_shrunk_before_the_settle_retries_on_the_allowance(billing, sb):
    sb.set_allowance(UID, 900)
    original = sb._settle
    done = []

    def settle(body):
        if not done:
            done.append(1)
            sb.set_allowance(UID, 900, spent_micro=850)  # 50 left
        return original(body)

    sb._settle = settle
    out = await stake_settle(billing, "r1", only=True)
    assert out == SettleOutcome(5_000, 50, 0)
    sent = [c.body for c in sb.calls_to(SETTLE_REQUEST)]
    assert [(b["p_stake_micro"], b["p_bill_micro"]) for b in sent] == [(900, 0), (50, 0)]


async def test_a_purchaser_keeps_the_split_and_the_retry_on_credit(billing, sb):
    sb.set_allowance(UID, 300)
    assert await stake_settle(billing, "r1") == SettleOutcome(5_000 - 700, 300, 700)
    sb.set_allowance(UID, 900)
    original = sb._settle
    done = []

    def settle(body):
        if not done:
            done.append(1)
            sb.set_allowance(UID, 900, spent_micro=850)
        return original(body)

    sb._settle = settle
    out = await stake_settle(billing, "r2")
    assert out == SettleOutcome(4_300 - BILL, 0, BILL)


async def test_bad_key_is_retried_without_the_key(billing, sb):
    sb.set_allowance(UID, 2_000)
    info = SettleInfo(
        key_id="key-gone",
        model="m",
        supplier=None,
        supplier_class="miner",
        input_tokens=1,
        output_tokens=1,
    )
    out = await stake_settle(billing, "r1", info=info, only=True)
    assert out == SettleOutcome(5_000, BILL, 0)
    keys = [c.body.get("p_key_id") for c in sb.calls_to(SETTLE_REQUEST)]
    assert keys == ["key-gone", None]


async def test_an_in_doubt_replay_reports_the_split_the_database_stored(billing, sb):
    """The first call stored stake 300 / credit 700 and its reply was lost; by the replay
    the allowance reads 1,000: the replay is accepted (any split), and the reported split
    is the stored one, not the 1,000 / 0 computed now."""
    sb.set_allowance(UID, 300)
    await stake_settle(billing, "r1")
    sb.set_allowance(UID, 5_000)
    out = await stake_settle(billing, "r1", doubt=True)
    assert (out.stake_micro, out.paid_charged_micro) == (300, 700)
    assert len(sb.calls_to(GATEWAY_SETTLEMENTS)) == 1
    # Without the doubt flag nothing is read back.
    await stake_settle(billing, "r2")
    assert len(sb.calls_to(GATEWAY_SETTLEMENTS)) == 1


async def test_an_unreadable_stored_split_keeps_the_computed_one_and_counts(billing, sb):
    sb.set_allowance(UID, 300)
    await stake_settle(billing, "r1")
    sb.set_allowance(UID, 5_000)
    sb.fail(GATEWAY_SETTLEMENTS, 503)
    out = await stake_settle(billing, "r1", doubt=True)
    assert (out.stake_micro, out.paid_charged_micro) == (BILL, 0)
    assert billing.stake_split_unread == 1


# --------------------------------------------------------------------------- the price

RETAIL = make_price_row("retail/x/v1", 1_250_000, 10_000_000)
MINER = SupplierRoute(
    route_id="miner:w:x",
    supplier_id="w",
    cls=SupplierClass.MINER,
    product_id="x",
    upstream_model="x",
    cost_source=CostSource.PRICED,
    price=make_price_row("miner/x/v1", 400_000, 3_200_000),
    miner_hotkey="5Fminer",
    worker_id="w",
)
USAGE = Usage(input_tokens=1_000, output_tokens=500)


@pytest.mark.parametrize("markup", [0, 500])
def test_the_stake_tier_is_billed_the_miners_base_bill(markup):
    """One price per request (Deviation 8): a request that uses any allowance is billed the
    miner's base bill, ``min(official, earning + markup)``; pinned here because the fee
    pull request adds a demand fee for other tiers."""
    cfg = PricingConfig(markup_bp=markup)
    earn = price(MINER.price, USAGE)
    cost = Cost(earn, CostSource.PRICED)
    stake = compute_charge(MINER, USAGE, cost, RETAIL, PayTier.STAKE, cfg)
    assert stake.bill_pico == min(price(RETAIL, USAGE), apply_markup(earn, markup))
    assert stake.miner_earn_pico == earn
    paid = compute_charge(MINER, USAGE, cost, RETAIL, PayTier.PAID, cfg)
    assert stake.bill_pico == paid.bill_pico


def test_a_miner_bills_a_never_bought_account_only_on_the_stake_tier():
    cost = Cost(price(MINER.price, USAGE), CostSource.PRICED)
    kw = dict(miner_needs_purchase=True, purchased_ever=False)
    got = compute_charge(MINER, USAGE, cost, RETAIL, PayTier.STAKE, PricingConfig(), **kw)
    assert got.bill_pico > 0
    with pytest.raises(PricingError):
        compute_charge(MINER, USAGE, cost, RETAIL, PayTier.PAID, PricingConfig(), **kw)


# --------------------------------------------------------------------------- exposure


def _readings(*, credit: int, stake: int) -> LedgerReadings:
    return LedgerReadings(
        account=AccountState(
            credit_micro=credit, requests_today=99, cost_micro_today=0, purchased_ever=False
        ),
        platform=None,
        limits=FreeTierLimits(daily_reqs=0, daily_pico=0, monthly_pico=0),
        stake_remaining_micro=stake,
    )


def test_allowance_only_holds_fit_the_allowance_alone():
    """Three worst cases of 300 micro fit a 1,000 micro allowance; the fourth does not,
    however much (starter) credit the account holds."""
    exposure = Exposure()
    readings = _readings(credit=10**9, stake=1_000)
    admitted = []
    for _ in range(4):
        hold = exposure.enter("a", PayTier.STAKE, readings=readings)
        hold.allowance_only = True
        try:
            exposure.admit(
                hold,
                readings=readings,
                read_at=exposure.now(),
                worst_cost_pico=1,
                worst_bill_pico=300 * 10**6,
            )
            admitted.append(hold)
        except ExposureRefused as e:
            assert e.outcome == "worst_case"
    assert len(admitted) == 3
    assert exposure.reserved_pico("a") <= 1_000 * 10**6
    # The same holds paid normally would use the credit too.
    hold = exposure.enter("b", PayTier.STAKE, readings=readings)
    assert exposure.covers(hold, readings=readings, read_at=exposure.now(), worst_bill_pico=10**15)


async def test_a_settlement_after_a_call_in_doubt_asks_for_the_stored_split(tmp_path):
    billing = ThreeBilling(lambda bill: SettleOutcome(9_999, 7, bill - 7))
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        row = dataclasses.replace(
            make_open(kind="miner"), pay_tier=PayTier.STAKE, purchased_ever=True
        )
        j.open(row)
        j.usage_known(row.request_id, *amounts("miner"))
        j.begin_billing(row.request_id)  # an earlier call whose answer was lost
        result = await Settler(j, billing).settle(row.request_id)
        assert result.status is SettleStatus.SETTLED
        assert billing.calls[0]["stake"] == StakeSettle(allowance_only=False, in_doubt=True)
        got = j.get(row.request_id)
        assert (got["stake_micro"], got["collected_micro"]) == (7, 0)  # in doubt: 0
