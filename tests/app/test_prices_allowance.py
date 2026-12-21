"""``GET /v1/prices`` per model ``allowance`` (2026-12-21, additive).

The site's Settings page lists the models the lock allowance works on. It guessed from the
feed and had to leave out the 15 long-context models and could still be wrong (a Fugal
supplier missing from the list at that moment, a price-book row above the catalog row, the
lockers' pool switch closed while the buyers' is open: fugal-web PR #110). The gateway now
says it per model, with the same functions the answer path uses
(``handlers.answer.allowance_cover``), only while the stake allowance is on. Fakes only."""

from __future__ import annotations

import json
import pathlib
import types

import pytest

from fugal_gateway import board as price_board
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.types import (
    CostSource,
    PayTier,
    ProductKind,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.handlers import answer as A
from fugal_gateway.registry.offers import miner_price
from tests.fakes.miners import FakeMinerSupplier, miner_answering
from tests.registry.test_ramp import ramp_doc, supplier_for

from . import world as W
from .test_credits_support import STAKE_ENV, build_credit_world
from .test_lock_serve import DEAR_PRICE, _switches
from .test_lock_serve import _world as lock_world
from .test_miners_only_rails import CHAT, DOLLAR, NAMED, plans

ROOT = pathlib.Path(__file__).resolve().parents[2]
PRODUCTION = load_catalog(ROOT / "deploy" / "catalog.production.json")
PROD = PricingConfig.from_env(
    {
        "FUGAL_PRICING_POLICY": "aggregator=market",
        "FUGAL_BILL_MARKUP_BP": "500",
        "FUGAL_BILL_MARKUP_BP_BY_CLASS": "miner=0",
    }
)
CODES = {
    A.ALLOWANCE_COVERED,
    A.ALLOWANCE_NOT_NAMED,
    A.ALLOWANCE_NO_FUGAL_ROUTE,
    A.ALLOWANCE_NO_PRICED_ROUTE,
    A.ALLOWANCE_NO_MINER,
    A.ALLOWANCE_LOCKERS_CLOSED,
    A.ALLOWANCE_MINER_NOT_CHEAPER,
}


async def _feed(w) -> dict[str, dict]:
    w.gw._prices_cache = None
    r = await w.get("/v1/prices")
    assert r.status_code == 200, r.text
    return {m["id"]: m for m in r.json()["models"]}


async def _stake_tier(w, monkeypatch) -> PayTier:
    seen = plans(monkeypatch)
    r = await w.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    return seen[-1].pay_tier


# ---- the app world: the flag and the answer path agree ---------------------------------


async def test_a_cheap_miner_covers_the_model_and_the_request_agrees(tmp_path, monkeypatch):
    w = lock_world(tmp_path)  # w1 below Fugal's cheapest route, w2 above it
    try:
        feed = await _feed(w)
        assert feed[W.MODEL]["allowance"] == {"covered": True, "why": "covered"}
        assert feed["fugal/auto"]["allowance"] == {"covered": False, "why": "not_a_named_model"}
        assert {m["allowance"]["why"] for m in feed.values()} <= CODES
        assert await _stake_tier(w, monkeypatch) is PayTier.STAKE
    finally:
        await w.aclose()


async def test_only_a_dear_miner_is_not_cheaper_and_the_request_agrees(tmp_path, monkeypatch):
    dear = FakeMinerSupplier("w2", miner_answering(), product_id=W.MODEL, price=DEAR_PRICE)
    w = build_credit_world(tmp_path, STAKE_ENV, more_suppliers={"w2": dear})
    try:
        w.sb.set_usage(W.USER, 20, 0)
        w.sb.set_credit(W.USER, 5 * DOLLAR)
        w.sb.set_allowance(W.USER, DOLLAR)
        feed = await _feed(w)
        assert feed[W.MODEL]["allowance"] == {"covered": False, "why": "miner_not_cheaper"}
        assert await _stake_tier(w, monkeypatch) is PayTier.PAID
    finally:
        await w.aclose()


async def test_no_miner_offers_it(tmp_path):
    w = build_credit_world(tmp_path, STAKE_ENV)
    try:
        feed = await _feed(w)
        assert feed[W.MODEL]["allowance"] == {"covered": False, "why": "no_miner"}
        # A catalog product with no Fugal route at all: check A.
        assert feed[W.SOL_PRO]["allowance"]["why"] in ("no_fugal_route", "no_priced_fugal_route")
    finally:
        await w.aclose()


async def test_lockers_closed_buyers_open(tmp_path, monkeypatch):
    w = lock_world(tmp_path)
    try:
        _switches(w, lockers=False, buyers=True)
        feed = await _feed(w)
        row = feed[W.MODEL]
        assert row["allowance"] == {"covered": False, "why": "lockers_pool_closed"}
        # The buyers' figures still show the miner (the guess the site could not make).
        assert row["best"]["supplier_class"] == "miner"
        assert await _stake_tier(w, monkeypatch) is PayTier.PAID
        _switches(w, lockers=True, buyers=False)
        feed = await _feed(w)
        assert feed[W.MODEL]["allowance"] == {"covered": True, "why": "covered"}
        assert feed[W.MODEL]["best"]["supplier_class"] != "miner"
    finally:
        await w.aclose()


async def test_the_flag_reveals_nothing_per_miner(tmp_path):
    w = lock_world(tmp_path)
    try:
        feed = await _feed(w)
        assert set(feed[W.MODEL]["allowance"]) == {"covered", "why"}
        text = json.dumps([m["allowance"] for m in feed.values()])
        assert "w1" not in text and "w2" not in text and "miner:" not in text
    finally:
        await w.aclose()


async def test_off_the_feed_is_exactly_as_before(tmp_path, monkeypatch):
    """With FUGAL_GATEWAY_STAKE_ALLOWANCE off, the coverage is never applied: no row gets
    the field and the feed's bytes are those of the code path without it."""

    def never(*a, **k):
        raise AssertionError("applied with the stake allowance off")

    monkeypatch.setattr(price_board, "with_allowance", never)
    w = W.build_world(tmp_path)
    try:
        r = await w.get("/v1/prices")
        assert r.status_code == 200, r.text
        assert all("allowance" not in m for m in r.json()["models"])
        assert A.allowance_coverage(w.gw) is None
    finally:
        await w.aclose()


async def test_the_flag_rides_the_feeds_60_second_cache(tmp_path):
    w = lock_world(tmp_path)
    try:
        first = await _feed(w)
        assert first[W.MODEL]["allowance"]["covered"] is True
        _switches(w, lockers=False, buyers=True)
        r = await w.get("/v1/prices")  # cached: the same body, no new coverage read
        cached = {m["id"]: m for m in r.json()["models"]}
        assert cached[W.MODEL]["allowance"]["covered"] is True
    finally:
        await w.aclose()


# ---- a ramp-capped miner: price and switches, not the moment ---------------------------


def test_a_miner_at_its_ramp_cap_still_counts_one_closed_for_the_epoch_does_not(tmp_path):
    s, a, b = supplier_for(tmp_path, ramp_doc(max_concurrent=1), ramp_doc(open_=False))
    s._inflight[a.hotkey] = 1  # at its cap on calls in flight: routes() leaves it out now
    assert {r.miner_hotkey for r in s.routes()} == set()
    assert {r.miner_hotkey for r in s.offered_routes()} == {a.hotkey}
    s._inflight.clear()
    assert {r.miner_hotkey for r in s.routes()} == {a.hotkey}
    assert {r.miner_hotkey for r in s.offered_routes()} == {a.hotkey}
    s2, a2, b2 = supplier_for(tmp_path, None)
    assert s2.offered_routes() == s2.routes()


# ---- over the production catalog --------------------------------------------------------


class _Miner:
    cls = SupplierClass.MINER
    supplier_id = "miner"

    def __init__(self, routes, switches=(True, True)):
        self._routes, self._switches = tuple(routes), switches

    def offered_routes(self):
        return self._routes

    def routes(self):
        return self._routes

    def pool_switches(self):
        return self._switches


def _gw(routes, switches=(True, True)):
    return types.SimpleNamespace(
        catalog=PRODUCTION,
        pricing=PROD,
        prices=None,
        suppliers={"miner": _Miner(routes, switches)},
        credits=types.SimpleNamespace(
            config=types.SimpleNamespace(stake=types.SimpleNamespace(enabled=True))
        ),
    )


def _miner(product, bp):
    return SupplierRoute(
        route_id=f"miner:wk_a:venice:{product.id}",
        supplier_id="miner",
        cls=SupplierClass.MINER,
        product_id=product.id,
        upstream_model=product.id,
        cost_source=CostSource.PRICED,
        price=miner_price(product, bp),
        caps=product.caps,
        miner_hotkey="5FakeMinerHotkey" + "X" * 32,
        worker_id="wk_a",
        upstream_class=SupplierClass.AGGREGATOR,
    )


NAMED_PRODUCTS = [
    p for p in PRODUCTION.products.values() if p.kind is not ProductKind.AUTO and p.retail
]


@pytest.mark.parametrize("bp", [0, 3000, 4647, 6000])
def test_the_flag_is_what_the_allowance_admits_for_every_production_model(bp):
    routes = [_miner(p, bp) for p in NAMED_PRODUCTS]
    gw = _gw(routes)
    flags = A.allowance_coverage(gw)
    assert set(flags) == set(PRODUCTION.products)
    for p in NAMED_PRODUCTS:
        guard = A.cheapest_route_guard(gw, p)
        open_ = A.drop_closed_miners(gw, [_miner(p, bp)], A.PAYER_LOCKERS)
        admitted = bool(A.allowance_miner_routes(open_, readings=None, guard=guard))
        assert flags[p.id]["covered"] is admitted, (p.id, bp)
        if not guard.has_fugal_route:
            assert flags[p.id]["why"] in ("no_fugal_route", "no_priced_fugal_route")
        elif not admitted:
            assert flags[p.id]["why"] == "miner_not_cheaper"
    auto = [pid for pid, p in PRODUCTION.products.items() if p.kind is ProductKind.AUTO]
    assert auto and all(flags[pid]["why"] == "not_a_named_model" for pid in auto)
    if bp == 0:  # at the official price no miner is below Fugal's own price... except
        # where Fugal itself sells at the official price, and a miner at it ties: refused.
        assert not any(f["covered"] for f in flags.values())


def test_long_context_models_are_covered_where_the_guard_admits_them():
    long_ctx = [p for p in NAMED_PRODUCTS if p.retail.long_context is not None]
    assert len(long_ctx) >= 10
    flags = A.allowance_coverage(_gw([_miner(p, 6000) for p in long_ctx]))
    covered = [p.id for p in long_ctx if flags[p.id]["covered"]]
    assert covered  # the site had to leave all of them out
    for p in long_ctx:
        gw = _gw([_miner(p, 6000)])
        admitted = A.cheapest_route_guard(gw, p).admits(_miner(p, 6000))
        assert flags[p.id]["covered"] is (admitted and flags[p.id]["why"] == "covered")


def test_openrouter_only_models_are_never_covered():
    only_or = [
        p
        for p in NAMED_PRODUCTS
        if PRODUCTION.routes_for(p.id)
        and all(r.supplier_id.startswith("openrouter") for r in PRODUCTION.routes_for(p.id))
    ]
    assert only_or  # the Gemini and Grok models
    for bp in (4647, 9000):
        flags = A.allowance_coverage(_gw([_miner(p, bp) for p in only_or]))
        for p in only_or:
            assert flags[p.id] == {"covered": False, "why": "no_priced_fugal_route"}, p.id


def test_the_lockers_switch_closed_over_the_catalog():
    routes = [_miner(p, 6000) for p in NAMED_PRODUCTS]
    flags = A.allowance_coverage(_gw(routes, switches=(False, True)))
    for p in NAMED_PRODUCTS:
        assert flags[p.id]["covered"] is False
        assert flags[p.id]["why"] in (
            "lockers_pool_closed",
            "no_fugal_route",
            "no_priced_fugal_route",
        )


async def test_a_failing_flag_leaves_the_feed_up_without_it(tmp_path, monkeypatch, caplog):
    def broken(gw):
        raise RuntimeError("boom-SECRET-TEXT")

    monkeypatch.setattr(A, "allowance_coverage", broken)
    w = lock_world(tmp_path)
    try:
        r = await w.get("/v1/prices")
        assert r.status_code == 200, r.text
        assert all("allowance" not in m for m in r.json()["models"])
        lines = [rec.getMessage() for rec in caplog.records]
        assert any("allowance flag failed (RuntimeError)" in m for m in lines)
        assert not any("boom-SECRET-TEXT" in m for m in lines)  # never the exception text
    finally:
        await w.aclose()
