"""Long context, end to end and on every kind of route (2026-12-15, owner approval to lift
the prompt caps that sat below the maker's window, catalogue 15d).

A prompt above the old cap (the maker's long-context threshold) is served, and billed at the
maker's long-context tier: on a reported route at what the supplier reports, capped at the
official long-context row; on a priced route at the route's own long-context rates
(``money.price_for_size``; until 2026-12-15 a priced route was costed at its base rates
whatever the size); on a miner route the earning is the discounted long-context row."""

from __future__ import annotations

import copy

import pytest

from fugal_gateway.billing.pricing import PricingConfig, PricingError, compute_charge
from fugal_gateway.catalog import make_price_row
from fugal_gateway.catalog.prices import with_extras
from fugal_gateway.contracts.money import (
    LongContext,
    PriceRow,
    Usage,
    apply_markup,
    price,
    price_for_size,
)
from fugal_gateway.contracts.types import CostSource, PayTier, SupplierClass, SupplierRoute
from fugal_gateway.suppliers.base import compute_cost

from . import world as W
from .test_prompt_limit import LIMIT, limit_product

MARKET = PricingConfig.from_env({"FUGAL_PRICING_POLICY": "aggregator=market"})
THRESHOLD = 1_000
OFFICIAL = with_extras(
    make_price_row("retail/x/m", 100_000, 500_000, 10_000),
    long_context=LongContext(THRESHOLD, PriceRow(200_000, 750_000, 20_000)),
)
ROW = with_extras(
    make_price_row("est/venice/x/m", 100_000, 500_000, 10_000),
    long_context=LongContext(THRESHOLD, PriceRow(200_000, 750_000, 20_000)),
)
OVER = Usage(input_tokens=THRESHOLD + 1, output_tokens=100)
UNDER = Usage(input_tokens=THRESHOLD, output_tokens=100)


def _route(cls=SupplierClass.RESELLER, row=ROW, source=CostSource.PRICED) -> SupplierRoute:
    miner = cls is SupplierClass.MINER
    return SupplierRoute(
        route_id=f"{cls.value}:x/m",
        supplier_id="miner" if miner else "venice",
        cls=cls,
        product_id="x/m",
        upstream_model="m",
        cost_source=source,
        price=row,
        miner_hotkey="5Hotkey" if miner else None,
        worker_id="wk_a" if miner else None,
    )


def test_a_priced_route_costs_its_long_context_rates_above_the_threshold():
    route = _route()
    over = compute_cost(route, OVER, None)
    assert over.pico == price(ROW.long_context.rates, OVER) == 1_001 * 200_000 + 100 * 750_000
    assert compute_cost(route, UNDER, None).pico == price(ROW, UNDER)  # base at the threshold
    charge = compute_charge(route, OVER, over, OFFICIAL, PayTier.PAID, MARKET)
    official = price(OFFICIAL.long_context.rates, OVER)
    # Cost plus the markup, held to the official long-context row (here they meet).
    assert charge.official_pico == official
    assert charge.bill_pico == min(apply_markup(over.pico, MARKET.markup_for(route.cls)), official)
    assert charge.bill_pico >= charge.cost_pico  # never sold below cost


def test_a_row_without_the_tier_is_its_base_price_at_any_size():
    plain = make_price_row("est/plain", 100_000, 500_000, 10_000)
    assert price_for_size(plain, OVER) == price(plain, OVER)


def test_a_miner_earns_its_discounted_long_context_rates_and_the_bill_covers_it():
    row = OFFICIAL.discounted(1_000)  # 10% off every rate, the tier included
    route = _route(SupplierClass.MINER, row)
    earn = price_for_size(row, OVER)
    assert earn == price(row.long_context.rates, OVER)
    charge = compute_charge(
        route, OVER, compute_cost(route, OVER, None), OFFICIAL, PayTier.PAID, MARKET
    )
    assert charge.miner_earn_pico == earn
    assert charge.bill_pico >= earn
    assert charge.bill_pico <= price(OFFICIAL.long_context.rates, OVER)


def test_a_miner_row_above_the_official_long_context_row_is_refused():
    dear = with_extras(
        make_price_row("m", 90_000, 450_000, 9_000),  # under retail at base...
        long_context=LongContext(THRESHOLD, PriceRow(300_000, 750_000, 20_000)),  # ...not above
    )
    route = _route(SupplierClass.MINER, dear)
    with pytest.raises(PricingError, match="above retail"):
        compute_charge(route, OVER, compute_cost(route, OVER, None), OFFICIAL, PayTier.PAID, MARKET)


@pytest.fixture
def lifted(tmp_path, monkeypatch):
    """The test world's model with the maker's long-context rates (twice the base) from
    ``LIMIT`` tokens and its cap lifted far above that (as 15d does), served by the
    reported OpenRouter route whose fake reports a prompt above the threshold."""
    real = W.catalog_doc

    def doc():
        d = copy.deepcopy(real())
        for p in d["products"]:
            if p["id"] == W.MODEL:
                limit_product(p, LIMIT)
                p["max_input_tokens"] = LIMIT * 100
        return d

    monkeypatch.setattr(W, "catalog_doc", doc)
    usage = {"prompt_tokens": LIMIT + 50, "completion_tokens": 10, "total_tokens": LIMIT + 60}
    world = W.build_world(
        tmp_path,
        pricing=MARKET,
        openrouter=W.answering(cost_text="1.000000", usage=usage),
    )
    yield world


async def test_a_prompt_above_the_old_cap_is_served_and_billed_at_the_long_context_row(lifted):
    world = lifted
    try:
        world.paid()
        r = await world.post(
            "/v1/chat/completions", W.chat("x" * 4 * LIMIT, model=W.MODEL, max_tokens=20)
        )
        assert r.status_code == 200, r.text
        assert world.openrouter.calls == 1
        (row,) = [x for x in world.rows() if x["state"] == "settled"]
        retail = W.RETAIL
        dearer = PriceRow(in_pico=retail.in_pico * 2, out_pico=retail.out_pico * 2)
        official = price(dearer, Usage(input_tokens=LIMIT + 50, output_tokens=10))
        # OpenRouter reported a dollar: the bill is held to the official long-context row.
        assert row["cost_pico"] == 10**12
        assert row["bill_pico"] == official
        assert official > price(retail, Usage(input_tokens=LIMIT + 50, output_tokens=10))
    finally:
        await world.aclose()
