"""The money for one finished supplier call: a pure function of the relay's result.

The normal case is ``billing.pricing.compute_charge``. This module decides what to hand
it, and what to record in the cases it does not cover (lead decisions, 2026-11-26):

- **No usable cost.** A route that reports its cost sent none (or the stream ended without
  a usage frame), or sent one that is not believable against the route's own price row
  (zero or under a tenth of it for a call that used tokens, or over 100 times it:
  ``billing/cost_bounds.py``; logged and counted in ``/health``, the high case also a
  problem the external check alerts on): the cost is priced from the route's own price
  row if it has one, else from the retail row, and the charge is marked estimated. With
  no row at all nothing is billed (policy ``unpriced``): a rate is never invented.
- **Wrong model.** The upstream's model echo does not match the model asked for, and the
  echo is enforced for this route (always for a miner; for other classes only with
  ``FUGAL_GATEWAY_ENFORCE_MODEL_ECHO=1``): the buyer is not billed and a miner earns
  nothing (policy ``model_mismatch``). What a non-miner supplier cost us is still
  recorded: we owe it either way. Not enforced, the mismatch is logged and counted and
  the call is billed normally (an aggregator may spell the same model differently).
- **Nothing delivered.** The call failed after the upstream had accepted it (answered 200:
  it may have produced reasoning, text or nothing yet), and the buyer received none of it
  (they get an error, or another route answers): not billed (policy ``not_delivered``),
  but what it cost us is recorded, so the loss is visible.
- **Nothing happened.** The call failed before the upstream accepted it: there is no
  usage, so the journal row is abandoned, not billed.
- **The supplier reported nothing used** (lead decision, 2026-11-29). Its usage frame
  says, explicitly, zero input and zero output tokens with an explicit zero cost, nothing
  else was reported (no total, no reasoning count, no error after it) and no content came
  (no text, tool call or reasoning): settled at zero, nothing billed or earned, no
  anomaly (policy ``supplier_reported_nothing_used``). Content with such a report is an
  anomaly counted against the supplier (policy ``supplier_zero_with_content``): the buyer
  is not billed and a miner earns nothing; any other supplier's cost is the estimate,
  marked estimated, because the frame cannot be true and we may owe it. A zero frame
  WITHOUT an explicit zero cost is still estimated and marked (``usage_not_credible``).
  The failures above (wrong model, nothing delivered, a verdict stream cut) are decided
  first, so they still count against a miner.
- **The upstream ended in an error and reported nothing used** (lead decision,
  2026-12-15). The reply's finish reason is ``error`` and its usage frame is such an
  explicit zero (OpenRouter after Google's RECITATION filter stopped an answer part way:
  it bills nothing). An ordinary failed request, whatever content came before the error:
  settled at zero under ``supplier_reported_nothing_used`` (``StreamResult.
  upstream_error_finish``), nothing billed or earned, no anomaly, never a worker fault or
  a strike toward suspension (a buyer could provoke it on purpose). The buyer is told
  ``error`` as the finish reason.

Every ``Bill`` returned satisfies the journal's checks: ``cost.pico == charge.cost_pico``,
no bill and no earning on a free-tier row, no earning on a route that is not a miner's.
All amounts are integer picodollars.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fugal_gateway.billing.cost_bounds import out_of_bounds
from fugal_gateway.billing.pricing import (
    PricingConfig,
    PricingError,
    capped_miner_charge,
    compute_charge,
    miner_row_above,
)
from fugal_gateway.contracts.money import MoneyError, PriceRow, Usage, price, price_for_size
from fugal_gateway.contracts.types import (
    Charge,
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.stream.relay import StreamResult
from fugal_gateway.suppliers.base import MSG_RELAY_CUT

log = logging.getLogger("fugal_gateway.charge")

POLICY_MODEL_MISMATCH = "model_mismatch"
# The supplier's own end-of-stream receipt broke a promise (suppliers/receipts.py: the
# model asked for, no request rewriting, zero retention): not billed, cost kept.
POLICY_RECEIPT_REJECTED = "receipt_rejected"
POLICY_NOT_DELIVERED = "not_delivered"
POLICY_UNPRICED = "unpriced"
POLICY_STREAM_CUT = "stream_cut"  # a verdict route's stream that did not complete
POLICY_RELAY_CUT = "relay_cut"  # a verdict route's stream the relay said it cut
# A served miner answer whose price row was above the list price it was billed against.
NOTE_MINER_ROW_ABOVE = "miner_row_above_list"

# The supplier's frame said, explicitly and with a zero cost, that nothing was used.
POLICY_NOTHING_USED = "supplier_reported_nothing_used"  # and no content came: settled at 0
POLICY_ZERO_WITH_CONTENT = "supplier_zero_with_content"  # but content came: an anomaly

UNPRICED_ERROR = "unpriced"  # what the relay puts in StreamResult.error when cost is unknown


@dataclass(frozen=True)
class Abandon:
    """Nothing billable happened: close the journal row as ABANDONED."""

    reason: str


@dataclass(frozen=True)
class Bill:
    """Usage is known: make it durable and settle it. ``note`` is ``"ok"`` or the name of
    the special policy that applied."""

    usage: Usage
    cost: Cost
    charge: Charge
    note: str = "ok"
    # Tokenomics v8, rule 2: the part of ``charge.bill_pico`` that is the demand fee and the
    # card share (margin, never a cost): 0 without them. What the house absorbs is measured
    # against the bill without it (``Run._held_to_reservation``).
    fee_pico: int = 0

    @property
    def fee_free_bill_pico(self) -> int:
        return self.charge.bill_pico - self.fee_pico

    @property
    def billed(self) -> bool:
        return self.note == "ok"


Decision = Abandon | Bill


def upstream_error(result: StreamResult) -> str | None:
    """The relay's error, unless it is only the note that the cost could not be found."""
    return None if result.error in (None, UNPRICED_ERROR) else result.error


