"""The owner's pricing of 2026-11-28, switched on by settings: every answer, the router's
included, is charged as the route that served it (cost + 5% on a route Fugal pays for, 0%
over the miner's price on a miner route), never above list. The default stays today's
(the router's pinned call at cost x 1.4), so the cutover bills exactly as before."""

from __future__ import annotations

import pytest

from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.money import pico_to_micro_charge

from . import world as W

MARKET = {
    "FUGAL_PRICING_POLICY": "aggregator=market",
    "FUGAL_BILL_MARKUP_BP": "500",
    "FUGAL_BILL_MARKUP_BP_BY_CLASS": "miner=0",
}
COST_PICO = 412_000_000  # the fake OpenRouter reports $0.000412


@pytest.fixture
async def market(tmp_path):
    w = W.build_world(tmp_path, pricing=PricingConfig.from_env(MARKET))
    yield w
    await w.aclose()


async def _ask(world, body, headers=None):
    r = await world.post("/v1/chat/completions", body, headers)
    assert r.status_code == 200, r.text
    await world.settle()
    return r


async def test_default_pricing_is_todays_router_at_cost_times_1_4(world):
    world.paid()
    r = await _ask(world, W.chat())
    meta = r.json()["fugal"]
    (row,) = world.rows()
    assert (row["cost_pico"], row["bill_pico"]) == (COST_PICO, COST_PICO * 14 // 10)
    assert row["pricing_policy"] == "legacy_margin"
    assert meta["cost"] == 0.000412 and meta["charge"] == 0.000577  # 0.0005768 shown
    assert r.headers["x-fugal-cost-usd"] == "0.000412"
    assert r.headers["x-fugal-charge-usd"] == "0.000577"


# 12 input and 5 output tokens at the entry's list price ($1.25 / $10 per million).
LIST_PICO = 12 * 1_250_000 + 5 * 10_000_000
BELOW_LIST = "0.00005"  # $0.00005 = 50,000,000 pico, under the list price of the usage


async def test_market_pricing_charges_the_router_cost_plus_5_percent(market):
    market.paid()
    market.openrouter.cost_text = BELOW_LIST
    r = await _ask(market, W.chat())
    meta = r.json()["fugal"]
    (row,) = market.rows()
    assert meta["supplier"] == "openrouter" and row["route_pinned"] == 1  # same call
    assert row["pricing_policy"] == "market"
    assert (row["cost_pico"], row["bill_pico"]) == (50_000_000, 52_500_000)
    assert meta["charge"] == 0.000053 and r.headers["x-fugal-charge-usd"] == "0.000053"
    assert meta["cost"] == 0.00005  # the supplier's cost, as before
    assert row["bill_micro"] == pico_to_micro_charge(52_500_000)


async def test_market_pricing_never_charges_above_the_list_price(market):
    market.paid()  # the fake reports $0.000412, above the list price of this usage
    await _ask(market, W.chat())
    (row,) = market.rows()
    assert (row["cost_pico"], row["bill_pico"]) == (COST_PICO, LIST_PICO)


async def test_market_pricing_on_a_named_fallback_route_is_cost_plus_5_percent(market):
    market.paid()
    market.openrouter.cost_text = BELOW_LIST
    r = await _ask(market, W.chat(model=W.MODEL))  # Direct only: OpenRouter serves it
    (row,) = market.rows()
    assert r.json()["fugal"]["supplier"] == "openrouter"
    assert row["bill_pico"] == 52_500_000 and row["pricing_policy"] == "market"


async def test_the_free_tier_is_unchanged_under_market_pricing(market):
    r = await _ask(market, W.chat())  # a new user: free allotment
    (row,) = market.rows()
    assert (row["pay_tier"], row["bill_pico"]) == ("free", 0)
    assert r.json()["fugal"]["charge"] == 0
