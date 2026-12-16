"""Conversations and route order (2026-12-13, owner plan phase 3).

- Routes are ordered by what THIS request is expected to cost (``expected_usage``): its
  input at the rates for its size, long context included, not a fixed reference request.
- The conversation's own route is priced with its warm prompt cache when how warm it is is
  known, and wins only when that makes it the cheaper choice; when it is not known the
  route goes first, as before.
- Miners tied on price share traffic fairly per HOTKEY, however many workers each runs.
"""

from __future__ import annotations

import dataclasses
from collections import Counter

from fugal_gateway.contracts.money import LongContext, PriceRow, Usage
from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.selection.health import HealthRegistry

from .helpers import HOTKEY_A, HOTKEY_B, FakeSupplier, named, route
from .test_select import Clock, ask, ids, selector

MAKER, MINER = SupplierClass.MAKER, SupplierClass.MINER
RETAIL = PriceRow(in_pico=10_000_000, out_pico=50_000_000, cached_in_pico=1_000_000)


def priced(route_id: str, row: PriceRow, cls: SupplierClass = MAKER, **kw):
    r = route(route_id, route_id, cls, in_pico=1, **kw)
    return dataclasses.replace(r, price=row)


def test_an_input_heavy_request_is_ordered_by_its_own_usage_not_the_reference():
    cheap_in = priced("cheap-in", PriceRow(in_pico=1_000_000, out_pico=9_000_000))
    cheap_out = priced("cheap-out", PriceRow(in_pico=3_000_000, out_pico=2_000_000))
    sups = [
        FakeSupplier(cheap_in.supplier_id, MAKER, [cheap_in]),
        FakeSupplier(cheap_out.supplier_id, MAKER, [cheap_out]),
    ]
    product = named(retail=RETAIL)
    # The reference request (1M in, 1M out): 10 vs 5 per token pair -> cheap-out first.
    assert ids(selector(sups).select(ask(product)))[0] == "cheap-out"
    # An agent turn: 50,000 tokens in, 500 out -> cheap-in first.
    agent = Usage(input_tokens=50_000, output_tokens=500)
    assert ids(selector(sups).select(ask(product, expected_usage=agent)))[0] == "cheap-in"


def test_long_context_rates_count_when_the_request_is_above_the_threshold():
    tiered = priced(
        "tiered",
        PriceRow(
            in_pico=1_000_000,
            out_pico=1_000_000,
            long_context=LongContext(100_000, PriceRow(in_pico=5_000_000, out_pico=5_000_000)),
        ),
    )
    flat = priced("flat", PriceRow(in_pico=2_000_000, out_pico=2_000_000))
    sups = [
        FakeSupplier(tiered.supplier_id, MAKER, [tiered]),
        FakeSupplier(flat.supplier_id, MAKER, [flat]),
    ]
    product = named(retail=PriceRow(in_pico=9_000_000, out_pico=9_000_000))
    short = Usage(input_tokens=10_000, output_tokens=100)
    long = Usage(input_tokens=150_000, output_tokens=100)
    assert ids(selector(sups).select(ask(product, expected_usage=short)))[0] == "tiered"
    assert ids(selector(sups).select(ask(product, expected_usage=long)))[0] == "flat"


def _warm_world(warm_bp):
    """Two routes: ``home`` (the conversation's, input 3, cached 0.3) and ``away`` (input
    2.5, no cache rate). Cold, away is cheaper; warm, home is."""
    home = priced("home", PriceRow(in_pico=3_000_000, out_pico=10_000_000, cached_in_pico=300_000))
    away = priced("away", PriceRow(in_pico=2_500_000, out_pico=10_000_000))
    sups = [
        FakeSupplier(home.supplier_id, MAKER, [home]),
        FakeSupplier(away.supplier_id, MAKER, [away]),
    ]
    health = HealthRegistry()
    health.mark_success("home", affinity_key="conv-1", cached_bp=warm_bp)
    return sups, health


def test_a_warm_conversation_stays_on_its_route_when_its_cache_makes_it_cheaper():
    turn = Usage(input_tokens=40_000, output_tokens=500)
    product = named(retail=RETAIL)
    sups, health = _warm_world(9_000)  # 90% of the last answer's input was a cache read
    got = ids(
        selector(sups, health=health).select(
            ask(product, affinity_key="conv-1", expected_usage=turn)
        )
    )
    assert got[0] == "home"


def test_a_cold_conversation_moves_to_the_cheaper_route():
    turn = Usage(input_tokens=40_000, output_tokens=500)
    product = named(retail=RETAIL)
    sups, health = _warm_world(0)  # measured: nothing was read from a cache
    got = ids(
        selector(sups, health=health).select(
            ask(product, affinity_key="conv-1", expected_usage=turn)
        )
    )
    assert got[0] == "away"


