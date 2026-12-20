"""Rule 2 of tokenomics v8, the demand fee (``billing.demand_fee`` and its use in
``billing.pricing.compute_charge``): buyer = cost + floor(ceiling x u x (official - cost)).

Pinned here: the fee is never negative and never lifts a bill above the official price,
for every policy and route kind; u = 0 is today's bill exactly; ordering survives every u;
the stake and free tiers never pay it; the card share is the identity at 0 and never
passes the official price; the miner's earning never includes the fee."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fugal_gateway.billing import demand_fee as F
from fugal_gateway.billing.pricing import (
    Policy,
    PricingConfig,
    PricingError,
    capped_miner_charge,
    compute_charge,
)
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import MoneyError, Usage, apply_markup, price
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)

PPB = F.PPB
amounts = st.integers(min_value=0, max_value=10**15)
u_values = st.integers(min_value=0, max_value=PPB)
ceilings = st.integers(min_value=0, max_value=9_999)
card_fees = st.integers(min_value=0, max_value=9_999)
rates = st.integers(min_value=0, max_value=10**8)
markups = st.integers(min_value=0, max_value=50_000)
ALL_CLASSES = [
    SupplierClass.AGGREGATOR,
    SupplierClass.RESELLER,
    SupplierClass.MAKER,
    SupplierClass.CLOUD,
    SupplierClass.HOST,
    SupplierClass.ATTESTED_HOST,
    SupplierClass.MARKETPLACE,
    SupplierClass.MINER,
]


@st.composite
def usages(draw):
    inp = draw(st.integers(min_value=0, max_value=10**7))
    return Usage(
        input_tokens=inp,
        output_tokens=draw(st.integers(min_value=0, max_value=10**7)),
        cached_tokens=draw(st.integers(min_value=0, max_value=inp)),
    )


def route(cls, row=None, source=CostSource.REPORTED):
    return SupplierRoute(
        route_id=f"{cls}:t",
        supplier_id=str(cls),
        cls=cls,
        product_id="x/t",
        upstream_model="x/t",
        cost_source=source,
        price=row,
        miner_hotkey="5Hotkey" if cls is SupplierClass.MINER else None,
        worker_id="w1" if cls is SupplierClass.MINER else None,
    )


RETAIL = make_price_row("retail/t", 1_250_000, 10_000_000, 125_000)
USAGE = Usage(input_tokens=1200, output_tokens=500, cached_tokens=200)
OFFICIAL = price(RETAIL, USAGE)


# --------------------------------------------------------------------------- the formula


@given(amounts, st.none() | amounts, u_values, ceilings)
def test_the_fee_is_never_negative_and_never_passes_the_official_price(cost, official, u, k):
    fee = F.fee_pico(cost, official, u, k)
    assert type(fee) is int and fee >= 0
    if official is None or cost >= official:
        assert fee == 0
    else:
        assert cost + fee <= official
        # The exact floor of the rule, in integers.
        assert fee == (official - cost) * k * u // (10_000 * PPB)


@given(amounts, st.none() | amounts, ceilings, card_fees, st.booleans())
def test_u_zero_and_no_card_share_is_the_identity(cost, official, k, c, card):
    assert F.buyer_pico(cost, official, u_ppb=0, ceiling_bps=k, card_fee_bps=0) == cost
    # A card share without card funding changes nothing either.
    assert F.buyer_pico(cost, official, u_ppb=0, ceiling_bps=k, card_fee_bps=c) == cost


def test_the_rule_at_full_demand_is_half_the_gap():
    assert F.fee_pico(60, 100, PPB, 5_000) == 20
    assert F.fee_pico(61, 100, PPB, 5_000) == 19  # 19.5 rounded down
    assert F.fee_pico(100, 100, PPB, 5_000) == 0  # capped: no gap
    assert F.fee_pico(120, 100, PPB, 5_000) == 0  # above list (subsidized, legacy margin)
    assert F.fee_pico(60, None, PPB, 5_000) == 0  # no official price
    assert F.fee_pico(60, 100, PPB // 2, 5_000) == 10


@given(
    st.integers(min_value=0, max_value=10**12),
    st.integers(min_value=0, max_value=10**12),
    st.integers(min_value=0, max_value=10**12),
    u_values,
    st.integers(min_value=0, max_value=5_000),
)
def test_ordering_survives_every_u(a, b, official, u, k):
    """miner_base < fugal_base => buyer(miner) <= buyer(fugal), both billed against one
    official price; strictly whenever the gap is two picodollars or more (k <= 1/2)."""
    lo, hi = sorted((a, b))
    buy_lo = F.buyer_pico(lo, official, u_ppb=u, ceiling_bps=k)
    buy_hi = F.buyer_pico(hi, official, u_ppb=u, ceiling_bps=k)
    assert buy_lo <= buy_hi
    if hi - lo >= 2:
        assert buy_lo < buy_hi


def test_a_one_picodollar_gap_can_tie_and_that_is_the_only_tie():
    # official 10, k u = 1/2: f(8) = 8 + 1 = 9, f(9) = 9 + 0 = 9.
    assert F.buyer_pico(8, 10, u_ppb=PPB, ceiling_bps=5_000) == 9
    assert F.buyer_pico(9, 10, u_ppb=PPB, ceiling_bps=5_000) == 9


@given(amounts, st.none() | amounts, st.integers(min_value=1, max_value=9_999))
def test_the_card_share_never_passes_the_official_price_and_never_lowers_a_bill(cost, off, c):
    got = F.card_cost(cost, off, c)
    assert got >= cost
    if off is not None:
        assert got <= max(cost, off)
    if off is None or cost < off:
        # ceil(cost / (1 - c)), held at the official price.
        raised = -(-cost * 10_000 // (10_000 - c))
        assert got == (raised if off is None else min(off, raised))


def test_the_card_share_as_specified():
    assert F.card_cost(9_700, 20_000, 300) == 10_000  # 9700 / 0.97
    assert F.card_cost(9_701, 20_000, 300) == 10_002  # 10001.03..., rounded up
    assert F.card_cost(9_700, 9_900, 300) == 9_900  # held at the official price
    assert F.card_cost(9_950, 9_900, 300) == 9_950  # already above: left as it is
    assert F.card_cost(9_700, None, 300) == 10_000
    assert F.card_cost(9_700, 20_000, 0) == 9_700


def test_settings_out_of_range_are_refused():
    for bad in (-1, 10_000, True, 1.5):
        with pytest.raises(MoneyError):
            F.check_bps(bad, "x")
    for bad in (-1, PPB + 1, False):
        with pytest.raises(MoneyError):
            F.check_u_ppb(bad)
    with pytest.raises(PricingError):
        PricingConfig(fee_ceiling_bps=10_000)
    with pytest.raises(PricingError):
        PricingConfig(card_fee_bps=-5)
    cfg = PricingConfig.from_env({"FUGAL_FEE_CEILING_BPS": "4000", "FUGAL_CARD_FEE_BPS": "290"})
    assert (cfg.fee_ceiling_bps, cfg.card_fee_bps) == (4_000, 290)
    assert (PricingConfig.from_env({}).fee_ceiling_bps, PricingConfig().card_fee_bps) == (5_000, 0)
    with pytest.raises(PricingError):
        PricingConfig.from_env({"FUGAL_FEE_CEILING_BPS": "-1"})


# --------------------------------------------------------------------------- compute_charge


def _priced(cls, cost_row, usage):
    return route(cls, cost_row, CostSource.PRICED), Cost(price(cost_row, usage), CostSource.PRICED)


@settings(max_examples=300)
@given(
    st.sampled_from(ALL_CLASSES),
    st.sampled_from(["market", "legacy_margin"]),
    rates,
    rates,
    usages(),
    u_values,
    ceilings,
    markups,
    st.booleans(),
    card_fees,
)
def test_every_policy_and_route_kind_never_negative_never_above_official(
    cls, policy, cin, cout, usage, u, k, markup, card, c
):
    """For every class and policy (market; legacy margin for any non-miner class), a paid
    bill with the fee is at least the fee-free bill and never above max(fee-free bill,
    official price): the fee only ever fills part of the gap to the official price."""
    if cls is SupplierClass.MINER:
        policy = "market"
        cin, cout = min(cin, RETAIL.in_pico), min(cout, RETAIL.out_pico)
        row = make_price_row("miner/t", cin, cout, min(cin, RETAIL.cached_in_pico))
    else:
        row = make_price_row("cost/t", cin, cout)
    overrides = {} if cls is SupplierClass.MINER else {cls: Policy(policy)}
    base_cfg = PricingConfig(markup_bp=markup, policy_by_class=overrides)
    cfg = PricingConfig(
        markup_bp=markup, policy_by_class=overrides, fee_ceiling_bps=k, card_fee_bps=c
    )
    r, cost = _priced(cls, row, usage)
    base = compute_charge(r, usage, cost, RETAIL, PayTier.PAID, base_cfg)
    got = compute_charge(
        r, usage, cost, RETAIL, PayTier.PAID, cfg, demand_u_ppb=u, card_funded=card
    )
    assert got.bill_pico >= base.bill_pico
    official = base.official_pico
    assert official is not None
    assert got.bill_pico <= max(base.bill_pico, official)
    if base.bill_pico <= official:
        assert got.bill_pico <= official
    # Exactly the rule on the fee-free bill.
    expect = F.buyer_pico(
        base.bill_pico, official, u_ppb=u, ceiling_bps=k, card_fee_bps=c, card_funded=card
    )
    assert got.bill_pico == expect
    # Nothing else moves: the earning, the cost, the policy name, the cap flag.
    assert got.miner_earn_pico == base.miner_earn_pico
    assert (got.cost_pico, got.policy, got.capped, got.markup_bp) == (
        base.cost_pico,
        base.policy,
        base.capped,
        base.markup_bp,
    )
    assert got.miner_earn_pico <= got.bill_pico


@given(usages(), st.integers(min_value=0, max_value=9990), markups)
def test_u_zero_is_todays_bill_exactly_on_every_tier(usage, discount, markup):
    cfg = PricingConfig(markup_bp=markup)
    miner = route(SupplierClass.MINER, RETAIL.discounted(discount), CostSource.PRICED)
    cost = Cost(price(miner.price, usage), CostSource.PRICED)
    for tier in (PayTier.PAID, PayTier.STAKE):
        today = compute_charge(miner, usage, cost, RETAIL, tier, cfg)
        assert compute_charge(miner, usage, cost, RETAIL, tier, cfg, demand_u_ppb=0) == today
        assert (
            compute_charge(miner, usage, cost, RETAIL, tier, cfg, demand_u_ppb=0, card_funded=True)
            == today
        )


@given(u_values, st.integers(min_value=0, max_value=9990))
def test_the_stake_tier_never_pays_the_fee(u, discount):
    """One price per request (Deviation 8): any allowance, the miner's base bill."""
    miner = route(SupplierClass.MINER, RETAIL.discounted(discount), CostSource.PRICED)
    earn = price(miner.price, USAGE)
    cost = Cost(earn, CostSource.PRICED)
    cfg = PricingConfig(card_fee_bps=500)
    stake = compute_charge(
        miner, USAGE, cost, RETAIL, PayTier.STAKE, cfg, demand_u_ppb=u, card_funded=True
    )
    assert stake.bill_pico == min(OFFICIAL, apply_markup(earn, cfg.markup_for(miner.cls)))
    assert stake.miner_earn_pico == earn


