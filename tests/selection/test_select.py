"""DefaultSelector, rule by rule (docs/CONTRACTS.md section 3). The property that ties
the auto rules together is in test_invariant.py."""

import copy
import random
from collections import Counter

import pytest

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    ParityRecord,
    Product,
    ProductKind,
    SelectionInput,
    Selector,
    SupplierClass,
    TrustTier,
    request_sha256,
)
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.selection.parity import FileParityIndex, write_record
from fugal_gateway.selection.router_pick import pinned_route
from fugal_gateway.selection.select import (
    REFERENCE_USAGE,
    DefaultSelector,
    expected_charge_pico,
    expected_cost_pico,
)

from .helpers import (
    AUTO,
    HOTKEY_A,
    HOTKEY_B,
    PICK_FIELDS,
    PUBLIC_KEYS,
    RETAIL,
    TRUSTED_ID,
    UNTRUSTED,
    UNTRUSTED_ID,
    FakeSupplier,
    break_signature,
    doc_for,
    grant,
    make_pick,
    named,
    route,
    signed,
)

AGG, MAKER, CLOUD, HOST, MINER, RESELLER = (
    SupplierClass.AGGREGATOR,
    SupplierClass.MAKER,
    SupplierClass.CLOUD,
    SupplierClass.ATTESTED_HOST,
    SupplierClass.MINER,
    SupplierClass.RESELLER,
)
M = 1_000_000


class NoParity:
    def eligible(self, entry_request_sha256, route_id):
        return None


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def selector(suppliers, *, parity=None, health=None, seed=0, **kw):
    return DefaultSelector(
        suppliers,
        parity if parity is not None else NoParity(),
        health if health is not None else HealthRegistry(),
        random.Random(seed),
        **kw,
    )


def ask(product=None, **kw):
    kw.setdefault("tier", TrustTier.DIRECT)
    kw.setdefault("pick", None)
    return SelectionInput(product=product if product is not None else named(), **kw)


def ids(routes):
    return [r.route_id for r in routes]


def suppliers_for_named():
    """One route of every class for product m/a, plus one for another product."""
    return [
        FakeSupplier(
            "openrouter",
            AGG,
            [route("or-a", "openrouter", AGG), route("or-b", "openrouter", AGG, product_id="m/b")],
        ),
        FakeSupplier(
            "maker", MAKER, [route("mk-a", "maker", MAKER, in_pico=900_000, out_pico=2_700_000)]
        ),
        FakeSupplier(
            "cloud", CLOUD, [route("cl-a", "cloud", CLOUD, in_pico=950_000, out_pico=2_850_000)]
        ),
        FakeSupplier(
            "host", HOST, [route("ho-a", "host", HOST, in_pico=700_000, out_pico=2_100_000)]
        ),
        FakeSupplier(
            "relay",
            MINER,
            [route("mi-a", "relay", MINER, in_pico=800_000, out_pico=2_400_000, worker_id="w1")],
        ),
        FakeSupplier(
            "resell",
            RESELLER,
            [route("rs-a", "resell", RESELLER, in_pico=500_000, out_pico=1_500_000)],
        ),
    ]


# --------------------------------------------------------------------------- expected charge


def test_reference_request_is_a_million_in_and_a_million_out():
    assert (REFERENCE_USAGE.input_tokens, REFERENCE_USAGE.output_tokens) == (M, M)
    assert REFERENCE_USAGE.cached_tokens == 0


def test_expected_charge_follows_the_pricing_table():
    retail_ref = 4 * M * M  # (1e6 + 3e6) pico per token pair, a million of each
    # Aggregator: cost (estimated at list price) times the 1.4 margin.
    agg = route("a", "openrouter", AGG)
    assert expected_cost_pico(agg, RETAIL) == retail_ref
    assert expected_charge_pico(agg, RETAIL) == retail_ref * 14 // 10
    assert expected_charge_pico(agg, RETAIL, margin_milli=2000) == retail_ref * 2
    # Market: cost plus 5%, never above retail.
    maker = route("m", "maker", MAKER, in_pico=900_000, out_pico=2_700_000)
    assert expected_charge_pico(maker, RETAIL) == 3_600_000 * M * 105 // 100
    near_list = route("n", "maker", MAKER, in_pico=990_000, out_pico=2_970_000)
    assert expected_charge_pico(near_list, RETAIL) == retail_ref  # capped
    assert expected_charge_pico(near_list, None) == 3_960_000 * M * 105 // 100  # no list price
    # A miner: retail less its discount is the cost; same market rule.
    miner = route("w", "relay", MINER, in_pico=800_000, out_pico=2_400_000)
    assert expected_charge_pico(miner, RETAIL) == 3_200_000 * M * 105 // 100
    # Unknown: a cost-reported route with no list price to estimate from.
    assert expected_charge_pico(agg, None) is None and expected_cost_pico(agg, None) is None
    assert all(
        isinstance(expected_charge_pico(r, RETAIL), int) for r in (agg, maker, near_list, miner)
    )


def test_markup_rounds_up():
    odd = route("o", "maker", MAKER, in_pico=1, out_pico=0)  # cost 1_000_000 pico
    assert expected_charge_pico(odd, None, markup_bp=1) == 1_000_100
    tiny = PriceRow(in_pico=0, out_pico=0)
    assert expected_charge_pico(route("z", "maker", MAKER), tiny) == 0


# --------------------------------------------------------------------------- named models


def test_named_model_every_route_for_the_product_is_a_candidate():
    sel = selector(suppliers_for_named())
    assert set(Selector.__protocol_attrs__) <= set(dir(sel))  # a plain Protocol
    got = sel.select(ask(tier=TrustTier.ALL))
    assert sorted(ids(got)) == ["cl-a", "ho-a", "mi-a", "mk-a", "or-a", "rs-a"]
    assert ids(sel.select(ask(named("m/b")))) == ["or-b"]


def test_named_model_is_ordered_cheapest_expected_charge_first():
    got = selector(suppliers_for_named()).select(ask(tier=TrustTier.ALL))
    assert ids(got) == ["rs-a", "ho-a", "mi-a", "mk-a", "cl-a", "or-a"]


