"""The exposure component (``billing.exposure``): running caps, the free tier's router-only
rule and max_tokens cap, the paid worst-case reservation, and in-flight free spend."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fugal_gateway.billing.allowance import (
    AccountState,
    FreeTierLimits,
    LedgerReadings,
    PlatformSpend,
)
from fugal_gateway.billing.exposure import (
    PROMPT_OVERHEAD_TOKENS,
    RECENT_WINDOW_S,
    Exposure,
    ExposureLimits,
    ExposureRefused,
    Unpriceable,
    prompt_tokens,
    worst_case,
)
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.money import PriceRow, Usage, micro_to_pico
from fugal_gateway.contracts.types import CostSource, PayTier, SupplierClass, SupplierRoute

LIMITS = FreeTierLimits(daily_reqs=20, daily_pico=micro_to_pico(50_000), monthly_pico=0)
RETAIL = PriceRow(in_pico=1_000_000, out_pico=10_000_000, row_id="retail")


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def readings(
    credit_micro=0, requests=0, cost_micro=0, limits=LIMITS, platform=None, age=0.0
) -> LedgerReadings:
    return LedgerReadings(
        account=AccountState(credit_micro, requests, cost_micro),
        platform=platform,
        limits=limits,
        platform_age_s=age,
    )


def route(cls=SupplierClass.AGGREGATOR, source=CostSource.REPORTED, price=None, rid="r"):
    return SupplierRoute(
        route_id=rid,
        supplier_id="s",
        cls=cls,
        product_id="m",
        upstream_model="m",
        cost_source=source,
        price=price,
    )


# --------------------------------------------------------------------------- running caps


def test_running_cap_per_account_is_429_and_a_release_frees_the_slot():
    ex = Exposure(ExposureLimits(free_max_running=2, paid_max_running=3))
    holds = [ex.enter("a", PayTier.FREE), ex.enter("a", PayTier.FREE)]
    with pytest.raises(ExposureRefused) as e:
        ex.enter("a", PayTier.FREE)
    assert (e.value.status, e.value.type) == (429, "rate_limit_error")
    ex.enter("b", PayTier.FREE)  # another account is not affected
    holds[0].release()
    holds[0].release()  # idempotent: one release frees one slot
    third = ex.enter("a", PayTier.FREE)
    assert ex.running("a") == 2
    for h in (holds[1], third):
        h.release()
    assert ex.running("a") == 0
    # Paid accounts get their own (larger) cap.
    paid = [ex.enter("p", PayTier.PAID) for _ in range(3)]
    with pytest.raises(ExposureRefused):
        ex.enter("p", PayTier.PAID)
    for h in paid:
        h.release()


def test_auth_slots_per_address():
    ex = Exposure(ExposureLimits(unauth_max_running_per_ip=2))
    a, b = ex.auth_slot("1.2.3.4"), ex.auth_slot("1.2.3.4")
    assert a is not None and b is not None
    assert ex.auth_slot("1.2.3.4") is None
    assert ex.auth_slot("5.6.7.8") is not None
    a.release()
    a.release()
    assert ex.auth_slot("1.2.3.4") is not None


# --------------------------------------------------------------------------- free tier


def test_free_tier_named_model_needs_credit_or_is_paid_from_it():
    ex = Exposure()
    hold = ex.enter("a", PayTier.FREE)
    with pytest.raises(ExposureRefused) as e:
        ex.product_tier(hold, free_allowed=False, readings=readings(credit_micro=0))
    assert (e.value.status, e.value.type) == (402, "insufficient_credit")
    assert "named models need credit" in e.value.message
    with pytest.raises(ExposureRefused):
        ex.product_tier(hold, free_allowed=False, readings=None)
    # A product the catalog opens to the free tier, or the router, stays free.
    assert ex.product_tier(hold, free_allowed=True, readings=None) is PayTier.FREE
    # With credit the named model is simply paid for.
    assert ex.product_tier(hold, free_allowed=False, readings=readings(1)) is PayTier.PAID
    assert hold.pay_tier is PayTier.PAID


def test_free_max_tokens_caps_the_callers_value():
    ex = Exposure(ExposureLimits(free_max_tokens=4096))
    assert ex.free_max_tokens(None) == 4096
    assert ex.free_max_tokens(32000) == 4096
    assert ex.free_max_tokens(64) == 64


def test_free_requests_in_flight_count_against_the_daily_ceiling():
    clock = Clock()
    ex = Exposure(ExposureLimits(free_max_running=10), clock=clock)
    r = readings(cost_micro=40_000)  # $0.04 of $0.05 spent
    first = ex.enter("a", PayTier.FREE)
    tier = ex.admit(
        first, readings=r, read_at=clock(), worst_cost_pico=micro_to_pico(20_000), worst_bill_pico=0
    )
    assert tier is PayTier.FREE
    # The first one's worst case is in flight: the second finds the ceiling reached.
    second = ex.enter("a", PayTier.FREE)
    with pytest.raises(ExposureRefused) as e:
        ex.admit(second, readings=r, read_at=clock(), worst_cost_pico=1, worst_bill_pico=0)
    assert (e.value.status, e.value.outcome) == (402, "free_busy")
    # ...unless the account has credit: then this one is paid.
    with_credit = readings(credit_micro=1_000_000, cost_micro=40_000)
    assert (
        ex.admit(
            second, readings=with_credit, read_at=clock(), worst_cost_pico=1, worst_bill_pico=5
        )
        is PayTier.PAID
    )
    assert second.holds_reservation and not first.holds_reservation
    # Rounded up to a whole microdollar (review of ba2fb42): what settling can take.
    assert ex.reserved_pico("a") == 1_000_000
    assert ex.free_in_flight_pico("a") == micro_to_pico(20_000)
    first.release(cost_pico=7)
    second.release(bill_pico=5)
    assert ex.reserved_pico("a") == 0 and ex.free_in_flight_pico() == 0
    assert not second.holds_reservation


def test_the_daily_request_count_includes_requests_in_flight():
    clock = Clock()
    ex = Exposure(ExposureLimits(free_max_running=10), clock=clock)
    r = readings(requests=19)
    one = ex.enter("a", PayTier.FREE)
    ex.admit(one, readings=r, read_at=clock(), worst_cost_pico=1, worst_bill_pico=0)
    two = ex.enter("a", PayTier.FREE)
    with pytest.raises(ExposureRefused):
        ex.admit(two, readings=r, read_at=clock(), worst_cost_pico=1, worst_bill_pico=0)


def test_the_monthly_ceiling_counts_every_account_in_flight_and_this_request():
    clock = Clock()
    ex = Exposure(clock=clock)
    month = FreeTierLimits(daily_reqs=100, daily_pico=10**15, monthly_pico=1000)
    plat = PlatformSpend(cost_micro_today=0, cost_micro_month=0, requests_today=0)
    r = readings(limits=month, platform=plat)
    admitted = []
    for account in "abcdefghij":
        h = ex.enter(account, PayTier.FREE)
        try:
            ex.admit(h, readings=r, read_at=clock(), worst_cost_pico=300, worst_bill_pico=0)
            admitted.append(h)
        except ExposureRefused:
            h.release()
    assert len(admitted) == 3  # 3 x 300 <= 1000 < 4 x 300: never over the ceiling
    # An unknown platform reading closes the free tier (fail closed).
    h = ex.enter("z", PayTier.FREE)
    with pytest.raises(ExposureRefused):
        ex.admit(
            h,
            readings=readings(limits=month),
            read_at=clock(),
            worst_cost_pico=1,
            worst_bill_pico=0,
        )


def test_spend_that_finished_after_a_cached_reading_still_counts():
    clock = Clock()
    ex = Exposure(clock=clock)
    m = micro_to_pico
    month = FreeTierLimits(daily_reqs=100, daily_pico=10**15, monthly_pico=m(1000))
    before = PlatformSpend(cost_micro_today=0, cost_micro_month=0, requests_today=0)
    h = ex.enter("a", PayTier.FREE)
    first = readings(limits=month, platform=before)
    ex.admit(h, readings=first, read_at=clock(), worst_cost_pico=m(600), worst_bill_pico=0)
    clock.t += 5
    h.release(cost_pico=m(600))  # settled; a platform reading cached before it misses it
    clock.t += 5
    stale = readings(limits=month, platform=before, age=30.0)  # read 30 s ago
    b = ex.enter("b", PayTier.FREE)
    with pytest.raises(ExposureRefused):
        ex.admit(b, readings=stale, read_at=clock(), worst_cost_pico=m(600), worst_bill_pico=0)
    # A reading taken after the settlement carries it itself, and it is not counted twice.
    after = PlatformSpend(cost_micro_today=600, cost_micro_month=600, requests_today=1)
    fresh = readings(limits=month, platform=after, age=0.0)
    ex.admit(b, readings=fresh, read_at=clock(), worst_cost_pico=m(400), worst_bill_pico=0)
    c = ex.enter("c", PayTier.FREE)
    with pytest.raises(ExposureRefused):  # 600 settled + 400 in flight + 1 > 1000
        ex.admit(c, readings=fresh, read_at=clock(), worst_cost_pico=1, worst_bill_pico=0)
    # Finished spend is forgotten after the window (a reading is never that old).
    clock.t += RECENT_WINDOW_S + 1
    b.release(cost_pico=0)
    assert ex.snapshot()["free_in_flight_pico"] == 0


# --------------------------------------------------------------------------- paid


def test_a_paid_request_must_fit_its_worst_case_in_the_balance_less_reservations():
    clock = Clock()
    ex = Exposure(clock=clock)
    # Whole microdollars (reservations are rounded up to one, review of ba2fb42).
    r = readings(credit_micro=1_000)
    a = ex.enter("u", PayTier.PAID)
    ex.admit(a, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=600_000_000)
    assert a.holds_reservation and ex.reserved_pico("u") == 600_000_000
    b = ex.enter("u", PayTier.PAID)
    with pytest.raises(ExposureRefused) as e:
        ex.admit(b, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=600_000_000)
    assert (e.value.status, e.value.type, e.value.outcome) == (
        402,
        "insufficient_credit",
        "worst_case",
    )
    assert not b.holds_reservation and ex.reserved_pico("u") == 600_000_000
    ex.admit(b, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=400_000_000)
    # A request that settled after this reading was taken is not believed from the
    # reading: what it billed is subtracted until the reading is newer than it.
    read_at = clock()
    clock.t += 1
    a.release(bill_pico=500_000_000)
    c = ex.enter("u", PayTier.PAID)
    with pytest.raises(ExposureRefused):
        ex.admit(c, readings=r, read_at=read_at, worst_cost_pico=0, worst_bill_pico=200_000_000)
    ex.admit(c, readings=r, read_at=clock() + 1, worst_cost_pico=0, worst_bill_pico=200_000_000)


def test_no_balance_reading_is_refused():
    ex = Exposure()
    h = ex.enter("u", PayTier.PAID)
    with pytest.raises(ExposureRefused) as e:
        ex.admit(h, readings=None, read_at=0.0, worst_cost_pico=0, worst_bill_pico=0)
    assert (e.value.status, e.value.type) == (503, "not_configured")


@settings(max_examples=200, deadline=None)
@given(
    balance_micro=st.integers(min_value=1, max_value=50),
    ops=st.lists(
        st.tuples(st.booleans(), st.integers(min_value=0, max_value=20_000_000)),
        min_size=1,
        max_size=60,
    ),
)
def test_reservations_never_exceed_the_balance_they_were_checked_against(balance_micro, ops):
    """Property: whatever mix of admissions and releases, what is reserved against an
    account never exceeds the balance every admission was checked against."""
    clock = Clock()
    ex = Exposure(ExposureLimits(paid_max_running=1000), clock=clock)
    r = readings(credit_micro=balance_micro)
    balance = micro_to_pico(balance_micro)
    live = []
    for admit_one, amount in ops:
        if admit_one or not live:
            h = ex.enter("u", PayTier.PAID)
            try:
                ex.admit(h, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=amount)
                live.append(h)
            except ExposureRefused:
                h.release()
        else:
            live.pop(0).release(bill_pico=0)
        assert ex.reserved_pico("u") == sum(h.reserved_pico for h in live) <= balance


# --------------------------------------------------------------------------- estimates


def test_prompt_estimate_is_conservative():
    assert prompt_tokens(0) == PROMPT_OVERHEAD_TOKENS
    assert prompt_tokens(1001) == 501 + PROMPT_OVERHEAD_TOKENS
    assert prompt_tokens(1000, 1000) == 1000 + PROMPT_OVERHEAD_TOKENS


def test_worst_case_takes_the_dearest_route_with_its_margin_or_markup():
    usage = Usage(input_tokens=100, output_tokens=10)
    pricing = PricingConfig()
    agg = route(rid="agg")  # no row: priced at retail, x 1.4
    host = route(SupplierClass.ATTESTED_HOST, CostSource.PRICED, PriceRow(500_000, 2_000_000), "h")
    cost, bill = worst_case([agg, host], RETAIL, usage, pricing)
    retail_pico = 100 * 1_000_000 + 10 * 10_000_000
    assert cost == retail_pico and bill == retail_pico * 14 // 10
    # A market route alone: cost + 5%, never above retail.
    cost, bill = worst_case([host], RETAIL, usage, pricing)
    assert cost == 100 * 500_000 + 10 * 2_000_000 and bill == cost * 105 // 100
    with pytest.raises(Unpriceable):
        worst_case([agg], None, usage, pricing)


# --------------------------------------------------------------------------- stake tier


def test_a_stake_request_is_covered_by_the_allowance_plus_credit_and_stays_stake():
    import dataclasses

    ex = Exposure(clock=Clock())
    r = dataclasses.replace(readings(credit_micro=300), stake_remaining_micro=700)
    hold = ex.enter("u", PayTier.STAKE)
    assert ex.covers(hold, readings=r, read_at=1000.0, worst_bill_pico=micro_to_pico(1000))
    assert not ex.covers(hold, readings=r, read_at=1000.0, worst_bill_pico=micro_to_pico(1001))
    tier = ex.admit(
        hold, readings=r, read_at=1000.0, worst_cost_pico=1, worst_bill_pico=micro_to_pico(1000)
    )
    assert tier is PayTier.STAKE and hold.pay_tier is PayTier.STAKE and hold.holds_reservation
    # A paid request of the same account is not covered by the allowance.
    paid = ex.enter("v", PayTier.PAID)
    with pytest.raises(ExposureRefused):
        ex.admit(
            paid, readings=r, read_at=1000.0, worst_cost_pico=1, worst_bill_pico=micro_to_pico(301)
        )


def test_a_free_request_for_a_named_model_is_paid_from_the_stake_allowance_first():
    import dataclasses

    ex = Exposure(clock=Clock())
    r = dataclasses.replace(readings(credit_micro=5_000), stake_remaining_micro=10)
    hold = ex.enter("u", PayTier.FREE)
    assert ex.product_tier(hold, free_allowed=False, readings=r) is PayTier.STAKE
    no_stake = ex.enter("v", PayTier.FREE)
    assert ex.product_tier(no_stake, free_allowed=False, readings=readings(5_000)) is PayTier.PAID


# ------------------------------------------- accounts that have never bought credit


def starter(credit_micro=1_000_000, purchased=False, requests=0, cost_micro=0) -> LedgerReadings:
    """An account's reading with its purchase fact (False: only the starter credit)."""
    return LedgerReadings(
        account=AccountState(credit_micro, requests, cost_micro, purchased_ever=purchased),
        platform=None,
        limits=LIMITS,
    )


