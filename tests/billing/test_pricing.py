"""Pricing policy (docs/CONTRACTS.md section 4): free, legacy_margin, market, market on miners."""

import math
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fugal_gateway.billing.pricing import (
    DEFAULT_MARGIN_MILLI,
    DEFAULT_MARKUP_BP,
    Policy,
    PricingConfig,
    PricingError,
    compute_charge,
    parse_margin,
)
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import (
    Charge,
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)

CFG = PricingConfig()
amounts = st.integers(min_value=0, max_value=10**15)
rates = st.integers(min_value=0, max_value=10**8)
discounts = st.integers(min_value=0, max_value=9990)
markups = st.integers(min_value=0, max_value=50_000)
paying = st.sampled_from([PayTier.PAID, PayTier.STAKE])
market_classes = st.sampled_from(
    [SupplierClass.RESELLER, SupplierClass.MAKER, SupplierClass.CLOUD, SupplierClass.ATTESTED_HOST]
)
sources = st.sampled_from(list(CostSource))


@st.composite
def usages(draw):
    inp = draw(st.integers(min_value=0, max_value=10**7))
    return Usage(
        input_tokens=inp,
        output_tokens=draw(st.integers(min_value=0, max_value=10**7)),
        cached_tokens=draw(st.integers(min_value=0, max_value=inp)),
    )


@st.composite
def retail_rows(draw):
    return make_price_row("retail/t", draw(rates), draw(rates), draw(st.none() | rates))


def route(cls, price_row=None, source=CostSource.REPORTED):
    return SupplierRoute(
        route_id=f"{cls}:t",
        supplier_id=str(cls),
        cls=cls,
        product_id="x/t",
        upstream_model="x/t",
        cost_source=source,
        price=price_row,
        miner_hotkey="5Hotkey" if cls is SupplierClass.MINER else None,
        worker_id="w1" if cls is SupplierClass.MINER else None,
    )


def miner_route(retail, discount_bp):
    return route(SupplierClass.MINER, retail.discounted(discount_bp), CostSource.PRICED)


def _all_int(c: Charge):
    for v in (c.cost_pico, c.bill_pico, c.miner_earn_pico):
        assert type(v) is int and v >= 0


# --------------------------------------------------------------------------- properties


@given(retail_rows(), discounts, usages(), paying, markups, sources)
def test_miner_bill_never_below_earning(retail, d, usage, tier, markup, source):
    r = miner_route(retail, d)
    earn = price(r.price, usage)
    cfg = PricingConfig(markup_bp=markup)
    c = compute_charge(r, usage, Cost(earn, source), retail, tier, cfg)
    assert c.miner_earn_pico == earn == c.cost_pico
    assert c.bill_pico >= c.miner_earn_pico
    assert c.bill_pico <= price(retail, usage)
    assert c.policy == "market"
    assert c.estimated is (source is CostSource.ESTIMATED)
    _all_int(c)


@given(st.sampled_from(list(SupplierClass)), retail_rows(), amounts, usages(), paying, sources)
def test_bill_never_below_miner_earning_any_class(cls, retail, cost, usage, tier, source):
    if cls is SupplierClass.MINER:
        r = miner_route(retail, 0)
        cost = price(r.price, usage)
    else:
        r = route(cls)
    c = compute_charge(r, usage, Cost(cost, source), retail, tier, CFG)
    assert c.bill_pico >= c.miner_earn_pico
    if cls is not SupplierClass.MINER:
        assert c.miner_earn_pico == 0
    _all_int(c)


@given(market_classes, retail_rows(), amounts, usages(), paying, markups)
def test_market_bill_never_exceeds_retail(cls, retail, cost, usage, tier, markup):
    c = compute_charge(
        route(cls),
        usage,
        Cost(cost, CostSource.PRICED),
        retail,
        tier,
        PricingConfig(markup_bp=markup),
    )
    assert c.policy == "market"
    assert c.bill_pico <= price(retail, usage)
    assert c.bill_pico == min(
        price(retail, usage), math.ceil(Fraction(cost) * (10_000 + markup) / 10_000)
    )
    assert c.cost_pico == cost
    _all_int(c)


@given(
    st.sampled_from([c for c in SupplierClass if c is not SupplierClass.MINER]),
    st.none() | retail_rows(),
    amounts,
    usages(),
    sources,
)
def test_free_bill_is_always_zero(cls, retail, cost, usage, source):
    c = compute_charge(route(cls), usage, Cost(cost, source), retail, PayTier.FREE, CFG)
    assert c.bill_pico == 0 and c.miner_earn_pico == 0
    assert c.cost_pico == cost
    assert c.policy == "free"
    assert c.estimated is (source is CostSource.ESTIMATED)
    _all_int(c)


