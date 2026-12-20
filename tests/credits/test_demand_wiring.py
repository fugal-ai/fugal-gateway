"""Rule 2's demand fee where it meets the rest of the gateway: the public feed's two fields,
the switch and its start-up problems, the burn's base (bills carry the fee), and route
ordering (the fee never changes which route serves)."""

from __future__ import annotations

import json
import random
from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fugal_gateway.billing.demand_fee import PPB, buyer_pico
from fugal_gateway.billing.pricing import PricingConfig, compute_charge
from fugal_gateway.catalog import make_price_row
from fugal_gateway.config import ConfigError, CreditsConfig, DemandFeeConfig
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    Product,
    ProductKind,
    SelectionInput,
    SupplierClass,
    SupplierRoute,
    TrustTier,
)
from fugal_gateway.credits import burn as B
from fugal_gateway.credits import feed as F
from fugal_gateway.selection import DefaultSelector, HealthRegistry
from tests.credits.test_burn import WINDOW, settlement
from tests.credits.test_feed import NO_BURN, NOW, day_record, tao, writer

# --------------------------------------------------------------------------- the feed


def test_the_feed_fields_are_null_with_the_fee_off():
    doc = F.build_document(day_record(), tao(), NO_BURN, written_at=NOW)
    assert doc["buyers_pool_usage_u"] is None and doc["demand_fee_share"] is None