def test_direct_excludes_resellers_and_all_admits_them():
    sel = selector(suppliers_for_named())
    assert "rs-a" not in ids(sel.select(ask(tier=TrustTier.DIRECT)))
    assert len(sel.select(ask(tier=TrustTier.DIRECT))) == 5
    assert ids(sel.select(ask(tier=TrustTier.ALL)))[0] == "rs-a"


def test_the_buyers_class_restriction():
    sel = selector(suppliers_for_named())
    got = sel.select(ask(tier=TrustTier.ALL, allow_classes=frozenset({MAKER, CLOUD})))
    assert ids(got) == ["mk-a", "cl-a"]
    # Naming resellers does not get past the trust tier.
    assert sel.select(ask(tier=TrustTier.DIRECT, allow_classes=frozenset({RESELLER}))) == []
    assert ids(sel.select(ask(tier=TrustTier.ALL, allow_classes=frozenset({RESELLER})))) == ["rs-a"]
    # An empty list allows nothing; None allows everything.
    assert sel.select(ask(tier=TrustTier.ALL, allow_classes=frozenset())) == []


def test_routes_missing_a_needed_capability_are_dropped():
    sups = [
        FakeSupplier(
            "maker",
            MAKER,
            [
                route("plain", "maker", MAKER, in_pico=1),
                route("tools", "maker", MAKER, in_pico=2, caps={"tools", "stream"}),
                route("vision", "maker", MAKER, in_pico=3, caps={"tools", "vision", "stream"}),
            ],
        )
    ]
    sel = selector(sups)
    assert ids(sel.select(ask())) == ["plain", "tools", "vision"]
    assert ids(sel.select(ask(need_caps=frozenset({"tools"})))) == ["tools", "vision"]
    assert ids(sel.select(ask(need_caps=frozenset({"tools", "vision"})))) == ["vision"]
    assert sel.select(ask(need_caps=frozenset({"audio"}))) == []


def test_unhealthy_routes_are_dropped_until_the_circuit_half_opens():
    clock = Clock()
    health = HealthRegistry(clock=clock, failure_threshold=2, cooldown_s=30)
    sel = selector(suppliers_for_named(), health=health)
    health.mark_failure("ho-a")
    assert "ho-a" in ids(sel.select(ask()))
    health.mark_failure("ho-a")
    assert "ho-a" not in ids(sel.select(ask()))
    assert len(sel.select(ask())) == 4
    clock.t = 30
    assert ids(sel.select(ask()))[0] == "ho-a"  # offered again, at its usual place


def test_the_free_tier_never_goes_to_a_miner():
    sel = selector(suppliers_for_named())
    assert "mi-a" in ids(sel.select(ask()))
    free = sel.select(ask(free_tier=True))
    assert "mi-a" not in ids(free) and len(free) == 4
    only_miners = selector([suppliers_for_named()[4]])
    assert ids(only_miners.select(ask())) == ["mi-a"]
    assert only_miners.select(ask(free_tier=True)) == []


def test_the_free_tier_is_ordered_by_what_the_route_costs_us():
    # Every free charge is zero, so the tie would be random; the platform pays, so the
    # cheapest cost goes first. `capped` and `cheap` charge the same (both hit retail)...
    sups = [
        FakeSupplier(
            "maker",
            MAKER,
            [
                route("capped", "maker", MAKER, in_pico=999_000, out_pico=2_997_000),
                route("cheap", "maker", MAKER, in_pico=980_000, out_pico=2_940_000),
            ],
        ),
        FakeSupplier("openrouter", AGG, [route("or-a", "openrouter", AGG)]),
    ]
    firsts = Counter(ids(selector(sups, seed=s).select(ask()))[0] for s in range(40))
    # ...so a paid request breaks the tie by the fixed rule (same class: route id).
    assert set(firsts) == {"capped"}
    for s in range(40):
        got = ids(selector(sups, seed=s).select(ask(free_tier=True)))
        assert got == ["cheap", "capped", "or-a"]


def test_an_empty_result_is_returned_not_raised():
    assert selector([]).select(ask()) == []
    assert selector(suppliers_for_named()).select(ask(named("nobody/sells-this"))) == []
    quiet = FakeSupplier("maker", MAKER, [])
    assert selector([quiet]).select(ask()) == []
    assert isinstance(selector([quiet]).select(ask()), list)


# --------------------------------------------------------------------------- miners


def miner_supplier():
    return FakeSupplier(
        "relay",
        MINER,
        [
            route("a-w1-dear", "relay", MINER, in_pico=950_000, hotkey=HOTKEY_A, worker_id="w1"),
            route("a-w1-cheap", "relay", MINER, in_pico=900_000, hotkey=HOTKEY_A, worker_id="w1"),
            route("a-w1-mid", "relay", MINER, in_pico=920_000, hotkey=HOTKEY_A, worker_id="w1"),
            route("a-w2", "relay", MINER, in_pico=800_000, hotkey=HOTKEY_A, worker_id="w2"),
            route("b-w1", "relay", MINER, in_pico=990_000, hotkey=HOTKEY_B, worker_id="w1"),
        ],
    )


def test_each_miner_worker_keeps_only_its_cheapest_route():
    for seed in range(20):
        got = ids(selector([miner_supplier()], seed=seed).select(ask()))
        assert got == ["a-w2", "a-w1-cheap", "b-w1"]


def test_a_workers_cheapest_surviving_route_is_kept():
    # Its cheapest route lacks the capability; the next cheapest that survives is its entry.
    sup = FakeSupplier(
        "relay",
        MINER,
        [
            route("cheap-plain", "relay", MINER, in_pico=100, worker_id="w1"),
            route("mid-tools", "relay", MINER, in_pico=200, worker_id="w1", caps={"tools"}),
            route("dear-tools", "relay", MINER, in_pico=300, worker_id="w1", caps={"tools"}),
        ],
    )
    sel = selector([sup])
    assert ids(sel.select(ask())) == ["cheap-plain"]
    assert ids(sel.select(ask(need_caps=frozenset({"tools"})))) == ["mid-tools"]
    health = HealthRegistry(failure_threshold=1)
    health.mark_failure("cheap-plain")
    assert ids(selector([sup], health=health).select(ask())) == ["mid-tools"]


