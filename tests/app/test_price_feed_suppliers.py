"""``GET /v1/prices`` per supplier (launch gate 11, 2026-12-14; docs/WEB_CONTRACT.md): each
model's one price, the suppliers that can serve it by id in the order requests go (each at
its own price, sealed / keeps-nothing read from the routes), the top-level ``key_suppliers``
with ``cheapest_on``, and the preset fields gone. Same board, same billing code; supplier ids
are public, route ids and hotkeys never are."""

from __future__ import annotations

import copy
import dataclasses
import json
import random
from types import SimpleNamespace

from fugal_gateway import board as B
from fugal_gateway import cli
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.handlers.limits import RateLimiter
from fugal_gateway.selection import DefaultSelector, HealthRegistry
from tests.shape import assert_same_shape, load_fixture

from .test_price_board import HOT_A, HOT_B, MODEL, RESELLER, Miners, fixture
from .test_price_feed import feed, pico


def gw_with(*, attested=(), zdr=()):
    """The price board's fixture, with the named miner workers marked attested / zdr."""
    catalog, selector, pricing = fixture(cheap_miner_down=False)
    suppliers = list(selector._suppliers)
    miners = next(s for s in suppliers if isinstance(s, Miners))
    miners._routes = [
        dataclasses.replace(r, attested=r.worker_id in attested, zdr=r.worker_id in zdr)
        for r in miners._routes
    ]
    selector = DefaultSelector(
        suppliers, cli.NoParity(), HealthRegistry(), random.Random(0), pricing=PricingConfig()
    )
    return SimpleNamespace(
        catalog=catalog,
        selector=selector,
        pricing=pricing,
        suppliers={s.supplier_id: s for s in suppliers},
        route_limiter=RateLimiter(100),
        client_ip=lambda request: "203.0.113.7",
    )


def _no_upstream_class(body):
    body = copy.deepcopy(body)
    for m in body["models"]:
        if isinstance(m.get("best"), dict):
            m["best"].pop("upstream_class", None)
    return body


async def test_the_feed_matches_the_fixture_shape():
    _, body, _ = await feed(gw_with(attested={"wk_a", "wk_b"}))
    assert_same_shape(_no_upstream_class(body), _no_upstream_class(load_fixture("prices")))
    for gone in ("presets", "default_preset"):
        assert gone not in body
    for m in body["models"]:
        for gone in ("direct", "verified", "zdr", "providers"):
            assert gone not in m


async def test_one_entry_per_supplier_in_the_order_requests_go():
    gw = gw_with(attested={"wk_a", "wk_b"})
    _, body, _ = await feed(gw)
    m = next(x for x in body["models"] if x["id"] == MODEL)
    assert [(e["id"], e["label"]) for e in m["suppliers"]] == [
        ("miner", "Independent operator (TEE)"),  # both miners: one supplier, the cheaper
        ("cheaper", "Reseller"),  # the fixture's "cheaper" has no company name: its class
        ("maker", "Model maker"),
        ("openrouter", "OpenRouter"),
    ]
    miner, reseller, maker, openrouter = m["suppliers"]
    assert miner == {
        "id": "miner",
        "label": "Independent operator (TEE)",
        "price": {"in": 0.39375, "out": 3.15, "cached_in": miner["price"]["cached_in"]},
        # A posted price is the bill: typical and max are the same, exact.
        "price_max": miner["price"],
        "price_basis": "exact",
        "price_measured": None,
        "estimated": False,
        "price_checked_at": None,  # a miner's posted price: no refresh confirms it
        "sealed": True,  # both miners' routes attested
        "keeps_nothing": False,
        "e2ee": False,  # attested, but not end-to-end encrypted
        "zero_retention": False,  # miners: not both keep nothing
    }
    assert miner["price"]["cached_in"] <= miner["price"]["in"]
    assert (m["price"]["in"], m["price"]["out"]) == (0.39375, 3.15)  # the first serves
    assert reseller["sealed"] is reseller["keeps_nothing"] is False
    assert openrouter["estimated"] is True and "cached_in" not in openrouter["price"]
    totals = [e["price"]["in"] + e["price"]["out"] for e in m["suppliers"]]
    assert totals == sorted(totals)  # selection's order: cheapest first here


