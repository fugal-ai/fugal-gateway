"""One answer, from the first supplier call to the settled charge.

A ``Run`` is started once a request has been authenticated, allowed, picked and selected.
It owns everything after that, in its own task, so none of it depends on the buyer's
connection:

    for each route the selector returned, best first:
        Journal.open            (its own ULID: one journal row is one route attempt)
        supplier stream, through the relay
        decide the money        (handlers.charge)
        Journal.usage_known -> Billing.settle -> Journal.settled     (ledger.Settler)
          or Journal.abandon

The HTTP handler only reads ``Run.events`` and writes frames. When the buyer goes away it
calls ``client_gone()``: the relay stops forwarding, keeps reading the upstream for the
grace period to catch the usage frame, and the accounts are settled all the same.

Rules kept here:

- **Fallback** to the next route happens only when the call failed before any byte of an
  answer reached the buyer, the buyer is still there, the failure was the supplier's (an
  upstream 400, 404, 413 or 422 is the buyer's request being refused: it goes back to the
  buyer as a 400 and no other route is tried), and the selector returned another route.
  Exception: such a status from a miner relay's provider or from a gateway-side
  marketplace, reseller or host (``ROUTE_REJECT_CLASSES``) may be the route's fault (its
  model id, a parameter it does not take): ONE other route is tried with the same request.
  If that one refuses too, the buyer gets the 400; if it serves, the refusing route is
  counted as failed (a gateway-side route: its circuit; a miner: a journal anomaly).
  The selector never returns a route for a different model, so neither does a fallback.
  An attempt the upstream accepted (it answered 200, then failed) keeps a journal row with
  what it cost us, unbilled, before the next route is tried.
- **Route health.** A supplier failure marks the route failed; an upstream 429 marks it
  saturated (sorted last, not failed); a refused request marks nothing. A model echo that
  does not match is enforced (not billed, the route marked failed) on miner, marketplace
  and reseller routes (``ECHO_ENFORCED_CLASSES``), or everywhere with
  ``FUGAL_GATEWAY_ENFORCE_MODEL_ECHO=1``; otherwise it is logged and counted for
  ``/health`` and the call is billed normally. On marketplace and reseller routes
  (``ECHO_GATED_CLASSES``: other people's accounts behind one API, which choose the model
  themselves) the echo is checked before the first byte is forwarded, so a wrong model is
  stopped there and the next route serves the buyer.
- **Exposure.** The plan's ``hold`` (``billing.exposure``) gives back its running slot
  (``Hold.finish``) as soon as the request is over for the buyer and the supplier: the
  handler has delivered the answer or the error (``delivered``), or the buyer has gone and
  no supplier call is being read any more (after the grace read; a verdict route's to its
  deadline). Its reservation is released once every attempt's accounts are written, with
  what was actually billed (2026-12-06, launch rehearsal B9a: a slot held through the
  accounting refused clients that never had more than the cap in flight).
- **A miner's usage is bounded.** A miner route bills and earns on the usage its relay
  reports, capped at what the request could legitimately have used: input at the
  gateway's own prompt estimate (``Plan.prompt_tokens_bound``), output at the
  ``max_tokens`` sent. A reported figure above either bound is billed at the bound, the
  worker is marked faulted (every route of it fails in the health registry) and the
  reported figures go on the request's log line. Every other route's paid request is billed
  for at most what its reservation held (2026-12-06, ``_bound_billed_usage``).
- **The accounts run in the relay's own task** (its ``on_result`` hook), so cancelling the
  run does not stop them either.
- **A settlement failure is not the buyer's problem.** The answer is delivered; the row
  stays USAGE_KNOWN and the reconciler finishes it.
- **A request never outlives its journal row.** A row left OPEN past its deadline is
  abandoned by the reconciler, and usage arriving after that is not billed. So each
  attempt is cut off (as if the buyer had left) before the deadline.
- Nothing here logs or stores a prompt or an answer: ids, sizes, counts and money only.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from fugal_gateway.billing.estimate import message_text, tokens_low
from fugal_gateway.contracts.money import PICO_PER_MICRO, PriceRow, Usage, ceil_div
from fugal_gateway.contracts.types import (
    AUTO_PRODUCT_ID,
    Cost,
    CostSource,
    DeltaKind,
    JournalOpen,
    PayTier,
    Principal,
    PrincipalKind,
    Product,
    RouterPick,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
    tier_needed,
)
from fugal_gateway.httpclient import wait_without_cancelling
from fugal_gateway.ledger.journal import CAPPED_POLICIES
from fugal_gateway.stream.relay import Relay, StreamResult
from fugal_gateway.suppliers.base import (
    MSG_CANNOT_CARRY,
    MSG_NO_ENDPOINT_AT_PRICE,
    MSG_NOT_CONFIGURED,
    MSG_REJECTED,
    MSG_RELAY_CUT,
    MSG_UNAVAILABLE,
    ErrorKind,
    buyer_message,
    error_kind,
)

from .charge import (
    NOTE_MINER_ROW_ABOVE,
    POLICY_MODEL_MISMATCH,
    POLICY_NOT_DELIVERED,
    POLICY_NOTHING_USED,
    POLICY_RECEIPT_REJECTED,
    POLICY_RELAY_CUT,
    POLICY_STREAM_CUT,
    POLICY_UNPRICED,
    POLICY_ZERO_WITH_CONTENT,
    UNPRICED_ERROR,
    Abandon,
    Bill,
    Decision,
    decide,
    reported_cost_bound,
    upstream_error,
)

log = logging.getLogger("fugal_gateway.run")

MSG_TOO_LONG = "The model did not finish answering in time"
MSG_JOURNAL = "The gateway cannot accept requests at the moment"
MSG_INTERNAL = "Internal error"
RELAY_CANCELLED = "relay cancelled"
# Why a journal row was abandoned when the fault was the gateway's own. The control
# process reads these back (``control.served_outcome``): they are not a miner's failure.
ABANDON_INTERNAL = "internal error"
ABANDON_ACCOUNTING = "accounting error"

_ID_CHARS = re.compile(r"[^A-Za-z0-9._:/@+-]")


def safe_id(value: Any, limit: int = 100) -> str:
    """An upstream-supplied identifier made safe to log: id characters only, bounded."""
    return _ID_CHARS.sub("?", str(value))[:limit]


REJECTION_PREFIX = "p400:"
INPUT_SAMPLE_TIMEOUT_S = 2.0  # the input-ratio sample is best effort


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _tool_choice_kind(choice: Any) -> str | None:
    """``auto``, ``none``, ``required``, or ``function`` (a named tool, whatever its name):
    the kind a provider refuses on, not a value an attacker can vary freely."""
    if choice is None:
        return None
    if isinstance(choice, str):
        return choice if choice in ("auto", "none", "required") else "other"
    if isinstance(choice, Mapping):
        kind = choice.get("type")
        return kind if isinstance(kind, str) and kind in ("function", "tool", "any") else "other"
    return "other"


def _modalities(messages: Any) -> list[str]:
    """The content part types a request uses (``text``, ``image_url``, ...), never text."""
    kinds = set()
    for m in messages or ():
        content = m.get("content") if isinstance(m, Mapping) else None
        if isinstance(content, str):
            kinds.add("text")
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, Mapping) and isinstance(part.get("type"), str):
                    kinds.add(part["type"])
    return sorted(kinds)


def request_shape(plan: Plan) -> str:
    """Six hex characters: a stable digest of what about a request a provider could refuse
    on, never its content. Tool names with a hash of each schema, the tool-choice KIND,
    the response format, the reasoning setting, the extra field names, the content
    modalities. Varying a free value (a tool's description, the message text, which named
    tool is chosen) does not change it."""
    tools = []
    for t in plan.tools or ():
        fn = t.get("function") if isinstance(t, Mapping) else None
        fn = fn if isinstance(fn, Mapping) else {}
        tools.append((str(fn.get("name") or ""), _digest(fn.get("parameters"))[:12]))
    shape = {
        "tools": sorted(tools),
        "tool_choice": _tool_choice_kind(plan.tool_choice),
        "response_format": _digest(plan.extra.get("response_format"))[:12]
        if plan.extra.get("response_format") is not None
        else None,
        "reasoning": plan.extra.get("reasoning"),
        "extra": sorted(plan.extra),
        "modalities": _modalities(plan.messages),
    }
    return _digest(shape)[:6]


# Model echo: enforced (a mismatch is not billed and counts against the route) on these
# classes whatever FUGAL_GATEWAY_ENFORCE_MODEL_ECHO says; gated (checked before the first
# byte, so the next route can serve) on the gateway-side ones that resell other people's
# accounts. Makers, clouds, hosts and the aggregator keep the global default.
ECHO_ENFORCED_CLASSES = frozenset(
    {SupplierClass.MINER, SupplierClass.MARKETPLACE, SupplierClass.RESELLER}
)
ECHO_GATED_CLASSES = frozenset({SupplierClass.MARKETPLACE, SupplierClass.RESELLER})
# Resold supply whose reported usage the buyer is billed for only up to what the request
# could have used (``Run._bound_billed_usage``), as a miner's is.
RESOLD_CLASSES = ECHO_GATED_CLASSES
RESOLD_OVER_BOUND = "resold_usage_over_bound"
# /health problem once this many resold answers were over their bound.
RESOLD_OVER_BOUND_PROBLEM_AT = 3
# The never-bought brake's tolerance per attempt (2026-12-06, review 2, F3/F6, the owner's
# rule): of what the house absorbs on an attempt, the brake counts only what exceeds
# max(1 micro-dollar, r x what the account was billed), r = this ratio in basis points (1.0:
# a supplier honestly up to twice the bill, DeepSeek at peak or a promotion that ended, and
# a supplier's rounding never count). The full amount still goes to /health.
ABSORB_TOLERANCE_RATIO_BP = 10_000
# Outcomes that are the supplier's (or the gateway's) fault and that the buyer cannot cause:
# what the house pays on them never counts toward the account's brake (the route is already
# counted against). Every other billed or unbilled outcome may be the buyer's doing.
SUPPLIER_FAULT_POLICIES = frozenset(
    {
        POLICY_MODEL_MISMATCH,
        POLICY_RECEIPT_REJECTED,
        POLICY_ZERO_WITH_CONTENT,
        POLICY_UNPRICED,
        POLICY_RELAY_CUT,
        POLICY_STREAM_CUT,
    }
)
# Any other gateway-side route (maker, cloud, host, the aggregator) whose reported usage on
# a paid request was beyond what the request could have used (2026-12-06, launch rehearsal
# E3b): billed at the bound, counted, a /health problem from the same count.
SUPPLIER_OVER_BOUND = "supplier_usage_over_bound"
# The run's watchdog (review 3): an attempt still not decided this long after its own cap
# and the grace read is abandoned, so no run can hold its slot and reservation for ever.
WATCHDOG_MARGIN_S = 15.0


def uptime_outcome(status: Any, *, gone: bool, admitted: bool, outcome: Any = None) -> bool | None:
    """How one buyer request counts toward its model's public uptime (owner-approved
    2026-12-06, ``fugal_gateway.uptime``): True answered, False a failure the buyer saw, None
    not counted.

    - Not counted: a request no supplier was called for (refused before: 400, 402, 429, a
      journal that could not be opened for its first attempt); the buyer's own disconnect
      before the answer was delivered (at any point, whatever the supplier did after: an
      answer it finished for nobody is not counted either way); a refusal after the call
      (400: the request refused upstream, cannot be carried as asked, no zero-retention
      route); a run cancelled by a shutdown.
    - Answered: the answer was sent (200).
    - Failure: any other end the buyer saw as an error after every fallback was tried: a
      supplier error or broken stream, a timeout, no route left, and the gateway's own
      errors while serving (500, a journal that failed between attempts): the buyer's view,
      so Fugal's own faults lower the figure too."""
    if not admitted or gone or outcome == "cancelled":
        return None
    if status == 200:
        return True
    if not isinstance(status, int) or status < 500:
        return None
    return False