@pytest.mark.parametrize(
    "u, ceiling, usage, share",
    [
        (0, 5_000, "0.000000000", "0.000000000"),
        (PPB // 4, 5_000, "0.250000000", "0.125000000"),
        (PPB, 5_000, "1.000000000", "0.500000000"),
        (123_456_789, 5_000, "0.123456789", "0.061728394"),  # rounded down
        (PPB, 4_000, "1.000000000", "0.400000000"),
    ],
)
def test_the_feed_fields_with_the_fee_on(u, ceiling, usage, share):
    doc = F.build_document(
        day_record(), tao(), NO_BURN, written_at=NOW, demand_u_ppb=u, fee_ceiling_bps=ceiling
    )
    assert (doc["buyers_pool_usage_u"], doc["demand_fee_share"]) == (usage, share)
    F.check_document(doc)  # the serving side reads it


def test_the_writer_takes_u_from_the_demand_measure(tmp_path):
    w = writer(tmp_path)
    assert w.run_once()["buyers_pool_usage_u"] is None  # off
    w.demand = lambda: PPB // 2
    doc = w.run_once()
    assert (doc["buyers_pool_usage_u"], doc["demand_fee_share"]) == ("0.500000000", "0.250000000")
    assert json.loads((tmp_path / F.FILENAME).read_bytes()) == doc
    w.demand = lambda: None  # on, nothing computed yet: what serve uses, 0
    assert w.run_once()["buyers_pool_usage_u"] == "0.000000000"


def test_writer_for_reads_the_miner_sides_demand_measure(tmp_path):
    common = dict(
        chain=None,
        lock_day=lambda: None,
        finalizer_state=SimpleNamespace(records=lambda: []),
        finalizer=SimpleNamespace(
            artifact_files=lambda i: None, _clock=SimpleNamespace(epoch_index_for_block=int)
        ),
        miners=SimpleNamespace(state_dir=str(tmp_path)),
    )
    assert F.writer_for(SimpleNamespace(**common, demand=None)).demand is None
    measure = SimpleNamespace(u_ppb=lambda: 42)
    w = F.writer_for(SimpleNamespace(**common, demand=measure), fee_ceiling_bps=4_000)
    assert w.demand() == 42 and w.fee_ceiling_bps == 4_000


# --------------------------------------------------------------------------- the switch

ON = {
    "FUGAL_GATEWAY_DEMAND_FEE": "1",
    "FUGAL_GATEWAY_MINERS": "1",
    "FUGAL_GATEWAY_MINERS_DIR": "/var/lib/fugal-gateway/miners",
}


def test_the_switch_is_off_by_default():
    assert DemandFeeConfig.from_env({}) == DemandFeeConfig()
    assert CreditsConfig.from_env({}).demand.enabled is False
    assert CreditsConfig.from_env({}).any_enabled is False
    for process in ("serve", "control"):
        assert DemandFeeConfig.from_env({}).problems(process) == []


def test_on_it_needs_miner_supply_in_control_and_the_directory_in_serve():
    cfg = DemandFeeConfig.from_env(ON)
    assert (cfg.enabled, cfg.window_epochs) == (True, 140)
    assert cfg.problems("control") == [] and cfg.problems("serve") == []
    no_miners = DemandFeeConfig.from_env({**ON, "FUGAL_GATEWAY_MINERS": "0"})
    (p,) = no_miners.problems("control")
    assert "FUGAL_GATEWAY_MINERS=1" in p and "lock" in p  # it says it opens the store
    assert no_miners.problems("serve") == []
    no_dir = {k: v for k, v in ON.items() if k != "FUGAL_GATEWAY_MINERS_DIR"}
    assert DemandFeeConfig.from_env(no_dir).problems("serve")
    assert DemandFeeConfig.from_env(no_dir).problems("control")
    with pytest.raises(ConfigError, match="DEMAND_FEE"):
        CreditsConfig.from_env({"FUGAL_GATEWAY_DEMAND_FEE": "1"}).check("control")
    assert DemandFeeConfig.from_env({**ON, "FUGAL_DEMAND_WINDOW_EPOCHS": "20"}).window_epochs == 20
    with pytest.raises(ConfigError):
        DemandFeeConfig.from_env({**ON, "FUGAL_DEMAND_WINDOW_EPOCHS": "0"})


# --------------------------------------------------------------------------- the burn


def test_the_burn_counts_what_was_billed_fee_included():
    """The weekly burn sums ``bill_micro`` of miner rows: a bill that carries the fee is
    burned whole (on a miner route the fee is buyer dollars, burned like the rest)."""
    base, with_fee = 22, 44  # a miner bill without and with the fee, microdollars
    r = B.sum_miner_revenue(
        [settlement("gw:1", bill=base), settlement("gw:2", bill=with_fee)], WINDOW
    )
    assert r.gross_bill_micro == base + with_fee and r.rows == 2


# --------------------------------------------------------------------------- ordering

RETAIL = make_price_row("retail/x", 1_250_000, 10_000_000)
PRODUCT = Product(id="x/t", kind=ProductKind.MODEL, retail=RETAIL)


def _route(i: int, cls: SupplierClass, cin: int, cout: int) -> SupplierRoute:
    miner = cls is SupplierClass.MINER
    return SupplierRoute(
        route_id=f"{cls.value}:{i}",
        supplier_id=f"w{i}" if miner else f"s{i}",
        cls=cls,
        product_id="x/t",
        upstream_model="x/t",
        cost_source=CostSource.PRICED,
        price=make_price_row(f"p/{i}", cin, cout),
        miner_hotkey=f"5Hot{i}" if miner else None,
        worker_id=f"w{i}" if miner else None,
    )


@settings(max_examples=60, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from([SupplierClass.MINER, SupplierClass.MAKER, SupplierClass.RESELLER]),
            st.integers(min_value=0, max_value=RETAIL.in_pico),
            st.integers(min_value=0, max_value=RETAIL.out_pico),
        ),
        min_size=2,
        max_size=6,
    ),
    st.integers(min_value=0, max_value=PPB),
    st.integers(min_value=1, max_value=50_000),
    st.integers(min_value=1, max_value=4_000),
)
def test_selections_order_is_the_buyer_prices_order_at_every_u(rows, u, inp, out):
    """Routes billed against ONE official price (every route cold): the fee-aware selector's
    order is the order of the buyer prices at u, strict wherever the fee-free gap is two
    picodollars or more; the fee never moves a miner behind a Fugal route it beat at u = 0
    (with one official price the fee is the same increasing function for every route)."""
    routes = [_route(i, cls, cin, cout) for i, (cls, cin, cout) in enumerate(rows)]
    pricing = PricingConfig(markup_bp_by_class={SupplierClass.MINER: 0})
    sel = DefaultSelector(
        [],  # ``_order`` is given the routes
        parity=SimpleNamespace(),
        health=HealthRegistry(),
        rng=random.Random(0),
        pricing=pricing,
    ).with_demand(u, False)
    usage = Usage(input_tokens=inp, output_tokens=out)
    inp_ = SelectionInput(product=PRODUCT, pick=None, tier=TrustTier.ALL, expected_usage=usage)
    ordered = sel._order(routes, inp_)
    official = price(RETAIL, usage)

    def bill(r: SupplierRoute, u_ppb: int) -> int:
        cost = Cost(price(r.price, usage), CostSource.PRICED)
        return compute_charge(
            r, usage, cost, RETAIL, PayTier.PAID, pricing, demand_u_ppb=u_ppb
        ).bill_pico

    buyers = [bill(r, u) for r in ordered]
    assert buyers == sorted(buyers)
    for r in ordered:
        assert bill(r, u) == buyer_pico(bill(r, 0), official, u_ppb=u)
    # Strict where it was strict at u = 0 by two picodollars or more (k = 1/2).
    for a, b in zip(ordered, ordered[1:], strict=False):
        if bill(b, 0) - bill(a, 0) >= 2:
            assert bill(a, u) < bill(b, u)