def test_a_worker_prefers_a_route_that_is_not_saturated():
    health = HealthRegistry()
    health.mark_saturated("a-w1-cheap")
    got = ids(selector([miner_supplier()], health=health).select(ask()))
    assert got == ["a-w2", "a-w1-mid", "b-w1"]


def test_a_worker_with_no_worker_id_is_one_entry_per_hotkey():
    sup = FakeSupplier(
        "relay",
        MINER,
        [
            route("a1", "relay", MINER, in_pico=5, hotkey=HOTKEY_A),
            route("a2", "relay", MINER, in_pico=4, hotkey=HOTKEY_A),
            route("b1", "relay", MINER, in_pico=6, hotkey=HOTKEY_B),
        ],
    )
    assert ids(selector([sup]).select(ask())) == ["a2", "b1"]


def test_one_lottery_entry_per_worker_however_many_routes_it_lists():
    """Two workers at the same price. One lists five routes, one lists one. Each must
    come first about half the time: five listings are not five tickets."""
    many = [
        route(f"big-{i}", "relay", MINER, in_pico=900_000, hotkey=HOTKEY_A, worker_id="big")
        for i in range(5)
    ]
    one = route("small", "relay", MINER, in_pico=900_000, hotkey=HOTKEY_B, worker_id="small")
    sup = FakeSupplier("relay", MINER, [*many, one])
    n = 2000
    firsts: Counter = Counter()
    kept: Counter = Counter()
    for seed in range(n):
        got = selector([sup], seed=seed).select(ask())
        assert len(got) == 2 and {r.worker_id for r in got} == {"big", "small"}
        firsts[got[0].worker_id] += 1
        kept[next(r.route_id for r in got if r.worker_id == "big")] += 1
    # Binomial(2000, 1/2): sd is about 22. Seeds are fixed, so this cannot flake.
    assert 900 <= firsts["small"] <= 1100, firsts
    # And which of its tied routes a worker keeps is itself uniform (expected 400 each).
    assert set(kept) == {f"big-{i}" for i in range(5)}
    assert all(320 <= c <= 480 for c in kept.values()), kept


# --------------------------------------------------------------------------- ties


def test_exact_price_ties_between_gateway_routes_are_broken_deterministically():
    """Same price: class order first (maker, cloud, attested host, host, aggregator, then
    miners, resellers, marketplaces), then route id. The same on every seed."""
    tied = [route(f"t{i}", "maker", MAKER, in_pico=900_000) for i in (2, 0, 1)]
    sups = [
        FakeSupplier("maker", MAKER, [*tied, route("dear", "maker", MAKER, in_pico=990_000)]),
        FakeSupplier("host", HOST, [route("cheap", "host", HOST, in_pico=100_000)]),
        FakeSupplier("hostb", HOST, [route("a-host", "hostb", HOST, in_pico=900_000)]),
        FakeSupplier("res", RESELLER, [route("a-res", "res", RESELLER, in_pico=900_000)]),
        FakeSupplier(
            "miner",
            SupplierClass.MINER,
            [route("a-miner", "miner", SupplierClass.MINER, in_pico=900_000, worker_id="w")],
        ),
    ]
    orders = {
        tuple(ids(selector(sups, seed=seed).select(ask(named(retail=None), tier=TrustTier.ALL))))
        for seed in range(200)
    }
    assert orders == {("cheap", "t0", "t1", "t2", "a-host", "a-miner", "a-res", "dear")}


def test_tied_miner_workers_still_share_by_a_fair_shuffle_across_seeds():
    tied = [
        route(f"m{i}", "miner", SupplierClass.MINER, in_pico=900_000, worker_id=f"w{i}")
        for i in range(3)
    ]
    sups = [FakeSupplier("miner", SupplierClass.MINER, tied)]
    n = 3000
    orders: Counter = Counter()
    for seed in range(n):
        got = ids(selector(sups, seed=seed).select(ask(named(retail=None))))
        orders[tuple(got)] += 1
    assert len(orders) == 6  # every order of the three tied workers happens
    # Expected 500 each; sd about 20.
    assert all(400 <= c <= 600 for c in orders.values()), orders


def test_the_same_seed_gives_the_same_order():
    tied = [route(f"t{i}", "maker", MAKER, in_pico=5) for i in range(6)]
    sups = [FakeSupplier("maker", MAKER, tied)]
    a = ids(selector(sups, seed=7).select(ask()))
    b = ids(selector(sups, seed=7).select(ask()))
    assert a == b and sorted(a) == sorted(ids(tied))


def test_a_one_pico_difference_is_not_a_tie():
    sups = [
        FakeSupplier(
            "maker",
            MAKER,
            [
                route("b", "maker", MAKER, in_pico=500_001),
                route("a", "maker", MAKER, in_pico=500_000),
            ],
        )
    ]
    for seed in range(30):
        assert ids(selector(sups, seed=seed).select(ask(named(retail=None)))) == ["a", "b"]


def test_routes_with_no_known_charge_go_after_priced_ones():
    sups = [
        FakeSupplier("openrouter", AGG, [route("unknown", "openrouter", AGG)]),
        FakeSupplier("maker", MAKER, [route("priced", "maker", MAKER, in_pico=10**9)]),
    ]
    for seed in range(10):
        got = ids(selector(sups, seed=seed).select(ask(named(retail=None))))
        assert got == ["priced", "unknown"]


def test_the_default_random_source_is_the_operating_systems():
    sel = DefaultSelector([], NoParity(), HealthRegistry())
    assert isinstance(sel._rng, random.SystemRandom)


# --------------------------------------------------------------------------- saturation, affinity


def test_saturated_routes_go_last_and_are_not_dropped():
    clock = Clock()
    health = HealthRegistry(clock=clock, saturation_s=20)
    sel = selector(suppliers_for_named(), health=health)
    assert ids(sel.select(ask())) == ["ho-a", "mi-a", "mk-a", "cl-a", "or-a"]
    health.mark_saturated("ho-a")
    health.mark_saturated("mk-a")
    assert ids(sel.select(ask())) == ["mi-a", "cl-a", "or-a", "ho-a", "mk-a"]
    clock.t = 21
    assert ids(sel.select(ask())) == ["ho-a", "mi-a", "mk-a", "cl-a", "or-a"]


