"""The cheapest-route guard, rate by rate (tokenomics v8, 2026-12-19; review of PR 88).

A stake (lock) allowance may pay a miner route only when that miner bills LESS than every
route Fugal itself sells the model on, for ANY request: otherwise a locker running its own
miner could choose a request shape (a long answer, a huge prompt, cache writes) at which
its miner is dearer than Fugal and pay itself the difference out of the allowance.

Comparing two totals at one expected usage is not enough (the bill uses the actual usage).
So the guard compares RATES, independent of usage:

- Token classes: uncached input, cache read, cache write (5-minute), cache write (1-hour),
  output. A row that states no rate for a class bills it at the next rate down
  (``PriceRow.cached_rate`` / ``write_rate`` / ``write_1h_rate``): that IS the rate it
  bills, so it is the rate compared.
- Context tiers: a long-context price applies to the whole request above its threshold.
  The rates are compared at one input size inside every region the union of all the rows'
  thresholds cuts the line into (0, and each threshold plus one), so two sides with
  different thresholds are compared everywhere.
- Fugal's routes: those with a LISTED price (a catalog row or a refreshed price-book row).
  A route whose cost is reported after the call and that has neither (OpenRouter's plain
  routes) contributes no rate: its bill on a reported cost can be anywhere below the
  official price, so the allowance works only on models where Fugal has a route with a
  listed price (check A). A reported-cost route that DOES have a row (SayGM: the row is its
  offer floor) is priced by that row: settlement uses the reported cost, which today runs
  at or above that floor, so the guard is conservative for it; it would be wrong only if
  the supplier's floor dropped between two price-book refreshes.
- Fugal's side, per route (``fugal_floor``): the per-token rate it bills with no demand fee,
  following ``billing.pricing.compute_charge``: under ``market`` its cost rate plus the
  class markup, rounded DOWN, capped at the official rate for the class (the lower of the
  rates in force and every time window's, and for cache writes also the input rate, since
  a write the request did not ask for is billed as input); under ``legacy_margin`` its
  cost rate times the margin, rounded DOWN, uncapped. Its cost rate is the lower, rate by
  rate, of the catalog row and the refreshed price-book row (the prices Fugal sells at
  now, the substitution ``suppliers.base`` makes). The refreshed row is taken exactly as
  the serving side bills it, with nothing added here: ``pricefeed.PriceBook.row_for``
  returns ``pricefeed.served_row`` (the refreshed rates plus the current catalog row's
  cache writes and long-context tier), the one row a refreshed route is billed from; a
  book that returned a bare row would be billed AND guarded at that row's fallbacks, so
  the guard never prices a Fugal route below what it bills. A route under ``market`` with no
  official row bills nothing (``compute_charge`` cannot price it): its floor is 0, so no
  miner passes against it.
- The miner's side (``miner_ceiling``): its earning rate plus the miner markup, rounded UP
  (an upper bound of its bill, which is also capped at the official price).

A miner passes when, at every tier point and for every class, its rate is at or below the
LOWEST Fugal rate for that class and tier (the minimum over Fugal's routes), and strictly
below it on input and on output. Why this suffices: a bill is ``min(official total,
marked-up cost total)`` (or the margin total), and the minimum of two sums is at least the
sum of the per-class minima, so each Fugal route bills at least ``sum(usage_c x floor_c)``;
the miner bills at most ``sum(usage_c x ceiling_c)``. With every ceiling at or below every
floor, and strictly below on input and output, the miner bills STRICTLY less than every
Fugal route for any request with at least one uncached input or output token, and never
more for any other. The per-rate minimum is at or below Fugal's true cheapest price at
every usage, so this is a strict sufficient condition (it may refuse a miner that would
have been cheaper for the request at hand; it never admits one that is dearer).

Integer arithmetic throughout; Fugal's side rounds down and the miner's up, so neither
rounding nor a tie ever favours the miner. "Strictly less" holds in picodollars: once each
bill is rounded up to whole microdollars for settlement, a small request can tie, or the
two can differ by one microdollar.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from fugal_gateway.contracts.money import BP, PriceRow
from fugal_gateway.contracts.types import SupplierClass, SupplierRoute

Rates = tuple[int, int, int, int, int]  # input, cache read, write 5m, write 1h, output
CLASSES = ("input", "cache_read", "cache_write", "cache_write_1h", "output")
INPUT, OUTPUT = 0, 4


def rates_of(row: PriceRow) -> Rates:
    """The rate ``row`` bills each token class at (fallbacks as ``PriceRow`` defines)."""
    return (row.in_pico, row.cached_rate, row.write_rate, row.write_1h_rate, row.out_pico)


def thresholds(rows: Iterable[PriceRow | None]) -> set[int]:
    return {r.long_context.above_input_tokens for r in rows if r and r.long_context}


def points(cuts: Iterable[int]) -> list[int]:
    """One input size inside every region the thresholds cut the line into."""
    return [0, *sorted({t + 1 for t in cuts})]


def official_rows(retail: PriceRow | None) -> list[PriceRow]:
    """The official row and each of its time windows' rates (with the row's long-context
    part, as ``PriceRow.in_force`` gives them)."""
    if retail is None:
        return []
    out = [dataclasses.replace(retail, windows=())]
    for w in retail.windows:
        out.append(
            dataclasses.replace(retail._as(w.rates), long_context=retail.long_context)  # noqa: SLF001
        )
    return out


def official_floor(retail_rows: Sequence[PriceRow], at: int) -> Rates | None:
    """Per class, the lowest official rate at input size ``at`` across the rows in force
    and the windows; a cache write also no higher than the input rate."""
    if not retail_rows:
        return None
    each = [rates_of(r.for_input(at)) for r in retail_rows]
    low = tuple(min(r[i] for r in each) for i in range(5))
    return (low[0], low[1], min(low[2], low[0]), min(low[3], low[0]), low[4])


def _min_rates(a: Rates, b: Rates) -> Rates:
    return tuple(min(x, y) for x, y in zip(a, b, strict=True))  # type: ignore[return-value]


@dataclasses.dataclass(frozen=True)
class FugalRoute:
    """One of Fugal's own routes for the model, as the guard prices it."""

    route_id: str
    policy: str  # "market" or "legacy_margin"
    markup_bp: int
    margin_milli: int
    cost_rows: tuple[PriceRow, ...]  # the catalog row and the price-book row (or retail)

    def floor(self, at: int, retail_rows: Sequence[PriceRow]) -> Rates:
        cost: Rates | None = None
        for row in self.cost_rows:
            r = rates_of(row.for_input(at))
            cost = r if cost is None else _min_rates(cost, r)
        if cost is None:
            return (0, 0, 0, 0, 0)
        if self.policy == "legacy_margin":
            return tuple(c * self.margin_milli // 1000 for c in cost)  # type: ignore[return-value]
        official = official_floor(retail_rows, at)
        if official is None:
            return (0, 0, 0, 0, 0)  # compute_charge cannot price it: bills nothing
        marked = tuple(c * (BP + self.markup_bp) // BP for c in cost)
        return _min_rates(marked, official)  # type: ignore[arg-type]


def miner_ceiling(route: SupplierRoute, at: int, pricing: Any) -> Rates | None:
    """Per class, at most what the miner route bills a token at input size ``at``: its
    row's rate plus the class markup (or times the margin), rounded UP. None when the
    route has no row (it cannot be billed: never admitted)."""
    row = route.price
    if row is None:
        return None
    rates = rates_of(row.for_input(at))
    if str(pricing.policy_for(route.cls)) == "legacy_margin":
        m = pricing.margin_milli
        return tuple(-(-c * m // 1000) for c in rates)  # type: ignore[return-value]
    markup = pricing.markup_for(route.cls)
    return tuple(-(-c * (BP + markup) // BP) for c in rates)  # type: ignore[return-value]


@dataclasses.dataclass(frozen=True)
class RateGuard:
    """The guard for one product: Fugal's routes as priced (``FugalRoute``), the official
    rows, and the billing's pricing. ``admits(route)`` for one miner route."""

    fugal: tuple[FugalRoute, ...]
    retail_rows: tuple[PriceRow, ...]
    pricing: Any
    # Fugal's routes for the model left out for having no listed price (``fugal_routes``):
    # for the log's reason when check A fails.
    unpriced_routes: int = 0

    @property
    def has_fugal_route(self) -> bool:
        """Check A: Fugal has a route for the model."""
        return bool(self.fugal)

    def floor(self, at: int) -> Rates | None:
        """The lowest Fugal rate per class at input size ``at`` (None: no Fugal route)."""
        out: Rates | None = None
        for f in self.fugal:
            r = f.floor(at, self.retail_rows)
            out = r if out is None else _min_rates(out, r)
        return out

    def cuts(self, route: SupplierRoute | None = None) -> set[int]:
        rows: list[PriceRow | None] = [*self.retail_rows]
        for f in self.fugal:
            rows.extend(f.cost_rows)
        if route is not None:
            rows.append(route.price)
        return thresholds(rows)

    def admits(self, route: SupplierRoute) -> bool:
        """Check B for one miner route (see the module docstring)."""
        if not self.fugal or route.cls is not SupplierClass.MINER:
            return False
        for at in points(self.cuts(route)):
            floor = self.floor(at)
            ceiling = miner_ceiling(route, at, self.pricing)
            if floor is None or ceiling is None:
                return False
            if any(c > f for c, f in zip(ceiling, floor, strict=True)):
                return False
            if ceiling[INPUT] >= floor[INPUT] or ceiling[OUTPUT] >= floor[OUTPUT]:
                return False
        return True


def fugal_routes(
    listed: Iterable[SupplierRoute],
    pricing: Any,
    retail: PriceRow | None,
    book_row: Callable[[str], PriceRow | None] | None = None,
) -> tuple[FugalRoute, ...]:
    """Fugal's own (non-miner) routes among ``listed`` (the catalog's for the model) that
    have a row to price them by, each with its cost rows: the catalog row and the refreshed
    price-book row when there is one. A route with NEITHER (its cost is reported after the
    call: OpenRouter's plain routes) is left out: its bill, ``min(official, cost + markup)``
    on a reported cost, can be anywhere below the official price, so no rate of it can be
    a floor; it contributes nothing, and a model whose only Fugal routes are such routes
    has no Fugal route here (check A fails)."""
    out = []
    for r in listed:
        if r.cls is SupplierClass.MINER:
            continue
        rows: list[PriceRow] = []
        if r.price is not None:
            rows.append(r.price)
        if book_row is not None:
            try:
                b = book_row(r.route_id)
            except Exception:  # noqa: BLE001 - a broken book: the catalog row stands
                b = None
            if b is not None:
                rows.append(b)
        if not rows:
            continue  # no listed price: see the docstring
        out.append(
            FugalRoute(
                route_id=r.route_id,
                policy=str(pricing.policy_for(r.cls)),
                markup_bp=pricing.markup_for(r.cls),
                margin_milli=pricing.margin_milli,
                cost_rows=tuple(rows),
            )
        )
    return tuple(out)
