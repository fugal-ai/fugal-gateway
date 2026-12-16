"""Selection across many suppliers for one named model: the cheapest eligible route for the
buyer's mode wins, unhealthy routes and failing suppliers are skipped, the rest are the
fallbacks in price order, and per-class markups order routes as the bill will charge."""

from __future__ import annotations

from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.types import SelectionInput, SupplierClass, TrustTier
from fugal_gateway.selection import DefaultSelector, HealthRegistry

from .helpers import RETAIL, FakeSupplier, named, route

C = SupplierClass


class NoParity:
    def eligible(self, entry_request_sha256, route_id):
        return None


NO_PARITY_FOR_TESTS = NoParity()
RETAIL_BIG = RETAIL.__class__(in_pico=2_000_000, out_pico=10_000_000, row_id="retail-big")


def suppliers():
    return [
        FakeSupplier(
            "maker",
            C.MAKER,
            [route("maker", "maker", C.MAKER, in_pico=1_000_000, out_pico=8_000_000)],
        ),
        FakeSupplier(
            "cloud",
            C.CLOUD,
            [route("cloud", "cloud", C.CLOUD, in_pico=900_000, out_pico=7_500_000)],
        ),
        FakeSupplier(
            "host", C.HOST, [route("host", "host", C.HOST, in_pico=800_000, out_pico=6_000_000)]
        ),
        FakeSupplier(
            "res",
            C.RESELLER,
            [route("res", "res", C.RESELLER, in_pico=500_000, out_pico=4_000_000)],
        ),
        FakeSupplier(
            "mkt",
            C.MARKETPLACE,
            [route("mkt", "mkt", C.MARKETPLACE, in_pico=450_000, out_pico=3_800_000)],
        ),
        FakeSupplier(
            "miner",
            C.MINER,
            [
                route(
                    "m-maker", "miner", C.MINER, in_pico=700_000, out_pico=5_500_000, worker_id="w1"
                ),
                route(
                    "m-res",
                    "miner",
                    C.MINER,
                    in_pico=400_000,
                    out_pico=3_000_000,
                    worker_id="w2",
                    hotkey="5" + "C" * 47,
                    upstream_class=C.RESELLER,
                ),
            ],
        ),
        FakeSupplier("openrouter", C.AGGREGATOR, [route("or", "openrouter", C.AGGREGATOR)]),
    ]


def ids(routes):
    return [r.route_id for r in routes]


def select(tier, health=None, pricing=None, sups=None):
    sel = DefaultSelector(
        sups or suppliers(), NO_PARITY_FOR_TESTS, health or HealthRegistry(), pricing=pricing
    )
    return ids(sel.select(SelectionInput(product=named(retail=RETAIL_BIG), pick=None, tier=tier)))


def test_direct_only_gets_the_cheapest_direct_route_and_never_resold_supply():
    assert select(TrustTier.DIRECT) == ["m-maker", "host", "cloud", "maker", "or"]


def test_best_price_gets_the_cheapest_of_everything():
    assert select(TrustTier.ALL) == [
        "m-res",
        "mkt",
        "res",
        "m-maker",
        "host",
        "cloud",
        "maker",
        "or",
    ]


def test_an_open_route_circuit_and_a_failing_supplier_are_skipped_and_fall_back_in_order():
    h = HealthRegistry()
    h.mark_down("m-maker")
    h.mark_supplier_down("host")
    # The fallbacks (tried only before the first byte) are the rest, cheapest first.
    assert select(TrustTier.DIRECT, h) == ["cloud", "maker", "or"]
    # The pinned aggregator is never behind the supplier circuit.
    h.mark_supplier_down("openrouter")
    assert select(TrustTier.DIRECT, h)[-1] == "or"


def test_a_supplier_circuit_opens_after_failures_on_any_of_its_routes_and_half_opens():
    now = [0.0]
    h = HealthRegistry(clock=lambda: now[0], supplier_failure_threshold=3, cooldown_s=30)
    for _ in range(2):
        h.mark_supplier_failure("cloud")
    assert h.supplier_healthy("cloud")
    h.mark_supplier_failure("cloud")
    assert not h.supplier_healthy("cloud") and h.marks()["suppliers_open"] == ["cloud"]
    assert "cloud" not in select(TrustTier.DIRECT, h)
    now[0] = 31
    assert h.supplier_healthy("cloud")  # half-open: offered again
    h.mark_supplier_success("cloud")
    assert h.marks()["suppliers_open"] == []


def test_the_order_key_uses_the_markup_the_bill_will_use():
    sups = [
        FakeSupplier(
            "maker",
            C.MAKER,
            [route("maker", "maker", C.MAKER, in_pico=1_000_000, out_pico=6_000_000)],
        ),
        FakeSupplier(
            "host", C.HOST, [route("host", "host", C.HOST, in_pico=980_000, out_pico=5_900_000)]
        ),
    ]
    assert select(TrustTier.DIRECT, sups=sups) == ["host", "maker"]  # both +5%
    zero_makers = PricingConfig(markup_bp_by_class={C.MAKER: 0})
    assert select(TrustTier.DIRECT, sups=sups, pricing=zero_makers) == ["maker", "host"]


def test_the_same_inputs_give_the_same_order_every_time():
    orders = {tuple(select(TrustTier.ALL)) for _ in range(50)}
    assert len(orders) == 1