RUN_WATCHDOG = "run_watchdog"
# A single supplier cost above this many times what the request held (its reservation, or a
# free request's worst-case estimate): recorded and an operator /health problem at once
# (review 3, item 7), not from the third occurrence.
ABSURD_COST_MULTIPLE = 10
SUPPLIER_COST_ABSURD = "supplier_cost_absurd"
# A stream that completed without a usage frame (review 4, C2): billed on the relay's estimate
# and an operator /health problem at once (a supplier must not be served on silently).
COMPLETED_WITHOUT_USAGE = "completed_without_usage"


class RunStuck(RuntimeError):
    """An attempt outlived its watchdog (``Run._call``): abandoned, the run ends."""


def rejection_kind(route: SupplierRoute, shape: str = "000000") -> str | None:
    """The journal anomaly kind for "this relay route's provider refused a request that
    another route then served": ``p400:<worker>:<provider>:<6 hex of the product>:<shape>``
    (at most 64 characters). None for a route that is not a miner's."""
    parts = route.route_id.split(":", 3)
    if route.cls is not SupplierClass.MINER or len(parts) != 4 or not route.worker_id:
        return None
    product = hashlib.sha256(route.product_id.encode()).hexdigest()[:6]
    return f"{REJECTION_PREFIX}{route.worker_id}:{parts[2]}:{product}:{shape}"[:64]


def parse_rejection_kind(kind: str) -> tuple[str, str, str, str] | None:
    """``(worker_id, provider, product hash, shape)`` from a ``rejection_kind``."""
    if not kind.startswith(REJECTION_PREFIX):
        return None
    parts = kind[len(REJECTION_PREFIX) :].split(":")
    return (parts[0], parts[1], parts[2], parts[3]) if len(parts) == 4 else None


def cannot_carry_message(plan: Plan) -> str:
    """The buyer's 400 when no route of the model can carry the request as asked."""
    from fugal_gateway.suppliers.carry import BUYER_PARAMS

    asked = sorted(k for k in plan.extra if k in BUYER_PARAMS)
    if "reasoning" in plan.extra:
        asked.append("reasoning")
    what = ", ".join(asked) if asked else "the request's settings"
    return (
        f"No provider of {plan.product.id} available now can take this request as asked "
        f"({what}): remove or change it, or try another model."
    )


def _tool_call_text(call: Any) -> str:
    """A delivered tool call's name and arguments, as text (for the low estimate)."""
    fn = call.get("function") if isinstance(call, Mapping) else None
    if not isinstance(fn, Mapping):
        return ""
    return f"{fn.get('name') or ''} {fn.get('arguments') or ''}"


def output_tolerance(cap: int, *, bp: int, floor: int) -> int:
    """How far a provider's reported output may exceed the cap sent and still be normal
    (billed at the cap, not an anomaly): the larger of ``floor`` tokens and ``bp`` basis
    points of the cap, rounded up."""
    return max(int(floor), ceil_div(int(cap) * int(bp), 10_000))


def bound_usage(
    usage: Usage, *, input_bound: int | None, output_bound: int
) -> tuple[Usage, tuple[str, ...]]:
    """``usage`` capped at the bounds, and which bounds it was over (``"input"``,
    ``"output"``). With no input bound only the output is capped. Cache reads, then cache
    writes, never exceed the capped input."""
    over: list[str] = []
    inp, out = usage.input_tokens, usage.output_tokens
    if input_bound is not None and inp > input_bound:
        inp = max(0, int(input_bound))
        over.append("input")
    if out > output_bound:
        out = max(0, int(output_bound))
        over.append("output")
    if not over:
        return usage, ()
    cached = min(usage.cached_tokens, inp)
    writes = min(usage.cache_write_tokens, inp - cached)
    return dataclasses.replace(
        usage,
        input_tokens=inp,
        output_tokens=out,
        cached_tokens=cached,
        cache_write_tokens=writes,
        cache_write_1h_tokens=min(usage.cache_write_1h_tokens, writes),
    ), tuple(over)


# --------------------------------------------------------------------------- plan and events


@dataclass(frozen=True)
class Plan:
    """Everything decided before the first supplier call."""

    request_id: str  # the first attempt's journal id
    stream: bool
    principal: Principal
    pay_tier: PayTier
    product: Product
    pick: RouterPick | None
    routes: Sequence[SupplierRoute]
    retail: PriceRow | None
    final_model: str  # what the buyer is shown: the entry id, or the product id
    messages: Sequence[Mapping[str, Any]]
    max_tokens: int
    temperature: float | None
    tools: Sequence[Mapping[str, Any]] | None
    tool_choice: Any
    extra: Mapping[str, Any]
    timeout_s: float
    parity: Mapping[str, str] = field(default_factory=dict)  # route_id -> parity record id
    # Set when the buyer named a model the catalog does not list and the router picked
    # instead: the id they sent, so the answer says what was asked for and what answered.
    requested_model: str | None = None
    # The request's place in the exposure accounts (billing.exposure.Hold), or None.
    hold: Any = None
    # The gateway's own conservative prompt estimate for what is sent (the one the
    # reservation uses): a miner's reported input is billed and earned at most at it.
    prompt_tokens_bound: int | None = None  # the input bound (exposure.input_bound)
    reserved_input_tokens: int | None = None  # the input the reservation was sized at
    input_estimate: int | None = None  # the gateway's own prompt estimate
    input_allowance: int = 0  # the model's catalog input allowance (in the bound)
    notes: tuple[str, ...] = ()  # what was changed to fit the model (meta reasoning_applied)
    ignored_params: tuple[str, ...] = ()  # buyer parameters a router pick does not send
    # A named model's output budget when the gateway chose it rather than the buyer (no
    # max_tokens sent: the default, 4096 or the model's lower ceiling) or lowered it (the
    # model's ceiling, the free tier's cap): meta ``max_tokens_applied``. None otherwise.
    max_tokens_applied: int | None = None
    # A router answer: how long its pick took, waiting for the router included, in whole
    # milliseconds (meta ``route_ms``, additive 2026-12-05). None for a named model.
    route_ms: int | None = None
    # A router answer that reused its conversation's first pick (handlers/sticky.py): no
    # pass ran for this turn (meta ``pick_reused``, additive 2026-12-17).
    pick_reused: bool = False
    # The buyer asked for the usage chunk at the end of a stream (stream_options).
    include_usage: bool = False
    # Prompt caching (2026-12-05; docs/WEB_CONTRACT.md "Prompt caching"). ``cache_control``:
    # what adapters do with the buyer's markers (``UpstreamRequest.cache_control``: None for
    # a router pick, its request unchanged). ``cache_requested``: a cache write may be billed
    # at the model's official write rate (the maker caches automatically, or the buyer
    # marked the prompt); otherwise a write a supplier reports is capped as plain input.
    # ``cache_1h_only``: every marker asked for a 1-hour lifetime.
    cache_control: str | None = None
    cache_requested: bool = False
    cache_1h_only: bool = False
    # The longest cache write the request can cause, for the reservation's worst case:
    # None (no write billable above input), "5m" or "1h".
    cache_write_worst: str | None = None
    # The rates the reservation prices at when they differ from ``retail``: its long-context
    # rates when the request could be above the threshold (2026-12-05). None: ``retail``.
    reserve_retail: PriceRow | None = None
    # Whether the account had ever bought credit when the request was admitted (the
    # allowance's reading, ``AccountState.purchased_ever``); None when unknown. Recorded in
    # the journal (``JournalOpen.purchased_ever``) for the measured prices and the miner
    # rejection holds; nothing about the charge, the selection or the reservation reads it.
    purchased_ever: bool | None = None
    # The conversation's key (2026-12-13; ``handlers.answer.conversation_key``, a hash,
    # never content): bound to the route that answers it (``Health.mark_success``) with
    # how warm its prompt cache was, and sent to adapters with several upstream accounts
    # (a miner relay's key slots) so the conversation stays on one account.
    affinity_key: str | None = None
    # What this request holds of the day's subsidy allowance (2026-12-15,
    # ``billing.subsidy``): the worst case of its subsidized routes, released once its
    # accounts are written (``Run._release_subsidy``). 0: none held (no subsidized route).
    subsidy_held_pico: int = 0
    # When the whole request must have ended, in unix seconds (wall clock), or None: no
    # limit but each attempt's own cap. Set for a request paid from a stake allowance
    # (tokenomics v8, ``billing.stake_window.stake_ends_by``): it must finish, and settle,
    # on the UTC day it was admitted, so every attempt is cut at this instant at the latest
    # (as a timed-out stream is cut, billed for what was delivered) and no attempt starts
    # after it.
    ends_by: float | None = None
    # The demand fee (tokenomics v8, rule 2; ``billing.demand_fee``): the ``u`` (parts per
    # billion) this request was ADMITTED with, frozen here and used for its reservation and
    # for every attempt's bill, and recorded in the journal (``demand_u_ppb``). None: the fee
    # switch (FUGAL_GATEWAY_DEMAND_FEE) is off, which bills as 0 and records NULL.
    demand_u_ppb: int | None = None
    # Whether card credit pays the request (a user's session or API key, not a hotkey
    # wallet): the card share (FUGAL_CARD_FEE_BPS, 0 by default) applies only then.
    card_funded: bool = False

    @property
    def reserve_rates(self) -> PriceRow | None:
        """The rates a reservation prices at: ``reserve_retail`` when set, else ``retail``
        (its short-context rates)."""
        if self.reserve_retail is not None:
            return self.reserve_retail
        return None if self.retail is None else self.retail.for_input(0)

    @property
    def holds_reservation(self) -> bool:
        """True while this request holds a worst-case reservation against the buyer's
        balance (``billing.exposure``). A miner route may be used only when it does."""
        return bool(self.hold is not None and self.hold.holds_reservation)

    def upstream_request(self, route: SupplierRoute) -> UpstreamRequest:
        extra = self.extra
        if (
            self.pick is not None
            and route.cls is SupplierClass.MINER
            and route.route_id not in self.parity
            and "provider" in extra
        ):
            # A router pick on a vetted miner route (no parity record; owner decision
            # 2026-12-29): the entry's OpenRouter routing is not a model setting and is not
            # sent, as for a vetted supplier (``DefaultSelector.vetted_miner_ok``). A miner
            # route holding a record keeps the whole pinned extra (its order is checked).
            extra = {k: v for k, v in extra.items() if k != "provider"}
        return UpstreamRequest(
            model=route.upstream_model,
            messages=self.messages,
            max_tokens=self.max_tokens,
            stream=True,  # always: the usage frame and the disconnect rule need a stream
            temperature=self.temperature,
            tools=self.tools,
            tool_choice=self.tool_choice,
            extra=extra,
            timeout_s=self.timeout_s,
            # ``need_attested`` / ``need_zdr`` stay False: no buyer input sets them since
            # presets were removed (2026-12-14, launch gate 11).
            cache_control=self.cache_control,
            affinity_key=self.affinity_key,
        )