@given(amounts, usages(), paying, st.none() | retail_rows())
def test_legacy_margin_1_4_is_exact_ceil(cost, usage, tier, retail):
    cfg = PricingConfig.from_env({"FUGAL_BILL_MARGIN": "1.4"})
    c = compute_charge(
        route(SupplierClass.AGGREGATOR), usage, Cost(cost, CostSource.REPORTED), retail, tier, cfg
    )
    assert c.policy == "legacy_margin"
    assert c.bill_pico == math.ceil(Fraction(cost) * Fraction(14, 10))
    assert c.miner_earn_pico == 0 and c.cost_pico == cost
    _all_int(c)


@given(rates, rates, rates, usages(), discounts)
def test_cached_tokens_at_cached_rate_when_set(i, o, cached, usage, d):
    retail = make_price_row("retail/c", i, o, cached)
    r = miner_route(retail, d)
    row = r.price
    want = (
        (usage.input_tokens - usage.cached_tokens) * row.in_pico
        + usage.cached_tokens * row.cached_in_pico
        + usage.output_tokens * row.out_pico
    )
    c = compute_charge(r, usage, Cost(want, CostSource.PRICED), retail, PayTier.PAID, CFG)
    assert c.miner_earn_pico == want
    # retail cap uses the retail's own cached rate
    retail_want = (
        (usage.input_tokens - usage.cached_tokens) * i
        + usage.cached_tokens * cached
        + usage.output_tokens * o
    )
    huge = compute_charge(
        route(SupplierClass.RESELLER),
        usage,
        Cost(10**30, CostSource.PRICED),
        retail,
        PayTier.PAID,
        CFG,
    )
    assert huge.bill_pico == retail_want


@given(rates, rates, usages(), discounts)
def test_cached_tokens_at_input_rate_when_unset(i, o, usage, d):
    retail = make_price_row("retail/n", i, o, None)
    r = miner_route(retail, d)
    row = r.price
    want = usage.input_tokens * row.in_pico + usage.output_tokens * row.out_pico
    c = compute_charge(r, usage, Cost(want, CostSource.PRICED), retail, PayTier.PAID, CFG)
    assert c.miner_earn_pico == want
    huge = compute_charge(
        route(SupplierClass.RESELLER),
        usage,
        Cost(10**30, CostSource.PRICED),
        retail,
        PayTier.PAID,
        CFG,
    )
    assert huge.bill_pico == usage.input_tokens * i + usage.output_tokens * o


# --------------------------------------------------------------------------- examples


def test_default_policy_per_class():
    assert CFG.policy_for(SupplierClass.AGGREGATOR) is Policy.LEGACY_MARGIN
    for cls in (
        SupplierClass.RESELLER,
        SupplierClass.MAKER,
        SupplierClass.CLOUD,
        SupplierClass.ATTESTED_HOST,
        SupplierClass.MINER,
    ):
        assert CFG.policy_for(cls) is Policy.MARKET
    assert CFG.margin_milli == DEFAULT_MARGIN_MILLI == 1400
    assert CFG.markup_bp == DEFAULT_MARKUP_BP == 500


def test_market_worked_example():
    retail = make_price_row("retail/x", 3_000_000, 15_000_000)
    usage = Usage(input_tokens=1000, output_tokens=100)
    # cost $0.001 -> 1e9 pico; 5% markup -> 1.05e9; retail = 3e9 + 1.5e9 = 4.5e9
    c = compute_charge(
        route(SupplierClass.RESELLER),
        usage,
        Cost(10**9, CostSource.PRICED),
        retail,
        PayTier.PAID,
        CFG,
    )
    assert c == Charge(
        cost_pico=10**9,
        bill_pico=1_050_000_000,
        policy="market",
        official_pico=4_500_000_000,
        markup_bp=500,
    )
    # cost above retail: bill capped at retail (we take the loss, the buyer never pays more)
    c = compute_charge(
        route(SupplierClass.RESELLER),
        usage,
        Cost(10**10, CostSource.PRICED),
        retail,
        PayTier.PAID,
        CFG,
    )
    assert c.bill_pico == 4_500_000_000


def test_legacy_rounds_up():
    c = compute_charge(
        route(SupplierClass.AGGREGATOR),
        Usage(),
        Cost(1, CostSource.REPORTED),
        None,
        PayTier.PAID,
        CFG,
    )
    assert c.bill_pico == 2  # ceil(1.4)


def test_market_without_retail_raises():
    with pytest.raises(PricingError, match="official price"):
        compute_charge(
            route(SupplierClass.RESELLER),
            Usage(),
            Cost(1, CostSource.PRICED),
            None,
            PayTier.PAID,
            CFG,
        )


