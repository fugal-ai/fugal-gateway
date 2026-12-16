"""Bounds on a supplier's reported cost, against the route's own price row.

A supplier that reports its cost per call (``CostSource.REPORTED``) is billed on that
figure. Where the route also has a price row (its estimate, which orders selection), a
report far from the row is not believed:

- ``reported_cost_low``: zero, or under a tenth of the row, for a call that used tokens
  (a dropped figure, a unit slip, or a cost field that is not the charge);
- ``reported_cost_high``: more than 100 times the row, the row taken as at least one
  micro-dollar so rounding on a tiny call cannot trip it (a cost in another unit, e.g.
  nano-dollars, which would read about a billion times the row).

The low bound is judged against the row with cache reads priced at zero (a supplier may
charge a tenth of the input rate or less for them, which the row cannot express), so a
heavily cached call is not mistaken for a dropped figure.

Either way the call is costed on the row instead, marked estimated, logged and counted
(``handlers/charge.py``, ``handlers/run.py``); ``supplier-test`` fails the same bounds.
Not judged: miner routes (a miner's cost is its posted price) and the aggregator
(OpenRouter: the router's pinned call is priced at the menu entry's row, which its
provider order pins, and its named-model fallbacks have no row).
"""

from __future__ import annotations

HIGH_FACTOR = 100
LOW_DIVISOR = 10
FLOOR_PICO = 10**6  # one micro-dollar
LOW = "reported_cost_low"
HIGH = "reported_cost_high"


def out_of_bounds(
    reported_pico: int, expected_pico: int, *, tokens: int, low_expected_pico: int | None = None
) -> str | None:
    """``LOW``, ``HIGH`` or None for a reported cost against the row's price of the same
    usage (``expected_pico``; ``low_expected_pico``, the same with cache reads at zero,
    for the low bound when given). A call that used no tokens is never judged."""
    if tokens <= 0:
        return None
    low = expected_pico if low_expected_pico is None else low_expected_pico
    if reported_pico == 0 or reported_pico * LOW_DIVISOR < low:
        return LOW
    if reported_pico > HIGH_FACTOR * max(expected_pico, FLOOR_PICO):
        return HIGH
    return None