def reported_cost_bound(route: SupplierRoute, result: StreamResult) -> str | None:
    """``cost_bounds.LOW`` / ``HIGH`` when a gateway-side route's REPORTED cost is not
    believable against its own price row for the same usage (``billing/cost_bounds.py``),
    else None (no row, a miner or aggregator route, no reported cost, or within bounds)."""
    usage, cost = result.usage, result.cost
    if (
        route.cls in (SupplierClass.MINER, SupplierClass.AGGREGATOR)
        or route.cost_source is not CostSource.REPORTED
        or route.price is None
        or usage is None
        or cost is None
        or cost.source is not CostSource.REPORTED
        or result.raw_cost is None
    ):
        return None
    try:
        expected = price_for_size(route.price, usage)
        fresh = Usage(
            input_tokens=usage.input_tokens - usage.cached_tokens,
            output_tokens=usage.output_tokens,
        )
        low = price_for_size(route.price, fresh)
    except MoneyError:
        return None
    return out_of_bounds(
        cost.pico,
        expected,
        tokens=usage.input_tokens + usage.output_tokens,
        low_expected_pico=low,
    )


def resolve_cost(
    route: SupplierRoute, result: StreamResult, retail: PriceRow | None
) -> Cost | None:
    """What the call cost us, or None when no row can price it.

    The relay's own figure stands when the supplier reported a cost, and for a priced
    route with a real usage frame, except a reported cost out of bounds against the
    route's row (``reported_cost_bound``: zero or under a tenth of it, or over 100 times
    it), which is not believed. In every other case the tokens are priced from the route's
    row, else the retail row, and the source is ESTIMATED."""
    usage = result.usage
    if usage is None:
        return None
    reported = route.cost_source is CostSource.REPORTED and result.raw_cost is not None
    if result.cost is not None and not result.estimated:
        if reported and reported_cost_bound(route, result) is not None:
            pass  # priced from the row below, marked estimated
        elif reported or route.cost_source is not CostSource.REPORTED:
            return result.cost
    row = route.price if route.price is not None else retail
    if row is None:
        return None
    return Cost(pico=price(row, usage), source=CostSource.ESTIMATED)


