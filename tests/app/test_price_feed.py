"""``GET /v1/prices``: the public price feed, built from the price board (the selector's
own choice and order for a key that allows every supplier, charged by the billing code; per
supplier since 2026-12-14, launch gate 11). No private field, cached 60 s, a clean 503 when
the board cannot be built."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from fugal_gateway import board as B
from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.handlers import info
from fugal_gateway.handlers.limits import RateLimiter

from .test_price_board import HOT_A, HOT_B, MODEL, fixture


def gw_for(**kw):
    catalog, selector, pricing = fixture(**kw)
    return SimpleNamespace(
        catalog=catalog,
        selector=selector,
        pricing=pricing,
        route_limiter=RateLimiter(100),
        client_ip=lambda request: "203.0.113.7",
    )


def request():
    return Request({"type": "http", "method": "GET", "path": "/v1/prices", "headers": []})


async def feed(gw):
    r = await info.prices(gw, request())
    return r.status_code, json.loads(r.body), r.headers


def pico(x):
    """A feed number back to picodollars (dollars per million tokens x 10^12)."""
    return int(Decimal(repr(x)).scaleb(12))


async def test_values_are_the_boards_and_round_trip_to_the_picodollar():
    gw = gw_for(cheap_miner_down=False, cheap_upstream=SupplierClass.RESELLER)
    status, body, headers = await feed(gw)
    assert status == 200 and headers["cache-control"] == "public, max-age=60"
    assert (body["currency"], body["unit"]) == ("USD", "per_million_tokens")
    assert isinstance(body["updated_at"], int)
    for gone in ("presets", "default_preset"):
        assert gone not in body
    rows = {m["id"]: m for m in body["models"]}
    auto = rows["fugal/auto"]
    assert auto["list"] is auto["price"] is auto["best"] is None and auto["suppliers"] == []
    assert auto["note"] == "priced per answer by the model the router picks"
    board = next(
        b for b in B.build_board(gw.catalog, gw.selector, gw.pricing) if b.product_id == MODEL
    )
    m = rows[MODEL]
    for gone in ("direct", "verified", "zdr", "providers"):
        assert gone not in m
    assert m["maker"] == "openai"
    assert m["list"] == {"in": 1.25, "out": 10.0, "cached_in": 1.25, "cache_write": 1.25}
    line = {r.route_id: r for r in board.routes}[board.choice_all]
    assert pico(m["price"]["in"]) == line.buyer_in_pico
    assert pico(m["price"]["out"]) == line.buyer_out_pico
    assert f"{m['price']['in']:.6f}".rstrip("0").rstrip(".") == line.buyer_in
    assert pico(m["price"]["cached_in"]) == line.cached_in_pico
    assert set(m["price"]) == {"in", "out", "cached_in", "estimated", "price_checked_at"}
    # The deprecated Best-price object: the same figure, in its old shape.
    assert (m["best"]["in"], m["best"]["out"]) == (m["price"]["in"], m["price"]["out"])
    assert m["best"]["supplier_class"] == "miner" and m["best"]["upstream_class"] == "reseller"


async def test_suppliers_follow_selections_order_one_entry_per_supplier_id():
    gw = gw_for(cheap_miner_down=False)
    _, body, _ = await feed(gw)
    board = next(
        b for b in B.build_board(gw.catalog, gw.selector, gw.pricing) if b.product_id == MODEL
    )
    m = next(x for x in body["models"] if x["id"] == MODEL)
    sids = [e["id"] for e in m["suppliers"]]
    lines = {r.route_id: r for r in board.routes}
    want: list[str] = []
    for rid in board.order_all:
        if lines[rid].supplier_id not in want:
            want.append(lines[rid].supplier_id)
    assert sids == want and len(set(sids)) == len(sids)
    # The two miners are one supplier, "Independent operator (TEE)", at the first's price.
    assert sids[0] == "miner" and m["suppliers"][0]["label"] == "Independent operator (TEE)"
    assert (m["suppliers"][0]["price"]["in"], m["suppliers"][0]["price"]["out"]) == (
        m["price"]["in"],
        m["price"]["out"],
    )
    for e in m["suppliers"]:
        assert set(e) == {
            "id",
            "label",
            "price",
            "price_max",
            "price_basis",
            "price_measured",
            "estimated",
            "price_checked_at",
            "sealed",
            "keeps_nothing",
            "e2ee",
            "zero_retention",
        }
        assert set(e["price"]) <= {"in", "out", "cached_in"}
        assert set(e["price_max"]) <= {"in", "out", "cached_in"}
        line = next(r for r in board.routes if r.supplier_id == e["id"])
        assert e["sealed"] is line.attested and e["keeps_nothing"] is line.zdr
        assert e["e2ee"] is line.e2ee is False  # no Venice e2ee-* route in this catalogue
    # OpenRouter reports its cost after the call: no cached rate known before it.
    orr = next(e for e in m["suppliers"] if e["id"] == "openrouter")
    assert "cached_in" not in orr["price"] and orr["estimated"] is True


async def test_key_suppliers_count_who_is_cheapest_from_the_rows_as_shown():
    gw = gw_for(cheap_miner_down=False)
    gw.suppliers = {s.supplier_id: s for s in gw.selector._suppliers}
    _, body, _ = await feed(gw)
    ks = {e["id"]: e for e in body["key_suppliers"]}
    named = [m for m in body["models"] if m["id"] != "fugal/auto"]
    for sid, e in ks.items():
        assert e["models"] == sum(any(x["id"] == sid for x in m["suppliers"]) for m in named)
        assert e["cheapest_on"] == sum(
            bool(m["suppliers"]) and m["suppliers"][0]["id"] == sid for m in named
        )
    assert ks["miner"]["cheapest_on"] >= 1
    assert ks["openrouter"]["router"] is True  # the router's pinned call
    assert ks["openrouter"]["sealed"] is ks["openrouter"]["keeps_nothing"] is False
    assert all(e["router"] is False for sid, e in ks.items() if sid != "openrouter")
    assert [e["label"] for e in body["key_suppliers"]] == sorted(
        e["label"] for e in body["key_suppliers"]
    )


def test_key_suppliers_by_hand():
    models = [
        {
            "id": "a",
            "suppliers": [
                {"id": "s1", "label": "S1", "sealed": True, "keeps_nothing": True},
                {"id": "s2", "label": "S2", "sealed": True, "keeps_nothing": False},
            ],
        },
        {
            "id": "b",
            "suppliers": [{"id": "s2", "label": "S2", "sealed": False, "keeps_nothing": False}],
        },
        {"id": "c", "suppliers": []},
    ]
    out = {e["id"]: e for e in B.key_suppliers(models, router_supplier=("or", "OpenRouter"))}
    assert out["s1"] == {
        "id": "s1",
        "label": "S1",
        "sealed": True,
        "keeps_nothing": True,
        "e2ee": False,
        "zero_retention": False,
        "models": 1,
        "cheapest_on": 1,
        "router": False,
    }
    assert (out["s2"]["models"], out["s2"]["cheapest_on"], out["s2"]["sealed"]) == (2, 1, False)
    assert out["or"] == {
        "id": "or",
        "label": "OpenRouter",
        "sealed": False,
        "keeps_nothing": False,
        "e2ee": False,
        "zero_retention": False,
        "models": 0,
        "cheapest_on": 0,
        "router": True,
    }
    assert "or" not in {e["id"] for e in B.key_suppliers(models)}


async def test_no_private_field_leaks():
    status, body, _ = await feed(gw_for(cheap_miner_down=False))
    text = json.dumps(body)
    # Supplier ids are public since 2026-12-14 (a key's list names them); route ids, worker
    # ids and miner hotkeys never are.
    for private in (HOT_A, HOT_B, "wk_a", "wk_b", "miner:", "route_id", "supplier_id"):
        assert private not in text, private
    for m in body["models"]:
        side = m.get("best")
        if side:
            assert set(side) <= {
                "in",
                "out",
                "supplier_class",
                "upstream_class",
                "estimated",
                "price_checked_at",
            }
            if side["supplier_class"] != "miner":
                assert "upstream_class" not in side


async def test_a_short_outage_does_not_flicker_but_a_long_one_shows(monkeypatch):
    gw = gw_for(cheap_miner_down=False)
    clock = [1000.0]
    monkeypatch.setattr(info.time, "monotonic", lambda: clock[0])
    _, body, _ = await feed(gw)
    before = next(x for x in body["models"] if x["id"] == MODEL)
    assert before["suppliers"][0]["id"] == "miner"
    # Both miners' circuits open (cooling down): within the grace period the public figure
    # stays the healthy one.
    gw.selector._health.mark_down(f"miner:wk_a:openai:{MODEL}")
    gw.selector._health.mark_down(f"miner:wk_b:openai:{MODEL}")
    clock[0] += 61  # past the cache
    _, body, _ = await feed(gw)
    m = next(x for x in body["models"] if x["id"] == MODEL)
    assert (m["price"], m["suppliers"]) == (before["price"], before["suppliers"])
    # Still out after the 10-minute grace: shown as it is.
    clock[0] += 600
    gw.selector._health.mark_down(f"miner:wk_a:openai:{MODEL}")  # keep them open
    gw.selector._health.mark_down(f"miner:wk_b:openai:{MODEL}")
    _, body, _ = await feed(gw)
    m = next(x for x in body["models"] if x["id"] == MODEL)
    assert "miner" not in [e["id"] for e in m["suppliers"]]
    assert m["suppliers"][0]["id"] == "cheaper" and m["best"]["supplier_class"] == "reseller"


def test_smoothing_shows_a_lasting_change_at_once():
    live = [{"id": "m", "price": None, "best": None}]
    healthy = [{"id": "m", "price": None, "best": None}]
    outages: dict = {}
    assert B.smooth_feed(live, healthy, outages, 0.0) == live and outages == {}
    live = [{"id": "m", "price": {"in": 1}, "best": None}]
    healthy = [{"id": "m", "price": {"in": 2}, "best": None}]
    assert B.smooth_feed(live, healthy, outages, 0.0)[0]["price"] == {"in": 2}
    assert B.smooth_feed(live, healthy, outages, 599.0)[0]["price"] == {"in": 2}
    assert B.smooth_feed(live, healthy, outages, 601.0)[0]["price"] == {"in": 1}
    assert B.smooth_feed(healthy, healthy, outages, 602.0) == healthy and outages == {}


async def test_estimated_is_false_on_priced_and_miner_routes_and_true_on_reported(monkeypatch):
    gw = gw_for(cheap_miner_down=False, cheap_upstream=SupplierClass.RESELLER)
    clock = [1000.0]
    monkeypatch.setattr(info.time, "monotonic", lambda: clock[0])
    _, body, _ = await feed(gw)
    m = next(x for x in body["models"] if x["id"] == MODEL)
    assert m["suppliers"][0]["id"] == "miner" and m["price"]["estimated"] is False
    # Only OpenRouter (cost reported per call) left: an estimate.
    for rid in (
        f"miner:wk_a:openai:{MODEL}",
        f"miner:wk_b:openai:{MODEL}",
        f"maker:{MODEL}",
        f"cheaper:{MODEL}",
    ):
        gw.selector._health.mark_down(rid)
    # Out for longer than the grace period, so shown as it is.
    gw._prices_outages = {(MODEL, mode): -10_000.0 for mode in ("price", "best", "suppliers")}
    clock[0] += 61
    _, body, _ = await feed(gw)
    m = next(x for x in body["models"] if x["id"] == MODEL)
    assert [e["id"] for e in m["suppliers"]] == ["openrouter"]
    assert m["price"]["estimated"] is True and "cached_in" not in m["price"]
    # A priced gateway-side route is exact.
    gw.selector._health.mark_success(f"maker:{MODEL}")
    clock[0] += 61
    _, body, _ = await feed(gw)
    m = next(x for x in body["models"] if x["id"] == MODEL)
    assert m["suppliers"][0]["id"] == "maker" and m["price"]["estimated"] is False


async def test_the_feed_is_cached_for_60_seconds(monkeypatch):
    gw = gw_for(cheap_miner_down=False)
    calls = []
    real = B.build_board

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(B, "build_board", counting)
    clock = [1000.0]
    monkeypatch.setattr(info.time, "monotonic", lambda: clock[0])
    await feed(gw)
    await feed(gw)
    assert len(calls) == 2  # one live board and one with every circuit closed, once
    clock[0] += 61
    await feed(gw)
    assert len(calls) == 4


async def test_a_failing_selector_is_a_clean_503():
    gw = gw_for(cheap_miner_down=False)

    def broken(_product_id):
        raise RuntimeError("secret detail sk-not-a-key")

    gw.selector.candidates = broken
    status, body, _ = await feed(gw)
    assert status == 503
    assert body["error"]["message"] == info.MSG_PRICES
    assert "sk-not-a-key" not in json.dumps(body)


async def test_the_feed_is_rate_limited_per_address():
    gw = gw_for(cheap_miner_down=False)
    gw.route_limiter = RateLimiter(1)
    assert (await feed(gw))[0] == 200
    assert (await feed(gw))[0] == 429


@pytest.mark.parametrize("pico_value", [1, 999_999, 1_250_000_000_000, 123_456_789_012_345])
def test_numbers_round_trip_exactly(pico_value):
    assert pico(B._per_million_number(pico_value)) == pico_value


async def test_the_route_is_served_without_a_credential(world):
    from . import world as W

    r = await world.get("/v1/prices")
    assert r.status_code == 200, r.text
    ids = [m["id"] for m in r.json()["models"]]
    assert ids[0] == "fugal/auto" and W.MODEL in ids


async def test_each_figure_carries_when_its_price_was_last_confirmed():
    # The price book's confirmation time per route (the price refresh), null for a route
    # whose price no refresh has confirmed (a hand-entered row, a miner's posted price).
    gw = gw_for(cheap_miner_down=False)
    checked = {r.route_id: 1_796_400_000 for r in gw.catalog.routes}
    gw.prices = SimpleNamespace(checked_at=checked.get)
    _, body, _ = await feed(gw)
    m = next(x for x in body["models"] if x["id"] == MODEL)
    assert all("price_checked_at" in s for s in [m["price"], m["best"], *m["suppliers"]])
    got = [p["price_checked_at"] for p in m["suppliers"]]
    assert 1_796_400_000 in got and set(got) <= {None, 1_796_400_000}
    gw2 = gw_for(cheap_miner_down=False)  # no price book: every figure null
    _, body2, _ = await feed(gw2)
    m2 = next(x for x in body2["models"] if x["id"] == MODEL)
    assert all(p["price_checked_at"] is None for p in m2["suppliers"])
