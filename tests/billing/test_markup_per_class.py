"""Markup per supplier class, down to zero (the owner's "no markup to start").

The miner invariant, stated and tested here for every markup including 0: on a miner route
the user's bill is never below the miner's earning, so what is collected always covers what
the miner is paid (``collected >= effective earning`` for every request)."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fugal_gateway.billing.pricing import (
    MARKUP_CLASSES,
    NEGATIVE_MINER_MARKUP,
    PricingConfig,
    PricingError,
    compute_charge,
    parse_markup_map,
)
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import PICO_PER_MICRO, Usage, pico_to_micro_charge, price
from fugal_gateway.contracts.types import Cost, CostSource, PayTier, SupplierClass
from fugal_gateway.finalizer.artifact import effective_earn_pico

from .test_pricing import miner_route, retail_rows, route, usages

rates = st.integers(min_value=0, max_value=10**8)


def test_defaults_are_todays_values():
    cfg = PricingConfig()
    for cls in MARKUP_CLASSES:
        assert cfg.markup_for(cls) == 500
    assert cfg.margin_milli == 1400
    # The aggregator's markup applies only once its policy is market (owner's pricing).
    assert cfg.policy_for(SupplierClass.AGGREGATOR).value == "legacy_margin"


def test_each_class_can_be_set_down_to_zero_from_the_environment():
    cfg = PricingConfig.from_env(
        {"FUGAL_BILL_MARKUP_BP_BY_CLASS": "maker=0, miner=0,reseller=300,marketplace=250"}
    )
    assert cfg.markup_for(SupplierClass.MAKER) == 0
    assert cfg.markup_for(SupplierClass.MINER) == 0
    assert cfg.markup_for(SupplierClass.RESELLER) == 300
    assert cfg.markup_for(SupplierClass.MARKETPLACE) == 250
    assert cfg.markup_for(SupplierClass.HOST) == 500  # not named: the global markup
    assert cfg.margin_milli == 1400  # the router's pinned route is not touched


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("miner=-1", "less than the miner earns"),
        ("maker=-5", "below cost"),
        ("nobody=0", "bad markup override"),
        ("maker=0,maker=1", "given twice"),
        ("maker=1.5", "non-negative integer"),
        ("maker", "the classes are"),
    ],
)
def test_unsafe_or_malformed_markups_are_refused(text, message):
    with pytest.raises(PricingError, match=message):
        parse_markup_map(text)


def test_a_negative_miner_markup_stops_the_start_with_a_plain_sentence():
    with pytest.raises(PricingError) as e:
        PricingConfig.from_env({"FUGAL_BILL_MARKUP_BP_BY_CLASS": "miner=-100"})
    assert str(e.value) == NEGATIVE_MINER_MARKUP
    assert "separate feature" in str(e.value)
    with pytest.raises(PricingError, match="less than the miner earns"):
        PricingConfig.from_env({"FUGAL_BILL_MARKUP_BP": "-100"})
    with pytest.raises(PricingError, match="less than the miner earns"):
        PricingConfig(markup_bp_by_class={SupplierClass.MINER: -1})


def test_zero_markup_bills_exactly_the_supplier_cost():
    cfg = PricingConfig(markup_bp_by_class={SupplierClass.MAKER: 0})
    retail = make_price_row("retail/t", 3_000_000, 15_000_000)
    usage = Usage(input_tokens=1234, output_tokens=567)
    r = route(SupplierClass.MAKER, make_price_row("cost/t", 2_000_000, 10_000_000))
    cost = Cost(price(r.price, usage), CostSource.PRICED)
    c = compute_charge(r, usage, cost, retail, PayTier.PAID, cfg)
    assert c.bill_pico == c.cost_pico == cost.pico
    # The reseller (not named) still pays the global 5%.
    r2 = route(SupplierClass.RESELLER, make_price_row("cost/r", 2_000_000, 10_000_000))
    c2 = compute_charge(r2, usage, cost, retail, PayTier.PAID, cfg)
    assert c2.bill_pico == -(-cost.pico * 10_500 // 10_000)


@given(
    retail_rows(),
    st.integers(min_value=0, max_value=9990),
    usages(),
    st.sampled_from([0, 1, 50, 500, 5000]),
    st.data(),
)
def test_on_a_miner_route_what_is_collected_always_covers_the_miner(
    retail, discount, usage, markup, data
):
    cfg = PricingConfig(markup_bp_by_class={SupplierClass.MINER: markup})
    r = miner_route(retail, discount)
    earn = price(r.price, usage)
    c = compute_charge(r, usage, Cost(earn, CostSource.PRICED), retail, PayTier.PAID, cfg)
    assert c.bill_pico >= c.miner_earn_pico == earn
    if markup == 0:
        assert c.bill_pico == earn  # earn <= retail, so the cap never bites below it
    bill_micro = pico_to_micro_charge(c.bill_pico)
    collected = data.draw(st.integers(min_value=0, max_value=bill_micro), label="collected")
    row = {
        "request_id": "r",
        "state": "settled",
        "miner_earn_pico": c.miner_earn_pico,
        "bill_micro": bill_micro,
        "collected_micro": collected,
    }
    paid = effective_earn_pico(row)
    assert paid <= collected * PICO_PER_MICRO
    if collected == bill_micro:
        assert paid == earn


def test_the_two_production_pricing_blocks():
    """``deploy/env``: block 1 bills exactly as the old server (router and OpenRouter at
    cost x 1.4); block 2 is the owner's 2026-11-28 pricing (cost + 5% on routes Fugal pays
    for, 0% over the miner's price on miner routes, the router priced the same way)."""
    import pathlib

    from fugal_gateway.billing.pricing import Policy
    from fugal_gateway.cli import parse_env_file

    env_dir = pathlib.Path(__file__).resolve().parents[2] / "deploy" / "env"
    cutover = PricingConfig.from_env(
        parse_env_file((env_dir / "pricing.cutover-day.env").read_text())
    )
    market = PricingConfig.from_env(
        parse_env_file((env_dir / "pricing.market-2026-11-28.env").read_text())
    )
    assert cutover == PricingConfig()  # today's defaults, written out
    assert cutover.policy_for(SupplierClass.AGGREGATOR) is Policy.LEGACY_MARGIN
    assert cutover.margin_milli == 1400
    assert market.policy_for(SupplierClass.AGGREGATOR) is Policy.MARKET
    assert market.markup_for(SupplierClass.AGGREGATOR) == 500
    assert market.markup_for(SupplierClass.MINER) == 0
    for cls in MARKUP_CLASSES:
        if cls is not SupplierClass.MINER:
            assert market.markup_for(cls) == 500, cls
    # The pinned router call under block 2, for an entry with a menu price and without.
    retail = make_price_row("menu/x@high", 1_250_000, 10_000_000)
    usage = Usage(input_tokens=1000, output_tokens=100)
    r = route(SupplierClass.AGGREGATOR)
    cost = Cost(1_000_000, CostSource.REPORTED)
    with_menu = compute_charge(r, usage, cost, retail, PayTier.PAID, market)
    assert with_menu.bill_pico == 1_050_000
    # Without any official price it is never billed uncapped (2026-12-05): refused.
    with pytest.raises(PricingError):
        compute_charge(r, usage, cost, None, PayTier.PAID, market)
    assert compute_charge(r, usage, cost, retail, PayTier.PAID, cutover).bill_pico == 1_400_000
