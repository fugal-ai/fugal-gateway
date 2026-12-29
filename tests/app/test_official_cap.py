"""Every answer, named or router, is billed at most the official price of the tokens it
used (2026-12-05, review of 89ca858; docs/WEB_CONTRACT.md "Prompt caching").

A router answer's cap is the catalog's official retail row for the picked model, combined
per class with the entry's menu price (the lower wins); a model the catalog does not price
caps its cache reads at 0. Rounding to microdollars never crosses the cap."""

from __future__ import annotations

import random

import pytest

from fugal_gateway.billing.pricing import Policy, PricingConfig, compute_charge, router_cap
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import PICO_PER_MICRO, PriceRow, Usage, pico_to_micro_charge
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.ledger.journal import billed_micro

from . import world as W
from .test_prompt_caching import caching_model

MARKET = PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})
# The world's picked model (gpt-6.1-sol, menu $1.25 / $10) with its maker's official
# cached rate: $1.25 in, $0.125 cached, $10 out.
SOL = make_price_row("retail/test/sol", 1_250_000, 10_000_000, 125_000)


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    w.paid()
    caching_model(w, "automatic", retail=SOL)
    yield w
    await w.aclose()


async def test_a_router_answer_with_cached_tokens_is_capped_at_the_cached_price(world):
    """10,000 input of which 9,000 read from the maker's cache, 200 output: the official
    price is $0.0044; the supplier's cost plus 5% would be more; the bill is the official."""
    world.openrouter.usage = {
        "prompt_tokens": 10_000,
        "completion_tokens": 200,
        "prompt_tokens_details": {"cached_tokens": 9_000},
    }
    official = 1_000 * 1_250_000 + 9_000 * 125_000 + 200 * 10_000_000
    world.openrouter.cost_text = "0.004375"  # = official: cost + 5% is above it
    # A prompt that can tokenize to 10,000 (a paid answer's billed input is at most what was
    # held: one token per byte sent, 2026-12-06).
    r = await world.post("/v1/chat/completions", W.chat(W.PROMPT + " context" * 1_300))
    assert r.status_code == 200, r.text
    row = world.rows()[-1]
    assert row["product_id"] == "fugal/auto"
    assert row["official_pico"] == official
    assert row["bill_pico"] == official and row["capped"] == 1
    assert row["bill_micro"] * PICO_PER_MICRO <= official
    # Before: the menu row had no cached rate, so 9,000 reads counted at $1.25.
    assert official < 10_000 * 1_250_000 + 200 * 10_000_000


def test_the_router_cap_is_the_official_row_when_there_is_one():
    """Owner decision 2026-12-29: the official row alone (until then the lower of menu and
    official per class, which billed some picks below what their pinned host charged)."""
    menu = PriceRow(in_pico=1_000_000, out_pico=12_000_000, row_id="menu/x", sha256="ab" * 32)
    retail = make_price_row("retail/x", 1_250_000, 10_000_000, 125_000, 1_500_000)
    cap = router_cap(menu, retail, "x@high")
    assert (cap.in_pico, cap.out_pico, cap.cached_in_pico, cap.cache_write_pico) == (
        1_250_000,
        10_000_000,
        125_000,
        1_500_000,
    )
    # A model the catalog does not price: menu rates, cache reads at 0 (no published
    # cached rate to promise), writes at the input rate.
    only = router_cap(menu, None, "x@high")
    assert (only.cached_in_pico, only.write_rate) == (0, 1_000_000)
    assert router_cap(None, None, "x@high") is None


def _route() -> SupplierRoute:
    return SupplierRoute(
        route_id="openrouter:x",
        supplier_id="openrouter",
        cls=SupplierClass.AGGREGATOR,
        product_id="p",
        upstream_model="p",
        cost_source=CostSource.REPORTED,
    )


def test_property_the_charge_never_exceeds_the_official_price_of_the_tokens_used():
    """Random usage, rates and supplier costs, every capped policy (market; miners are
    market too): the charge in picodollars AND in billed microdollars is at or below the
    official price of the tokens used."""
    rng = random.Random(20261205)
    for _ in range(4000):
        rates = [rng.randint(0, 20_000_000) for _ in range(5)]
        retail = PriceRow(
            in_pico=rates[0],
            out_pico=rates[1],
            cached_in_pico=rng.choice([None, rates[2] // 10]),
            cache_write_pico=rng.choice([None, rates[0] + rates[3] // 4]),
            cache_write_1h_pico=rng.choice([None, rates[0] * 2]),
        )
        n = rng.randint(1, 200_000)
        read = rng.randint(0, n)
        write = rng.randint(0, n - read)
        usage = Usage(
            input_tokens=n,
            output_tokens=rng.randint(0, 50_000),
            cached_tokens=read,
            cache_write_tokens=write,
            cache_write_1h_tokens=rng.randint(0, write),
        )
        cost = Cost(rng.randint(0, 10**10), CostSource.REPORTED)
        asked = rng.random() < 0.5
        ch = compute_charge(
            _route(), usage, cost, retail, PayTier.PAID, MARKET, cache_requested=asked
        )
        assert ch.official_pico is not None
        assert ch.bill_pico <= ch.official_pico
        row = {
            "bill_pico": ch.bill_pico,
            "official_pico": ch.official_pico,
            "pricing_policy": ch.policy,
        }
        assert billed_micro(row) * PICO_PER_MICRO <= ch.official_pico


def test_rounding_up_stops_at_the_cap():
    assert pico_to_micro_charge(1_500_000) == 2
    assert pico_to_micro_charge(1_500_000, 1_900_000) == 1  # the house gives up 0.5 micro
    assert pico_to_micro_charge(1_500_000, 2_000_000) == 2
    assert pico_to_micro_charge(1_500_000, None) == 2