def _special(
    route: SupplierRoute, usage: Usage, cost: Cost | None, policy: str, *, estimated: bool
) -> Bill:
    """A row that bills nothing. A miner's "cost" is its earning, so it is zero too; any
    other supplier's cost is kept, because we owe it whoever was at fault."""
    is_miner = route.cls is SupplierClass.MINER
    if cost is None or is_miner:
        kept = Cost(pico=0, source=CostSource.ESTIMATED if cost is None else cost.source)
    else:
        kept = cost
    return Bill(
        usage=usage,
        cost=kept,
        charge=Charge(
            cost_pico=kept.pico,
            bill_pico=0,
            miner_earn_pico=0,
            policy=policy,
            estimated=estimated or cost is None or kept.source is CostSource.ESTIMATED,
        ),
        note=policy,
    )


def decide(
    route: SupplierRoute,
    result: StreamResult,
    *,
    retail: PriceRow | None,
    pay_tier: PayTier,
    pricing: PricingConfig,
    delivered: bool,
    enforce_model_echo: bool = True,
    verdict_route: bool = False,
    bill_usage: Usage | None = None,
    cache_requested: bool = False,
    purchased_ever: bool | None = True,
    demand_u_ppb: int = 0,
    card_funded: bool = False,
) -> Decision:
    """What to record for one relayed call. ``delivered`` is whether the buyer received
    (or will receive) the answer, in whole or in part: false when they are being sent an
    error instead. ``enforce_model_echo`` says whether a model echo mismatch withholds the
    bill (see the module docstring). ``demand_u_ppb`` / ``card_funded``: the demand fee's
    ``u`` frozen on the request at admission and whether card credit pays it (tokenomics
    v8, rule 2; read on the paid tier only, ``compute_charge``). Never raises."""
    error = upstream_error(result)
    usage = result.usage
    if route.cls is SupplierClass.MINER and error == MSG_RELAY_CUT:
        # The relay cut the stream on a verdict route and said so (its fugal_relay_cut
        # event): the reply was served with the account's own key or not proven otherwise.
        # Nobody is paid, whatever reached the buyer; a settled row, so the control process
        # can count it toward the worker's suspension.
        return _special(
            route,
            # Recorded as 0 in / 0 out: what a call the relay refused to vouch for used is
            # not the account of anything delivered. The policy says why; the cut reason is
            # on the request's log line.
            Usage(input_tokens=0, output_tokens=0),
            None,
            POLICY_RELAY_CUT,
            estimated=True,
        )
    if usage is None:
        return Abandon(error or "no usage")
    if error is not None and result.estimated and not result.accepted:
        # Failed before the upstream accepted the call (the relay only estimated a prompt
        # because the buyer had already left).
        return Abandon(error)

    if result.nothing_used:
        # The supplier's own explicit report (0 in, 0 out, cost 0), taken as given.
        cost: Cost | None = Cost(pico=0, source=CostSource.REPORTED)
    else:
        try:
            cost = resolve_cost(route, result, retail)
        except MoneyError:
            cost = None
    estimated = result.estimated

    if result.model_mismatch and enforce_model_echo:
        return _special(route, usage, cost, POLICY_MODEL_MISMATCH, estimated=estimated)
    if result.receipt_rejected:
        return _special(route, usage, cost, POLICY_RECEIPT_REJECTED, estimated=estimated)
    if not delivered:
        return _special(route, usage, cost, POLICY_NOT_DELIVERED, estimated=estimated)
    if route.cls is SupplierClass.MINER and verdict_route and not result.completed:
        # A verdict route (the relay holds [DONE] back until its own-key verdict) whose
        # stream did not complete: a break, the gateway's read timeout, an upstream error,
        # or the deadline passing after the buyer left. Never verified, so nobody is paid
        # for the part that arrived, and no estimate from counted tokens is ever used. Not
        # the worker's fault: it feeds the route's circuit as any failed call and does not
        # count toward suspension (only the relay's own cut marker does). A buyer who
        # leaves is charged once if the verdict ([DONE]) still comes: the run reads on to
        # the attempt's deadline. Every other miner route keeps the general rule (a finish
        # reason or usage completes a stream; a truncated answer is billed as relayed).
        return _special(route, usage, cost, POLICY_STREAM_CUT, estimated=estimated)
    if result.nothing_used:
        # Zero tokens and a zero cost, explicitly, and nothing else, or the upstream's own
        # error with that report (``upstream_error_finish``; see the module docstring):
        # nobody pays, nothing is owed, nobody is at fault.
        return _special(route, usage, cost, POLICY_NOTHING_USED, estimated=False)
    if result.zero_with_content:
        # Content with an explicit zero report: the supplier's anomaly; the buyer pays
        # nothing. A miner's row is 0 in / 0 out (its cost is its earning: none). Any other
        # supplier's cost is the relay's estimate, kept and marked estimated: the loss we
        # may owe it.
        if route.cls is SupplierClass.MINER:
            return _special(
                route,
                Usage(input_tokens=0, output_tokens=0),
                Cost(pico=0, source=CostSource.REPORTED),
                POLICY_ZERO_WITH_CONTENT,
                estimated=False,
            )
        return _special(route, usage, cost, POLICY_ZERO_WITH_CONTENT, estimated=True)
    if cost is None:
        log.error("route %s: no price row can price this call; nothing billed", route.route_id)
        return _special(route, usage, None, POLICY_UNPRICED, estimated=True)
    if (
        route.cls is SupplierClass.MINER
        and purchased_ever is not True
        and pay_tier is not PayTier.STAKE
    ):
        # A miner serves only accounts that have bought credit (2026-12-13, owner decision;
        # selection keeps every other account off miner routes). Reached only if that check
        # failed: nothing is billed or earned, and the anomaly is logged. Not on the stake
        # tier (tokenomics v8, 2026-12-19: the lock is enough): such an account's stake-tier
        # request is paid from its allowance alone (``Hold.allowance_only``), never from
        # starter credit.
        log.error("route %s: a miner served an account that never bought credit", route.route_id)
        return _special(route, usage, cost, POLICY_UNPRICED, estimated=True)
    if (
        route.cls is SupplierClass.MINER
        and pay_tier is not PayTier.FREE
        and retail is not None
        and miner_row_above(route, retail)
    ):
        # Selection refuses such a route; if one is served anyway (a menu price that moved
        # between selection and settlement), the answer is still billed and the miner
        # still paid, conservatively, and the anomaly is recorded (NOTE_MINER_ROW_ABOVE).
        try:
            charge = capped_miner_charge(
                route,
                usage,
                retail,
                pricing,
                estimated=estimated,
                pay_tier=pay_tier,
                demand_u_ppb=demand_u_ppb,
                card_funded=card_funded,
            )
            fee_free = capped_miner_charge(route, usage, retail, pricing, estimated=estimated)
        except (PricingError, MoneyError):
            return _special(route, usage, cost, POLICY_UNPRICED, estimated=True)
        log.error(
            "route %s: the miner's price row is above the list price it is billed against; "
            "billed at most the list price, the miner paid at most the bill",
            route.route_id,
        )
        return Bill(
            usage=usage,
            cost=Cost(charge.cost_pico, cost.source),
            charge=charge,
            note=NOTE_MINER_ROW_ABOVE,
            fee_pico=max(0, charge.bill_pico - fee_free.bill_pico),
        )
    # ``bill_usage``: the usage the BUYER is billed for when it differs from what the
    # supplier reported (a resold route's usage capped at what the request could have
    # used, handlers/run.py). The cost stays the supplier's own; the list-price cap and
    # the journal's token counts follow the billed usage.
    billed = usage if bill_usage is None else bill_usage

    def priced(u: int, card: bool) -> Charge:
        return compute_charge(
            route,
            billed,
            cost,
            retail,
            pay_tier,
            pricing,
            cache_requested=cache_requested,
            miner_needs_purchase=True,
            purchased_ever=purchased_ever,
            # A pinned prompt count read differently from detection: the official-price cap
            # is the smaller of the two readings', so a wrong pin can only lower a bill.
            cap_usage=None if result.estimated else result.usage_detected,
            demand_u_ppb=u,
            card_funded=card,
        )

    try:
        charge = priced(demand_u_ppb, card_funded)
        fee = 0
        if demand_u_ppb or card_funded:
            fee = max(0, charge.bill_pico - priced(0, False).bill_pico)
    except (PricingError, MoneyError) as e:
        log.error(
            "route %s: the pricing policy cannot price this call (%s); nothing billed",
            route.route_id,
            type(e).__name__,
        )
        return _special(route, usage, cost, POLICY_UNPRICED, estimated=True)
    return Bill(usage=billed, cost=cost, charge=charge, fee_pico=fee)
