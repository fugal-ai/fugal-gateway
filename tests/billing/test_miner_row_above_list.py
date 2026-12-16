"""A served miner answer whose price row is above the list price it is billed against (the
reviewer's case: a router menu price that moved below the catalog's) is never "free and
unpaid": the buyer is charged at most the list price of the usage (what a miner route is
reserved at), the miner earns at most the bill, and the anomaly is recorded."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fugal_gateway.billing.pricing import (
    POLICY_MARKET_CAPPED,
    PricingConfig,
    capped_miner_charge,
)
from fugal_gateway.contracts.money import PriceRow, Usage, price
from fugal_gateway.contracts.types import Cost, CostSource, PayTier, SupplierClass, SupplierRoute
from fugal_gateway.handlers.charge import NOTE_MINER_ROW_ABOVE, Bill, decide
from fugal_gateway.handlers.info import pricing_problems
from fugal_gateway.stream.relay import StreamResult

MINER_ROW = PriceRow(in_pico=1_900_000, out_pico=9_500_000, row_id="cat", sha256="ab" * 32)
MENU_ROW = PriceRow(in_pico=1_750_000, out_pico=8_750_000, row_id="menu/x", sha256="cd" * 32)
USAGE = Usage(input_tokens=2_000, output_tokens=500)


def miner(row=MINER_ROW):
    return SupplierRoute(
        "miner:w:x",
        "miner",
        SupplierClass.MINER,
        "p",
        "m",
        CostSource.PRICED,
        price=row,
        miner_hotkey="5F",
        worker_id="w",
        upstream_class=SupplierClass.MAKER,
    )


def result(route):
    return StreamResult(
        usage=USAGE,
        cost=Cost(price(route.price, USAGE), CostSource.PRICED),
        completed=True,
        accepted=True,
        first_byte_sent=True,
    )


@pytest.mark.parametrize("markup", [0, 500])
def test_the_reviewers_example_is_billed_at_list_and_the_miner_paid_at_most_the_bill(markup):
    cfg = PricingConfig(markup_bp_by_class={SupplierClass.MINER: markup})
    route = miner()
    d = decide(
        route, result(route), retail=MENU_ROW, pay_tier=PayTier.PAID, pricing=cfg, delivered=True
    )
    assert isinstance(d, Bill) and d.note == NOTE_MINER_ROW_ABOVE
    list_pico = price(MENU_ROW, USAGE)  # 3,500,000 + 4,375,000
    earn_full = price(MINER_ROW, USAGE)  # 3,800,000 + 4,750,000
    assert earn_full > list_pico
    assert d.charge.bill_pico == list_pico  # never above the reserved bound
    assert d.charge.miner_earn_pico == list_pico <= d.charge.bill_pico  # never above the bill
    assert d.charge.cost_pico == d.charge.miner_earn_pico
    assert d.charge.policy == POLICY_MARKET_CAPPED


def test_a_row_within_list_is_priced_normally():
    route = miner(PriceRow(in_pico=1_700_000, out_pico=8_000_000, row_id="ok", sha256="ef" * 32))
    d = decide(
        route,
        result(route),
        retail=MENU_ROW,
        pay_tier=PayTier.PAID,
        pricing=PricingConfig(),
        delivered=True,
    )
    assert isinstance(d, Bill) and d.note == "ok" and d.charge.policy == "market"


@given(
    st.integers(0, 10**7),
    st.integers(0, 10**8),
    st.integers(0, 10**7),
    st.integers(0, 10**8),
    st.integers(0, 10**6),
    st.integers(0, 10**5),
    st.sampled_from([0, 1, 500, 5000]),
)
def test_capped_charge_bounds(mi, mo, ri, ro, tin, tout, markup):
    usage = Usage(input_tokens=tin, output_tokens=tout)
    route = miner(PriceRow(in_pico=mi, out_pico=mo))
    retail = PriceRow(in_pico=ri, out_pico=ro)
    c = capped_miner_charge(route, usage, retail, PricingConfig(markup_bp=markup))
    assert c.bill_pico <= price(retail, usage)
    assert c.miner_earn_pico <= c.bill_pico and c.miner_earn_pico <= price(route.price, usage)


def test_the_anomaly_is_a_health_problem():
    class Stats:
        anomalies = {NOTE_MINER_ROW_ABOVE: 1}

    class GW:
        stats = Stats()

    (sentence,) = pricing_problems(GW())
    assert "above the list price" in sentence
