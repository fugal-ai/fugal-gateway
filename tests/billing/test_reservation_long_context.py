"""Security review 2026-12-16: a reservation covers the bill a route can reach.

A supplier route whose own price row has long-context rates is billed at those rates above
its threshold (``suppliers.base.compute_cost`` uses ``price_for_size``). The reservation
(``billing.exposure.worst_case``) must price the route the same way, or an admitted request
can be billed more than was held for it."""

from __future__ import annotations

import pytest

from fugal_gateway.billing.exposure import worst_case
from fugal_gateway.billing.pricing import Policy, PricingConfig, compute_charge
from fugal_gateway.catalog import make_price_row
from fugal_gateway.catalog.prices import with_extras
from fugal_gateway.contracts.money import LongContext, PriceRow, Usage, price_for_size
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)

MARKET = PricingConfig(
    policy_by_class={c: Policy.MARKET for c in SupplierClass if c is not SupplierClass.MINER}
)
THRESHOLD = 1_000


def lc_row(row_id: str, base_in: int, base_out: int, lc_in: int, lc_out: int) -> PriceRow:
    return with_extras(
        make_price_row(row_id, base_in, base_out),
        long_context=LongContext(THRESHOLD, PriceRow(in_pico=lc_in, out_pico=lc_out)),
    )


# The official (retail) price and the supplier's own row: both double above the threshold.
RETAIL = lc_row("retail/x", 2_000_000, 10_000_000, 4_000_000, 20_000_000)
SUPPLIER = lc_row("supplier/x", 1_500_000, 8_000_000, 3_000_000, 16_000_000)


def route(cls=SupplierClass.AGGREGATOR, price=SUPPLIER, rid="r") -> SupplierRoute:
    return SupplierRoute(
        route_id=rid,
        supplier_id="s",
        cls=cls,
        product_id="m",
        upstream_model="m",
        cost_source=CostSource.PRICED,
        price=price,
        miner_hotkey="5Hk" if cls is SupplierClass.MINER else None,
    )


@pytest.mark.parametrize("n_in", [10, THRESHOLD, THRESHOLD + 1, 50_000])
@pytest.mark.parametrize("cls", [SupplierClass.AGGREGATOR, SupplierClass.MARKETPLACE])
def test_the_reservation_covers_the_bill_at_the_routes_own_long_context_rates(n_in, cls):
    usage = Usage(input_tokens=n_in, output_tokens=2_000)
    retail = RETAIL.for_input(n_in)  # what ``Plan.reserve_rates`` passes
    r = route(cls)
    worst_cost, worst_bill = worst_case([r], retail, usage, MARKET)
    cost = price_for_size(SUPPLIER, usage)
    real = compute_charge(r, usage, Cost(cost, CostSource.PRICED), retail, PayTier.PAID, MARKET)
    assert worst_cost == cost
    assert worst_bill >= real.bill_pico


def test_a_miner_route_is_reserved_at_its_long_context_cost():
    usage = Usage(input_tokens=THRESHOLD + 1, output_tokens=100)
    retail = RETAIL.for_input(usage.input_tokens)
    worst_cost, worst_bill = worst_case([route(SupplierClass.MINER)], retail, usage, MARKET)
    assert worst_cost == price_for_size(SUPPLIER, usage)
    assert worst_bill >= worst_cost


# --------------------------------------------------------------------------- settle in full


def _run(kind, tier, reserved_pico):
    """Just what ``Run._held_to_reservation`` reads, for a purchaser's admitted request."""
    from types import SimpleNamespace

    from fugal_gateway.contracts.types import Principal

    anomalies: list[tuple[str, int]] = []
    plan = SimpleNamespace(
        purchased_ever=True,
        pay_tier=tier,
        hold=SimpleNamespace(admitted=True, reserved_pico=reserved_pico),
        principal=Principal(user_id="u", kind=kind),
    )
    gw = SimpleNamespace(note_anomaly=lambda k, n: anomalies.append((k, n)))
    return SimpleNamespace(plan=plan, _billed_pico=0, record={}, gw=gw), anomalies


def _bill(bill_pico):
    from fugal_gateway.contracts.types import Charge
    from fugal_gateway.handlers.charge import Bill

    usage = Usage(input_tokens=1, output_tokens=1)
    return Bill(usage, Cost(bill_pico, CostSource.PRICED), Charge(bill_pico, bill_pico))


@pytest.mark.parametrize(
    "kind,tier",
    [
        ("hotkey", PayTier.PAID),  # a hotkey wallet: settles in full or is refused
        ("supabase", PayTier.STAKE),  # the stake tier: the same
    ],
)
def test_an_all_or_nothing_account_is_billed_at_most_its_reservation(kind, tier):
    """Above the reservation such a settlement would be refused and the answer free; held
    to it, the account pays what was held and the excess is recorded."""
    from types import SimpleNamespace

    from fugal_gateway.contracts.types import PrincipalKind
    from fugal_gateway.handlers.run import Run

    run, anomalies = _run(PrincipalKind(kind), tier, reserved_pico=5_000_000)
    attempt = SimpleNamespace(journal_id="j")
    decision, brake = Run._held_to_reservation(run, attempt, route(), _bill(8_000_000))
    assert decision.charge.bill_pico == 5_000_000
    assert brake == 0
    assert run.record["over_reservation_pico"] == 3_000_000
    assert anomalies == [("bill_over_reservation", 3_000_000)]


def test_a_web_purchaser_on_the_paid_tier_is_unchanged():
    """Its settlement may take the balance below zero by the documented bound; the bill is
    not held."""
    from types import SimpleNamespace

    from fugal_gateway.contracts.types import PrincipalKind
    from fugal_gateway.handlers.run import Run

    run, anomalies = _run(PrincipalKind.SUPABASE, PayTier.PAID, reserved_pico=5_000_000)
    attempt = SimpleNamespace(journal_id="j")
    decision, brake = Run._held_to_reservation(run, attempt, route(), _bill(8_000_000))
    assert decision.charge.bill_pico == 8_000_000
    assert (brake, anomalies) == (0, [])
