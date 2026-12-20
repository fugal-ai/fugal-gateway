# The decision rule is ported from the Fugal production server's `allowance()`
# (openfugu-core `openfugu/fugu2.py`, Apache-2.0), with integer money.
"""Who pays for the next answer: a pure function of the ledger readings.

Order: the free daily allotment first (a user with credit is not charged while free
answers remain), then the stake allowance while any of today's grant remains, then paid
credit. The monthly
platform-wide ceiling closes the FREE tier only: a user who has paid is never locked out
because strangers exhausted the free budget.

Fails closed: no account reading means no answer. No platform reading means the free
tier is treated as closed for this call (paid credit still works).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

from fugal_gateway.contracts.money import micro_to_pico
from fugal_gateway.contracts.types import Allowance, AllowanceCode, PayTier

# The app maps these to a status: ledger unavailable -> 503 service_error, free tier used
# up -> 402 insufficient_credit. `Allowance` (frozen) has no reason code, so the message
# text is the discriminator; compare against these constants, not literals.
MSG_LEDGER_UNAVAILABLE = (
    "billing is temporarily unavailable; routing (POST /v1/route) is unaffected and stays free"
)
MSG_FREE_EXHAUSTED = (
    "your free answers for today are used up (they reset at midnight UTC) and this account "
    "has no credit; add credit at https://fugalai.com/credits to keep going"
)
# The same refusal when no free allowance is configured at all (FUGAL_FREE_DAILY_REQS or
# FUGAL_FREE_DAILY_USD set to 0): nothing resets at midnight, so the text says only what
# is true. The site's credits page is /credits (fugal-web's Playground links there too).
CREDITS_URL = "https://fugalai.com/credits"
MSG_NEEDS_CREDIT = f"this account has no credit: add credit at {CREDITS_URL}"


@dataclass(frozen=True)
class AccountState:
    """One user's row from ``account_state``: microdollars and a request count.

    ``purchased_ever``: the account has ever bought credit (fugal-web, 2026-12-04: a
    ``topup`` row in its ledger). False for an account whose credit is only the one-time
    starter credit. None when unknown: the database does not return the column (one older
    than the starter credit, so it cannot hold a starter credit either). Only True counts
    as a PAYING customer where a public figure or a decision about a third party depends on
    it (the measured prices, ``fugal_gateway.measured``; the miner rejection holds,
    ``control``). Anything but True (False or unknown, since 2026-12-05) makes the
    account's paid requests reserved at their true worst case and capped at fewer at once
    (``billing.exposure.never_purchased``). It never
    changes what a request is charged, nor the route."""

    credit_micro: int
    requests_today: int
    cost_micro_today: int
    purchased_ever: bool | None = None


@dataclass(frozen=True)
class PlatformSpend:
    """Metered spend across all users, from ``platform_spend``."""

    cost_micro_today: int
    cost_micro_month: int
    requests_today: int


@dataclass(frozen=True)
class FreeTierLimits:
    daily_reqs: int
    daily_pico: int
    monthly_pico: int  # 0 disables the monthly ceiling


@dataclass(frozen=True)
class LedgerReadings:
    """What an allowance was decided from, for the exposure check (``billing.exposure``),
    which counts the requests still running on top of these settled figures.
    ``platform_age_s`` is how old the (cached) platform reading was when it was used."""

    account: AccountState
    platform: PlatformSpend | None
    limits: FreeTierLimits
    platform_age_s: float = 0.0
    # Today's remaining stake allowance (0 with the stake pilot off, or unreadable). A
    # stake-tier request is covered by this plus the paid credit (``billing.exposure``).
    stake_remaining_micro: int = 0


class SettleOutcome(NamedTuple):
    """What a billing's ``settle_detail`` reports: the balance after the charge, the part
    of the bill drawn from a stake allowance (0 off the stake tier) and the part actually
    charged to credit (``paid_charged_micro``; None: the rest of the bill, ``bill -
    stake``, as on every tier but an allowance-only stake settlement, where it is 0). The
    journal's collection rule needs all three (``ledger.journal.collected_micro``)."""

    balance_micro: int
    stake_micro: int = 0
    paid_charged_micro: int | None = None