def _journal_open(gw: Any, plan: Plan) -> Callable[[JournalOpen], None]:
    """``gw.journal_open`` for this plan: with the fee switch on (``plan.demand_u_ppb`` not
    None) the ``u`` the request was admitted with is recorded on the row at open (the
    journal's additive ``demand_u_ppb``), so every bill can be re-derived."""
    if plan.demand_u_ppb is None:
        return gw.journal_open
    return partial(gw.journal_open, demand_u_ppb=plan.demand_u_ppb)


def _held_bill(decision: Bill, billed: int) -> Bill:
    """``decision`` billed ``billed`` (held to the reservation). A miner's earning is held
    to it too (2026-12-19): never more than the bill, the rule the journal enforces, as
    ``capped_miner_charge`` does; the epoch then scales it by what was collected."""
    charge = dataclasses.replace(
        decision.charge,
        bill_pico=billed,
        miner_earn_pico=min(decision.charge.miner_earn_pico, billed),
    )
    return dataclasses.replace(decision, charge=charge, fee_pico=min(decision.fee_pico, billed))


# The most supplier calls one request makes before it fails (2026-12-13): every route the
# selector returned was tried before, however many there were.
MAX_ATTEMPTS = 4


def _cached_bp(usage: Any) -> int | None:
    """The share of an answer's input read from a prompt cache, in basis points, or None
    when the supplier reported no usage (2026-12-13: the conversation's warmth)."""
    if usage is None or not getattr(usage, "input_tokens", 0):
        return None
    return int(usage.cached_tokens) * 10_000 // int(usage.input_tokens)


def _logging_of(supplier: Any, route: SupplierRoute) -> str | None:
    """A miner route's provider-side logging state (``verified_off``, ``enabled``,
    ``unknown``, ``not_verifiable``), for the request log; None for other routes. Recorded
    so a later private mode can be audited against it."""
    if route.cls is not SupplierClass.MINER:
        return None
    read = getattr(supplier, "logging_for", None)
    try:
        return str(read(route)) if callable(read) else None
    except Exception:  # a record, never in the way of the request
        return None


@dataclass(frozen=True)
class Text:
    text: str


@dataclass(frozen=True)
class Served:
    """The answer is complete. ``journal_id`` is the id of the attempt that produced it:
    the journal row that is settled, and the ``request_id`` the buyer is shown."""

    journal_id: str
    route: SupplierRoute
    usage: Usage
    cost_pico: int
    tool_calls: Sequence[Mapping[str, Any]]
    parity_record: str | None
    note: str  # "ok", or the special charge policy that applied
    bill_pico: int = 0  # what the buyer is charged (0 on the free tier)
    finish_reason: str | None = None  # the provider's (internal, OpenAI's vocabulary)
    stop_sequence: str | None = None  # a stop-sequence end: its text ("" when not given)
    # The serving zero-retention route's receipt said zero retention did not hold (kept for
    # the operator's request record; the buyer's meta field was removed on 2026-12-14).
    zero_retention_refuted: bool = False
    # The official-price cap the bill's rounding may not cross (``journal.billed_micro``),
    # None when the policy has none.
    charge_cap_pico: int | None = None


@dataclass(frozen=True)
class Failed:
    status: int
    message: str
    type: str = "service_error"
    journal_id: str | None = None
    code: str | None = None  # error.code and X-Fugal-Error-Code, when the refusal has one


class _Gone:
    """Put on the queue when the buyer has left: the handler stops waiting."""


GONE = _Gone()
Event = Text | Served | Failed | _Gone


@dataclass
class Attempt:
    index: int
    journal_id: str
    route: SupplierRoute
    decided: asyncio.Future[Decision]
    accounted: asyncio.Future[str]
    relay: Relay | None = None
    result: StreamResult | None = None
    text_sent: bool = False
    timed_out: bool = False
    usage_fault: bool = False  # a worker fault was recorded (no success mark)
    # A miner's reported usage over its bound: recorded (journal anomaly, counted by the
    # control process toward suspension), never a circuit mark.
    accounting_anomaly: str | None = None
    # The text forwarded to the buyer, in order (the estimate of what was delivered when no
    # supplier usage came, ``delivered_estimate``). Held in memory only, never logged.
    sent_text: list[str] = field(default_factory=list)
    # The supplier's stream failed while the buyer was there and before the time cap: what
    # the house pays on it never counts toward a never-bought account's brake.
    supplier_broke: bool = False
    # On a disconnect the call is cancelled at the supplier (``Run._cancels``).
    cancel_mode: bool = False
    # This attempt's time cap in seconds: the run's ``attempt_cap_s``, or less when the plan
    # must end by a set instant (``Plan.ends_by``).
    cap_s: float = 0.0


# --------------------------------------------------------------------------- the run