# --------------------------------------------------------------------------- warm routes

M = 1_000_000  # picodollars per token at $1 per million
WARM_RETAIL = make_price_row("retail/w", 10 * M, 10 * M, 1 * M)
WARM_PRODUCT = Product(id="x/t", kind=ProductKind.MODEL, retail=WARM_RETAIL)


class WarmHealth(HealthRegistry):
    """A conversation bound to ``route_id`` whose cache served ``warm_bp`` of its input."""

    def __init__(self, route_id: str, warm_bp: int) -> None:
        super().__init__()
        self._bound, self._warm = route_id, warm_bp

    def affinity(self, key):
        return self._bound

    def warmth(self, key):
        return self._warm


def _priced(rid, cls, cin, cout, cached):
    miner = cls is SupplierClass.MINER
    return SupplierRoute(
        route_id=rid,
        supplier_id=rid,
        cls=cls,
        product_id="x/t",
        upstream_model="x/t",
        cost_source=CostSource.PRICED,
        price=make_price_row(f"p/{rid}", cin, cout, cached),
        miner_hotkey="5Hot" + rid if miner else None,
        worker_id=rid if miner else None,
    )


def _warm_input(usage, warm_bp):
    return Usage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cached_tokens=usage.input_tokens * warm_bp // 10_000,
    )


def test_the_reviewers_warm_route_case():
    """Official $10/M in and out, $1/M cached. Route A (the conversation's, 90% of its input
    cached) costs $6/M ($0.60 cached); route B (a miner) $1.50/M. 1000 in, 100 out. Fee-free,
    B's cold charge is below A's warm one and B serves; at u = 1 B would bill far more than
    A (its gap to the official price, and so its fee, is much larger). With the fee in the
    order key, A serves at u = 1 and B at u = 0, each the lowest buyer price."""
    a = _priced("maker:a", SupplierClass.MAKER, 6 * M, 6 * M, 6 * M // 10)
    b = _priced("miner:b", SupplierClass.MINER, 15 * M // 10, 15 * M // 10, 15 * M // 100)
    usage = Usage(input_tokens=1000, output_tokens=100)
    pricing = PricingConfig()
    sel = DefaultSelector(
        [],
        parity=SimpleNamespace(),
        health=WarmHealth(a.route_id, 9_000),
        rng=random.Random(0),
        pricing=pricing,
    )
    inp = SelectionInput(
        product=WARM_PRODUCT,
        pick=None,
        tier=TrustTier.ALL,
        affinity_key="c",
        expected_usage=usage,
    )
    assert [r.route_id for r in sel._order([a, b], inp)] == ["miner:b", "maker:a"]
    assert [r.route_id for r in sel.with_demand(0, True)._order([a, b], inp)] == [
        "miner:b",
        "maker:a",
    ]
    assert [r.route_id for r in sel.with_demand(PPB, True)._order([a, b], inp)] == [
        "maker:a",
        "miner:b",
    ]
    warm = _warm_input(usage, 9_000)

    def bill(r, use, u):
        cost = Cost(price(r.price, use), CostSource.PRICED)
        return compute_charge(r, use, cost, WARM_RETAIL, PayTier.PAID, pricing, demand_u_ppb=u)

    assert bill(a, warm, PPB).bill_pico < bill(b, usage, PPB).bill_pico
    assert bill(b, usage, 0).bill_pico < bill(a, warm, 0).bill_pico


@settings(max_examples=80, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from([SupplierClass.MINER, SupplierClass.MAKER, SupplierClass.RESELLER]),
            st.integers(min_value=0, max_value=10 * M),
            st.integers(min_value=0, max_value=10 * M),
            st.integers(min_value=0, max_value=1 * M),
        ),
        min_size=2,
        max_size=5,
    ),
    st.integers(min_value=0, max_value=4),
    st.integers(min_value=0, max_value=10_000),
    st.integers(min_value=0, max_value=PPB),
    st.integers(min_value=1, max_value=20_000),
    st.integers(min_value=1, max_value=4_000),
)
def test_with_routes_at_different_official_prices_the_order_is_the_buyer_prices(
    rows, warm_index, warm_bp, u, inp_tokens, out_tokens
):
    """One route is the conversation's warm route (scored with its cached share, so a lower
    official price): along the selector's order the buyer prices, each at the usage that
    route is scored on and against that usage's official price, never decrease."""
    routes = [
        _priced(f"{cls.value}:{i}", cls, cin, cout, cached)
        for i, (cls, cin, cout, cached) in enumerate(rows)
    ]
    warm_route = routes[warm_index % len(routes)]
    pricing = PricingConfig(markup_bp_by_class={SupplierClass.MINER: 0})
    sel = DefaultSelector(
        [],
        parity=SimpleNamespace(),
        health=WarmHealth(warm_route.route_id, warm_bp),
        rng=random.Random(0),
        pricing=pricing,
    ).with_demand(u, True)
    usage = Usage(input_tokens=inp_tokens, output_tokens=out_tokens)
    inp = SelectionInput(
        product=WARM_PRODUCT,
        pick=None,
        tier=TrustTier.ALL,
        affinity_key="c",
        expected_usage=usage,
    )
    ordered = sel._order(routes, inp)

    def buyer(r):
        use = _warm_input(usage, warm_bp) if r is warm_route else usage
        cost = Cost(price(r.price, use), CostSource.PRICED)
        return compute_charge(
            r, use, cost, WARM_RETAIL, PayTier.PAID, pricing, demand_u_ppb=u, card_funded=True
        ).bill_pico

    prices = [buyer(r) for r in ordered]
    assert prices == sorted(prices)


