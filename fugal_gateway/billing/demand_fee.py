"""Rule 2 of tokenomics v8, the demand fee: integer arithmetic only, no state.

    buyer price = cost + floor(ceiling x u x (official - cost))

- ``cost`` is what the route bills today with no fee (``billing.pricing.compute_charge``):
  under ``market`` ``min(official, ceil(cost x (1 + markup)))`` (a miner route: its
  earning plus the miner markup, capped at the official price), under ``legacy_margin``
  ``ceil(cost x margin)``. For a card-funded request, ``card_cost`` first raises it to
  ``ceil(cost / (1 - c))`` (``FUGAL_CARD_FEE_BPS``, default 0: the identity), still never
  above the official price.
- ``ceiling`` is ``FUGAL_FEE_CEILING_BPS`` / 10000 (default 5000: the rule's one half);
  ``u`` is the buyers' use of the miner pool's room over the last week, a fraction from 0
  to 1 held as parts per billion (``u_ppb``; ``credits.demand`` computes and publishes it).
- The fee is applied to the request's TOTAL (one ``cost`` and one ``official`` per bill),
  rounded down, and is never negative: a bill already at or above the official price
  (capped, a subsidized route whose cost sits above list, an uncapped ``legacy_margin``
  bill, no official price at all) gets 0. So ``cost <= buyer <= max(cost, official)``.

Ordering. ``x -> x + k(official - x)`` is increasing in ``x`` for ``k < 1``, so for two
routes billed against the SAME official price, ``a <= b`` gives ``buyer(a) <= buyer(b)``
(property-tested in ``tests/billing/test_demand_fee.py``); with integer rounding a strict
``a < b`` can tie only for a gap of one picodollar (``k <= 1/2``). Routes scored at
different usages (a conversation's warm route reads cached input, which has a lower official
price) do NOT share one official price, and there the fee CAN change which route is
cheaper for the buyer. So selection orders a paying request by the buyer's price itself,
fee included, each route at the usage it is scored on (``DefaultSelector.with_demand``),
with the fee-free charge as the tie-break (so ``u = 0`` is today's order exactly).
"""

from __future__ import annotations

from fugal_gateway.contracts.money import BP, MoneyError, ceil_div

PPB = 1_000_000_000  # u in parts per billion: 1.0 == PPB
DEFAULT_FEE_CEILING_BPS = 5_000  # the rule's one half
DEFAULT_CARD_FEE_BPS = 0  # decided 0 at launch (spec section 8); kept as a setting
DEFAULT_WINDOW_EPOCHS = 140  # 7 days x 20 epochs of 72 minutes


def _whole(v: object, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise MoneyError(f"{what} must be a non-negative integer")
    return v


def check_u_ppb(u_ppb: object) -> int:
    """``u_ppb`` if it is an integer from 0 to ``PPB``, else ``MoneyError``."""
    u = _whole(u_ppb, "u_ppb")
    if u > PPB:
        raise MoneyError("u_ppb must not exceed 1_000_000_000")
    return u


def check_bps(v: object, what: str) -> int:
    """A share in basis points below one whole (0 to 9999): a ceiling of 1 would give
    every route the official price at full demand (no order left), and a card fee of 1
    divides by zero."""
    bps = _whole(v, what)
    if bps >= BP:
        raise MoneyError(f"{what} must be below 10000")
    return bps


def fee_pico(cost: int, official: int | None, u_ppb: int, ceiling_bps: int) -> int:
    """``max(0, floor(ceiling_bps / 10000 x u_ppb / 1e9 x (official - cost)))``; 0 with no
    official price. Never makes ``cost + fee`` exceed ``official``."""
    _whole(cost, "cost")
    u = check_u_ppb(u_ppb)
    k = check_bps(ceiling_bps, "ceiling_bps")
    if official is None or u == 0 or k == 0:
        return 0
    room = _whole(official, "official") - cost
    if room <= 0:
        return 0
    return room * k * u // (BP * PPB)


def card_cost(cost: int, official: int | None, card_fee_bps: int) -> int:
    """``cost`` with the payment processor's share added for a card-funded request:
    ``ceil(cost / (1 - c))``, held at the official price, and never below ``cost`` (a
    bill already above the official price is left as it is). ``card_fee_bps`` 0 is the
    identity."""
    _whole(cost, "cost")
    c = check_bps(card_fee_bps, "card_fee_bps")
    if c == 0:
        return cost
    if official is not None and cost >= _whole(official, "official"):
        return cost
    raised = ceil_div(cost * BP, BP - c)
    return raised if official is None else min(official, raised)


def buyer_pico(
    cost: int,
    official: int | None,
    *,
    u_ppb: int = 0,
    ceiling_bps: int = DEFAULT_FEE_CEILING_BPS,
    card_fee_bps: int = DEFAULT_CARD_FEE_BPS,
    card_funded: bool = False,
) -> int:
    """What a PAYING buyer is billed for a request whose fee-free bill is ``cost``: the
    card share first (card-funded requests only), then the demand fee on the result."""
    base = card_cost(cost, official, card_fee_bps) if card_funded else _whole(cost, "cost")
    return base + fee_pico(base, official, u_ppb, ceiling_bps)


def share_text(u_ppb: int, ceiling_bps: int | None = None) -> tuple[int, int]:
    """``(numerator, denominator)`` of ``u`` (``ceiling_bps`` None) or of ``ceiling x u``,
    for an exact decimal rendering (the public feed's ``fraction``)."""
    u = check_u_ppb(u_ppb)
    if ceiling_bps is None:
        return u, PPB
    return check_bps(ceiling_bps, "ceiling_bps") * u, BP * PPB


__all__ = [
    "DEFAULT_CARD_FEE_BPS",
    "DEFAULT_FEE_CEILING_BPS",
    "DEFAULT_WINDOW_EPOCHS",
    "PPB",
    "buyer_pico",
    "card_cost",
    "check_bps",
    "check_u_ppb",
    "fee_pico",
    "share_text",
]