def test_when_warmth_is_unknown_the_conversations_route_goes_first_as_before():
    home = priced("home", PriceRow(in_pico=3_000_000, out_pico=10_000_000))
    away = priced("away", PriceRow(in_pico=1_000_000, out_pico=1_000_000))
    sups = [
        FakeSupplier(home.supplier_id, MAKER, [home]),
        FakeSupplier(away.supplier_id, MAKER, [away]),
    ]
    health = HealthRegistry()
    health.mark_success("home", affinity_key="conv-1")  # no usage reported: warmth unknown
    turn = Usage(input_tokens=1_000, output_tokens=100)
    got = ids(
        selector(sups, health=health).select(
            ask(named(retail=RETAIL), affinity_key="conv-1", expected_usage=turn)
        )
    )
    assert got[0] == "home"


def test_warmth_is_forgotten_with_the_binding():
    clock = Clock()
    health = HealthRegistry(clock=clock, affinity_ttl_s=60)
    health.mark_success("r", affinity_key="k", cached_bp=7_500)
    assert health.warmth("k") == 7_500 and health.affinity("k") == "r"
    clock.t = 61
    assert health.warmth("k") is None and health.affinity("k") is None
    health.mark_success("r", affinity_key="k", cached_bp=99_999)
    assert health.warmth("k") == 10_000  # clamped to the whole input
    health.forget_affinity("k")
    assert health.warmth("k") is None


def test_tied_miners_share_fairly_per_hotkey_however_many_workers_each_runs():
    """Hotkey A runs eight workers, hotkey B one, all at the same price: B comes first about
    half the time (it was one ticket in nine)."""
    many = [
        route(f"a{i}", "relay", MINER, in_pico=900_000, hotkey=HOTKEY_A, worker_id=f"w{i}")
        for i in range(8)
    ]
    one = route("b", "relay", MINER, in_pico=900_000, hotkey=HOTKEY_B, worker_id="solo")
    sups = [FakeSupplier("relay", MINER, [*many, one])]
    firsts: Counter = Counter()
    n = 2000
    for seed in range(n):
        got = selector(sups, seed=seed).select(ask(named(retail=None)))
        firsts[got[0].miner_hotkey] += 1
    # Binomial(2000, 1/2): sd about 22. Fixed seeds, so this cannot flake.
    assert 900 <= firsts[HOTKEY_B] <= 1100, firsts


def test_a_flaky_miner_is_charged_for_it_and_a_very_flaky_one_goes_behind():
    steady = dataclasses.replace(
        route("steady", "relay", MINER, in_pico=1_000_000, hotkey=HOTKEY_A, worker_id="s"),
        reliability_fail_bp=0,
    )
    shaky = dataclasses.replace(
        route("shaky", "relay", MINER, in_pico=950_000, hotkey=HOTKEY_B, worker_id="k"),
        reliability_fail_bp=1_000,  # fails 10%: 950 * 1.1 = 1045 > 1000
    )
    sups = [FakeSupplier("relay", MINER, [steady, shaky])]
    assert ids(selector(sups).select(ask(named(retail=None)))) == ["steady", "shaky"]
    broken = dataclasses.replace(shaky, route_id="broken", reliability_fail_bp=3_000)
    cheap_broken = dataclasses.replace(broken, price=PriceRow(in_pico=1, out_pico=1))
    sups = [FakeSupplier("relay", MINER, [steady, cheap_broken])]
    # Very flaky (30% > 20%): behind, however cheap.
    assert ids(selector(sups).select(ask(named(retail=None)))) == ["steady", "broken"]


def test_a_route_far_slower_than_the_others_goes_behind():
    a = priced("fast-a", PriceRow(in_pico=2_000_000, out_pico=2_000_000))
    b = priced("fast-b", PriceRow(in_pico=2_100_000, out_pico=2_100_000))
    slow = priced("slow", PriceRow(in_pico=1_000_000, out_pico=1_000_000))
    sups = [FakeSupplier(r.supplier_id, MAKER, [r]) for r in (a, b, slow)]
    health = HealthRegistry()
    for _ in range(10):
        health.note_speed("fast-a", 800)
        health.note_speed("fast-b", 900)
        health.note_speed("slow", 30_000)
    got = ids(selector(sups, health=health).select(ask(named(retail=RETAIL))))
    assert got == ["fast-a", "fast-b", "slow"]
    # Without the measurements the cheapest goes first.
    assert ids(selector(sups).select(ask(named(retail=RETAIL))))[0] == "slow"