def test_the_free_tier_never_pays_the_fee():
    maker = route(SupplierClass.MAKER, make_price_row("cost/m", 100_000, 400_000))
    cost = Cost(price(maker.price, USAGE), CostSource.PRICED)
    got = compute_charge(
        maker, USAGE, cost, RETAIL, PayTier.FREE, PricingConfig(), demand_u_ppb=PPB
    )
    assert got.bill_pico == 0 and got.policy == "free"


def test_a_miner_route_at_full_demand_bills_the_fee_and_earns_the_same():
    miner = route(SupplierClass.MINER, RETAIL.discounted(6_000), CostSource.PRICED)
    earn = price(miner.price, USAGE)
    cfg = PricingConfig(policy_by_class={}, markup_bp_by_class={SupplierClass.MINER: 0})
    cost = Cost(earn, CostSource.PRICED)
    base = compute_charge(miner, USAGE, cost, RETAIL, PayTier.PAID, cfg)
    full = compute_charge(miner, USAGE, cost, RETAIL, PayTier.PAID, cfg, demand_u_ppb=PPB)
    assert base.bill_pico == earn  # miner markup 0, as in production
    assert full.bill_pico == earn + (OFFICIAL - earn) // 2
    assert full.miner_earn_pico == base.miner_earn_pico == earn