@dataclass(frozen=True)
class StakeSettle:
    """What the settler tells a stake-tier settlement besides the amounts (tokenomics v8,
    2026-12-19), from the journal row, never inferred by the billing:

    - ``allowance_only``: the account had never bought credit when the request was
      admitted (the row's ``purchased_ever`` is not 1): it is paid from the allowance
      alone, never split onto credit (``Hold.allowance_only``).
    - ``in_doubt``: an earlier billing call for the row may have been applied and its
      answer lost (``Journal.begin_billing``): the split the database stored is read back
      rather than assumed (the database accepts a stake replay with any split)."""

    allowance_only: bool = False
    in_doubt: bool = False


@dataclass(frozen=True)
class LedgerAllowance(Allowance):
    """An ``Allowance`` that also carries the readings it was decided from. A billing that
    returns a plain ``Allowance`` gives the exposure check nothing to bound a request with,
    and the request is refused (fail closed)."""

    readings: LedgerReadings | None = None


def with_readings(allowance: Allowance, readings: LedgerReadings | None) -> LedgerAllowance:
    return LedgerAllowance(
        ok=allowance.ok,
        pay_tier=allowance.pay_tier,
        message=allowance.message,
        code=allowance.code,
        readings=readings,
    )


def within_free_daily(state: AccountState, limits: FreeTierLimits) -> bool:
    """Both per-user daily caps have room (compared in picodollars, no rounding)."""
    return (
        state.requests_today < limits.daily_reqs
        and micro_to_pico(max(0, state.cost_micro_today)) < limits.daily_pico
    )


def free_tier_configured(limits: FreeTierLimits) -> bool:
    """A free allowance exists at all: both daily caps are above zero (either one at zero
    means no request can ever be free)."""
    return limits.daily_reqs > 0 and limits.daily_pico > 0


def monthly_ceiling_reached(platform: PlatformSpend | None, limits: FreeTierLimits) -> bool:
    """True when the free tier must close for the month. An unknown reading counts as
    reached (fail closed); a ceiling of 0 is disabled."""
    if limits.monthly_pico <= 0:
        return False
    if platform is None:
        return True
    return micro_to_pico(max(0, platform.cost_micro_month)) >= limits.monthly_pico


def decide(
    state: AccountState | None,
    platform: PlatformSpend | None,
    limits: FreeTierLimits,
    *,
    stake_ok: bool = False,
) -> Allowance:
    """The allowance for one request. ``state`` None means the ledger could not be read.
    ``platform`` is only consulted when the user is within the free daily caps.
    ``stake_ok`` is True when the user has stake allowance left today (the caller reads
    ``stake_allowance_state``; an unreadable stake ledger is passed as False, so the
    request falls through to paid credit rather than failing)."""
    if state is None:
        return Allowance(
            ok=False,
            pay_tier=None,
            message=MSG_LEDGER_UNAVAILABLE,
            code=AllowanceCode.LEDGER_UNAVAILABLE,
        )
    if within_free_daily(state, limits) and not monthly_ceiling_reached(platform, limits):
        return Allowance(ok=True, pay_tier=PayTier.FREE)
    if stake_ok:
        return Allowance(ok=True, pay_tier=PayTier.STAKE)
    if state.credit_micro > 0:
        return Allowance(ok=True, pay_tier=PayTier.PAID)
    message = MSG_FREE_EXHAUSTED if free_tier_configured(limits) else MSG_NEEDS_CREDIT
    return Allowance(ok=False, pay_tier=None, message=message, code=AllowanceCode.EXHAUSTED)


def selection_free_tier(pay_tier: PayTier | None) -> bool:
    """``SelectionInput.free_tier`` for a request paid from ``pay_tier``. Only the free tier
    is kept off miner routes; a stake-funded request may be served by a miner."""
    return pay_tier is PayTier.FREE