async def test_sealed_and_keeps_nothing_hold_only_when_every_route_of_the_supplier_has_it():
    _, body, _ = await feed(gw_with(attested={"wk_a"}, zdr={"wk_a", "wk_b"}))
    m = next(x for x in body["models"] if x["id"] == MODEL)
    miner = next(e for e in m["suppliers"] if e["id"] == "miner")
    assert (miner["sealed"], miner["keeps_nothing"]) == (False, True)  # wk_b is not attested
    ks = next(e for e in body["key_suppliers"] if e["id"] == "miner")
    assert (ks["sealed"], ks["keeps_nothing"]) == (False, True)


async def test_the_price_is_the_billing_codes_charge_on_the_first_route():
    gw = gw_with()
    _, body, _ = await feed(gw)
    m = next(x for x in body["models"] if x["id"] == MODEL)
    board = next(
        b for b in B.build_board(gw.catalog, gw.selector, gw.pricing) if b.product_id == MODEL
    )
    first = {r.route_id: r for r in board.routes}[board.choice_all]
    assert first.route_id == f"miner:wk_a:openai:{MODEL}"
    assert pico(m["price"]["in"]) == first.buyer_in_pico
    assert pico(m["price"]["cached_in"]) == first.cached_in_pico
    assert pico(m["suppliers"][0]["price"]["out"]) == first.buyer_out_pico


async def test_a_route_out_of_service_is_not_a_supplier():
    gw = gw_with()
    for wk in ("wk_a", "wk_b"):
        gw.selector._health.mark_down(f"miner:{wk}:openai:{MODEL}")
    board = next(
        b for b in B.build_board(gw.catalog, gw.selector, gw.pricing) if b.product_id == MODEL
    )
    assert all(e["id"] != "miner" for e in B.feed_suppliers(board))


async def test_cheapest_on_counts_the_models_a_supplier_is_first_on():
    _, body, _ = await feed(gw_with())
    ks = {e["id"]: e for e in body["key_suppliers"]}
    assert ks["miner"]["cheapest_on"] == 1 and ks["miner"]["models"] == 1
    assert ks["cheaper"]["cheapest_on"] == 0 and ks["cheaper"]["models"] >= 1
    assert ks["openrouter"]["router"] is True


async def test_capabilities_and_the_router_row():
    _, body, _ = await feed(gw_with())
    rows = {m["id"]: m for m in body["models"]}
    assert rows[MODEL]["capabilities"] == ["stream", "tools"]
    auto = rows["fugal/auto"]
    assert auto["price"] is auto["best"] is None and auto["suppliers"] == []
    assert "context_tokens" not in rows[MODEL]  # the catalog holds no context window


async def test_no_hotkey_route_or_worker_id_anywhere():
    _, body, _ = await feed(gw_with(attested={"wk_a"}, zdr={"wk_a"}))
    text = json.dumps(body)
    for private in (HOT_A, HOT_B, "wk_a", "wk_b", "miner:", "route_id", "supplier_id"):
        assert private not in text, private


def test_route_flags_come_from_where_routes_are_built():
    from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec
    from fugal_gateway.suppliers.rules import RequestRules, forces_zdr

    def routes(force_body, cls=SupplierClass.RESELLER):
        return OpenAICompatSupplier(
            supplier_id="x",
            cls=cls,
            base_url="https://x.test/v1",
            key_env="X_API_KEY",
            routes=[RouteSpec(product_id=MODEL, price=RESELLER)],
            rules=RequestRules(force_body=force_body),
        ).routes()

    assert routes({"zdr": True})[0].zdr is True  # Cheaper Inference's flag
    assert routes({"provider": {"zdr": True}})[0].zdr is True  # Engy's
    assert routes({"store": False})[0].zdr is False  # OpenAI's: not zero retention
    assert forces_zdr({"provider.zdr": True}) and not forces_zdr({"provider.zdr": False})
    assert not forces_zdr({"provider.data_collection": "deny"})
    assert routes({})[0].attested is False
    assert routes({}, SupplierClass.ATTESTED_HOST)[0].attested is True