def test_only_a_known_purchase_is_a_purchaser():
    """2026-12-05: unknown (None: a web database without the column, or null in it) takes
    the side that is safe for money, as False does. Only True is a purchaser. No reading
    at all is refused at admission (503), not decided here."""
    from fugal_gateway.billing.exposure import never_purchased

    assert never_purchased(starter(purchased=True)) is False
    for other in (starter(purchased=False), starter(purchased=None)):
        assert never_purchased(other) is True
    assert never_purchased(None) is False


def test_a_never_purchased_paid_account_runs_at_most_two_others_keep_eight():
    ex = Exposure(ExposureLimits(paid_max_running=8, unpurchased_max_running=2))
    for _ in range(2):
        ex.enter("s", PayTier.PAID, readings=starter())
    with pytest.raises(ExposureRefused) as e:
        ex.enter("s", PayTier.PAID, readings=starter())
    assert (e.value.status, e.value.type, e.value.outcome) == (
        429,
        "rate_limit_error",
        "too_many_running",
    )
    # An unknown account (no column yet) is held to 2 as well (2026-12-05).
    for _ in range(2):
        ex.enter("u", PayTier.PAID, readings=starter(purchased=None))
    with pytest.raises(ExposureRefused):
        ex.enter("u", PayTier.PAID, readings=starter(purchased=None))
    # A purchaser (a hotkey account's reading says purchased too) keeps 8.
    for _ in range(8):
        ex.enter("p", PayTier.PAID, readings=starter(purchased=True))
    with pytest.raises(ExposureRefused):
        ex.enter("p", PayTier.PAID, readings=starter(purchased=True))
    # The free tier keeps its own cap (2 by default), starter or not.
    ex2 = Exposure(ExposureLimits(free_max_running=3, unpurchased_max_running=2))
    for _ in range(3):
        ex2.enter("s", PayTier.FREE, readings=starter())


