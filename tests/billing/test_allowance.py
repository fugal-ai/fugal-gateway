import pytest

from fugal_gateway.billing.allowance import (
    MSG_FREE_EXHAUSTED,
    MSG_LEDGER_UNAVAILABLE,
    MSG_NEEDS_CREDIT,
    AccountState,
    FreeTierLimits,
    PlatformSpend,
    decide,
    monthly_ceiling_reached,
    within_free_daily,
)
from fugal_gateway.contracts.money import usd_text_to_pico
from fugal_gateway.contracts.types import AllowanceCode, PayTier

LIM = FreeTierLimits(
    daily_reqs=10, daily_pico=usd_text_to_pico("0.02"), monthly_pico=usd_text_to_pico("50")
)
QUIET = PlatformSpend(cost_micro_today=0, cost_micro_month=0, requests_today=0)
FULL = PlatformSpend(cost_micro_today=0, cost_micro_month=50_000_000, requests_today=0)


def st(credit=0, reqs=0, cost=0):
    return AccountState(credit_micro=credit, requests_today=reqs, cost_micro_today=cost)


def test_ledger_unreadable_denies():
    a = decide(None, QUIET, LIM)
    assert not a.ok and a.pay_tier is None and a.message == MSG_LEDGER_UNAVAILABLE


def test_free_first_even_with_credit():
    assert decide(st(credit=5_000_000), QUIET, LIM).pay_tier is PayTier.FREE


def test_then_paid_after_free_requests_used():
    a = decide(st(credit=5_000_000, reqs=10), QUIET, LIM)
    assert a.ok and a.pay_tier is PayTier.PAID


def test_then_paid_after_free_dollars_used():
    assert decide(st(credit=1, cost=20_000), QUIET, LIM).pay_tier is PayTier.PAID
    assert decide(st(credit=1, cost=19_999), QUIET, LIM).pay_tier is PayTier.FREE


def test_no_free_no_credit_denies():
    a = decide(st(credit=0, reqs=10), QUIET, LIM)
    assert not a.ok and a.message == MSG_FREE_EXHAUSTED
    assert not decide(st(credit=-5, reqs=10), QUIET, LIM).ok


@pytest.mark.parametrize(
    "off",
    [
        FreeTierLimits(daily_reqs=0, daily_pico=0, monthly_pico=0),
        FreeTierLimits(daily_reqs=0, daily_pico=LIM.daily_pico, monthly_pico=LIM.monthly_pico),
        FreeTierLimits(daily_reqs=10, daily_pico=0, monthly_pico=0),
    ],
)
def test_no_free_tier_configured_says_only_that_credit_is_needed(off):
    # FUGAL_FREE_DAILY_REQS=0 or FUGAL_FREE_DAILY_USD=0: nothing resets at midnight, so the
    # refusal names no free allowance; the code (and so the 402 the app answers) is the same.
    a = decide(st(credit=0), QUIET, off)
    assert not a.ok and a.pay_tier is None and a.code is AllowanceCode.EXHAUSTED
    assert a.message == MSG_NEEDS_CREDIT
    assert a.message == "this account has no credit: add credit at https://fugalai.com/credits"
    assert "free" not in a.message and "midnight" not in a.message
    assert decide(st(credit=1), QUIET, off).pay_tier is PayTier.PAID


def test_free_tier_on_keeps_the_free_allowance_message():
    a = decide(st(credit=0, reqs=10), QUIET, LIM)
    assert a.code is AllowanceCode.EXHAUSTED and a.message == MSG_FREE_EXHAUSTED


def test_monthly_ceiling_closes_free_not_paid():
    assert not decide(st(credit=0), FULL, LIM).ok
    a = decide(st(credit=1_000), FULL, LIM)
    assert a.ok and a.pay_tier is PayTier.PAID


def test_unknown_platform_closes_free_only():
    assert not decide(st(credit=0), None, LIM).ok
    assert decide(st(credit=1), None, LIM).pay_tier is PayTier.PAID


def test_ceiling_zero_disables():
    off = FreeTierLimits(daily_reqs=10, daily_pico=LIM.daily_pico, monthly_pico=0)
    assert not monthly_ceiling_reached(None, off)
    assert decide(st(), FULL, off).pay_tier is PayTier.FREE


def test_ceiling_boundary():
    just_under = PlatformSpend(0, 49_999_999, 0)
    assert not monthly_ceiling_reached(just_under, LIM)
    assert monthly_ceiling_reached(FULL, LIM)


def test_within_free_daily_compares_exactly():
    # $0.0000005 a day is half a microdollar: one micro of usage is already over it
    tiny = FreeTierLimits(daily_reqs=10, daily_pico=usd_text_to_pico("0.0000005"), monthly_pico=0)
    assert within_free_daily(st(cost=0), tiny)
    assert not within_free_daily(st(cost=1), tiny)


def test_stake_hook_spends_stake_after_free_before_paid():
    # Was test_stake_hook_not_implemented; lane s2 implemented PayTier.STAKE.
    assert decide(st(reqs=10, credit=1), QUIET, LIM, stake_ok=True).pay_tier is PayTier.STAKE