class Run:
    """``gw`` is the application's ``Gateway`` (suppliers, journal, settler, health,
    pricing, config, ``attempt_cap_s``, ``new_id``, ``note_spend``, ``finish_record``).
    ``record`` is the request's log record; the run fills it in and emits it exactly
    once, at the end."""

    def __init__(self, gw: Any, plan: Plan, record: dict[str, Any]) -> None:
        self.gw = gw
        self.plan = plan
        self.record = record
        self.events: asyncio.Queue[Event] = asyncio.Queue()
        self.task: asyncio.Task[None] | None = None
        self._gone = False
        self._attempt: Attempt | None = None
        self._attempts: list[Attempt] = []
        # Relay routes whose provider refused this request with a 400 before another
        # route was tried (``ErrorKind.ROUTE_REJECTED``).
        self._rejected_routes: list[SupplierRoute] = []
        self._cap_s = float(gw.attempt_cap_s)
        self._wall = getattr(gw, "wall_clock", time.time)
        # What this request's attempts have been billed so far (picodollars): an account
        # that has never bought credit is billed at most its reservation in all
        # (``_held_to_reservation``).
        self._billed_pico = 0
        # What the house absorbed on this request's attempts in full (for /health), whatever
        # the brake counts of it.
        self._absorbed_full = 0
        # The running slot (``_free_slot``): given back once no supplier call is being
        # read (``_supplier_idle``) and the buyer has the final answer (``_delivered``) or
        # has gone (``_gone``).
        self._supplier_idle = True
        self._delivered = False
        # The admission cap's hold on this request (handlers/admission.py), given back
        # with the running slot.
        self.admission_release: Any = None
        # A supplier was called for this request (a journal row opened): it counts toward
        # its model's public uptime (``_note_outcome``).
        self._admitted = False

    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.create_task(self._drive(), name=f"run-{self.plan.request_id}")
            self.gw.track(self.task)

    def client_gone(self) -> None:
        """The buyer left. Idempotent. Nothing more is forwarded and no fallback is
        tried; the call in flight is still read to its usage frame and accounted for."""
        if self._gone:
            return
        self._gone = True
        attempt = self._attempt
        if attempt is not None and attempt.relay is not None:
            attempt.relay.client_gone()
        self.events.put_nowait(GONE)
        self._maybe_free_slot()

    def delivered(self) -> None:
        """The handler has written the final answer or error to the buyer. Idempotent.
        Called only after the run's terminal event (``Served`` or ``Failed``), so no
        supplier call is in progress: the running slot is given back now, the reservation
        when the accounts are written."""
        self._delivered = True
        self._maybe_free_slot()

    def _maybe_free_slot(self) -> None:
        if self._supplier_idle and (self._delivered or self._gone):
            self._free_slot()

    def _free_slot(self) -> None:
        """Give back the running slot (``Hold.finish``), never the reservation; and the
        request's place under the gateway's admission cap."""
        if self.admission_release is not None:
            self.admission_release()
        hold = self.plan.hold
        finish = getattr(hold, "finish", None)
        if not callable(finish):
            return
        try:
            finish()
        except Exception as e:  # never fails the request
            log.error("request %s: running slot not given back (%s)", self.plan.request_id, e)

    # ---------------------------------------------------------------- driver

    async def _drive(self) -> None:
        rec = self.record
        try:
            await self._serve()
        except asyncio.CancelledError:
            rec.setdefault("outcome", "cancelled")
            raise
        except Exception as e:  # never str(e)
            log.error("request %s: run failed (%s)", self.plan.request_id, type(e).__name__)
            rec.update(outcome="internal_error", status=500)
            self.events.put_nowait(Failed(500, MSG_INTERNAL))
        finally:
            rec["client_gone"] = self._gone
            self.gw.finish_record(rec)
            self._note_outcome()
            self._supplier_idle = True
            self._free_slot()
            self._release_when_accounted()
            self._release_subsidy_when_accounted()

    # ---------------------------------------------------------------- exposure

    def _release_when_accounted(self) -> None:
        """Release the exposure hold once every attempt's accounts are written (they run in
        the relay's own task and may finish after this run). A timer releases it anyway at
        the journal's OPEN deadline, so a hold can never outlive its rows."""
        hold = self.plan.hold
        if hold is None:
            return
        pending = [a.accounted for a in self._attempts if not a.accounted.done()]
        if not pending:
            self._release(hold)
            return
        left = set(pending)
        loop = asyncio.get_running_loop()
        timer = loop.call_later(float(self.gw.config.open_deadline_s), hold.release)

        def done(f: asyncio.Future[str]) -> None:
            left.discard(f)
            if not left:
                timer.cancel()
                self._release(hold)

        for f in pending:
            f.add_done_callback(done)

    def _release_subsidy_when_accounted(self) -> None:
        """Give back the request's hold on the day's subsidy allowance once every attempt's
        accounts are written (each attempt on a subsidized route has recorded its real
        subsidy by then); at the journal's OPEN deadline at the latest."""
        if not self.plan.subsidy_held_pico:
            return
        budget = getattr(self.gw, "subsidy", None)
        if budget is None:
            return
        rid = self.plan.request_id
        pending = [a.accounted for a in self._attempts if not a.accounted.done()]
        if not pending:
            budget.release(rid)
            return
        left = set(pending)
        loop = asyncio.get_running_loop()
        timer = loop.call_later(float(self.gw.config.open_deadline_s), budget.release, rid)

        def done(f: asyncio.Future[str]) -> None:
            left.discard(f)
            if not left:
                timer.cancel()
                budget.release(rid)

        for f in pending:
            f.add_done_callback(done)

    def _release(self, hold: Any) -> None:
        """Release with what the attempts' rows recorded; None (the hold's own figures)
        when an attempt's accounts could not be written. A row whose usage is durable but
        whose settlement billing has not confirmed (``pending``: billing slow or down) is
        handed over as unsettled: it keeps counting against the account until billing
        confirms it, however long that takes (2026-12-07; it used to count for
        ``RECENT_WINDOW_S`` only)."""
        bill = cost = 0
        exact = True
        unsettled: dict[str, tuple[int, int]] = {}
        for a in self._attempts:
            ok = a.accounted.done() and not a.accounted.cancelled()
            status = a.accounted.result() if ok else "unknown"
            decision = None
            if a.decided.done() and not a.decided.cancelled():
                decision = a.decided.result()
            if ok and status == "pending" and isinstance(decision, Bill):
                unsettled[a.journal_id] = (decision.charge.bill_pico, decision.charge.cost_pico)
                continue
            if status.startswith("error:") or status in ("pending", "unknown"):
                exact = False
            if isinstance(decision, Bill):
                bill += decision.charge.bill_pico
                cost += decision.charge.cost_pico
        try:
            hold.release(
                bill_pico=bill if exact else None,
                cost_pico=cost if exact else None,
                unsettled=unsettled,
            )
        except Exception as e:  # never fails the request
            log.error("request %s: exposure release failed (%s)", self.plan.request_id, e)

    async def _serve(self) -> None:
        gw, plan, rec = self.gw, self.plan, self.record
        loop = asyncio.get_running_loop()
        rec["fallbacks"] = []
        tried = 0
        for index, route in enumerate(plan.routes):
            if self._gone:
                rec.update(outcome="client_gone", status=499)
                return
            if tried >= MAX_ATTEMPTS:
                # A bounded failover (2026-12-13, owner plan): the buyer waits through at
                # most this many supplier calls before the request fails.
                log.warning(
                    "request %s: %d routes tried; no more fallbacks", plan.request_id, tried
                )
                break
            supplier = gw.suppliers.get(route.supplier_id)
            if supplier is None:  # the selector and the map are built from one list
                log.error("route %s names a supplier that is not configured", route.route_id)
                continue
            if route.cls is SupplierClass.MINER and not plan.holds_reservation:
                # The answer path drops these already; this is the last line: no miner is
                # handed work unless the request holds a worst-case reservation.
                log.error("request %s: miner route without a reservation skipped", plan.request_id)
                continue
            if getattr(route, "subsidized", False) and not plan.subsidy_held_pico:
                # The answer path reserves the subsidy first; a subsidized route is never
                # called without that hold on the day's allowance (billing.subsidy).
                log.error("request %s: subsidized route without a hold skipped", plan.request_id)
                continue
            if plan.ends_by is not None and self._left_s() <= 0:
                # A stake-tier request past the instant it must have ended by (its UTC day's
                # settlement margin, ``Plan.ends_by``): no new attempt.
                log.warning("request %s: no time left today; no more fallbacks", plan.request_id)
                rec["ends_by_reached"] = True
                break
            # A supplier call is about to be made: the slot stays until it is read out.
            self._supplier_idle = False
            tried += 1
            attempt = Attempt(
                index=index,
                journal_id=plan.request_id if index == 0 else gw.new_id(),
                route=route,
                decided=loop.create_future(),
                accounted=loop.create_future(),
            )
            self._attempts.append(attempt)
            rec.update(
                journal_id=attempt.journal_id,
                attempts=index + 1,
                route=route.route_id,
                supplier=route.supplier_id,
                supplier_class=route.cls.value,
                upstream_class=route.upstream_class.value if route.upstream_class else None,
                supply_tier=tier_needed(route).value,
                upstream_logging=_logging_of(supplier, route),
                upstream_model=route.upstream_model,
                pinned=route.pinned,
            )
            try:
                await asyncio.to_thread(
                    _journal_open(gw, plan),
                    JournalOpen(
                        request_id=attempt.journal_id,
                        principal=plan.principal,
                        product_id=plan.product.id,
                        route=route,
                        pay_tier=plan.pay_tier,
                        entry_id=None if plan.pick is None else plan.pick.entry_id,
                        retail=plan.retail,
                        purchased_ever=plan.purchased_ever,
                        route_ms=plan.route_ms,
                    ),
                )
                self._admitted = True
            except Exception as e:
                # No journal, no service: the supplier is not called.
                if not attempt.accounted.done():
                    attempt.accounted.set_result("not_opened")
                log.error(
                    "request %s: journal open failed (%s); supplier not called",
                    attempt.journal_id,
                    type(e).__name__,
                )
                rec.update(outcome="journal_unavailable", status=503)
                self._supplier_idle = True
                self.events.put_nowait(Failed(503, MSG_JOURNAL, journal_id=attempt.journal_id))
                return

            try:
                decision = await self._call(attempt, supplier)
                # The supplier is no longer read for this attempt. A buyer who has gone gets
                # no fallback, so the slot can go now (its accounts may still be pending).
                self._supplier_idle = True
                self._maybe_free_slot()
            except Exception:
                # The call never got as far as the relay's accounts (a bug, not an
                # upstream failure). Close the row now rather than at its deadline.
                if not attempt.decided.done():
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            gw.journal.abandon, attempt.journal_id, ABANDON_INTERNAL
                        )
                    if not attempt.accounted.done():
                        attempt.accounted.set_result("abandoned")
                raise
            result = attempt.result
            error = None if result is None else upstream_error(result)
            rejected = error_kind(error) == ErrorKind.BUYER
            # A relay provider's own 400: one more route is tried (the request may be fine
            # on another provider account); a second refusal makes it the buyer's error.
            route_rejected = error_kind(error) == ErrorKind.ROUTE_REJECTED
            may_fall_back = (
                result is not None
                and error is not None
                and not rejected
                and not (route_rejected and self._rejected_routes)
                and result.retryable
                and not result.first_byte_sent
                and not attempt.text_sent
                and not self._gone
                and not attempt.timed_out
                and index + 1 < len(plan.routes)
            )

            # A ROUTER pick refused (any class, any refusal status) on a route that is not
            # its pinned call falls through while the pinned call remains: the pinned call is
            # always the last resort (docs/CONTRACTS.md 3, "Auto product"). The refusing
            # route is counted if another route then serves. Named models keep the rule above.
            if (
                plan.pick is not None
                and (rejected or route_rejected)
                and not route.pinned
                and any(r.pinned for r in plan.routes[index + 1 :])
                and result is not None
                and not result.first_byte_sent
                and not attempt.text_sent
                and not self._gone
                and not attempt.timed_out
            ):
                may_fall_back, rejected, route_rejected = True, False, False
                self._rejected_routes.append(route)
            if route_rejected:
                if may_fall_back:
                    self._rejected_routes.append(route)
                else:
                    rejected = True
            # The aggregator's 404 under its price limit is a refusal of the ROUTE (no host
            # at the official price: next route, nothing marked); but when it is the last
            # route and another route already refused the request as invalid, both refused
            # it: the buyer's request, as before the limit (review 8). Nothing is billed.
            if error == MSG_NO_ENDPOINT_AT_PRICE and self._rejected_routes and not may_fall_back:
                rejected = True
            if isinstance(decision, Abandon):
                rec["settle"] = await attempt.accounted
                if may_fall_back:
                    rec["fallbacks"].append(route.route_id)
                    continue
                if rejected:
                    # The buyer's request was refused upstream: their error, told plainly
                    # and generically (never the upstream's words).
                    rec.update(outcome="rejected_upstream", status=400)
                    self.events.put_nowait(
                        Failed(
                            400,
                            MSG_REJECTED,
                            "invalid_request_error",
                            journal_id=attempt.journal_id,
                        )
                    )
                    return
                if error == MSG_CANNOT_CARRY and not self._gone:
                    # No route left could carry the request as asked: the buyer is told what,
                    # plainly (a parameter that changes the answer is never dropped). A route
                    # skipped because its attested connection is not available
                    # (MSG_NOT_ATTESTED) is an outage, not the buyer's request: it falls
                    # through to the 503 below (MSG_UNAVAILABLE), which clients retry.
                    rec.update(outcome="cannot_carry", status=400)
                    self.events.put_nowait(
                        Failed(
                            400,
                            cannot_carry_message(plan),
                            "invalid_request_error",
                            journal_id=attempt.journal_id,
                        )
                    )
                    return
                rec.update(
                    outcome="timeout" if attempt.timed_out else "upstream_failed", status=503
                )
                message = (
                    MSG_TOO_LONG if attempt.timed_out else buyer_message(error or MSG_UNAVAILABLE)
                )
                if error == RELAY_CANCELLED:
                    message = MSG_UNAVAILABLE
                self.events.put_nowait(Failed(503, message, journal_id=attempt.journal_id))
                return

            self._record_bill(rec, decision, subsidized=getattr(route, "subsidized", False))
            if may_fall_back:
                # The upstream accepted the call and failed before the buyer saw a byte:
                # its cost is journalled (unbilled) and the next route is tried.
                rec["settle"] = await attempt.accounted
                rec["fallbacks"].append(route.route_id)
                continue
            if attempt.timed_out:
                rec.update(outcome="timeout", status=503)
                self.events.put_nowait(Failed(503, MSG_TOO_LONG, journal_id=attempt.journal_id))
            elif error is not None:
                rec.update(outcome="upstream_error", status=503)
                message = MSG_UNAVAILABLE if error == RELAY_CANCELLED else buyer_message(error)
                self.events.put_nowait(Failed(503, message, journal_id=attempt.journal_id))
            elif result is not None and result.completed:
                rec.update(outcome=decision.note, status=200)
                self.events.put_nowait(
                    Served(
                        journal_id=attempt.journal_id,
                        route=route,
                        usage=decision.usage,
                        cost_pico=decision.charge.cost_pico,
                        tool_calls=list(result.tool_calls),
                        parity_record=plan.parity.get(route.route_id),
                        note=decision.note,
                        bill_pico=decision.charge.bill_pico,
                        finish_reason=result.finish_reason,
                        stop_sequence=result.stop_sequence,
                        zero_retention_refuted=result.zdr_refuted,
                        charge_cap_pico=(
                            decision.charge.official_pico
                            if decision.charge.policy in CAPPED_POLICIES
                            else None
                        ),
                    )
                )
                if self._rejected_routes:
                    rec["settle"] = await attempt.accounted
                    await self._note_rejections(attempt)
            else:
                # The buyer left and the upstream did not finish within the grace period.
                rec.update(outcome="client_gone", status=499)
                if not self._gone:
                    self.events.put_nowait(Failed(503, MSG_UNAVAILABLE))
            rec["settle"] = await attempt.accounted
            return

        rec.update(outcome="no_route", status=503)
        self.events.put_nowait(Failed(503, MSG_UNAVAILABLE))

    def _held_to_reservation(
        self, attempt: Attempt, route: SupplierRoute, decision: Decision
    ) -> tuple[Decision, int]:
        """By construction (2026-12-05, review of a5e4f28): an account that has never
        bought credit is never billed more than was held for the request. Whatever a
        supplier reports (input the gateway did not count, output above ``max_tokens``,
        any route class, the router's pick or a named model), the request's bills in all
        are capped at its reservation (``hold.reserved_pico``); the excess is recorded on
        the request's log line (``over_reservation_pico``) and counted for the operator
        ``/health`` (``budget.anomalies.bill_over_reservation``, with its running total
        ``bill_over_reservation_pico``). A purchaser's bill is unchanged.

        Returns the decision and the amount this attempt adds to such an account's BRAKE
        (2026-12-06; review 2, F3/F6, the owner's rule). What the house absorbs on the
        attempt is the larger of the supplier's cost and the bill the pricing computed
        WITHOUT the demand fee and the card share (``Bill.fee_pico``: margin, never a loss;
        tokenomics v8 rule 2), less what the account is billed; all of it is recorded
        (``absorbed_pico`` on the log line, the operator ``/health`` window). The brake
        counts only ``absorbed - max(1 micro-dollar, r x billed)`` when positive
        (``ABSORB_TOLERANCE_RATIO_BP``), and nothing on an outcome the buyer cannot cause
        (``brake_counts``). 0 for every other account."""
        if not isinstance(decision, Bill):
            return decision, 0
        plan = self.plan
        hold = plan.hold
        strict = (
            plan.purchased_ever is not True
            and plan.pay_tier not in (PayTier.FREE, PayTier.STAKE)
            and hold is not None
            and getattr(hold, "admitted", False)
        )
        # An account whose settlement collects in full or is refused (a hotkey wallet; the
        # stake tier) is billed at most its reservation too, which admission checked fits
        # its balance: it pays what was held and any excess is recorded (2026-12-16,
        # security review). No brake: these accounts have bought credit, or (the stake tier
        # of an account that never has, tokenomics v8) are paid from a lock allowance alone,
        # which the brake on starter credit does not guard.
        all_or_nothing = (
            not strict
            and (
                getattr(plan.principal, "kind", None) is PrincipalKind.HOTKEY
                or plan.pay_tier is PayTier.STAKE
            )
            and hold is not None
            and getattr(hold, "admitted", False)
        )
        bill = decision.charge.bill_pico
        if not strict and not all_or_nothing:
            self._billed_pico += bill
            return decision, 0
        room = max(0, int(hold.reserved_pico) - self._billed_pico)
        over = max(0, bill - room)
        billed = bill - over
        self._billed_pico += billed
        # The demand fee and the card share in this bill (rule 2), taken before any hold.
        fee = min(int(getattr(decision, "fee_pico", 0) or 0), bill)
        if over:
            Run._note_over(self, attempt, route, decision, over, bill)
            decision = _held_bill(decision, billed)
        if all_or_nothing:
            return decision, 0
        # On a subsidized route the cost above the bill is the subsidy, paid from the day's
        # allowance (``billing.subsidy``), never the account's brake.
        # Against the bill WITHOUT the demand fee and the card share (rule 2): those are
        # margin, so an uncollected fee is never a house loss, never counts toward a
        # never-bought account's brake, and never inflates the /health absorbed figures.
        fee_free = bill - fee
        cost = fee_free if getattr(route, "subsidized", False) else int(decision.charge.cost_pico)
        absorbed = max(fee_free, cost) - billed
        counted = 0
        if absorbed > 0:
            self.record["absorbed_pico"] = self.record.get("absorbed_pico", 0) + absorbed
            if self.brake_counts(attempt, decision):
                tolerance = max(PICO_PER_MICRO, billed * ABSORB_TOLERANCE_RATIO_BP // 10_000)
                counted = max(0, absorbed - tolerance)
            if counted:
                self.record["absorbed_counted_pico"] = (
                    self.record.get("absorbed_counted_pico", 0) + counted
                )
            self._absorbed_full += absorbed
        return decision, counted

    def _note_over(
        self, attempt: Attempt, route: SupplierRoute, decision: Bill, over: int, bill: int
    ) -> None:
        """A bill held to the reservation by ``over`` picodollars. The demand fee and the
        card share are the top of the bill (rule 2: margin, never a cost), so the part held
        back up to them is recorded apart (``over_reservation_fee_pico``) and only the rest
        is what the house absorbs (``over_reservation_pico``, the ``bill_over_reservation``
        anomaly), as the absorbed figures are measured against the fee-free bill."""
        fee = min(int(getattr(decision, "fee_pico", 0) or 0), bill)
        lost = max(0, over - fee)
        fee_held = over - lost
        if fee_held:
            self.record["over_reservation_fee_pico"] = (
                self.record.get("over_reservation_fee_pico", 0) + fee_held
            )
        if not lost:
            return
        log.warning(
            "request %s route %s: billed above the reservation (fee-free part); held to it, "
            "the house absorbs %d picodollars",
            attempt.journal_id,
            route.route_id,
            lost,
        )
        self.record["over_reservation_pico"] = self.record.get("over_reservation_pico", 0) + lost
        self.gw.note_anomaly("bill_over_reservation", lost)

    def brake_counts(self, attempt: Attempt, decision: Bill) -> bool:
        """Whether what the house absorbs on this attempt may count toward a never-bought
        account's brake: not on an outcome that is the supplier's or the gateway's fault and
        that the buyer cannot cause (``SUPPLIER_FAULT_POLICIES``: a wrong model echoed, a
        receipt that broke a promise, content with a zero report, no price, a miner relay's
        cut); an attempt that failed after the supplier accepted it (``not_delivered``)
        counts only when the buyer left or the attempt ran to its time cap (a disconnect, a
        cancel and resend, an answer too long), not for a supplier-side failure. Answers
        that were billed always count."""
        note = decision.note
        if note in SUPPLIER_FAULT_POLICIES:
            return False
        if getattr(attempt, "supplier_broke", False):
            return False  # a stream the supplier broke (billed on what was delivered)
        if note == POLICY_NOT_DELIVERED:
            return self._gone or attempt.timed_out
        return True

    def _record_bill(
        self, rec: dict[str, Any], decision: Bill, *, subsidized: bool = False
    ) -> None:
        """``subsidized``: the attempt's route is subsidized, so cost above the bill is the
        subsidy (recorded as ``subsidy_pico`` when the attempt was decided), not a sale
        below cost."""
        usage, charge = decision.usage, decision.charge
        rec.update(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
            cost_pico=charge.cost_pico,
            cost_source=decision.cost.source.value,
            bill_pico=charge.bill_pico,
            miner_earn_pico=charge.miner_earn_pico,
            policy=charge.policy,
            estimated=charge.estimated,
        )
        if decision.billed and self.plan.pay_tier is not PayTier.FREE and not subsidized:
            shortfall = charge.cost_pico - charge.bill_pico
            if shortfall > 0:
                # Sold below cost (the market policy caps the bill at retail): recorded
                # on the request line and counted for /health, never hidden.
                rec["shortfall_pico"] = shortfall
                self.gw.note_anomaly("below_cost", shortfall)
        self.gw.note_spend(charge.cost_pico, self.plan.pay_tier)

    async def _call(self, attempt: Attempt, supplier: Any) -> Decision:
        """Run one supplier call through the relay; forward its text; return what the
        accounts decided."""
        gw, plan, rec = self.gw, self.plan, self.record
        loop = asyncio.get_running_loop()
        # Every route keeps reading after a disconnect until the attempt's own deadline
        # (``attempt_cap_s`` from now; each read is still bounded by the request's timeout
        # and the output by its token cap), not the short grace: on a verdict route only the
        # relay's verdict makes the answer payable; on every route the supplier's real usage
        # is what a buyer who left is billed (review 4, C1).
        # A supplier that can be cancelled with its usage read after the fact (declared by
        # its adapter AND switched on by the operator, ``FUGAL_GATEWAY_CANCEL_ON_DISCONNECT``,
        # review 5): on a disconnect the call is closed at once (no grace, no read to the
        # end); ``_on_result`` then settles on the supplier's own usage of it.
        attempt.cancel_mode = self._cancels(supplier, attempt.route)
        attempt.cap_s = cap = self._attempt_cap_s()
        relay = Relay(
            supplier,
            attempt.route,
            plan.upstream_request(attempt.route),
            request_id=attempt.journal_id,
            grace_s=0.0 if attempt.cancel_mode else gw.config.grace_s,
            expected_model=attempt.route.upstream_model,
            echo_gate=attempt.route.cls in ECHO_GATED_CLASSES,
            on_result=partial(self._on_result, attempt),
            # When the buyer leaves, every route is read to the END of the answer (bounded by
            # the attempt's cap), not only a verdict route: the supplier's real usage is then
            # billed (review 4, C1: a buyer who walks away gets no discount), and the running
            # slot stays taken while a supplier call is in flight.
            hold_until=None if attempt.cancel_mode else loop.time() + cap,
        )
        attempt.relay = relay
        self._attempt = attempt
        if self._gone:  # they left while the journal row was being written
            relay.client_gone()
        timer = loop.call_later(cap, self._expire, attempt)
        called_at = time.monotonic()
        # The watchdog (review 3): no attempt outlives its cap plus the grace read and a
        # margin, whatever the relay does. Past it the attempt is abandoned (``_serve``),
        # its journal row closed, and the run ends, so its running slot and reservation are
        # given back (``_drive``) instead of being held until a restart.
        watchdog = cap + float(gw.config.grace_s) + WATCHDOG_MARGIN_S
        try:
            async with asyncio.timeout(watchdog):
                async with contextlib.aclosing(relay.deltas()) as deltas:
                    async for d in deltas:
                        if d.kind is DeltaKind.TEXT and d.text:
                            if not attempt.text_sent:
                                attempt.text_sent = True
                                rec["first_text_ms"] = int((time.monotonic() - called_at) * 1000)
                            attempt.sent_text.append(d.text)
                            self.events.put_nowait(Text(d.text))
                        # Tool-call fragments are kept by the relay and sent whole at the end.
                decision = await attempt.decided
            self._note_timing(attempt, decision, called_at)
            return decision
        except TimeoutError:
            log.error(
                "request %s route %s: no end after %.0fs; abandoned by the run's watchdog",
                attempt.journal_id,
                attempt.route.route_id,
                watchdog,
            )
            attempt.timed_out = True
            relay.client_gone()
            gw.note_anomaly(RUN_WATCHDOG)
            raise RunStuck(attempt.journal_id) from None
        finally:
            timer.cancel()
            rec["upstream_ms"] = int((time.monotonic() - called_at) * 1000)

    def _note_outcome(self) -> None:
        """The public uptime's input (``fugal_gateway.uptime``): for a request that reached a
        supplier, whether it was answered or the buyer saw a failure after every fallback
        (``uptime_outcome``), under the model asked for (a router answer: the model its
        last attempt called). Written to the journal in the background; refusals, buyer
        disconnects and a request no supplier was called for are not written. A failure
        loses one sample, never the answer."""
        try:
            answered = uptime_outcome(
                self.record.get("status"),
                gone=self._gone,
                admitted=self._admitted,
                outcome=self.record.get("outcome"),
            )
            note = getattr(self.gw.journal, "note_outcome", None)
            if answered is None or note is None:
                return
            model = self._uptime_model()
            if model is None:
                return
            self.gw.spawn(asyncio.to_thread(note, self.plan.request_id, model, answered=answered))
        except Exception as e:  # a diagnostic: never in the way of the request
            log.error("request %s: outcome not recorded (%s)", self.plan.request_id, e)

    def _uptime_model(self) -> str | None:
        """The catalog model a request counts under: the one it named; for a router answer
        the product of the route its last attempt called, else that route's model slug
        when it is a catalog product (as ``fugal_gateway.measured.model_of``)."""
        products = self.gw.catalog.products
        product = self.plan.product.id
        if product != AUTO_PRODUCT_ID:
            return product
        if not self._attempts:
            return None
        route = self._attempts[-1].route
        for candidate in (route.product_id, route.upstream_model):
            if candidate != AUTO_PRODUCT_ID and candidate in products:
                return candidate
        return None

    def _note_timing(self, attempt: Attempt, decision: Decision, called_at: float) -> None:
        """The public latency figures' input (``fugal_gateway.live``): for an answer that
        streamed text and completed, the time from calling the upstream to the first text,
        the whole call, and the output tokens, by the model served. Written to the journal
        after the answer, in the background; a failure loses one sample, never the answer."""
        note = getattr(self.gw.journal, "note_timing", None)
        ttft = self.record.get("first_text_ms")
        if not attempt.text_sent or ttft is None or attempt.timed_out:
            return
        if not isinstance(decision, Bill) or not decision.billed or attempt.result is None:
            return
        if upstream_error(attempt.result) is not None:
            return
        # The route's own speed (2026-12-13): ordering puts a far slower route behind.
        speed = getattr(self.gw.health, "note_speed", None)
        if callable(speed):
            speed(attempt.route.route_id, int(ttft))
        if note is None:
            return
        self.gw.spawn(
            asyncio.to_thread(
                note,
                attempt.journal_id,
                attempt.route.product_id,
                ttft_ms=int(ttft),
                total_ms=int((time.monotonic() - called_at) * 1000),
                output_tokens=int(decision.usage.output_tokens),
            )
        )

    def _left_s(self) -> float:
        """Seconds until ``Plan.ends_by`` (wall clock); infinite with none."""
        if self.plan.ends_by is None:
            return float("inf")
        return float(self.plan.ends_by) - float(self._wall())

    def _attempt_cap_s(self) -> float:
        """The next attempt's time cap: the run's own, or what is left until the plan must
        have ended (``Plan.ends_by``), whichever is shorter (at least 1 ms)."""
        return max(0.001, min(self._cap_s, self._left_s()))

    def _expire(self, attempt: Attempt) -> None:
        if attempt.decided.done() or attempt.relay is None:
            return
        log.warning(
            "request %s route %s: cut off after %.0fs, before its journal row's deadline",
            attempt.journal_id,
            attempt.route.route_id,
            attempt.cap_s or self._cap_s,
        )
        attempt.timed_out = True
        attempt.relay.client_gone()

    # ---------------------------------------------------------------- accounts

    async def _on_result(self, attempt: Attempt, result: StreamResult) -> None:
        """The relay's ``on_result`` hook. Runs in the relay's task, whether or not the
        buyer (or this run) is still there. Decides the money, then makes it durable and
        settles it, or abandons the row."""
        gw, plan, route = self.gw, self.plan, attempt.route
        reported = result  # what the relay reported, before the bounds
        if route.cls is SupplierClass.MINER:
            result = self._bound_miner_usage(attempt, result)
        attempt.result = result
        error = upstream_error(result)
        enforce = route.cls in ECHO_ENFORCED_CLASSES or bool(gw.config.enforce_model_echo)
        if (
            plan.cache_1h_only
            and result.usage is not None
            and result.usage.cache_write_tokens
            and not result.usage.cache_write_1h_tokens
        ):
            # Every marker asked for a 1-hour lifetime and the supplier reported its writes
            # without one (OpenRouter's cache_write_tokens): they are 1-hour writes.
            result = dataclasses.replace(
                result,
                usage=dataclasses.replace(
                    result.usage, cache_write_1h_tokens=result.usage.cache_write_tokens
                ),
            )
        if (
            plan.cache_write_worst != "1h"
            and result.usage is not None
            and result.usage.cache_write_1h_tokens
        ):
            # 1-hour writes the request never asked for (no 1-hour marker): billed as
            # 5-minute writes, within the reservation and never above the official price of
            # what was asked (2026-12-05).
            result = dataclasses.replace(
                result,
                usage=dataclasses.replace(result.usage, cache_write_1h_tokens=0),
            )
        if (
            attempt.cancel_mode
            and self._gone
            and result.estimated
            and route.cls is not SupplierClass.MINER
        ):
            result = await self._usage_after_cancel(attempt, result)
        attempt.supplier_broke = error is not None and not self._gone and not attempt.timed_out
        if result.estimated and result.usage is not None and route.cls is not SupplierClass.MINER:
            # Billed without the supplier's usage (review 4, the owner's rule). The house's
            # COST is the relay's estimate of what the supplier produced (text, tool calls,
            # reasoning), bounded by what the request could have used. The BILL:
            # - the supplier failed while the buyer was still there (an error, not the time
            #   cap): what was delivered, estimated LOW (``delivered_estimate``);
            # - the buyer left (the answer was read to its end and still no usage came), the
            #   attempt ran to its time cap, or the stream COMPLETED without usage: that
            #   bounded cost estimate, within the normal bounds and the official-price cap.
            #   A completed answer without usage is also an operator problem.
            # (A miner route keeps section 7: its earning is its usage, bounded already, and
            # a bill may not fall below an earning.)
            result = dataclasses.replace(result, usage=self._cost_bounded(result.usage))
            if attempt.supplier_broke:
                bill_usage: Usage | None = self.delivered_estimate(attempt, result)
                self.record["delivered_estimate"] = True
            else:
                bill_usage = self._bound_billed_usage(attempt, result)
                self.record["cost_estimate_billed"] = True
                if result.completed and error is None and not self._gone:
                    gw.note_anomaly(COMPLETED_WITHOUT_USAGE)
                    log.warning(
                        "request %s route %s: the stream completed without a usage frame; "
                        "billed on the relay's estimate",
                        attempt.journal_id,
                        route.route_id,
                    )
        else:
            bill_usage = self._bound_billed_usage(attempt, result)
        try:
            failed = error is not None or attempt.timed_out
            delivered = not failed or (plan.stream and attempt.text_sent)
            decision = decide(
                route,
                result,
                retail=plan.retail,
                pay_tier=plan.pay_tier,
                pricing=gw.pricing,
                delivered=delivered,
                enforce_model_echo=enforce,
                verdict_route=self._verdict_route(route),
                bill_usage=bill_usage,
                cache_requested=plan.cache_requested,
                purchased_ever=plan.purchased_ever,
                demand_u_ppb=plan.demand_u_ppb or 0,
                card_funded=plan.card_funded,
            )
        except Exception as e:
            log.error(
                "request %s: could not decide the charge (%s)",
                attempt.journal_id,
                type(e).__name__,
            )
            decision = Abandon(ABANDON_ACCOUNTING)
        self._note_absurd_cost(attempt, decision)
        if getattr(route, "subsidized", False) and isinstance(decision, Bill):
            # What the house pays above the charge on a subsidized route (cost minus the
            # charge the pricing computed): durable, and counted toward the day's allowance.
            subsidy = max(0, int(decision.charge.cost_pico) - int(decision.charge.bill_pico))
            if subsidy:
                self.record["subsidy_pico"] = self.record.get("subsidy_pico", 0) + subsidy
                await gw.note_subsidy(attempt.journal_id, route.route_id, subsidy)
        full_before = self._absorbed_full
        decision, counted = self._held_to_reservation(attempt, route, decision)
        full = self._absorbed_full - full_before
        if full:
            # The brake's share is durable, so the account's brake survives restarts
            # (gw.absorbed_total); written before the attempt is decided, so before its
            # running slot can be given back. /health sees the full amount.
            await gw.note_absorbed(attempt.journal_id, plan.hold.account, counted, full_pico=full)
        if not attempt.decided.done():
            attempt.decided.set_result(decision)

        status = "none"
        try:
            if isinstance(decision, Bill) and decision.note == POLICY_STREAM_CUT:
                # A verdict route that did not complete: why, on the log line.
                self.record["not_completed"] = "deadline" if error is None else safe_id(str(error))
            if result.usage_details_inconsistent:
                # The provider reported more reasoning than output: recorded, billed at the
                # output count (what it bills), never a fault.
                self.record["usage_details_inconsistent"] = True
                gw.note_anomaly("usage_details_inconsistent")
            if (
                result.usage_not_credible
                and route.cost_source is CostSource.REPORTED
                and getattr(gw.config, "lookup_zero_cost_generations", False)
            ):
                # Designed, not built: the supplier's generation record would be read here
                # before settling (docs/CONTRACTS.md section 4). Marked for the operator.
                self.record["generation_lookup"] = "not_built"
            if isinstance(decision, Bill) and decision.note == POLICY_NOTHING_USED:
                # The supplier said, explicitly with a zero cost, that nothing was used,
                # and no content came: settled at zero, by rule. Not an anomaly.
                self.record["settled_zero"] = POLICY_NOTHING_USED
                if result.upstream_error_finish:
                    # The upstream ended in its own error and charged nothing: an ordinary
                    # failed request, not the supplier's anomaly (no fault, no strike).
                    self.record["upstream_error_finish"] = True
            if isinstance(decision, Bill) and decision.note == POLICY_ZERO_WITH_CONTENT:
                # Content with an explicit zero report: nobody paid, and counted against
                # the supplier (a miner's worker: toward suspension, from the journal row).
                self.record["zero_with_content"] = True
                gw.note_anomaly(POLICY_ZERO_WITH_CONTENT)
                if route.cls is SupplierClass.MINER:
                    supplier = gw.suppliers.get(route.supplier_id)
                    fault = getattr(supplier, "zero_report_fault", None)
                    if callable(fault):
                        fault(route.route_id, attempt.journal_id)
            bound = reported_cost_bound(route, result)
            if bound is not None:
                # The supplier's reported cost is not believable against the route's row:
                # costed on the row, marked estimated (charge.resolve_cost). Ids and
                # amounts only.
                log.warning(
                    "request %s route %s: reported cost %s is out of bounds against the "
                    "price row (%s); costed on the row, estimated",
                    attempt.journal_id,
                    route.route_id,
                    result.raw_cost,
                    bound,
                )
                self.record["reported_cost"] = bound
                gw.note_anomaly(bound)
            if result.usage_not_credible:
                # A usage frame with no input tokens: estimated rather than settled free.
                self.record["usage_not_credible"] = True
                gw.note_anomaly("usage_not_credible")
            if result.model_mismatch:
                # Logged without content: ids only.
                log.warning(
                    "model echo mismatch request=%s route=%s asked=%s echoed=%s; %s",
                    attempt.journal_id,
                    route.route_id,
                    safe_id(result.expected_model),
                    safe_id(result.model_echo),
                    "not billed" if enforce else "billed (echo not enforced for this class)",
                )
                self.record["model_echo"] = safe_id(result.model_echo)
                gw.note_anomaly("model_echo_mismatch")
            if result.receipt_rejected:
                # The supplier's own receipt broke a promise: not billed (policy
                # receipt_rejected), counted against the route below. Names only.
                log.warning(
                    "receipt rejected request=%s route=%s zero_retention_refuted=%s; not billed",
                    attempt.journal_id,
                    route.route_id,
                    result.zdr_refuted,
                )
                self.record["receipt_rejected"] = True
                if result.zdr_refuted:
                    self.record["zero_retention_refuted"] = True
                gw.note_anomaly("receipt_rejected")
            if (
                isinstance(decision, Bill)
                and decision.note == POLICY_RELAY_CUT
                and error == MSG_RELAY_CUT
            ):
                # The worker's relay said it cut the stream (own key, or unproven): a fault
                # of the worker, counted toward its suspension by the control process from
                # the journal row. A break, a read timeout or the buyer leaving is not.
                supplier = gw.suppliers.get(route.supplier_id)
                call = getattr(supplier, "call_result", lambda _rid: None)(attempt.journal_id)
                self.record["relay_cut"] = getattr(call, "cut_reason", None) or "unknown"
                gw.note_anomaly("miner_relay_cut")
                cut = getattr(supplier, "relay_cut_fault", None)
                if callable(cut):
                    cut(route.route_id, attempt.journal_id)
            if isinstance(decision, Bill) and decision.note == NOTE_MINER_ROW_ABOVE:
                # Journaled with policy market_capped; counted for /health problems.
                self.record["miner_row_above_list"] = True
                gw.note_anomaly(NOTE_MINER_ROW_ABOVE)
            if isinstance(decision, Abandon):
                await asyncio.to_thread(gw.journal.abandon, attempt.journal_id, decision.reason)
                status = "abandoned"
                self._mark_health(route, error)
            else:
                if route.cls is SupplierClass.MINER:
                    # Receipts version 2: keep the verified receipt BEFORE the row settles,
                    # so every settled miner row the finalizer sees has its leaf.
                    await self._record_receipt(gw, route, attempt)
                settled = await gw.settler.record_and_settle(
                    attempt.journal_id, decision.usage, decision.cost, decision.charge
                )
                status = settled.status.value
                if route.cls is SupplierClass.MINER:
                    # After settlement, in the background, with its own short timeout: a
                    # diagnostic never holds up a charge.
                    gw.spawn(self._record_input_ratio(attempt, reported))
                if attempt.accounting_anomaly is not None:
                    # Durable, for the control process's count toward suspension.
                    await asyncio.to_thread(
                        gw.journal.note_anomaly, attempt.journal_id, attempt.accounting_anomaly
                    )
                if (result.model_mismatch and enforce) or result.receipt_rejected:
                    gw.health.mark_failure(route.route_id)
                elif decision.note == POLICY_STREAM_CUT and error is None:
                    # A verdict route that reached its deadline with neither [DONE] nor the
                    # relay's cut marker: a transport failure for the route's circuit.
                    gw.health.mark_failure(route.route_id)
                elif attempt.usage_fault:
                    pass  # the worker was marked faulted; an answer does not clear it
                elif error is not None:
                    self._mark_health(route, error)
                elif result.nothing_used:
                    # Nothing used (an explicit zero report and no content, or on a miner
                    # route reasoning only): no success mark; an error above still marks.
                    # Not an answer: it must not clear the route's failure streak.
                    pass
                elif result.completed:
                    gw.health.mark_success(
                        route.route_id,
                        affinity_key=self.plan.affinity_key,
                        cached_bp=_cached_bp(result.usage),
                    )
                    self._mark_supplier(route, ok=True)
        except Exception as e:
            # Usage could not be made durable, or the row could not be closed. The row
            # stays as it is; nothing was billed that the journal does not know about.
            log.error(
                "request %s: accounts not written (%s); the reconciler will close the row",
                attempt.journal_id,
                type(e).__name__,
            )
            status = "error:" + type(e).__name__
        finally:
            if not attempt.accounted.done():
                attempt.accounted.set_result(status)

    async def _record_input_ratio(self, attempt: Attempt, result: StreamResult) -> None:
        """A miner's reported input against the gateway's estimate, durably (the journal's
        ``input_samples``), for the aggregate control (``billing.input_ratio``)."""
        ratios = getattr(self.gw, "input_ratios", None)
        usage = result.usage
        if ratios is None or usage is None or result.estimated or not self.plan.input_estimate:
            return
        if result.nothing_used or result.zero_with_content:
            return  # not a count of the prompt
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    ratios.record,
                    attempt.route.worker_id or "",
                    attempt.route.product_id,
                    reported=usage.input_tokens,
                    estimate=self.plan.input_estimate,
                    allowance=self.plan.input_allowance,
                    request_id=attempt.journal_id,
                ),
                INPUT_SAMPLE_TIMEOUT_S,
            )
        except Exception as e:  # a diagnostic: never in the way of the accounts
            log.error("request %s: input sample not recorded (%s)", attempt.journal_id, e)

    def _cancels(self, supplier: Any, route: SupplierRoute) -> bool:
        """Whether a disconnect cancels this attempt at the supplier (review 5): the adapter
        declares it can (``suppliers.base.CancelCapability``: closing stops the call and its
        usage can be read after the fact) and the operator switched the supplier on."""
        from fugal_gateway.suppliers.base import cancel_capability

        if route.cls is SupplierClass.MINER or self._verdict_route(route):
            return False
        listed = route.supplier_id in getattr(self.gw.config, "cancel_on_disconnect", ())
        return bool(listed and cancel_capability(supplier).can)

    async def _usage_after_cancel(self, attempt: Attempt, result: StreamResult) -> StreamResult:
        """A call cancelled on a disconnect: the upstream connection is closed, so the
        running slot goes back now; the reservation stays until the accounts are written.
        Then the supplier's own usage of the cancelled call is looked for, off the request
        path, for at most ``cancel_usage_window_s``. Found: that usage and cost (reported, not
        estimated). Not found: the result stays the relay's estimate of what it RECEIVED up
        to the cancel, billed as the bounded cost estimate (never the low one)."""
        self._supplier_idle = True
        self._maybe_free_slot()
        supplier = self.gw.suppliers.get(attempt.route.supplier_id)
        read = getattr(supplier, "usage_after_cancel", None)
        window = float(getattr(self.gw.config, "cancel_usage_window_s", 10.0))
        self.record["cancelled_on_disconnect"] = True
        if not callable(read):
            return result
        loop = asyncio.get_running_loop()
        deadline = loop.time() + window
        while True:
            try:
                # Never cancelled from outside (an HTTP lookup): past the window it is left
                # to finish on its own (httpclient.wait_without_cancelling).
                got = await wait_without_cancelling(
                    read(attempt.route, attempt.journal_id), max(0.01, deadline - loop.time())
                )
            except Exception as e:  # a lookup that failed is not usage
                log.warning(
                    "request %s: usage after cancel unavailable (%s)",
                    attempt.journal_id,
                    type(e).__name__,
                )
                got = None
            if got is not None:
                # Usage the adapter cannot price (a malformed record, a cost it cannot read)
                # is not usage: the estimate is billed now. Raising here would leave the
                # accounts undecided, the reservation held until the run's watchdog and the
                # row unbilled (review 6, E2).
                try:
                    usage, raw_cost = got
                    if not isinstance(usage, Usage):
                        raise TypeError("usage")
                    cost = supplier.cost(attempt.route, usage, raw_cost)
                except Exception as e:
                    log.warning(
                        "request %s: usage after cancel not priced (%s); billed on the estimate",
                        attempt.journal_id,
                        type(e).__name__,
                    )
                    self.record["usage_after_cancel"] = "unpriced"
                    return result
                self.record["usage_after_cancel"] = "found"
                return dataclasses.replace(
                    result,
                    usage=usage,
                    cost=cost,
                    raw_cost=raw_cost,
                    estimated=False,
                    usage_not_credible=False,
                )
            if loop.time() >= deadline:
                self.record["usage_after_cancel"] = "none"
                return result
            await asyncio.sleep(min(0.5, max(0.0, deadline - loop.time())))

    def _note_absurd_cost(self, attempt: Attempt, decision: Decision) -> None:
        """A supplier cost more than ``ABSURD_COST_MULTIPLE`` times what the request held:
        logged with ids and amounts, on the request line, and counted (an operator /health
        problem from the first)."""
        hold = self.plan.hold
        if not isinstance(decision, Bill) or hold is None:
            return
        held = max(
            int(getattr(hold, "reserved_pico", 0) or 0),
            int(getattr(hold, "free_estimate_pico", 0) or 0),
        )
        cost = int(decision.cost.pico)
        if held <= 0 or cost <= ABSURD_COST_MULTIPLE * held:
            return
        log.error(
            "request %s route %s: supplier cost %d picodollars is over %dx what was held (%d)",
            attempt.journal_id,
            attempt.route.route_id,
            cost,
            ABSURD_COST_MULTIPLE,
            held,
        )
        self.record["absurd_cost_pico"] = cost
        self.gw.note_anomaly(SUPPLIER_COST_ABSURD, cost)

    def _cost_bounded(self, usage: Usage) -> Usage:
        """An estimated usage, for the house's cost: at most what the request could have
        used (the hold's input when there is one, the output budget with the reasoning
        floor). The relay's estimate counts image data at four characters a token."""
        plan = self.plan
        bounded, _ = bound_usage(
            usage,
            input_bound=plan.reserved_input_tokens,
            output_bound=max(plan.max_tokens, self._output_allowance()),
        )
        return bounded

    def delivered_estimate(self, attempt: Attempt, result: StreamResult | None = None) -> Usage:
        """What an answer is billed for when the supplier reported no usage (review 3, the
        owner's rule): the messages' TEXT and the text that reached the buyer
        (``Attempt.sent_text``: never reasoning, never undelivered text), each estimated
        LOW by ``billing.estimate.tokens_low``; images and files count nothing. Priced on
        the route's row and capped, as any bill, at the official price of this same usage
        and at what was held."""
        out = "".join(attempt.sent_text)
        if result is not None and result.completed:
            # Tool calls are sent whole at the end: delivered only when the stream completed.
            out += "".join(_tool_call_text(c) for c in result.tool_calls)
        return Usage(
            input_tokens=tokens_low(message_text(self.plan.messages)),
            output_tokens=tokens_low(out),
        )

    def _output_allowance(self) -> int:
        """The output a paid request may be billed beyond its ``max_tokens``: the model
        family's documented reasoning floor when reasoning is on (``answer.
        REASONING_OUTPUT_FLOOR``: Anthropic 2048), else none. The reservation counts the
        same (``answer.reserved_output_tokens``)."""
        from .answer import reasoning_output_floor

        plan = self.plan
        return reasoning_output_floor(plan.final_model, plan.extra.get("reasoning"))

    def _bound_billed_usage(self, attempt: Attempt, result: StreamResult) -> Usage | None:
        """The usage the BUYER is billed for, capped at what this request could have used,
        or None when the reported usage is within it (or the route is a miner's: its result
        is bounded already, ``_bound_miner_usage``). The supplier's reported cost stays our
        cost (we owe it); only the bill is bounded, so a hidden prompt or an inflated count
        upstream is never passed on.

        - Marketplace and reseller routes (any tier, since 2026-12-03): input at the
          gateway's prompt bound (``Plan.prompt_tokens_bound``), output at the ``max_tokens``
          sent.
        - Every paid request on every other route too (2026-12-06, launch rehearsal E3b, the
          owner's rule): input at what its reservation held (``Plan.reserved_input_tokens``:
          one token per byte sent plus the template, image, tool and model allowances),
          output at what the reservation held: the larger of the ``max_tokens`` sent and
          the model family's documented reasoning output floor when reasoning is on
          (``_output_allowance``: Anthropic 2048), so a reasoning answer is billed up to the
          output the supplier bills for it. (2026-12-15 to release 17b the bill stopped at
          ``max_tokens`` and the house paid the rest.) A paid resold route keeps its
          tighter bound, ``max_tokens`` without the floor, and takes the smaller of both.

        Over the input bound, or over the output bound by more than the tolerance
        (``output_tolerance``: a few tokens of a different count are normal), on a reported
        (not estimated) usage: an anomaly (``resold_usage_over_bound`` or
        ``supplier_usage_over_bound``), logged, counted in /health and a problem when it
        recurs. Within the tolerance the bill is at the bound and nothing is flagged."""
        usage = result.usage
        route, plan = attempt.route, self.plan
        if usage is None or route.cls is SupplierClass.MINER:
            return None
        resold = route.cls in RESOLD_CLASSES
        paid = plan.pay_tier is not PayTier.FREE
        if not (resold or paid):
            return None
        inputs: list[int] = []
        if resold and plan.prompt_tokens_bound is not None:
            inputs.append(int(plan.prompt_tokens_bound))
        if paid and plan.reserved_input_tokens is not None:
            inputs.append(int(plan.reserved_input_tokens))
        input_bound = min(inputs) if inputs else None
        # Exactly the output the reservation held (``answer.reserved_output_tokens``): the
        # budget sent, or the family's reasoning floor when that is larger, which is what
        # the supplier bills a reasoning answer at least. Resold routes: ``max_tokens``.
        allowed = plan.max_tokens if resold else max(plan.max_tokens, self._output_allowance())
        output_bound = allowed
        bounded, over = bound_usage(usage, input_bound=input_bound, output_bound=output_bound)
        if not over:
            return None
        cfg = self.gw.config
        tolerance = output_tolerance(
            allowed,
            bp=getattr(cfg, "miner_output_tolerance_bp", 1000),
            floor=getattr(cfg, "miner_output_tolerance_tokens", 32),
        )
        anomalous = tuple(
            o for o in over if o == "input" or usage.output_tokens > allowed + tolerance
        )
        self.record["resold_usage_capped" if resold else "usage_capped"] = {
            "reported_input": usage.input_tokens,
            "reported_cached": usage.cached_tokens,
            "reported_output": usage.output_tokens,
            "input_bound": input_bound,
            "output_bound": output_bound,
            "over": over,
            "estimated": result.estimated,
        }
        if anomalous and not result.estimated:
            self.gw.note_anomaly(RESOLD_OVER_BOUND if resold else SUPPLIER_OVER_BOUND)
            log.warning(
                "request %s route %s: reported usage over its bound (%s: input %d of %s, "
                "output %d of %d); the buyer is billed at the bound, the supplier's cost is kept",
                attempt.journal_id,
                route.route_id,
                ",".join(anomalous),
                usage.input_tokens,
                input_bound,
                usage.output_tokens,
                output_bound,
            )
        return bounded

    def _bound_miner_usage(self, attempt: Attempt, result: StreamResult) -> StreamResult:
        """``result`` with its usage capped at what this request could have used (input at
        the prompt estimate, output at the ``max_tokens`` sent) and its cost (the miner's
        earning) recomputed on the capped usage. A reported figure over a bound marks the
        worker faulted (only when the relay reported it; an estimate is the gateway's own)
        and is recorded on the request's log line. If the capped usage cannot be priced,
        the result has no cost (``unpriced``): nothing is billed or earned."""
        usage = result.usage
        if usage is None:
            return result
        bounded, over = bound_usage(
            usage, input_bound=self.plan.prompt_tokens_bound, output_bound=self.plan.max_tokens
        )
        if not over:
            return result
        route, rec = attempt.route, self.record
        cfg = self.gw.config
        tolerance = output_tolerance(
            self.plan.max_tokens,
            bp=getattr(cfg, "miner_output_tolerance_bp", 1000),
            floor=getattr(cfg, "miner_output_tolerance_tokens", 32),
        )
        # Over the input BOUND (what the request could possibly tokenize to), or over the
        # output cap by more than the tolerance: an accounting anomaly. Within the
        # tolerance a provider's overshoot is normal: billed at the cap, nothing more.
        anomalous = tuple(
            o
            for o in over
            if o == "input" or usage.output_tokens > self.plan.max_tokens + tolerance
        )
        rec["miner_usage_capped"] = {
            "reported_input": usage.input_tokens,
            "reported_output": usage.output_tokens,
            "input_bound": self.plan.prompt_tokens_bound,
            "output_bound": self.plan.max_tokens,
            "output_tolerance": tolerance,
            "over": over,
            "estimated": result.estimated,
        }
        if anomalous and not result.estimated:
            # The relay reported it. Recorded and billed at the bound; NOT a circuit mark
            # (the worker's routes stay in selection). The control process counts it
            # toward the worker's suspension (``RegistryStore.record_accounting``).
            attempt.accounting_anomaly = "miner_usage_over_bound"
            rec["miner_accounting"] = attempt.accounting_anomaly
            self.gw.note_anomaly("miner_usage_over_bound")
            supplier = self.gw.suppliers.get(route.supplier_id)
            note = getattr(supplier, "accounting_anomaly", None)
            try:
                if callable(note):
                    note(route.route_id, attempt.journal_id, attempt.accounting_anomaly)
            except Exception as e:
                log.error("request %s: accounting anomaly not recorded (%s)", attempt.journal_id, e)
            log.warning(
                "request %s route %s: miner usage over its bound (%s); billed at the bound",
                attempt.journal_id,
                route.route_id,
                ",".join(anomalous),
            )
        else:
            log.info(
                "request %s route %s: output %d within the tolerance over the cap %d; "
                "billed at the cap",
                attempt.journal_id,
                route.route_id,
                usage.output_tokens,
                self.plan.max_tokens,
            )
        capped = dataclasses.replace(result, usage=bounded)
        if result.cost is not None:
            try:
                supplier = self.gw.suppliers.get(route.supplier_id)
                cost = supplier.cost(route, bounded, None)
                capped.cost = Cost(cost.pico, CostSource.ESTIMATED) if result.estimated else cost
            except Exception as e:
                log.error(
                    "request %s: capped miner cost unknown (%s); nothing billed",
                    attempt.journal_id,
                    type(e).__name__,
                )
                capped.cost = None
                capped.error = capped.error or UNPRICED_ERROR
        return capped

    async def _note_rejections(self, served: Attempt) -> None:
        """Another route served what a relay provider refused with a 400: evidence against
        that worker's provider account for the model. One journal anomaly per refusing
        route on the served row (``rejection_kind``); the control process marks the
        worker's provider unhealthy past a threshold (never on one)."""
        self.record["provider_rejected_elsewhere_served"] = [
            r.route_id for r in self._rejected_routes
        ]
        shape = request_shape(self.plan)
        for r in self._rejected_routes:
            if r.cls is not SupplierClass.MINER:
                # A gateway-side marketplace, reseller or host refused what another route
                # served: the route's fault (a wrong model id, a parameter it does not
                # take), counted against its circuit, so it leaves selection for the
                # cool-down after the threshold instead of staying first. Only when another
                # route served: a request every route refuses is the buyer's, and marks
                # nothing.
                self.gw.health.mark_failure(r.route_id)
                continue
            kind = rejection_kind(r, shape)
            if kind is None:
                continue
            try:
                await asyncio.to_thread(self.gw.journal.note_anomaly, served.journal_id, kind)
            except Exception as e:
                log.error("request %s: rejection not recorded (%s)", served.journal_id, e)

    def _verdict_route(self, route: SupplierRoute) -> bool:
        """Whether ``route`` is a miner route whose upstream the relay holds the stream's
        end back for until its verdict (from the relay list, via the miner supplier)."""
        if route.cls is not SupplierClass.MINER:
            return False
        check = getattr(self.gw.suppliers.get(route.supplier_id), "verdict_route", None)
        try:
            return bool(check(route)) if callable(check) else False
        except Exception:  # a supplier that cannot say: the general rule
            return False

    async def _record_receipt(self, gw: Any, route: Any, attempt: Any) -> None:
        """Store the relay's verified version-2 receipt with the request (journal
        ``miner_receipts``), when the supplier verified one. A failure is logged: the row
        then has no leaf, and the finalizer leaves its earning unbacked."""
        supplier = gw.suppliers.get(route.supplier_id)
        call = getattr(supplier, "call_result", lambda _rid: None)(attempt.journal_id)
        receipt = getattr(call, "receipt_v2_obj", None)
        record = getattr(gw.journal, "record_receipt", None)
        if receipt is None or call.epoch_index is None or not callable(record):
            return
        try:
            await asyncio.to_thread(
                record,
                attempt.journal_id,
                epoch_stamp=call.epoch_index,
                miner_hotkey=call.hotkey,
                td_pubkey=receipt.fields["td_pubkey"],
                payload_b64=receipt.payload_b64,
                signature_b64=receipt.signature_b64,
            )
        except Exception as e:  # noqa: BLE001 - class name only
            log.error(
                "receipt for request %s not stored (%s); its earning goes unbacked",
                attempt.journal_id,
                type(e).__name__,
            )

    def _mark_health(self, route: SupplierRoute, error: str | None) -> None:
        """A failed attempt's effect on its route: a supplier failure counts against the
        circuit, a rate limit only deprioritises the route, and a refused request (the
        buyer's fault) or a cancelled relay changes nothing."""
        if error is None or error == RELAY_CANCELLED:
            return
        kind = error_kind(error)
        if kind == ErrorKind.SATURATED:
            self.gw.health.mark_saturated(route.route_id)
        elif kind == ErrorKind.FAILURE:
            self.gw.health.mark_failure(route.route_id)
            self._mark_supplier(route, ok=False, down=error == MSG_NOT_CONFIGURED)

    def _mark_supplier(self, route: SupplierRoute, *, ok: bool, down: bool = False) -> None:
        """The per-supplier circuit (``HealthRegistry.mark_supplier_*``), for gateway-side
        suppliers only: never a miner (one relay's fault is that worker's) and never the
        pinned aggregator (the router's pinned call is not moved by it)."""
        if route.cls in (SupplierClass.MINER, SupplierClass.AGGREGATOR):
            return
        name = (
            "mark_supplier_success"
            if ok
            else ("mark_supplier_down" if down else "mark_supplier_failure")
        )
        mark = getattr(self.gw.health, name, None)
        if callable(mark):
            mark(route.supplier_id)