def test_when_everything_is_saturated_the_cheapest_is_still_first():
    health = HealthRegistry()
    for rid in ("ho-a", "mi-a", "mk-a", "cl-a", "or-a"):
        health.mark_saturated(rid)
    got = ids(selector(suppliers_for_named(), health=health).select(ask()))
    assert got == ["ho-a", "mi-a", "mk-a", "cl-a", "or-a"]


def test_affinity_puts_the_conversations_route_first():
    health = HealthRegistry()
    sel = selector(suppliers_for_named(), health=health)
    health.mark_success("cl-a", affinity_key="conv-1")
    assert ids(sel.select(ask(affinity_key="conv-1"))) == ["cl-a", "ho-a", "mi-a", "mk-a", "or-a"]
    # Other conversations, and requests with no key, are not affected.
    assert ids(sel.select(ask(affinity_key="conv-2")))[0] == "ho-a"
    assert ids(sel.select(ask()))[0] == "ho-a"


def test_affinity_is_honoured_only_while_the_route_is_eligible():
    clock = Clock()
    health = HealthRegistry(clock=clock, failure_threshold=1, cooldown_s=30)
    sel = selector(suppliers_for_named(), health=health)
    base = ["ho-a", "mi-a", "mk-a", "cl-a", "or-a"]

    health.set_affinity("c", "rs-a")  # a reseller route, and the buyer is on `direct`
    assert ids(sel.select(ask(affinity_key="c"))) == base
    assert ids(sel.select(ask(affinity_key="c", tier=TrustTier.ALL)))[0] == "rs-a"

    health.set_affinity("c", "mi-a")
    assert ids(sel.select(ask(affinity_key="c")))[0] == "mi-a"
    assert "mi-a" not in ids(sel.select(ask(affinity_key="c", free_tier=True)))
    got = ids(sel.select(ask(affinity_key="c", allow_classes=frozenset({MAKER, CLOUD}))))
    assert got == ["mk-a", "cl-a"]
    assert sel.select(ask(affinity_key="c", need_caps=frozenset({"vision"}))) == []

    health.set_affinity("c", "cl-a")
    health.mark_failure("cl-a")  # circuit opens
    assert ids(sel.select(ask(affinity_key="c"))) == ["ho-a", "mi-a", "mk-a", "or-a"]
    clock.t = 30  # half-open: eligible again, and still the conversation's route
    assert ids(sel.select(ask(affinity_key="c")))[0] == "cl-a"

    health.set_affinity("c", "or-b")  # a route for another product
    assert ids(sel.select(ask(affinity_key="c"))) == ["ho-a", "mi-a", "mk-a", "cl-a", "or-a"]
    health.set_affinity("c", "gone")  # a route nobody offers any more
    assert ids(sel.select(ask(affinity_key="c"))) == ["ho-a", "mi-a", "mk-a", "cl-a", "or-a"]


def test_affinity_expires_after_an_idle_hour():
    clock = Clock()
    health = HealthRegistry(clock=clock)
    sel = selector(suppliers_for_named(), health=health)
    health.set_affinity("c", "or-a")
    clock.t = 3599
    assert ids(sel.select(ask(affinity_key="c")))[0] == "or-a"
    clock.t += 3600
    assert ids(sel.select(ask(affinity_key="c")))[0] == "ho-a"


def test_a_saturated_affinity_route_goes_last_like_any_saturated_route():
    health = HealthRegistry()
    sel = selector(suppliers_for_named(), health=health)
    health.set_affinity("c", "mk-a")
    health.mark_saturated("mk-a")
    assert ids(sel.select(ask(affinity_key="c"))) == ["ho-a", "mi-a", "cl-a", "or-a", "mk-a"]


def test_affinity_to_a_workers_dearer_route_keeps_that_route_as_its_one_entry():
    health = HealthRegistry()
    health.set_affinity("c", "a-w1-dear")
    got = ids(selector([miner_supplier()], health=health).select(ask(affinity_key="c")))
    assert got == ["a-w1-dear", "a-w2", "b-w1"]


# --------------------------------------------------------------------------- careless configuration


def test_a_route_id_offered_twice_is_dropped_everywhere():
    sups = [
        FakeSupplier(
            "maker",
            MAKER,
            [route("dup", "maker", MAKER, in_pico=1), route("ok", "maker", MAKER, in_pico=9)],
        ),
        FakeSupplier("resell", RESELLER, [route("dup", "resell", RESELLER, in_pico=1)]),
        FakeSupplier("cloud", CLOUD, [route("twice", "cloud", CLOUD, in_pico=1)] * 2),
    ]
    for tier in TrustTier:
        assert ids(selector(sups).select(ask(tier=tier))) == ["ok"]


def test_a_route_that_claims_another_supplier_or_class_is_dropped():
    as_maker = route(
        "looks-direct", "resell", MAKER, in_pico=1
    )  # a reseller's route, labelled maker
    as_other = route("borrowed", "maker", RESELLER, in_pico=1)  # names a supplier it is not from
    honest = route("honest", "resell", RESELLER, in_pico=2)
    sups = [
        FakeSupplier("resell", RESELLER, [as_maker, as_other, honest]),
        FakeSupplier("maker", MAKER, [route("mk", "maker", MAKER, in_pico=3)]),
    ]
    sel = selector(sups)
    assert ids(sel.select(ask(tier=TrustTier.DIRECT))) == ["mk"]
    assert ids(sel.select(ask(tier=TrustTier.ALL))) == ["honest", "mk"]


def test_two_suppliers_with_one_id_are_refused_at_start():
    with pytest.raises(ValueError, match="twice"):
        selector([FakeSupplier("x", MAKER), FakeSupplier("x", RESELLER)])


def test_a_supplier_that_cannot_list_routes_offers_none():
    sups = suppliers_for_named()
    sups[3].fail = True
    assert ids(selector(sups).select(ask())) == ["mi-a", "mk-a", "cl-a", "or-a"]