def test_a_hotkey_request_pays_the_fee_but_not_the_card_share():
    maker = route(SupplierClass.MAKER, make_price_row("cost/m", 100_000, 400_000))
    cost = Cost(price(maker.price, USAGE), CostSource.PRICED)
    cfg = PricingConfig(card_fee_bps=300)
    base = compute_charge(maker, USAGE, cost, RETAIL, PayTier.PAID, cfg).bill_pico
    hotkey = compute_charge(
        maker, USAGE, cost, RETAIL, PayTier.PAID, cfg, demand_u_ppb=PPB, card_funded=False
    ).bill_pico
    card = compute_charge(
        maker, USAGE, cost, RETAIL, PayTier.PAID, cfg, demand_u_ppb=PPB, card_funded=True
    ).bill_pico
    assert hotkey == base + (OFFICIAL - base) // 2
    with_card = F.card_cost(base, OFFICIAL, 300)
    assert card == with_card + (OFFICIAL - with_card) // 2
    assert base < hotkey < card <= OFFICIAL


def test_the_capped_miner_charge_takes_the_fee_on_its_capped_bill():
    above = route(
        SupplierClass.MINER, make_price_row("miner/up", 2_000_000, 1_000_000), CostSource.PRICED
    )
    cfg = PricingConfig()
    base = capped_miner_charge(above, USAGE, RETAIL, cfg)
    full = capped_miner_charge(above, USAGE, RETAIL, cfg, demand_u_ppb=PPB)
    stake = capped_miner_charge(above, USAGE, RETAIL, cfg, pay_tier=PayTier.STAKE, demand_u_ppb=PPB)
    official = price(RETAIL, USAGE)
    assert base.bill_pico <= full.bill_pico <= official
    assert full.bill_pico == base.bill_pico + (official - base.bill_pico) // 2
    assert stake == base
    assert full.miner_earn_pico == base.miner_earn_pico <= base.bill_pico


