"""A reported cost that is not believable against the route's own price row is costed on
the row, marked estimated (billing/cost_bounds.py, handlers/charge.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fugal_gateway.billing import cost_bounds
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.handlers.charge import Bill, decide, reported_cost_bound
from fugal_gateway.handlers.info import pricing_problems
from fugal_gateway.stream.relay import StreamResult

ROW = make_price_row("est/x", 1_000_000, 4_000_000)  # $1 / $4 per million
RETAIL = make_price_row("retail/x", 2_000_000, 8_000_000)
USAGE = Usage(input_tokens=10, output_tokens=5)  # the row prices it at 30_000_000
EXPECTED = 30_000_000


def route(cls=SupplierClass.MARKETPLACE, price=ROW) -> SupplierRoute:
    miner = cls is SupplierClass.MINER
    return SupplierRoute(
        miner_hotkey="5" + "M" * 47 if miner else None,
        route_id=f"{cls.value}:x/y",
        supplier_id="sup",
        cls=cls,
        product_id="x/y",
        upstream_model="y",
        cost_source=CostSource.REPORTED,
        price=price,
    )


def result(pico: int, usage: Usage = USAGE) -> StreamResult:
    return StreamResult(
        usage=usage,
        cost=Cost(pico=pico, source=CostSource.REPORTED),
        raw_cost=str(pico),
        completed=True,
        accepted=True,
    )


def bill(r: SupplierRoute, res: StreamResult) -> Bill:
    out = decide(
        r,
        res,
        retail=RETAIL,
        pay_tier=PayTier.PAID,
        pricing=PricingConfig(),
        delivered=True,
    )
    assert isinstance(out, Bill)
    return out


@pytest.mark.parametrize(
    ("reported", "bound"),
    [
        (0, cost_bounds.LOW),
        (EXPECTED // 10 - 1, cost_bounds.LOW),
        (EXPECTED // 10, None),
        (EXPECTED, None),
        (100 * EXPECTED, None),
        (100 * EXPECTED + 1, cost_bounds.HIGH),
    ],
)
def test_the_bounds(reported, bound):
    assert reported_cost_bound(route(), result(reported)) == bound
    b = bill(route(), result(reported))
    if bound is None:
        assert (b.cost.pico, b.cost.source, b.charge.estimated) == (
            reported,
            CostSource.REPORTED,
            False,
        )
    else:  # costed on the row, marked estimated, billed from there (capped at list)
        assert (b.cost.pico, b.cost.source, b.charge.estimated) == (
            EXPECTED,
            CostSource.ESTIMATED,
            True,
        )
        assert 0 < b.charge.bill_pico <= 2_000_000 * 10 + 8_000_000 * 5


def test_a_nano_dollar_report_is_never_billed_as_dollars():
    nano = 30_000_000 * 1000  # the same call, reported in nano-dollars as if dollars
    assert reported_cost_bound(route(), result(nano)) == cost_bounds.HIGH


def test_cache_reads_do_not_trip_the_low_bound():
    cached = Usage(input_tokens=1000, output_tokens=5, cached_tokens=900)
    # Row: 1000 x 1e6 + 5 x 4e6 = 1.02e9; with cache reads at zero 1.2e8; a supplier that
    # charges cache reads at a tenth of input reports about 2.1e8: believed.
    assert reported_cost_bound(route(), result(210_000_000, cached)) is None
    assert reported_cost_bound(route(), result(11_000_000, cached)) == cost_bounds.LOW


@pytest.mark.parametrize("cls", [SupplierClass.AGGREGATOR, SupplierClass.MINER])
def test_the_aggregator_and_miners_are_not_judged(cls):
    assert reported_cost_bound(route(cls), result(0)) is None


def test_no_row_no_judgement():
    assert reported_cost_bound(route(price=None), result(0)) is None


def test_a_high_report_is_a_health_problem_and_a_low_one_only_a_count():
    high = SimpleNamespace(stats=SimpleNamespace(anomalies={cost_bounds.HIGH: 1}))
    low = SimpleNamespace(stats=SimpleNamespace(anomalies={cost_bounds.LOW: 3}))
    assert any("over 100 times its price row" in p for p in pricing_problems(high))
    assert pricing_problems(low) == []