def test_with_u_zero_the_order_is_exactly_todays():
    routes = [
        _priced(f"r{i}", cls, cin, cout, cached)
        for i, (cls, cin, cout, cached) in enumerate(
            [
                (SupplierClass.MINER, 3 * M, 3 * M, M // 2),
                (SupplierClass.MAKER, 3 * M, 3 * M, M // 2),  # an exact tie with the miner
                (SupplierClass.RESELLER, 2 * M, 9 * M, M // 3),
                (SupplierClass.MINER, 5 * M, M, M // 4),
            ]
        )
    ]
    for warm_bp in (0, 5_000, 9_000):
        sel = DefaultSelector(
            [],
            parity=SimpleNamespace(),
            health=WarmHealth("r2", warm_bp),
            rng=random.Random(0),
            pricing=PricingConfig(),
        )
        inp = SelectionInput(
            product=WARM_PRODUCT,
            pick=None,
            tier=TrustTier.ALL,
            affinity_key="c",
            expected_usage=Usage(input_tokens=800, output_tokens=300),
        )
        today = [r.route_id for r in sel._order(routes, inp)]
        sel.__init__(
            [],
            parity=SimpleNamespace(),
            health=WarmHealth("r2", warm_bp),
            rng=random.Random(0),
            pricing=PricingConfig(),
        )
        # A fee-aware copy at u = 0 (forced, so the fee path itself runs): the same order.
        import copy

        forced = copy.copy(sel)
        forced._demand_u_ppb, forced._card_funded = 0, True
        zero = [r.route_id for r in forced._order(routes, inp)]
        assert sel.with_demand(0, True) is sel  # nothing to change: the selector itself
        assert zero == today


def test_the_boards_first_place_ties_follow_the_selectors_tie_break():
    """Two miners whose fee made their amounts equal but whose fee-free amounts differ are
    in a fixed order (the selector breaks the tie on the fee-free amount): not a random
    pick. Equal on both: a real tie, shared by the shuffle."""
    from fugal_gateway import board as Bd

    a = _priced("miner:a", SupplierClass.MINER, M, M, M // 10)
    b = _priced("miner:b", SupplierClass.MINER, M, M, M // 10)
    amounts = {"miner:a": (100, 90), "miner:b": (100, 91)}
    sel = SimpleNamespace(
        saturated=lambda rid: False,
        order_amount=lambda r, inp: amounts[r.route_id][0],
        base_amount=lambda r, inp: amounts[r.route_id][1],
    )
    assert Bd._first_place(sel, [a, b], None) == []
    amounts["miner:b"] = (100, 90)
    assert Bd._first_place(sel, [a, b], None) == ["miner:a", "miner:b"]
