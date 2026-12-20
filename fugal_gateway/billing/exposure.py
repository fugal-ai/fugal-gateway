"""Exposure: what one account may have at risk at once, decided before any supplier is
called. Every answer request passes through the one ``Exposure`` the gateway holds.

The allowance (``billing.allowance``) reads the ledger, which only moves when a request
SETTLES. Without this module nothing would count requests still running: a few free
accounts could spend the whole monthly free budget at once, and a paid account with a tiny
balance could drive it arbitrarily negative. Four rules, applied in this order:

1. **Running requests.** At most ``free_max_running`` (free tier) or ``paid_max_running``
   (paid) requests per account at once; above that, 429. Before authentication, at most
   ``unauth_max_running_per_ip`` credential checks per address. A slot is given back
   (``Hold.finish``) as soon as the request is over for its buyer and its supplier: the
   answer or the error delivered, or the buyer gone and the supplier no longer read
   (2026-12-06, launch rehearsal B9a); its reservation (rule 3) stays held until the
   request's accounts are written (``Hold.release``, which also gives the slot back if
   ``finish`` was never called). So the running cap counts supplier calls and answers in
   progress, and the reservations, which bound the money, are untouched by it.
2. **Free tier: the router only.** A free-tier request may use ``fugal/auto`` and catalog
   products marked ``free_tier: true``; anything else is paid from the stake allowance or
   credit (one without either gets 402). A named product's ``max_tokens`` is capped at
   ``free_max_tokens``; a router request is not: it is the scored call, sent with the
   entry's own budget.
3. **Paid: a reservation.** Before the first supplier call the request's reserved charge
   (``worst_case`` over the reserved usage) must fit in the account's balance (credit; plus
   the remaining stake allowance for a stake-tier request; a hotkey's wallet balance) less
   what this process has already reserved for that account; else 402. The reservation is held until
   the request's accounts are written (settled, refused, or abandoned) and then released.
   ``Hold.holds_reservation`` is true while it is held: a miner route may be used only by a
   request that holds one. For a named model, and for a router request whose caller set
   ``max_tokens``, the reserved output is the budget sent: a true worst case. For a router
   request without one, the entry's own budget is sent (up to 128000 tokens) and the
   reserved output is the statistical bound ``router_reserve_output``, NOT a worst case:
   a single answer can exceed its reservation (it is settled all the same, at what it
   used). The exposure that remains per account is then at most the running-requests cap
   times the entry's full-budget charge (see docs/CONTRACTS.md section 2a for the number on
   the median menu entry). **Except for an account that has never bought credit**
   (``never_purchased``: its credit is only the one-time starter credit, 2026-12-04; or
   its purchase is unknown, 2026-12-05): its
   paid requests are reserved at the full output budget sent, a router pick's included (the
   pick is known before admission, so this is its true worst case), and it runs at most
   ``unpurchased_max_running`` (4) of them at once. A router request whose full budget does
   not fit is refused 402 with ``MSG_WORST_CASE_FULL_BUDGET`` (set ``max_tokens``).
4. **Free: in-flight spend counts.** A free-tier request's worst-case supplier cost is
   counted against the per-user daily ceiling and the platform monthly ceiling while it
   runs, on top of what the ledger says was spent. Spend that finished after the ledger
   reading was taken (the platform reading is cached) is counted too. If the free tier has
   no room, an account with credit pays instead; one without gets 402.

The overshoot that remains: per user per day, at most ONE request's worst-case cost above
``FUGAL_FREE_DAILY_USD`` (the last request admitted while the user was under the ceiling,
as on the old server; concurrency no longer multiplies it); platform per month, none from
concurrency: a request is admitted only if the settled spend, the spend in flight and its
own worst case all fit. Both bounds assume the worst-case estimate holds: a supplier that
charges more than its price row (a reported cost above the menu or retail price), a prompt
that tokenises to more than one token per two bytes, and a settlement that stays unconfirmed
for longer than ``RECENT_WINDOW_S`` can each add to it. See the operator runbook.

**One serving process.** Reservations live in this process's memory. A second serving
process would not see them, and each would admit up to the full balance and the full free
budget: ``serve`` refuses to start when the configuration suggests more than one.

No float: every amount is integer picodollars. Single event loop: nothing here awaits, so
each check-and-take is atomic.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fugal_gateway.contracts.money import (
    PICO_PER_MICRO,
    MoneyError,
    PriceRow,
    Usage,
    apply_margin,
    apply_markup,
    ceil_div,
    micro_to_pico,
    price,
    price_for_size,
)
from fugal_gateway.contracts.types import Cost, CostSource, PayTier, SupplierClass, SupplierRoute

from .allowance import LedgerReadings
from .demand_fee import card_cost
from .pricing import PricingConfig, PricingError, compute_charge

log = logging.getLogger("fugal_gateway.exposure")

# A prompt's token count is estimated from the request body: at most one token per two
# bytes (English runs at about four bytes per token, code three, Chinese or Japanese two to
# three, and JSON quoting only adds bytes), plus a fixed allowance for the chat template.
PROMPT_BYTES_PER_TOKEN = 2
PROMPT_OVERHEAD_TOKENS = 256
# How long finished spend is remembered, so a ledger reading taken before it settled is
# not believed (the platform reading is cached for FUGAL_PLATFORM_CACHE_S, 60 s by default).
RECENT_WINDOW_S = 600.0

DEFAULT_FREE_MAX_RUNNING = 2
DEFAULT_PAID_MAX_RUNNING = 8
# An account that has never bought credit (``AccountState.purchased_ever`` not True: its
# credit is only the one-time starter credit) runs at most this many paid answers at once.
# 4 since 2026-12-05 (it was 2): a coding agent sends parallel calls, and what bounds such an
# account's spend is the full worst-case reservation of each (their sum never exceeds the
# balance), not this cap. Raising it adds only the per-request error terms: the prompt
# estimate (one token per two bytes plus 256, high by design) and an output a supplier
# reports above the budget sent (a miner's at most 10% or 32 tokens over).
DEFAULT_UNPURCHASED_MAX_RUNNING = 4
DEFAULT_UNAUTH_MAX_RUNNING_PER_IP = 4
# Requests from one address waiting for another request's lookup of the same credential
# (single flight, ``auth.Authenticator``), at once (2026-12-06, review 2): bounded so one
# address cannot park unbounded requests on one made-up key during a slow lookup.
DEFAULT_UNAUTH_MAX_WAITING_PER_IP = 64
DEFAULT_FREE_MAX_TOKENS = 4096
# A router request without max_tokens is reserved at this multiple of its entry's measured
# mean output per call, never below the floor and never above the entry's own budget.
ROUTER_RESERVE_FLOOR_TOKENS = 4096
ROUTER_RESERVE_MEAN_MULTIPLE = 4

MSG_TOO_MANY = "too many requests running for this account; wait for one to finish"
# The same refusal naming the cap (2026-12-04): "... (at most 8 at once); ...".
MSG_TOO_MANY_CAP = (
    "too many requests running for this account (at most {cap} at once); wait for one to "
    "finish. An answer you cancelled may still be finishing at its supplier and counts until "
    "it does"
)
CODE_TOO_MANY = "too_many_running"
# ``Retry-After`` for the running-requests cap, in seconds. A running answer may finish at
# any moment, but most take seconds (a short chat answer about 2 to 5 s, a coding turn far
# longer), and every retry costs an account read before the cap is checked again. The
# OpenAI and Anthropic SDKs retry twice by default and wait what Retry-After says: at 1 s
# both retries were spent within about 2 s, before a typical answer had finished, so the
# client failed anyway after two wasted reads. At 5 s the two retries cover about 10 s.
RETRY_RUNNING_S = 5
MSG_TOO_MANY_IP = "too many sign-in checks running from this address; try again shortly"
# Only when the free tier is on (a request the free tier serves): named models need credit.
MSG_NAMED_NEEDS_CREDIT = (
    "named models need credit: free answers come from the router only (model fugal/auto); "
    "add credit at https://fugalai.com/credits to choose a model"
)
# Only when the free tier is on: the free answers of today are held by running requests.
MSG_FREE_BUSY = (
    "your free answers for today are used up or held by requests still running; wait for "
    "those to finish, or add credit at https://fugalai.com/credits to keep going"
)
MSG_WORST_CASE = (
    "not enough credit for this request: the most it can cost (the prompt plus max_tokens "
    "at this model's price) is more than your credit left after what your running requests "
    "hold; lower max_tokens or add credit at https://fugalai.com/credits"
)
# The same 402 for a request paid from a lock allowance ALONE (``Hold.allowance_only``: an
# account that never bought credit, on the stake tier, 2026-12-19): its limit is the
# allowance, never its starter credit, so it is told that (2026-12-20, rehearsal finding).
MSG_WORST_CASE_ALLOWANCE = (
    "not enough stake allowance for this request: the most it can cost (the prompt plus "
    "max_tokens at this model's price) is more than your stake allowance left after what "
    "your running requests hold (this account has not bought credit, so only its allowance "
    "pays for this request); lower max_tokens, or add credit at https://fugalai.com/credits"
)
# A router request from an account that has never bought credit is reserved at the full
# output budget the router's pick is sent with; this is what it is told when that does not
# fit (the named-model case keeps MSG_WORST_CASE, which already says what to do).
MSG_WORST_CASE_FULL_BUDGET = (
    "not enough credit for this request: without max_tokens, an answer gets up to "
    "the model's full budget ({budget} tokens here) or an even share of your credit "
    "across the answers you may run at once, never less than {floor} tokens so an ordinary "
    "answer is not cut, and even {floor} tokens do not fit in your credit left after what "
    "your running requests hold. Set max_tokens to a smaller value so the request fits, or "
    "add credit at https://fugalai.com/credits"
)
# ``MSG_WORST_CASE_FULL_BUDGET`` for a request paid from a lock allowance alone.
MSG_WORST_CASE_FULL_BUDGET_ALLOWANCE = (
    "not enough stake allowance for this request: without max_tokens, an answer gets up to "
    "the model's full budget ({budget} tokens here) or an even share of your allowance "
    "across the answers you may run at once, never less than {floor} tokens so an ordinary "
    "answer is not cut, and even {floor} tokens do not fit in your stake allowance left after "
    "what your running requests hold (this account has not bought credit, so only its "
    "allowance pays for this request). Set max_tokens to a smaller value so the request "
    "fits, or add credit at https://fugalai.com/credits"
)
# The machine-readable reason of a worst-case 402 (``error.code``, 2026-12-04), with
# ``error.max_tokens_fit``: the largest max_tokens that would fit (0: none; add credit).
CODE_WORST_CASE = "worst_case_exceeds_balance"
MSG_NO_READINGS = "this kind of credential cannot be served: its billing reports no balance"
MSG_UNPRICEABLE = "this model cannot be priced in advance right now; try again shortly"


class ExposureRefused(Exception):
    """The request may not start. ``status``/``type``/``message`` go into the error
    envelope; ``outcome`` into the request log."""

    def __init__(
        self,
        status: int,
        message: str,
        type: str,
        outcome: str,
        *,
        limit: int | None = None,
        retry_after_s: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.type = type
        self.outcome = outcome
        self.limit = limit  # a 429: the cap that was hit
        self.retry_after_s = retry_after_s  # a 429: Retry-After


# An account on its starter credit that runs one paid answer at a time (the brake's rule,
# 2026-12-05): the same 429 and code as the running cap, said plainly.
MSG_ONE_AT_A_TIME = (
    "this account runs one paid answer at a time on its starter credit; wait for the running "
    "one to finish, or add credit at https://fugalai.com/credits to run several at once"
)


def one_at_a_time() -> ExposureRefused:
    """The 429 for an account held to one paid answer at a time (``error.limit`` 1)."""
    return ExposureRefused(
        429,
        MSG_ONE_AT_A_TIME,
        "rate_limit_error",
        CODE_TOO_MANY,
        limit=1,
        retry_after_s=RETRY_RUNNING_S,
    )


def too_many_running(cap: int) -> ExposureRefused:
    """The running-requests refusal (429), naming the cap."""
    return ExposureRefused(
        429,
        MSG_TOO_MANY_CAP.format(cap=cap),
        "rate_limit_error",
        CODE_TOO_MANY,
        limit=cap,
        retry_after_s=RETRY_RUNNING_S,
    )


@dataclass(frozen=True)
class ExposureLimits:
    free_max_running: int = DEFAULT_FREE_MAX_RUNNING
    paid_max_running: int = DEFAULT_PAID_MAX_RUNNING
    unauth_max_running_per_ip: int = DEFAULT_UNAUTH_MAX_RUNNING_PER_IP
    free_max_tokens: int = DEFAULT_FREE_MAX_TOKENS
    unpurchased_max_running: int = DEFAULT_UNPURCHASED_MAX_RUNNING
    unauth_max_waiting_per_ip: int = DEFAULT_UNAUTH_MAX_WAITING_PER_IP

    def __post_init__(self) -> None:
        for name in (
            "free_max_running",
            "paid_max_running",
            "unauth_max_running_per_ip",
            "unpurchased_max_running",
            "unauth_max_waiting_per_ip",
        ):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1")
        if self.free_max_tokens < 1:
            raise ValueError("free_max_tokens must be at least 1")


# --------------------------------------------------------------------------- estimates


def prompt_tokens(body_bytes: int, extra_bytes: int = 0) -> int:
    """A conservative prompt size: the request body (and any text the gateway adds, such as
    the router's house prompt) at ``PROMPT_BYTES_PER_TOKEN``, plus the template allowance."""
    return ceil_div(max(0, body_bytes) + max(0, extra_bytes), PROMPT_BYTES_PER_TOKEN) + (
        PROMPT_OVERHEAD_TOKENS
    )


# The input bound a miner's reported input is billed up to (see ``input_bound``).
DEFAULT_INPUT_BOUND_MARGIN_BP = 12_500  # 1.25 x the gateway's own estimate


def input_bound(estimate: int, *, margin_bp: int, allowance: int) -> int:
    """The most input a miner route is billed for: the gateway's own conservative estimate
    (``prompt_tokens``) times a small margin, plus the model's own allowance for a hidden
    preamble the provider adds (catalog ``input_allowance_tokens``, default 0).

    Evidence (menu sweep 2026-11-29, 77 served rows): the provider's reported input was at
    or below the estimate in 76; the worst ratio of reported to estimated input was 0.873
    (a tool request); the one row above it (``openai/gpt-6.2-sol-pro``, 2,056 reported
    against 617) is a model with a hidden preamble, which is what the allowance is for."""
    return ceil_div(max(0, estimate) * max(10_000, int(margin_bp)), 10_000) + max(0, allowance)


def router_reserve_output(
    sent_max_tokens: int, *, caller_set: bool, mean_output_tokens: int | None
) -> int:
    """The output tokens a router request is reserved at. ``sent_max_tokens`` is the budget
    sent: the entry's own (``worker_request(entry, None)``), or the caller's smaller value.

    - The caller set ``max_tokens``: the budget sent (their value, capped by the entry's).
    - Otherwise, with a measured mean: ``min(entry budget, max(4096, 4 x mean))``.
    - Otherwise (no measurement): the entry's full budget.

    The middle case is a statistical bound, not a worst case: one answer can use more than
    it reserved. It never changes what is sent."""
    sent = max(1, int(sent_max_tokens))
    if caller_set or mean_output_tokens is None or mean_output_tokens <= 0:
        return sent
    bound = max(ROUTER_RESERVE_FLOOR_TOKENS, ROUTER_RESERVE_MEAN_MULTIPLE * int(mean_output_tokens))
    return min(sent, bound)


# How long the running cap applied to an account is remembered (``Exposure.provisional``):
# one rate window. A cap is remembered for at most this many accounts.
CAP_MEMORY_S = 60.0
CAP_MEMORY_MAX = 65536


class Unpriceable(ValueError):
    """A route has no price row and the product no retail row: no worst case exists."""


def worst_case(
    routes: Sequence[SupplierRoute],
    retail: PriceRow | None,
    usage: Usage,
    pricing: PricingConfig,
    *,
    cache_writes: str | None = None,
    demand_u_ppb: int = 0,
    card_funded: bool = False,
) -> tuple[int, int]:
    """``(worst supplier cost, worst buyer charge)`` in picodollars over every route the
    request may be served by (a fallback may be any of them), for ``usage`` (the prompt
    estimate in, ``max_tokens`` out). Each route is priced at its own row, else the retail
    row (for the router product, the picked entry's menu price), and charged under the
    pricing policy with its margin or markup. A miner route is charged at retail for the
    usage: the most a miner route can ever bill (the market policy caps its bill there),
    so a reservation that covers it covers the miner's whole bill. Raises
    ``Unpriceable``; never guesses.

    ``cache_writes`` (2026-12-05, prompt caching): None, or the longest cache write the
    request can cause (``"5m"``, ``"1h"``). Then every input token is taken as written to
    the cache at that lifetime's official rate (Anthropic's writes cost 1.25x or 2x input;
    OpenAI's 1.25x), and the worst bill is at least the official price of that usage (the
    most the market policy can bill), so the reservation covers a full cache write.

    ``demand_u_ppb`` / ``card_funded`` (tokenomics v8, rule 2): the ``u`` frozen on the
    request at admission and whether card credit pays it. Every non-miner route is reserved
    at its bill WITH the demand fee (and the card share) at that ``u``, exactly as it will be
    billed on the paid tier (``compute_charge``); a miner route is already reserved at the
    official price, which no bill passes, fee included. 0 / False: the fee-free worst case,
    as before."""
    if cache_writes is not None:
        n = usage.input_tokens
        usage = Usage(
            input_tokens=n,
            output_tokens=usage.output_tokens,
            cache_write_tokens=n,
            cache_write_1h_tokens=n if cache_writes == "1h" else 0,
        )
    worst_cost = worst_bill = 0
    for r in routes:
        row = r.price if r.price is not None else retail
        if row is None:
            raise Unpriceable(r.route_id)
        try:
            # At the rates the route charges for a request of this size: a supplier row's
            # own long-context rates above its threshold, as ``compute_cost`` prices the
            # call (2026-12-16, security review). ``retail`` arrives already resolved
            # for the size (``Plan.reserve_rates``), so this is ``price`` for it.
            cost = price_for_size(row, usage)
        except MoneyError as e:
            raise Unpriceable(r.route_id) from e
        if r.cls is SupplierClass.MINER:
            if retail is None:
                raise Unpriceable(r.route_id)
            try:
                bill = price(retail, usage)
            except MoneyError as e:
                raise Unpriceable(r.route_id) from e
            worst_cost, worst_bill = max(worst_cost, cost), max(worst_bill, bill)
            continue
        try:
            bill = compute_charge(
                r,
                usage,
                Cost(cost, CostSource.PRICED),
                retail,
                PayTier.PAID,
                pricing,
                cache_requested=cache_writes is not None,
                demand_u_ppb=demand_u_ppb,
                card_funded=card_funded,
            ).bill_pico
            if cache_writes is not None and retail is not None:
                # A supplier's own row may state no write rate (it reports its cost): the
                # bill can still reach the official price of a full write.
                bill = max(bill, price(retail, usage))
        except (PricingError, MoneyError):
            # The policy cannot price it (the call would then bill nothing); reserve the
            # larger of the two policies' charges all the same.
            bill = max(
                apply_margin(cost, pricing.margin_milli),
                apply_markup(cost, pricing.markup_for(r.cls)),
            )
            if card_funded:  # no official price, so no demand fee; the card share still
                bill = card_cost(bill, None, pricing.card_fee_bps)
        worst_cost, worst_bill = max(worst_cost, cost), max(worst_bill, bill)
    return worst_cost, worst_bill


def whole_micro(pico: int) -> int:
    """``pico`` rounded up to a whole microdollar (what settling a bill of it can take)."""
    return ceil_div(max(0, pico), PICO_PER_MICRO) * PICO_PER_MICRO


def never_purchased(readings: LedgerReadings | None) -> bool:
    """True unless the reading says the account HAS bought credit (``purchased_ever`` is
    True: a purchaser, and a hotkey account, always one). False (its credit is only the
    starter credit), unknown (None: a web database without the column, or null in it) and
    anything else take the side that is safe for money (2026-12-05; unknown counted as a
    purchaser before): such an account's PAID or STAKE requests are reserved at their true
    worst case and capped at ``unpurchased_max_running`` at once (rule 3); its free-tier
    requests are unchanged. Where a third party or a public figure depends on it (measured
    prices, the miner rejection holds) unknown still counts as "not a purchaser": the same
    side. No reading at all is not an account (a billing that reports none is refused at
    admission, 503): False."""
    if readings is None:
        return False
    return getattr(readings.account, "purchased_ever", None) is not True


def _funded_tier(readings: LedgerReadings | None, *, stake_ok: bool = True) -> PayTier | None:
    """The tier a request leaving the free tier is paid from: the stake allowance while
    any is left today (unless ``stake_ok`` is False: the request may not be paid from it,
    ``Hold.stake_ok``), then credit; None when there is neither."""
    if readings is None:
        return None
    if stake_ok and readings.stake_remaining_micro > 0:
        return PayTier.STAKE
    if readings.account.credit_micro > 0:
        return PayTier.PAID
    return None


# --------------------------------------------------------------------------- holds


@dataclass
class Hold:
    """One request's place in the exposure accounts: its running slot, and (once admitted)
    its reservation (paid) or its in-flight estimate (free). ``release`` is idempotent."""

    account: str
    pay_tier: PayTier
    _exposure: Exposure = field(repr=False)
    reserved_pico: int = 0
    free_estimate_pico: int = 0
    admitted: bool = False
    released: bool = False
    # Judged against the account's true cap (``Exposure.enter`` or ``confirm``); a
    # ``provisional`` slot is not until its account has been read.
    confirmed: bool = True
    # The running slot was given back (``finish``); the reservation may still be held.
    finished: bool = False
    # Whether this request may still be paid from the stake allowance when it leaves the
    # free tier (``product_tier``, ``admit``). The answer path sets it False once it knows
    # the allowance cannot pay for it (tokenomics v8: the allowance pays subnet miners
    # only, never a router pick; ``handlers.answer.miners_only_rail``): it is then paid
    # from credit, as if there were no allowance.
    stake_ok: bool = True
    # Paid from the stake allowance ALONE (tokenomics v8, 2026-12-19): a stake-tier request
    # of an account that never bought credit (``never_purchased``), served by a miner on its
    # lock. Its reservation must fit the allowance left today, never the starter credit
    # (``Exposure._paid_room``), and its settlement never moves any of it onto credit
    # (``SupabaseBilling._settle_stake``). Set by the answer path from the rail.
    allowance_only: bool = False

    @property
    def holds_reservation(self) -> bool:
        """True while this request holds a worst-case reservation against its balance."""
        return self.admitted and not self.released and self.pay_tier is not PayTier.FREE

    def finish(self) -> None:
        """Give back the running slot only (2026-12-06): the request is over for its buyer
        and its supplier, its accounts may not be written yet. The reservation (or the free
        in-flight estimate) stays held until ``release``. Idempotent."""
        self._exposure._finish(self)

    def release(
        self,
        *,
        bill_pico: int | None = None,
        cost_pico: int | None = None,
        unsettled: Mapping[str, tuple[int, int]] | None = None,
    ) -> None:
        """Give back the slot (if ``finish`` has not) and the reservation.
        ``bill_pico``/``cost_pico`` are what the request's journal rows actually recorded
        and billing confirmed (None when unknown: the reservation or the estimate is
        remembered instead). ``unsettled``: journal id -> (bill, cost) of each row whose
        usage is durable but whose settlement billing has not confirmed yet; each counts
        against the account until it is (``Exposure.settled``), however long that takes."""
        self._exposure._release(self, bill_pico, cost_pico, unsettled or {})


class _IpSlot:
    def __init__(self, exposure: Exposure, ip: str, *, waiting: bool = False) -> None:
        self._exposure, self._ip, self._done = exposure, ip, False
        self._waiting = waiting

    def release(self) -> None:
        if not self._done:
            self._done = True
            self._exposure._ip_release(self._ip, waiting=self._waiting)


@dataclass
class _Recent:
    at: float
    account: str
    pico: int
    requests: int = 0


@dataclass(frozen=True)
class _Unsettled:
    account: str
    pico: int
    free: bool


class Exposure:
    """The process's exposure accounts. ``clock`` is a monotonic seconds source."""

    def __init__(
        self,
        limits: ExposureLimits | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limits = limits or ExposureLimits()
        self._clock = clock
        self._running: dict[str, int] = {}  # every slot, provisional ones included
        self._confirmed: dict[str, int] = {}  # slots judged against the account's true cap
        self._ip_running: dict[str, int] = {}
        self._ip_waiting: dict[str, int] = {}
        self._reserved: dict[str, int] = {}
        self._reserved_count: dict[str, int] = {}  # paid requests admitted and running
        self._free_pico: dict[str, int] = {}
        self._free_count: dict[str, int] = {}
        self._free_total = 0
        self._recent_paid: deque[_Recent] = deque()
        self._recent_free: deque[_Recent] = deque()
        # Delivered answers whose settlement billing has not confirmed yet (journal
        # USAGE_KNOWN; 2026-12-07): by journal id. The ledger does not show them, so each
        # counts against its account, whatever the reading's age, until ``settled``; then
        # it is recent spend like any other.
        self._unsettled: dict[str, _Unsettled] = {}
        self.refusals: dict[str, int] = {}
        # The running cap last applied to each account (``confirm``) and when, so a slot can
        # be taken against it BEFORE the account's ledger row is read (``provisional``).
        # Forgotten after ``CAP_MEMORY_S``: a cap that rose (the account bought credit) holds
        # it back for at most one window. Bounded; the oldest entry goes first.
        self._caps: OrderedDict[str, tuple[int, float]] = OrderedDict()

    def now(self) -> float:
        return self._clock()

    # ---------------------------------------------------------------- reads

    def reserved_pico(self, account: str) -> int:
        """What this process has reserved against ``account``'s balance right now."""
        return self._reserved.get(account, 0)

    def running(self, account: str) -> int:
        return self._running.get(account, 0)

    def paid_running(self, account: str) -> int:
        """The account's paid requests admitted and still running (their slot not yet given
        back, ``Hold.finish``). A request whose answer was delivered but whose accounts are
        not yet written still holds its reservation (``reserved_pico``), not a place here."""
        return self._reserved_count.get(account, 0)

    def free_in_flight_pico(self, account: str | None = None) -> int:
        return self._free_total if account is None else self._free_pico.get(account, 0)

    def snapshot(self) -> dict[str, Any]:
        """Counts for ``/health``. Integers; no account ids."""
        return {
            "running": sum(self._running.values()),
            "reserved_pico": sum(self._reserved.values()),
            "free_in_flight_pico": self._free_total,
            "unsettled": len(self._unsettled),
            "unsettled_pico": sum(u.pico for u in self._unsettled.values()),
            "refused": dict(sorted(self.refusals.items())),
        }

    # ---------------------------------------------------------------- slots

    def auth_slot(self, ip: str) -> _IpSlot | None:
        """A slot for one credential check from ``ip``, or None when that address already
        has ``unauth_max_running_per_ip`` running (answer 429)."""
        n = self._ip_running.get(ip, 0)
        if n >= self.limits.unauth_max_running_per_ip:
            self._count("ip_running")
            return None
        self._ip_running[ip] = n + 1
        return _IpSlot(self, ip)

    def auth_wait_slot(self, ip: str) -> _IpSlot | None:
        """A place for one request from ``ip`` waiting for a lookup of the same credential
        already in flight, or None when ``unauth_max_waiting_per_ip`` wait already (429)."""
        n = self._ip_waiting.get(ip, 0)
        if n >= self.limits.unauth_max_waiting_per_ip:
            self._count("ip_waiting")
            return None
        self._ip_waiting[ip] = n + 1
        return _IpSlot(self, ip, waiting=True)

    def _ip_release(self, ip: str, *, waiting: bool = False) -> None:
        if waiting:
            self._decrement(self._ip_waiting, ip)
            return
        n = self._ip_running.get(ip, 0) - 1
        if n > 0:
            self._ip_running[ip] = n
        else:
            self._ip_running.pop(ip, None)

    def running_cap(self, pay_tier: PayTier, readings: LedgerReadings | None = None) -> int:
        """The running-requests cap for a request of ``pay_tier`` from an account read as
        ``readings`` (``unpurchased_max_running`` for a paid request from an account that
        has never bought credit, ``never_purchased``)."""
        if pay_tier is PayTier.FREE:
            return self.limits.free_max_running
        if never_purchased(readings):
            return min(self.limits.paid_max_running, self.limits.unpurchased_max_running)
        return self.limits.paid_max_running

    def ceiling(self) -> int:
        """The largest running cap any account can have: what an account whose cap is not
        remembered is held to before its row is read."""
        return max(
            self.limits.free_max_running,
            self.limits.paid_max_running,
        )

    def remembered_cap(self, account: str) -> int:
        """The cap last applied to ``account`` within ``CAP_MEMORY_S``, else ``ceiling``."""
        got = self._caps.get(account)
        if got is None or self._clock() - got[1] > CAP_MEMORY_S:
            return self.ceiling()
        return got[0]

    def _remember_cap(self, account: str, cap: int) -> None:
        self._caps[account] = (cap, self._clock())
        self._caps.move_to_end(account)
        while len(self._caps) > CAP_MEMORY_MAX:
            self._caps.popitem(last=False)

    def enter(
        self, account: str, pay_tier: PayTier, *, readings: LedgerReadings | None = None
    ) -> Hold:
        """Take a running slot for ``account``. Raises ``ExposureRefused`` (429) above the
        cap for the tier the allowance gave (``running_cap``)."""
        cap = self.running_cap(pay_tier, readings)
        self._remember_cap(account, cap)
        if self._running.get(account, 0) >= cap:
            self._count("running")
            raise too_many_running(cap)
        self._running[account] = self._running.get(account, 0) + 1
        self._confirmed[account] = self._confirmed.get(account, 0) + 1
        return Hold(account=account, pay_tier=pay_tier, _exposure=self)

    def provisional(self, account: str) -> Hold:
        """A running slot taken BEFORE the account's ledger row is read (2026-12-05), held
        to the cap last applied to the account (``remembered_cap``; ``ceiling`` for one not
        seen in the last window), so a flood, sequential or concurrent, makes at most about
        that many ledger reads at once instead of one per request. ``confirm`` then judges
        it against the account's true cap. Raises ``ExposureRefused`` (429). The hold is
        released like any other (``Hold.release``)."""
        cap = self.remembered_cap(account)
        if self._running.get(account, 0) >= cap:
            self._count("running")
            raise too_many_running(cap)
        self._running[account] = self._running.get(account, 0) + 1
        return Hold(account=account, pay_tier=PayTier.PAID, _exposure=self, confirmed=False)

    def confirm(
        self, hold: Hold, pay_tier: PayTier, *, readings: LedgerReadings | None = None
    ) -> Hold:
        """A ``provisional`` slot, now that the account is read: kept when the account's
        running requests (this one included) are within its true cap, else released and
        refused (``ExposureRefused`` 429). Slots still being read do not count against it:
        of a burst, the first ones read keep their slots. The cap is remembered for the
        next request."""
        cap = self.running_cap(pay_tier, readings)
        self._remember_cap(hold.account, cap)
        if hold.confirmed or hold.released:
            raise ValueError("confirm takes a provisional hold that is still held")
        if self._confirmed.get(hold.account, 0) >= cap:
            hold.release()
            self._count("running")
            raise too_many_running(cap)
        self._confirmed[hold.account] = self._confirmed.get(hold.account, 0) + 1
        hold.confirmed = True
        hold.pay_tier = pay_tier
        return hold

    # ---------------------------------------------------------------- rules

    def free_max_tokens(self, requested: int | None) -> int:
        """A free-tier request's output budget: the caller's, capped."""
        cap = self.limits.free_max_tokens
        return cap if requested is None else max(1, min(int(requested), cap))

    def product_tier(
        self, hold: Hold, *, free_allowed: bool, readings: LedgerReadings | None
    ) -> PayTier:
        """Rule 2. A free-tier request for a product the free tier does not serve: paid from
        the stake allowance if any is left today, else from credit, else 402."""
        if hold.pay_tier is not PayTier.FREE or free_allowed:
            return hold.pay_tier
        funded = _funded_tier(readings, stake_ok=hold.stake_ok)
        if funded is not None:
            hold.pay_tier = funded
            return hold.pay_tier
        self._count("named_needs_credit")
        raise ExposureRefused(402, MSG_NAMED_NEEDS_CREDIT, "insufficient_credit", "needs_credit")

    def admit(
        self,
        hold: Hold,
        *,
        readings: LedgerReadings | None,
        read_at: float,
        worst_cost_pico: int,
        worst_bill_pico: int,
        full_bill_pico: int | None = None,
    ) -> PayTier:
        """Rules 3 and 4: count the request in. ``read_at`` is when the account was read
        (taken just before the allowance call). Returns the pay tier the request runs at
        (a free request may become paid when the free tier has no room and the account has
        credit). Raises ``ExposureRefused``; on a refusal the hold is unchanged.

        ``full_bill_pico``: the worst bill at the full output budget sent (a true worst
        case, also for a router pick). A paid request from an account that has never bought
        credit (``never_purchased``) is reserved at the larger of it and ``worst_bill_pico``,
        and refused (429) when the account already has ``unpurchased_max_running`` paid
        requests admitted and running (so a free request that becomes paid here is held to
        it too)."""
        if hold.admitted or hold.released:
            raise RuntimeError("a hold is admitted once")
        if readings is None:
            self._count("no_readings")
            raise ExposureRefused(503, MSG_NO_READINGS, "not_configured", "no_balance_reading")
        self._prune()
        account = hold.account
        if hold.pay_tier is PayTier.FREE:
            if self._free_room(account, readings, read_at, worst_cost_pico):
                hold.free_estimate_pico = worst_cost_pico
                self._free_pico[account] = self._free_pico.get(account, 0) + worst_cost_pico
                self._free_count[account] = self._free_count.get(account, 0) + 1
                self._free_total += worst_cost_pico
                hold.admitted = True
                return PayTier.FREE
            funded = _funded_tier(readings, stake_ok=hold.stake_ok)
            if funded is None:
                self._count("free_busy")
                raise ExposureRefused(402, MSG_FREE_BUSY, "insufficient_credit", "free_busy")
            # No free room, but a stake allowance or credit: this one is paid from it, as
            # the allowance would decide once the requests in flight had settled.
            tier = funded
        else:
            tier = hold.pay_tier
        # Each bill is rounded UP to whole microdollars when it is settled, so a reservation
        # is too (2026-12-05, review of ba2fb42): the sum of what the running requests can
        # be billed never exceeds the balance.
        worst_bill_pico = whole_micro(worst_bill_pico)
        if full_bill_pico is not None:
            full_bill_pico = whole_micro(full_bill_pico)
        if never_purchased(readings):
            cap = min(self.limits.paid_max_running, self.limits.unpurchased_max_running)
            if self._reserved_count.get(account, 0) >= cap:
                self._count("running")
                raise too_many_running(cap)
        # Every account is admitted on the full worst case (2026-12-05, review of
        # ba2fb42): nobody goes below zero from the estimate.
        if full_bill_pico is not None:
            worst_bill_pico = max(worst_bill_pico, full_bill_pico)
        if worst_bill_pico > self._paid_room(
            account, readings, read_at, tier, allowance_only=hold.allowance_only
        ):
            self._count("worst_case")
            message = MSG_WORST_CASE_ALLOWANCE if hold.allowance_only else MSG_WORST_CASE
            raise ExposureRefused(402, message, "insufficient_credit", "worst_case")
        hold.pay_tier = tier
        hold.reserved_pico = worst_bill_pico
        self._reserved[account] = self.reserved_pico(account) + worst_bill_pico
        self._reserved_count[account] = self._reserved_count.get(account, 0) + 1
        hold.admitted = True
        return tier

    def covers(
        self, hold: Hold, *, readings: LedgerReadings | None, read_at: float, worst_bill_pico: int
    ) -> bool:
        """Whether ``admit`` would reserve ``worst_bill_pico`` for this (paid) hold right
        now. Read-only: it reserves nothing and counts no refusal. The answer path asks it
        before deciding whether miner routes stay in the plan (a miner route needs a
        reservation at its retail bill)."""
        if hold.admitted or hold.released or readings is None:
            return False
        if hold.pay_tier is PayTier.FREE:
            return False
        self._prune()
        return whole_micro(worst_bill_pico) <= self._paid_room(
            hold.account, readings, read_at, hold.pay_tier, allowance_only=hold.allowance_only
        )

    def room_pico(
        self, hold: Hold, *, readings: LedgerReadings | None, read_at: float
    ) -> int | None:
        """What a paid reservation for this (not yet admitted) hold could be right now: the
        room ``admit`` compares a worst case with. Read-only. None when the hold could not
        be paid at all (no reading; a free hold with neither credit nor a stake allowance).
        The answer path asks it after a ``worst_case`` refusal, to tell the buyer the
        largest ``max_tokens`` that would fit."""
        if readings is None or hold.admitted or hold.released:
            return None
        tier = (
            hold.pay_tier
            if hold.pay_tier is not PayTier.FREE
            else _funded_tier(readings, stake_ok=hold.stake_ok)
        )
        if tier is None:
            return None
        self._prune()
        return self._paid_room(
            hold.account, readings, read_at, tier, allowance_only=hold.allowance_only
        )

    def _paid_room(
        self,
        account: str,
        readings: LedgerReadings,
        read_at: float,
        tier: PayTier,
        *,
        allowance_only: bool = False,
    ) -> int:
        """What can pay: the credit balance (a hotkey account's wallet balance), plus for a
        stake-tier request today's remaining stake allowance (its settlement draws on the
        allowance first and the credit for the rest), less this process's reservations
        for the account and the spend that settled after the reading was taken.

        ``allowance_only`` (``Hold.allowance_only``): the remaining allowance ALONE, less
        the same holds. Every hold of the account counts against it (its starter-credit
        requests' too), so the allowance-only requests' worst cases always add up to at
        most the allowance left, however many run at once; the account's credit is never
        counted for them (conservative both ways: a starter-credit request's room also
        counts the allowance requests' holds)."""
        stake = readings.stake_remaining_micro if tier is PayTier.STAKE else 0
        if allowance_only:
            return micro_to_pico(max(0, stake)) - self.held_pico(account, read_at)
        return micro_to_pico(readings.account.credit_micro + max(0, stake)) - self.held_pico(
            account, read_at
        )

    def held_pico(self, account: str, read_at: float) -> int:
        """What ``account``'s paid requests hold against a balance read at ``read_at``
        (``exposure.now()`` taken just before the read): the reservations of requests still
        running, the answers delivered whose settlement is not confirmed yet, and the spend
        that settled after the reading was taken. Read-only. ``GET /v1/key`` reports the
        balance less this; ``admit`` compares the same room."""
        return (
            self.reserved_pico(account)
            + self._recent(self._recent_paid, account, read_at)[0]
            + self._pending(account, free=False)[0]
        )

    def _free_room(
        self, account: str, readings: LedgerReadings, read_at: float, estimate: int
    ) -> bool:
        lim, state = readings.limits, readings.account
        recent_pico, recent_reqs = self._recent(self._recent_free, account, read_at)
        pending_pico, pending_reqs = self._pending(account, free=True)
        recent_pico, recent_reqs = recent_pico + pending_pico, recent_reqs + pending_reqs
        requests = state.requests_today + self._free_count.get(account, 0) + recent_reqs
        if requests >= lim.daily_reqs:
            return False
        spent = (
            micro_to_pico(max(0, state.cost_micro_today))
            + self._free_pico.get(account, 0)
            + recent_pico
        )
        if spent >= lim.daily_pico:
            return False
        if lim.monthly_pico > 0:
            if readings.platform is None:
                return False  # fail closed: the platform spend is unknown
            since = read_at - max(0.0, readings.platform_age_s)
            platform = (
                micro_to_pico(max(0, readings.platform.cost_micro_month))
                + self._free_total
                + self._recent(self._recent_free, None, since)[0]
                + self._pending(None, free=True)[0]
            )
            if platform + estimate > lim.monthly_pico:
                return False
        return True

    # ---------------------------------------------------------------- release

    @staticmethod
    def _decrement(counts: dict[str, int], account: str) -> None:
        n = counts.get(account, 0) - 1
        if n > 0:
            counts[account] = n
        else:
            counts.pop(account, None)

    def _finish(self, hold: Hold) -> None:
        """The running slot back (``Hold.finish``): the running count, the confirmed count
        and, for an admitted paid request, the paid running count. Nothing about money."""
        if hold.finished:
            return
        hold.finished = True
        account = hold.account
        self._decrement(self._running, account)
        if hold.confirmed:
            self._decrement(self._confirmed, account)
        if hold.admitted and hold.pay_tier is not PayTier.FREE:
            self._decrement(self._reserved_count, account)

    def _release(
        self,
        hold: Hold,
        bill_pico: int | None,
        cost_pico: int | None,
        unsettled: Mapping[str, tuple[int, int]],
    ) -> None:
        if hold.released:
            return
        self._finish(hold)
        hold.released = True
        account = hold.account
        if not hold.admitted:
            return
        free = hold.pay_tier is PayTier.FREE
        for request_id, (bill, cost) in unsettled.items():
            self.note_unsettled(request_id, account, cost if free else bill, free=free)
        now = self._clock()
        if hold.pay_tier is PayTier.FREE:
            est = hold.free_estimate_pico
            self._free_total -= est
            left = self._free_pico.get(account, 0) - est
            count = self._free_count.get(account, 0) - 1
            if left > 0 or count > 0:
                self._free_pico[account], self._free_count[account] = max(0, left), max(0, count)
            else:
                self._free_pico.pop(account, None)
                self._free_count.pop(account, None)
            spent = est if cost_pico is None else cost_pico
            self._recent_free.append(_Recent(now, account, spent, 1))
        else:
            left = self.reserved_pico(account) - hold.reserved_pico
            if left > 0:
                self._reserved[account] = left
            else:
                self._reserved.pop(account, None)
            spent = hold.reserved_pico if bill_pico is None else bill_pico
            if spent:
                self._recent_paid.append(_Recent(now, account, spent))

    # ---------------------------------------------------------------- unsettled

    def note_unsettled(self, request_id: str, account: str, pico: int, *, free: bool) -> None:
        """A row whose usage is durable and whose settlement billing has not confirmed:
        counted against ``account`` until ``settled(request_id)``. Also how a starting
        gateway takes over the journal's USAGE_KNOWN rows (``sync_unsettled``)."""
        if pico > 0 or free:
            self._unsettled[request_id] = _Unsettled(account, max(0, int(pico)), free)

    def settled(self, request_id: str) -> None:
        """Billing confirmed (or refused for good) ``request_id``'s settlement: from now on
        a fresh ledger reading includes it, so it is recent spend like any other (counted
        only against readings taken before now)."""
        u = self._unsettled.pop(request_id, None)
        if u is None:
            return
        now = self._clock()
        if u.free:
            self._recent_free.append(_Recent(now, u.account, u.pico, 1))
        elif u.pico:
            self._recent_paid.append(_Recent(now, u.account, u.pico))

    def unsettled_ids(self) -> list[str]:
        return list(self._unsettled)

    def _pending(self, account: str | None, *, free: bool) -> tuple[int, int]:
        pico = reqs = 0
        for u in self._unsettled.values():
            if u.free is free and (account is None or u.account == account):
                pico += u.pico
                reqs += 1
        return pico, reqs

    # ---------------------------------------------------------------- recent spend

    def _recent(self, q: deque[_Recent], account: str | None, since: float) -> tuple[int, int]:
        """Spend (and request count) that finished at or after ``since``: a ledger reading
        taken at ``since`` may not include it yet."""
        pico = reqs = 0
        for r in q:
            if r.at >= since and (account is None or r.account == account):
                pico += r.pico
                reqs += r.requests
        return pico, reqs

    def _prune(self) -> None:
        cutoff = self._clock() - RECENT_WINDOW_S
        for q in (self._recent_paid, self._recent_free):
            while q and q[0].at < cutoff:
                q.popleft()

    def _count(self, why: str) -> None:
        self.refusals[why] = self.refusals.get(why, 0) + 1


__all__ = [
    "PROMPT_BYTES_PER_TOKEN",
    "PROMPT_OVERHEAD_TOKENS",
    "Exposure",
    "ExposureLimits",
    "ExposureRefused",
    "Hold",
    "MSG_WORST_CASE_ALLOWANCE",
    "MSG_WORST_CASE_FULL_BUDGET",
    "MSG_WORST_CASE_FULL_BUDGET_ALLOWANCE",
    "Unpriceable",
    "never_purchased",
    "prompt_tokens",
    "worst_case",
]