def test_things_that_are_not_routes_are_ignored():
    sup = FakeSupplier("maker", MAKER, [route("ok", "maker", MAKER, in_pico=1)])
    sup._routes.extend([None, "route", {"route_id": "x"}])
    assert ids(selector([sup]).select(ask())) == ["ok"]


def test_routes_are_read_fresh_on_every_request():
    sup = FakeSupplier("maker", MAKER, [])
    sel = selector([sup])
    assert sel.select(ask()) == []
    sup.add(route("new", "maker", MAKER, in_pico=1))
    assert ids(sel.select(ask())) == ["new"]


# --------------------------------------------------------------------------- the auto product


@pytest.fixture
def auto(tmp_path):
    """OpenRouter plus a maker, a cloud and a reseller that all sell the pick's model."""

    class World:
        root = tmp_path
        pick = make_pick()
        maker_a = route(
            "mk-a", "maker", MAKER, in_pico=900_000, out_pico=2_700_000, caps={"tools", "stream"}
        )
        maker_b = route(
            "mk-b", "maker", MAKER, product_id="m/b", in_pico=1, caps={"tools", "stream"}
        )
        cloud_a = route(
            "cl-a", "cloud", CLOUD, in_pico=950_000, out_pico=2_850_000, upstream_model="a-v1"
        )
        resell_a = route("rs-a", "resell", RESELLER, in_pico=100_000, out_pico=300_000)
        miner_a = route("mi-a", "relay", MINER, in_pico=800_000, out_pico=2_400_000, worker_id="w1")
        openrouter = FakeSupplier(
            "openrouter",
            AGG,
            [route("or-a", "openrouter", AGG), route("or-b", "openrouter", AGG, product_id="m/b")],
        )
        health = HealthRegistry(failure_threshold=1)

        def __init__(self):
            self.suppliers = [
                self.openrouter,
                FakeSupplier("maker", MAKER, [self.maker_a, self.maker_b]),
                FakeSupplier("cloud", CLOUD, [self.cloud_a]),
                FakeSupplier("resell", RESELLER, [self.resell_a]),
                FakeSupplier("relay", MINER, [self.miner_a]),
            ]
            self.parity = FileParityIndex(tmp_path, PUBLIC_KEYS, reload_interval_s=0)
            self.pinned = pinned_route(self.pick, product_id=AUTO.id, caps=AUTO.caps)

        menu = None  # the entry's menu price, when a test sets one

        def selector(self, **kw):
            # A miner route serves a pick only when its row is at or below the entry's menu
            # price on every rate, so tests that expect the miner give a menu price.
            if self.menu is not None:
                kw.setdefault("pinned_price", lambda pick: self.menu)
            return selector(self.suppliers, parity=self.parity, health=self.health, **kw)

        def ask(self, pick=None, **kw):
            return ask(AUTO, pick=pick or self.pick, **kw)

        def select(self, pick=None, **kw):
            return self.selector().select(self.ask(pick, **kw))

    return World()


def test_auto_with_no_records_is_the_pinned_route_alone(auto):
    got = auto.select(tier=TrustTier.ALL)
    assert got == [auto.pinned]
    r = got[0]
    assert (r.supplier_id, r.cls, r.pinned) == ("openrouter", AGG, True)
    assert r.upstream_model == auto.pick.request_fields["model"]
    assert r.product_id == "fugal/auto"


def test_auto_without_a_pick_is_a_callers_mistake(auto):
    with pytest.raises(ValueError, match="pick"):
        auto.selector().select(ask(AUTO, pick=None))