@given(u_values)
def test_a_route_already_at_the_official_price_gets_no_fee(u):
    dear = route(SupplierClass.MAKER, RETAIL)  # cost = list: + 5% is capped at list
    cost = Cost(price(RETAIL, USAGE), CostSource.PRICED)
    got = compute_charge(dear, USAGE, cost, RETAIL, PayTier.PAID, PricingConfig(), demand_u_ppb=u)
    assert got.bill_pico == OFFICIAL and got.capped


@given(u_values)
def test_a_subsidized_route_above_list_gets_no_fee(u):
    above = route(SupplierClass.MAKER, make_price_row("cost/above", 3_000_000, 20_000_000))
    cost = Cost(price(above.price, USAGE), CostSource.PRICED)
    got = compute_charge(above, USAGE, cost, RETAIL, PayTier.PAID, PricingConfig(), demand_u_ppb=u)
    assert got.bill_pico == OFFICIAL  # capped, never more


@given(u_values)
def test_an_uncapped_legacy_margin_bill_above_list_gets_no_fee(u):
    agg = route(SupplierClass.AGGREGATOR)
    cost = Cost(OFFICIAL, CostSource.REPORTED)  # x 1.4 is above the official price
    base = compute_charge(agg, USAGE, cost, RETAIL, PayTier.PAID, PricingConfig())
    got = compute_charge(agg, USAGE, cost, RETAIL, PayTier.PAID, PricingConfig(), demand_u_ppb=u)
    assert got.bill_pico == base.bill_pico > OFFICIAL


# --------------------------------------------------------------------------- reservation


@given(u_values, st.booleans(), card_fees, usages())
def test_the_reservation_covers_the_bill_with_the_fee_at_the_frozen_u(u, card, c, usage):
    """``exposure.worst_case`` at the request's u (and card funding) is the bill a priced
    Fugal route charges for that usage, fee included; a miner route stays reserved at the
    official price, which no bill passes."""
    from fugal_gateway.billing.exposure import worst_case

    cfg = PricingConfig(card_fee_bps=c)
    maker = route(
        SupplierClass.MAKER, make_price_row("cost/m", 400_000, 3_000_000), CostSource.PRICED
    )
    miner = route(SupplierClass.MINER, RETAIL.discounted(7_000), CostSource.PRICED)
    _, worst = worst_case([maker], RETAIL, usage, cfg, demand_u_ppb=u, card_funded=card)
    cost = Cost(price(maker.price, usage), CostSource.PRICED)
    bill = compute_charge(
        maker, usage, cost, RETAIL, PayTier.PAID, cfg, demand_u_ppb=u, card_funded=card
    ).bill_pico
    assert worst == bill
    _, fee_free = worst_case([maker], RETAIL, usage, cfg)
    assert fee_free <= worst <= max(fee_free, price(RETAIL, usage))
    _, m_worst = worst_case([miner], RETAIL, usage, cfg, demand_u_ppb=u, card_funded=card)
    earn = Cost(price(miner.price, usage), CostSource.PRICED)
    m_bill = compute_charge(
        miner, usage, earn, RETAIL, PayTier.PAID, cfg, demand_u_ppb=u, card_funded=card
    ).bill_pico
    assert m_worst == price(RETAIL, usage) >= m_bill