def test_a_free_request_promoted_to_paid_is_held_to_the_cap_in_admit():
    ex = Exposure(ExposureLimits(free_max_running=5, unpurchased_max_running=2))
    r = starter(requests=LIMITS.daily_reqs)  # no free room left: admit promotes to paid
    holds = [ex.enter("s", PayTier.FREE, readings=r) for _ in range(3)]
    for h in holds[:2]:
        assert ex.admit(h, readings=r, read_at=0, worst_cost_pico=1, worst_bill_pico=1) is (
            PayTier.PAID
        )
    with pytest.raises(ExposureRefused) as e:
        ex.admit(holds[2], readings=r, read_at=0, worst_cost_pico=1, worst_bill_pico=1)
    assert e.value.status == 429 and not holds[2].admitted


def test_a_never_purchased_account_is_reserved_at_the_full_bill():
    ex = Exposure()
    one_dollar = micro_to_pico(1_000_000)
    # Statistical bill 0.2, full bill 0.6: reserved at 0.6; a second one does not fit.
    h = ex.enter("s", PayTier.PAID, readings=starter())
    kw = dict(readings=starter(), read_at=0, worst_cost_pico=1)
    ex.admit(h, worst_bill_pico=one_dollar // 5, full_bill_pico=one_dollar * 3 // 5, **kw)
    assert h.reserved_pico == one_dollar * 3 // 5
    h2 = ex.enter("s", PayTier.PAID, readings=starter())
    with pytest.raises(ExposureRefused) as e:
        ex.admit(h2, worst_bill_pico=one_dollar // 5, full_bill_pico=one_dollar * 3 // 5, **kw)
    assert (e.value.status, e.value.outcome) == (402, "worst_case")
    # Exactly the balance fits.
    h.release(bill_pico=0)
    ex3 = Exposure()
    h3 = ex3.enter("s", PayTier.PAID, readings=starter())
    ex3.admit(h3, worst_bill_pico=1, full_bill_pico=one_dollar, **kw)
    assert h3.reserved_pico == one_dollar


@pytest.mark.parametrize(
    ("purchased", "reserved"), [(True, 99 * 10**6), (None, 99 * 10**6), (False, 99 * 10**6)]
)
def test_every_account_is_held_to_the_full_bill(purchased, reserved):
    """Since the review of ba2fb42 a purchaser too (it once ignored the full bill)."""
    ex = Exposure()
    r = starter(purchased=purchased)
    h = ex.enter("p", PayTier.PAID, readings=r)
    ex.admit(
        h,
        readings=r,
        read_at=0,
        worst_cost_pico=1,
        worst_bill_pico=7 * 10**6,
        full_bill_pico=99 * 10**6,
    )
    assert h.reserved_pico == reserved


def test_the_free_tier_ignores_the_full_bill():
    ex = Exposure()
    r = starter()  # free room left
    h = ex.enter("s", PayTier.FREE, readings=r)
    tier = ex.admit(
        h, readings=r, read_at=0, worst_cost_pico=5, worst_bill_pico=0, full_bill_pico=99
    )
    assert tier is PayTier.FREE and h.free_estimate_pico == 5 and h.reserved_pico == 0


# --------------------------------------------------------------------------- finish (2026-12-06)


def test_finish_gives_back_the_slot_and_keeps_the_reservation():
    """``Hold.finish`` (the answer delivered): the running counts go back at once, the
    reservation stays until ``release`` (the accounts written)."""
    clock = Clock()
    ex = Exposure(ExposureLimits(paid_max_running=2, unpurchased_max_running=1), clock=clock)
    r = readings(credit_micro=1_000)  # never bought: purchased_ever absent
    a = ex.enter("u", PayTier.PAID, readings=r)
    ex.admit(a, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=600_000_000)
    assert (ex.running("u"), ex.paid_running("u")) == (1, 1)
    a.finish()
    a.finish()  # idempotent
    assert (ex.running("u"), ex.paid_running("u")) == (0, 0)
    assert a.holds_reservation and ex.reserved_pico("u") == 600_000_000
    # The next request gets a slot (cap 1) but only the money that is left.
    b = ex.enter("u", PayTier.PAID, readings=r)
    with pytest.raises(ExposureRefused) as e:
        ex.admit(b, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=600_000_000)
    assert e.value.status == 402
    ex.admit(b, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=400_000_000)
    assert ex.reserved_pico("u") == 1_000_000_000
    a.release(bill_pico=1)
    assert ex.reserved_pico("u") == 400_000_000 and ex.running("u") == 1
    b.release()
    assert (ex.running("u"), ex.paid_running("u"), ex.reserved_pico("u")) == (0, 0, 0)


def test_finish_on_a_provisional_slot_frees_it():
    ex = Exposure(ExposureLimits(paid_max_running=1))
    h = ex.provisional("u")
    h.finish()
    assert ex.running("u") == 0
    h.release()
    assert ex.running("u") == 0


@settings(max_examples=200, deadline=None)
@given(
    balance_micro=st.integers(min_value=1, max_value=50),
    ops=st.lists(
        st.tuples(st.integers(min_value=0, max_value=2), st.integers(0, 20_000_000)),
        min_size=1,
        max_size=80,
    ),
)
def test_finishing_slots_early_never_lets_reservations_exceed_the_balance(balance_micro, ops):
    """Property: admissions, early finishes (answer delivered) and late releases (accounts
    written) in any order: the reserved total never exceeds the balance every admission was
    checked against, and the running count is the holds not yet finished."""
    clock = Clock()
    ex = Exposure(ExposureLimits(paid_max_running=3, unpurchased_max_running=3), clock=clock)
    r = readings(credit_micro=balance_micro)
    balance = micro_to_pico(balance_micro)
    live: list = []
    for op, amount in ops:
        if op == 0 or not live:
            try:
                h = ex.enter("u", PayTier.PAID, readings=r)
            except ExposureRefused:
                assert ex.running("u") == 3
                continue
            try:
                ex.admit(h, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=amount)
                live.append(h)
            except ExposureRefused:
                h.release()
        elif op == 1:
            next((h for h in live if not h.finished), live[0]).finish()
        else:
            live.pop(0).release(bill_pico=0)
        assert ex.reserved_pico("u") == sum(h.reserved_pico for h in live) <= balance
        assert ex.running("u") == sum(1 for h in live if not h.finished)
        assert ex.paid_running("u") == ex.running("u")


# --------------------------------------------------------------------------- unsettled


def test_an_unsettled_charge_counts_until_billing_confirms_it_however_long_that_takes():
    """2026-12-07: a delivered answer whose settlement timed out (billing slow or down) is
    billed later by the reconciler; until then the ledger does not show it, so it keeps
    counting against the account, past the recent-spend window, and is let go only when
    the journal says it settled. A reading taken before that still counts it."""
    clock = Clock()
    ex = Exposure(clock=clock)
    m = micro_to_pico
    r = readings(credit_micro=1_000)
    a = ex.enter("u", PayTier.PAID)
    ex.admit(a, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=m(900))
    a.release(bill_pico=0, cost_pico=0, unsettled={"rid-1": (m(600), m(400))})
    assert ex.snapshot()["unsettled"] == 1 and ex.unsettled_ids() == ["rid-1"]
    assert ex.reserved_pico("u") == 0

    clock.t += RECENT_WINDOW_S * 3  # billing down for half an hour
    b = ex.enter("u", PayTier.PAID)
    with pytest.raises(ExposureRefused):  # 600 still owed: 500 does not fit in 1000
        ex.admit(b, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=m(500))
    ex.admit(b, readings=r, read_at=clock(), worst_cost_pico=0, worst_bill_pico=m(400))
    b.release(bill_pico=m(400))

    stale_at = clock()
    clock.t += 1
    ex.settled("rid-1")
    ex.settled("rid-1")  # idempotent
    assert ex.unsettled_ids() == []
    c = ex.enter("u", PayTier.PAID)
    with pytest.raises(ExposureRefused):  # a reading from before the settlement misses it
        ex.admit(c, readings=r, read_at=stale_at, worst_cost_pico=0, worst_bill_pico=m(100))
    after = readings(credit_micro=0)  # 1000 - 600 - 400: the ledger now has both
    with pytest.raises(ExposureRefused):
        ex.admit(c, readings=after, read_at=clock(), worst_cost_pico=0, worst_bill_pico=m(1))
    clock.t += 1
    fresh = readings(credit_micro=100)  # read after the settlement: it carries it itself
    ex.admit(c, readings=fresh, read_at=clock(), worst_cost_pico=0, worst_bill_pico=m(100))


def test_an_unsettled_free_answer_counts_toward_the_daily_requests_and_spend():
    clock = Clock()
    ex = Exposure(clock=clock)
    m = micro_to_pico
    day = FreeTierLimits(daily_reqs=2, daily_pico=m(1000), monthly_pico=0)
    r = readings(limits=day)
    a = ex.enter("f", PayTier.FREE)
    ex.admit(a, readings=r, read_at=clock(), worst_cost_pico=m(100), worst_bill_pico=0)
    a.release(cost_pico=0, unsettled={"rid-f": (0, m(100))})
    clock.t += RECENT_WINDOW_S * 2
    b = ex.enter("f", PayTier.FREE)
    ex.admit(b, readings=r, read_at=clock(), worst_cost_pico=m(100), worst_bill_pico=0)
    c = ex.enter("f", PayTier.FREE)
    with pytest.raises(ExposureRefused):  # 2 a day: the unsettled one and b
        ex.admit(c, readings=r, read_at=clock(), worst_cost_pico=m(1), worst_bill_pico=0)