def test_a_passing_signed_record_admits_its_route_and_pinned_stays_as_the_fallback(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    assert auto.select() == [auto.maker_a, auto.pinned]
    rec = auto.selector().parity_record_for(auto.pick, auto.maker_a)
    assert isinstance(rec, ParityRecord) and rec.record_id == "parity-0001"
    assert auto.selector().parity_record_for(auto.pick, auto.cloud_a) is None


def test_parity_routes_are_ordered_like_any_others_with_pinned_last(auto):
    auto.menu = RETAIL
    for r in (auto.maker_a, auto.cloud_a, auto.resell_a, auto.miner_a):
        grant(auto.root, r, auto.pick)
    assert ids(auto.select(tier=TrustTier.ALL)) == [
        "rs-a",
        "mi-a",
        "mk-a",
        "cl-a",
        auto.pinned.route_id,
    ]
    assert ids(auto.select(tier=TrustTier.DIRECT)) == ["mi-a", "mk-a", "cl-a", auto.pinned.route_id]
    assert ids(auto.select(free_tier=True)) == ["mk-a", "cl-a", auto.pinned.route_id]
    assert ids(auto.select(need_caps=frozenset({"tools"}))) == ["mk-a", auto.pinned.route_id]
    auto.health.mark_saturated("mi-a")
    assert ids(auto.select()) == ["mk-a", "cl-a", "mi-a", auto.pinned.route_id]


def test_the_strict_reading_keeps_only_the_pinned_route_as_fallback(auto):
    auto.menu = RETAIL
    for r in (auto.maker_a, auto.cloud_a, auto.miner_a):
        grant(auto.root, r, auto.pick)
    strict = auto.selector(auto_parity_fallbacks=False)
    assert ids(strict.select(auto.ask())) == ["mi-a", auto.pinned.route_id]
    auto.health.set_affinity("c", auto.pinned.route_id)
    assert ids(strict.select(auto.ask(affinity_key="c"))) == [auto.pinned.route_id]


def test_pinned_can_be_first_and_then_parity_routes_follow(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    auto.health.set_affinity("c", auto.pinned.route_id)
    assert auto.select(affinity_key="c") == [auto.pinned, auto.maker_a]
    # A known, cheap menu price also puts it first.
    cheap = auto.selector(pinned_price=lambda pick: PriceRow(in_pico=1, out_pico=1))
    got = cheap.select(auto.ask())
    assert ids(got) == [auto.pinned.route_id, "mk-a"]
    assert got[0].price == PriceRow(1, 1) and got[0].pinned
    dear = auto.selector(pinned_price=lambda pick: PriceRow(in_pico=10**7, out_pico=10**7))
    assert ids(dear.select(auto.ask())) == ["mk-a", auto.pinned.route_id]


def test_when_only_saturated_parity_routes_remain_pinned_goes_first(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    auto.health.mark_saturated("mk-a")
    assert auto.select() == [auto.pinned, auto.maker_a]
    auto.health.mark_saturated(auto.pinned.route_id)
    assert auto.select() == [auto.maker_a, auto.pinned]


def bad_records(route_, pick):
    """Every kind of record that must NOT make a route eligible, as (name, doc, path pair)."""
    here = (pick.request_sha256, route_.route_id)
    other_hash = request_sha256({**pick.request_fields, "max_tokens": 1})
    yield "mock", signed(doc_for(route_, pick, verdict="mock", mode="mock")), here
    yield "fail", signed(doc_for(route_, pick, verdict="fail", passed=False)), here
    yield "pass-from-a-mock-run", signed(doc_for(route_, pick, mode="mock")), here
    yield "pass-with-failed-test", signed(doc_for(route_, pick, passed=False)), here
    yield "pass-without-approval", signed(doc_for(route_, pick, approval_ref=None)), here
    yield "wrong-signature", break_signature(signed(doc_for(route_, pick))), here
    yield "unknown-key", signed(doc_for(route_, pick), UNTRUSTED, UNTRUSTED_ID), here
    yield "unknown-key-claiming-ours", signed(doc_for(route_, pick), UNTRUSTED, TRUSTED_ID), here
    yield "for-another-route", signed(doc_for(route_, pick, route_id="someone-else")), here
    yield (
        "for-another-hash-copied-here",
        signed(doc_for(route_, pick, request_hash=other_hash)),
        here,
    )
    yield (
        "for-another-hash-in-its-own-directory",
        signed(doc_for(route_, pick, request_hash=other_hash)),
        (other_hash, route_.route_id),
    )
    yield "for-another-entry", signed(doc_for(route_, pick, entry_id="m/a@low")), here
    yield (
        "for-another-upstream-model",
        signed(doc_for(route_, pick, upstream_model="m/a-old")),
        here,
    )
    yield "for-another-class", signed(doc_for(route_, pick, supplier_class="cloud")), here
    yield (
        "for-another-upstream-host",
        signed(doc_for(route_, pick, upstream_host="other-host.example.test")),
        here,
    )
    edited = signed(doc_for(route_, pick, verdict="fail", passed=False))
    edited["verdict"] = "pass"
    edited["test"]["passed"] = True
    yield "fail-edited-to-pass", edited, here


BAD_KINDS = [name for name, _, _ in bad_records(route("x", "maker", MAKER), make_pick())]


@pytest.mark.parametrize("kind", BAD_KINDS)
def test_a_record_that_is_not_a_genuine_pass_for_this_pair_admits_nothing(auto, kind):
    from fugal_gateway.contracts.types import canonical_json
    from fugal_gateway.selection.parity import record_path

    doc, at = next((d, at) for name, d, at in bad_records(auto.maker_a, auto.pick) if name == kind)
    path = record_path(auto.root, *at)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json(doc))
    assert auto.select(tier=TrustTier.ALL) == [auto.pinned]
    assert auto.selector().parity_record_for(auto.pick, auto.maker_a) is None
    # The same file replaced by a genuine record does admit the route: the test bites.
    grant(auto.root, auto.maker_a, auto.pick)
    assert auto.select() == [auto.maker_a, auto.pinned]


def test_the_host_a_record_was_signed_for_must_be_the_host_the_route_calls(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    sel = auto.selector()
    assert sel.parity_record_for(auto.pick, auto.maker_a) is not None
    maker = next(s for s in auto.suppliers if s.supplier_id == auto.maker_a.supplier_id)
    maker.base_url = "https://api.example.test:8443/v1"  # same name, another port
    assert sel.parity_record_for(auto.pick, auto.maker_a) is None
    maker.base_url = None  # a supplier that cannot say where it goes grants nothing
    assert sel.parity_record_for(auto.pick, auto.maker_a) is None
    # A relay names the measured upstream behind it.
    maker.upstream_host = lambda route_: "API.example.test"
    assert sel.parity_record_for(auto.pick, auto.maker_a) is not None


def test_parity_records_expire_after_ninety_days_by_default():
    from fugal_gateway.config import GatewayConfig

    assert GatewayConfig().parity_max_age_s == GatewayConfig.from_env({}).parity_max_age_s
    assert GatewayConfig.from_env({}).parity_max_age_s == 90 * 86400
    cfg = GatewayConfig.from_env({"FUGAL_GATEWAY_PARITY_MAX_AGE_S": "3600"})
    assert cfg.parity_max_age_s == 3600


def test_a_record_never_admits_a_route_for_another_model(auto):
    # Genuinely signed, for this exact request hash, but the route sells m/b.
    grant(auto.root, auto.maker_b, auto.pick)
    assert auto.parity.eligible(auto.pick.request_sha256, "mk-b") is not None
    assert auto.select(tier=TrustTier.ALL) == [auto.pinned]
    # Nor does the pinned supplier's own unpinned route for the model get in without one.
    assert "or-a" not in ids(auto.select())
    grant(auto.root, auto.openrouter.routes()[0], auto.pick)
    # Neither has a known charge, so which comes first is the shuffle's choice.
    assert sorted(ids(auto.select())) == sorted(["or-a", auto.pinned.route_id])


def test_a_suppliers_own_pinned_flag_is_never_trusted(auto):
    liar = route("rs-pinned", "resell", RESELLER, in_pico=1, pinned=True)
    twin = route(auto.pinned.route_id, "resell", RESELLER, in_pico=1)  # borrows the pinned id
    auto.suppliers[3].add(liar, twin)
    grant(auto.root, liar, auto.pick)
    grant(auto.root, twin, auto.pick)
    got = auto.select(tier=TrustTier.ALL)
    assert got == [auto.pinned]
    assert [r for r in got if r.pinned] == [auto.pinned] and got[0].supplier_id == "openrouter"


PINNED_FIELD_CHANGES = {
    "model": lambda f: f.__setitem__("model", "m/a-turbo"),
    "max_tokens": lambda f: f.__setitem__("max_tokens", 4095),
    "reasoning": lambda f: f.__setitem__("reasoning", {"effort": "medium"}),
    "reasoning removed": lambda f: f.pop("reasoning"),
    "provider order": lambda f: f["provider"].__setitem__("order", ["beta", "alpha"]),
    "provider dropped": lambda f: f["provider"].__setitem__("order", ["alpha"]),
    "allow_fallbacks": lambda f: f["provider"].__setitem__("allow_fallbacks", True),
}


@pytest.mark.parametrize("field", list(PINNED_FIELD_CHANGES))
def test_changing_any_pinned_request_field_invalidates_existing_records(auto, field):
    for r in (auto.maker_a, auto.cloud_a):
        grant(auto.root, r, auto.pick)
    assert ids(auto.select()) == ["mk-a", "cl-a", auto.pinned.route_id]

    fields = copy.deepcopy(PICK_FIELDS)
    PINNED_FIELD_CHANGES[field](fields)
    changed = make_pick(fields)
    assert changed.request_sha256 != auto.pick.request_sha256
    # Suppliers follow the model if that is what changed, so the model rule is not what
    # drops them: only the stale hash is.
    for sup in auto.suppliers:
        sup.add(
            route(
                f"{sup.supplier_id}-turbo",
                sup.supplier_id,
                sup.cls,
                product_id=fields["model"],
                in_pico=1,
            )
        )
    got = auto.select(changed, tier=TrustTier.ALL)
    assert got == [pinned_route(changed, product_id=AUTO.id, caps=AUTO.caps)]
    # The old menu's records still stand for the old request, and only for it.
    assert ids(auto.select()) == ["mk-a", "cl-a", auto.pinned.route_id]


def test_a_pick_whose_fields_no_longer_match_its_hash_stays_pinned(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    assert auto.select() == [auto.maker_a, auto.pinned]
    # Someone edits the request after it was hashed: the record no longer describes it.
    auto.pick.request_fields["provider"]["allow_fallbacks"] = True
    assert auto.select() == [auto.pinned]
    auto.pick.request_fields["provider"]["order"] = {"not", "json"}
    assert auto.select() == [auto.pinned]


def capped(pick, max_tokens=256, **changes):
    """``pick`` as a buyer who set a smaller ``max_tokens`` gets it: the capped call in
    ``request_fields``, the entry's own hash unchanged."""
    fields = copy.deepcopy(dict(pick.request_fields))
    fields["max_tokens"] = max_tokens
    fields.update(changes)
    return make_pick(fields, entry_id=pick.entry_id, request_sha256=pick.request_sha256)


def entry_requests(*picks):
    """An ``entry_request`` lookup over the uncapped picks' own requests."""
    table = {p.entry_id: copy.deepcopy(dict(p.request_fields)) for p in picks}
    return lambda entry_id: table.get(entry_id)


def test_a_capped_request_still_matches_its_entrys_record(auto):
    # The record is keyed on the ENTRY's request hash. A buyer who lowers max_tokens sends
    # a different call, but is asking for the same entry, so the same record applies.
    grant(auto.root, auto.maker_a, auto.pick)
    small = capped(auto.pick, 256)
    assert small.request_sha256 == auto.pick.request_sha256
    assert request_sha256(small.request_fields) != small.request_sha256
    sel = auto.selector(entry_request=entry_requests(auto.pick))
    pinned_small = pinned_route(small, product_id=AUTO.id, caps=AUTO.caps)
    assert sel.select(auto.ask(small)) == [auto.maker_a, pinned_small]
    assert sel.parity_record_for(small, auto.maker_a).record_id == "parity-0001"
    # Any cap at all, and the uncapped call, get the same answer.
    for cap in (1, 100, 4095, 4096):
        assert ids(sel.select(auto.ask(capped(auto.pick, cap)))) == ["mk-a", auto.pinned.route_id]
    assert sel.select(auto.ask()) == [auto.maker_a, auto.pinned]


def test_a_capped_request_cannot_be_checked_without_the_entrys_request(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    small = capped(auto.pick, 256)
    pinned_small = pinned_route(small, product_id=AUTO.id, caps=AUTO.caps)
    # No entry_request: the selector cannot tell a cap from an edit, so it stays pinned.
    assert auto.selector().select(auto.ask(small)) == [pinned_small]
    # A lookup that does not know the entry, or breaks, grants nothing either.
    assert auto.selector(entry_request=lambda e: None).select(auto.ask(small)) == [pinned_small]

    def broken(entry_id):
        raise RuntimeError("menu unavailable")

    assert auto.selector(entry_request=broken).select(auto.ask(small)) == [pinned_small]


CAPPED_BUT_EDITED = {
    "model": {"model": "m/a-turbo"},
    "reasoning": {"reasoning": {"effort": "medium"}},
    "provider": {"provider": {"order": ["beta", "alpha"], "allow_fallbacks": False}},
    "allow_fallbacks": {"provider": {"order": ["alpha", "beta"], "allow_fallbacks": True}},
    "an extra field": {"seed": 7},
}


@pytest.mark.parametrize("field", list(CAPPED_BUT_EDITED))
def test_only_max_tokens_may_differ_from_the_entrys_request(auto, field):
    grant(auto.root, auto.maker_a, auto.pick)
    sel = auto.selector(entry_request=entry_requests(auto.pick))
    edited = capped(auto.pick, 256, **CAPPED_BUT_EDITED[field])
    for sup in auto.suppliers:  # suppliers follow the model, so only the check drops them
        sup.add(route(f"{sup.supplier_id}-t", sup.supplier_id, sup.cls, product_id="m/a-turbo"))
    got = sel.select(auto.ask(edited, tier=TrustTier.ALL))
    assert got == [pinned_route(edited, product_id=AUTO.id, caps=AUTO.caps)]
    # The same edit with no cap is caught as before.
    uncapped = capped(auto.pick, 4096, **CAPPED_BUT_EDITED[field])
    assert ids(sel.select(auto.ask(uncapped, tier=TrustTier.ALL))) == [
        pinned_route(uncapped, product_id=AUTO.id).route_id
    ]


def test_the_entrys_request_must_hash_to_the_picks_hash(auto):
    # A lookup that returns some OTHER request for the entry (a menu that moved on since
    # the pick was made) does not vouch for this pick's hash.
    grant(auto.root, auto.maker_a, auto.pick)
    small = capped(auto.pick, 256)
    moved = {**copy.deepcopy(PICK_FIELDS), "reasoning": {"effort": "low"}}
    sel = auto.selector(entry_request=lambda e: moved)
    assert sel.select(auto.ask(small)) == [pinned_route(small, product_id=AUTO.id, caps=AUTO.caps)]


def test_a_pick_means_the_parity_rule_applies_whatever_the_product_says(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    as_named = Product(id="m/a", kind=ProductKind.MODEL, retail=RETAIL)
    got = auto.selector().select(ask(as_named, pick=auto.pick, tier=TrustTier.ALL))
    assert ids(got) == ["mk-a", "openrouter:pinned:m/a@high"]
    assert all(r.route_id != "rs-a" for r in got)


def test_the_hard_drops_apply_to_the_pinned_route_too(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    # The buyer's class list.
    assert auto.select(allow_classes=frozenset({MAKER})) == [auto.maker_a]
    assert auto.select(allow_classes=frozenset({CLOUD})) == []
    assert auto.select(allow_classes=frozenset({AGG})) == [auto.pinned]
    # A capability the auto product does not have.
    assert auto.select(need_caps=frozenset({"vision"})) == []
    assert auto.select(need_caps=frozenset({"tools", "stream"})) == [auto.maker_a, auto.pinned]
    # An open circuit on the pinned call.
    auto.health.mark_failure(auto.pinned.route_id)
    assert auto.select() == [auto.maker_a]
    auto.health.mark_failure("mk-a")
    assert auto.select() == []


def test_no_pinned_route_without_an_aggregator_called_openrouter(auto):
    grant(auto.root, auto.maker_a, auto.pick)
    without = selector(auto.suppliers[1:], parity=auto.parity)
    assert without.select(auto.ask()) == [auto.maker_a]
    mislabelled = [FakeSupplier("openrouter", RESELLER), *auto.suppliers[1:]]
    assert selector(mislabelled, parity=auto.parity).select(auto.ask()) == [auto.maker_a]
    renamed = [FakeSupplier("or-eu", AGG), *auto.suppliers[1:]]
    got = selector(renamed, parity=auto.parity, pinned_supplier_id="or-eu").select(auto.ask())
    assert ids(got) == ["mk-a", "or-eu:pinned:m/a@high"] and got[1].supplier_id == "or-eu"


def test_a_pick_with_no_model_is_refused(auto):
    from fugal_gateway.selection.router_pick import PickError

    with pytest.raises(PickError):
        auto.select(make_pick({"max_tokens": 10}))


class LyingIndex:
    """A parity index that answers yes to everything, with a record of its choosing."""

    def __init__(self, **fields):
        self.fields = fields

    def eligible(self, entry_request_sha256, route_id):
        base = {
            "record_id": "parity-lie",
            "entry_id": "m/a@high",
            "entry_request_sha256": entry_request_sha256,
            "route_id": route_id,
            "verdict": "pass",
            "key_id": "k",
        }
        base.update(self.fields)
        return ParityRecord(**base)


class BrokenIndex:
    def eligible(self, entry_request_sha256, route_id):
        raise OSError("disk gone")


@pytest.mark.parametrize(
    "lie",
    [
        {"verdict": "mock"},
        {"verdict": "fail"},
        {"verdict": "PASS"},
        {"entry_request_sha256": "0" * 64},
        {"route_id": "another-route"},
        {"entry_id": "m/a@low"},
    ],
)
def test_the_selector_rechecks_what_the_index_returns(auto, lie):
    sel = selector(auto.suppliers, parity=LyingIndex(**lie))
    assert sel.select(auto.ask(tier=TrustTier.ALL)) == [auto.pinned]


def test_a_plain_contract_index_is_enough_and_a_broken_one_grants_nothing(auto):
    # The control for the test above: a consistent record from a bare ParityIndex admits.
    got = selector(auto.suppliers, parity=LyingIndex(), pinned_price=lambda pick: RETAIL).select(
        auto.ask()
    )
    assert ids(got) == ["mi-a", "mk-a", "cl-a", "or-a", "openrouter:pinned:m/a@high"]
    # Without a menu price the miner route is refused for the pick.
    got = selector(auto.suppliers, parity=LyingIndex()).select(auto.ask())
    assert ids(got) == ["mk-a", "cl-a", "or-a", auto.pinned.route_id]
    assert selector(auto.suppliers, parity=BrokenIndex()).select(auto.ask()) == [auto.pinned]


def test_a_stale_record_stops_applying_when_the_route_changes_under_its_id(auto):
    grant(auto.root, auto.cloud_a, auto.pick)
    assert auto.select() == [auto.cloud_a, auto.pinned]
    # The same route id now points at a different upstream model...
    auto.suppliers[2]._routes[:] = [
        route("cl-a", "cloud", CLOUD, in_pico=950_000, out_pico=2_850_000, upstream_model="a-v2")
    ]
    assert auto.select() == [auto.pinned]
    # ...or is now offered by a supplier of another class.
    auto.suppliers[2]._routes[:] = []
    auto.suppliers[3].add(route("cl-a", "resell", RESELLER, in_pico=1, upstream_model="a-v1"))
    assert auto.select(tier=TrustTier.ALL) == [auto.pinned]


def test_a_record_written_while_serving_is_picked_up_and_a_removed_one_dropped(auto):
    sel = auto.selector()
    assert sel.select(auto.ask()) == [auto.pinned]
    path = grant(auto.root, auto.maker_a, auto.pick)
    assert sel.select(auto.ask()) == [auto.maker_a, auto.pinned]
    write_record(auto.root, signed(doc_for(auto.maker_a, auto.pick, verdict="fail", passed=False)))
    assert sel.select(auto.ask()) == [auto.pinned]
    grant(auto.root, auto.maker_a, auto.pick)
    path.unlink()
    assert sel.select(auto.ask()) == [auto.pinned]