def test_free_tier_on_miner_raises():
    retail = make_price_row("retail/x", 10, 10)
    r = miner_route(retail, 100)
    with pytest.raises(PricingError, match="free-tier"):
        compute_charge(r, Usage(), Cost(0, CostSource.PRICED), retail, PayTier.FREE, CFG)


def test_miner_cost_must_equal_earning():
    retail = make_price_row("retail/x", 10, 10)
    r = miner_route(retail, 100)
    usage = Usage(input_tokens=10, output_tokens=10)
    with pytest.raises(PricingError, match="cost"):
        compute_charge(r, usage, Cost(0, CostSource.PRICED), retail, PayTier.PAID, CFG)


def test_miner_priced_above_retail_raises():
    retail = make_price_row("retail/x", 10, 10)
    r = route(SupplierClass.MINER, make_price_row("retail/x2", 11, 10), CostSource.PRICED)
    with pytest.raises(PricingError, match="above retail"):
        compute_charge(
            r, Usage(input_tokens=1), Cost(11, CostSource.PRICED), retail, PayTier.PAID, CFG
        )


def test_miner_cached_rate_above_retail_raises():
    retail = make_price_row("retail/x", 10, 10, 1)  # retail cached is cheap
    r = route(SupplierClass.MINER, make_price_row("m", 10, 10, None), CostSource.PRICED)
    with pytest.raises(PricingError, match="above retail"):
        compute_charge(r, Usage(), Cost(0, CostSource.PRICED), retail, PayTier.PAID, CFG)


def test_estimated_passes_through():
    c = compute_charge(
        route(SupplierClass.AGGREGATOR),
        Usage(),
        Cost(100, CostSource.ESTIMATED),
        None,
        PayTier.PAID,
        CFG,
    )
    assert c.estimated and c.bill_pico == 140


def test_policy_is_configurable_per_class():
    cfg = PricingConfig.from_env(
        {"FUGAL_PRICING_POLICY": "aggregator=market, reseller=legacy_margin"}
    )
    retail = make_price_row("retail/x", 1000, 1000)
    usage = Usage(input_tokens=1)
    a = compute_charge(
        route(SupplierClass.AGGREGATOR),
        usage,
        Cost(100, CostSource.REPORTED),
        retail,
        PayTier.PAID,
        cfg,
    )
    assert a.policy == "market" and a.bill_pico == 105
    r = compute_charge(
        route(SupplierClass.RESELLER), usage, Cost(100, CostSource.PRICED), None, PayTier.PAID, cfg
    )
    assert r.policy == "legacy_margin" and r.bill_pico == 140


@pytest.mark.parametrize(
    "bad",
    ["miner=legacy_margin", "aggregator=free", "nope=market", "aggregator", "aggregator=cheap"],
)
def test_bad_policy_overrides_refused(bad):
    with pytest.raises(PricingError):
        PricingConfig.from_env({"FUGAL_PRICING_POLICY": bad})


@pytest.mark.parametrize(
    "text,milli",
    [("1.4", 1400), ("1", 1000), ("1.45", 1450), ("2.125", 2125), (" 1.4 ", 1400), ("10", 10_000)],
)
def test_parse_margin(text, milli):
    assert parse_margin(text) == milli


@pytest.mark.parametrize("bad", ["1.4567", "abc", "0.9", "-1.4", "1e0", "", "1.", ".5", "1,4"])
def test_parse_margin_refuses(bad):
    with pytest.raises(PricingError):
        parse_margin(bad)


def test_from_env_defaults_and_overrides():
    assert PricingConfig.from_env({}) == PricingConfig()
    cfg = PricingConfig.from_env({"FUGAL_BILL_MARGIN": "1.25", "FUGAL_BILL_MARKUP_BP": "750"})
    assert cfg.margin_milli == 1250 and cfg.markup_bp == 750
    with pytest.raises(PricingError):
        PricingConfig.from_env({"FUGAL_BILL_MARKUP_BP": "5.5"})


def test_from_env_reads_os_environ(monkeypatch):
    monkeypatch.setenv("FUGAL_BILL_MARGIN", "1.3")
    monkeypatch.delenv("FUGAL_BILL_MARKUP_BP", raising=False)
    monkeypatch.delenv("FUGAL_PRICING_POLICY", raising=False)
    assert PricingConfig.from_env().margin_milli == 1300


@pytest.mark.parametrize("bad", [-1, 1.4, True])
def test_bad_cost_refused(bad):
    with pytest.raises(PricingError):
        compute_charge(
            route(SupplierClass.AGGREGATOR),
            Usage(),
            Cost(bad, CostSource.REPORTED),
            None,
            PayTier.PAID,
            CFG,
        )


def test_config_refuses_bad_numbers():
    with pytest.raises(PricingError):
        PricingConfig(margin_milli=999)
    with pytest.raises(PricingError):
        PricingConfig(markup_bp=-1)
