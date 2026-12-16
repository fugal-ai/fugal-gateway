"""Zero retention through the aggregator's zero-data-retention endpoints (2026-12-05, the
owner's decision; docs/CONTRACTS.md 3b, docs/WEB_CONTRACT.md "Zero retention").

A route flagged ``zdr_endpoints`` sends ``provider: {zdr: true, data_collection: deny}``
(OpenRouter's provider routing, read 2026-12-04) on EVERY call it makes, and serves only a
selection that needs zero retention. Since 2026-12-14 (launch gate 11, presets removed) no
buyer input asks for one, so such a route serves no buyer: the tests that sent requests
under the Zero retention preset are gone; the adapter's restriction and the watch keep
theirs. The fake upstream records each request body; nothing reaches a network."""

from __future__ import annotations

import dataclasses
import json

import pytest

from fugal_gateway.contracts.types import UpstreamRequest

from . import world as W

ZDR_ROUTE = f"openrouter:zdr:{W.MODEL}"
# The products with an aggregator zero-retention route on 2026-12-05 (production-2026-12-05d).
ZDR_2026_12_05 = {
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-opus-5.5",
    "deepseek/deepseek-v4.1-flash-1017",
    "z-ai/glm-5.3",
    "moonshotai/kimi-k3.1-pro",
    "x-ai/grok-4.7",
}


def add_zdr_route(w) -> None:
    sup = w.gw.suppliers["openrouter"]
    base = next(r for r in sup._routes if r.product_id == W.MODEL)
    zdr = dataclasses.replace(
        base,
        route_id=ZDR_ROUTE,
        zdr_request=True,
        zdr_providers=("amazon-bedrock", "google-vertex"),
    )
    sup._routes = (*sup._routes, zdr)
    sup._priced_routes = sup._routes
    # A good reading of the zero-retention watch, fresh for the test (fails closed without).
    sup.set_zdr_reading({}, {ZDR_ROUTE: zdr.zdr_providers}, fresh_until=float("inf"))


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    w.paid()
    add_zdr_route(w)
    yield w
    await w.aclose()


NAMED_CHAT = {"model": W.MODEL, "messages": [{"role": "user", "content": W.PROMPT}]}
NAMED_MESSAGES = {
    "model": W.MODEL,
    "max_tokens": 64,
    "messages": [{"role": "user", "content": W.PROMPT}],
}
TOOL = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}


async def test_no_buyer_request_uses_the_zero_retention_route(world):
    for headers in ({}, W.ALL_SUPPLIERS):
        r = await world.post("/v1/chat/completions", NAMED_CHAT, headers)
        assert r.status_code == 200
        assert world.rows()[-1]["route_id"] != ZDR_ROUTE
    # Never the zero-retention restriction; only the plain route's own limits (review 8).
    for q in world.openrouter.requests:
        assert "zdr" not in q.json["provider"] and "only" not in q.json["provider"]
        assert q.json["provider"]["ignore"] == ["chutes", "venice"]


def test_no_extra_field_can_loosen_the_restriction(world):
    sup = world.gw.suppliers["openrouter"]
    route = next(r for r in sup.routes() if r.route_id == ZDR_ROUTE)
    req = UpstreamRequest(
        model=W.MODEL,
        messages=[{"role": "user", "content": "q"}],
        max_tokens=8,
        extra={"provider": {"zdr": False, "data_collection": "allow", "order": ["x"]}},
    )
    body = sup.payload(route, req)
    assert body["provider"] == {
        "zdr": True,
        "data_collection": "deny",
        "order": ["x"],
        "only": ["amazon-bedrock", "google-vertex"],
    }
    _, raw, _, _ = sup._prepare(route, req)
    assert json.loads(raw)["provider"]["zdr"] is True


async def test_the_price_feed_never_lists_the_zero_retention_route(world):
    from fugal_gateway import board as B

    board = next(
        b
        for b in B.build_board(world.gw.catalog, world.gw.selector, world.gw.pricing)
        if b.product_id == W.MODEL
    )
    assert ZDR_ROUTE not in board.order_all
    r = await world.get("/v1/prices")
    assert r.status_code == 200
    m = next(m for m in r.json()["models"] if m["id"] == W.MODEL)
    assert "zdr" not in m


def listing(*eps, **top):
    return json.dumps(
        {"data": [dict(e) if isinstance(e, dict) else e for e in eps], **top}
    ).encode()


def ep(provider, retention=False, model=W.MODEL, prompt="0.000001", completion="0.000005"):
    return {
        "model_id": model,
        "tag": f"{provider}/global",
        "provider_name": provider,
        "safety_retention": retention,
        "pricing": {"prompt": prompt, "completion": completion},
    }


def make_watch(world, readings, clock=None):
    from fugal_gateway.suppliers.zdr_watch import ZdrWatch

    sup = world.gw.suppliers["openrouter"]
    retail = world.gw.catalog.products[W.MODEL].retail

    async def fetch():
        r = readings.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    kw = {"clock": clock} if clock is not None else {}
    watch = ZdrWatch(sup, fetch, max_age_s=300, official_for=lambda r: retail, **kw)
    world.gw.zdr_watch = watch
    return watch


def _zdr_route(world):
    sup = world.gw.suppliers["openrouter"]
    return sup, next(r for r in sup._routes if r.route_id == ZDR_ROUTE)


def _only(world):
    sup, route = _zdr_route(world)
    req = UpstreamRequest(model=W.MODEL, messages=[{"role": "user", "content": "q"}], max_tokens=8)
    return sup.payload(route, req)["provider"]["only"]


async def test_the_watch_takes_a_route_out_and_puts_it_back(world):
    readings = [
        listing(ep("amazon-bedrock"), ep("google-vertex")),
        listing(ep("amazon-bedrock"), ep("google-vertex", retention=True)),
        listing(ep("some-other")),
        listing(ep("amazon-bedrock", prompt="0.5")),  # dearer than the official price
        listing(ep("amazon-bedrock")),
    ]
    sup, route = _zdr_route(world)
    watch = make_watch(world, readings)
    assert (await watch.run_once()) == {ZDR_ROUTE: (None, ("amazon-bedrock", "google-vertex"))}
    assert sup.zdr_in_service(route)
    # Google now reports safety retention: only Bedrock stays in provider.only.
    assert (await watch.run_once()) == {ZDR_ROUTE: (None, ("amazon-bedrock",))}
    assert _only(world) == ["amazon-bedrock"]
    found = await watch.run_once()  # the allow-listed providers vanished
    assert "no allow-listed" in found[ZDR_ROUTE][0]
    assert not sup.zdr_in_service(route)
    problems = (await world.get("/health")).json()["problems"]
    assert any(ZDR_ROUTE in p and "out of service" in p for p in problems)
    assert (await world.post("/v1/chat/completions", NAMED_CHAT)).status_code == 200  # plain
    found = await watch.run_once()  # every allowed provider above the official price
    assert "above the official price" in found[ZDR_ROUTE][0]
    assert not sup.zdr_in_service(route)
    assert (await watch.run_once())[ZDR_ROUTE][0] is None  # back
    assert sup.zdr_in_service(route)


async def test_zero_retention_fails_closed_without_a_fresh_reading(world):
    sup, route = _zdr_route(world)
    # The watch off (no reading at all): out, and the operator is told why.
    sup.set_zdr_reading({}, {}, fresh_until=float("-inf"))
    assert not sup.zdr_in_service(route)
    problems = (await world.get("/health")).json()["problems"]
    assert any("FUGAL_GATEWAY_ZDR_WATCH_S is 0" in p for p in problems)
    # A good reading, then only failures past the limit: out again.
    now = [1_000.0]
    watch = make_watch(world, [listing(ep("amazon-bedrock")), OSError("down")], lambda: now[0])
    await watch.run_once()
    assert sup.zdr_in_service(route)
    now[0] += 200
    assert (await watch.run_once()) == {}  # failed: the last good reading stands
    assert sup.zdr_in_service(route)
    now[0] += 200  # 400 s after the good reading: past the 300 s limit
    assert not sup.zdr_in_service(route)
    problems = (await world.get("/health")).json()["problems"]
    assert any("Zero retention is not served" in p and "s old" in p for p in problems)


@pytest.mark.parametrize(
    "raw, why",
    [
        (listing(ep("amazon-bedrock"), next_cursor="abc"), "more pages"),
        (listing(ep("amazon-bedrock"), has_more=True), "more pages"),
        (listing(ep("amazon-bedrock"), total=2), "partial"),
        (json.dumps({"data": [{"model_id": W.MODEL, "tag": "x"}]}).encode(), "safety_retention"),
        (listing({**ep("amazon-bedrock"), "pricing": {"prompt": "cheap"}}), "decimal"),
        (b"{}", "no data"),
    ],
)
async def test_a_partial_or_malformed_listing_fails_the_reading(world, raw, why):
    watch = make_watch(world, [raw])
    assert (await watch.run_once()) == {}
    assert why in watch.last_error and watch.last_ok is None


def test_the_recorded_listing_reaches_the_catalogs_allow_lists():
    """The real listing (recorded 2026-12-05): its model ids are our upstream ids, and the
    watch's rule on it gives exactly the catalog's zdr_providers for all seven routes."""
    import datetime as dt
    import pathlib

    from fugal_gateway.catalog import load_catalog
    from fugal_gateway.suppliers.zdr_watch import read_listing, verdicts

    root = pathlib.Path(__file__).resolve().parents[2]
    # Frozen: the catalogue as shipped through production-2026-12-10a (OpenRouter routes
    # left the site on 2026-12-13).
    cat = load_catalog(root / "tests/fixtures/deploy/catalog.production-2026-12-10a.json")
    raw = (root / "tests/fixtures/zdr/openrouter_endpoints_zdr_2026-12-05.json").read_text()
    entries = read_listing(raw)
    # The seven routes of 2026-12-05 (the 2026-12-08a catalog adds more, judged on the
    # 2026-12-07 list: tests/deploy/test_launch_catalogue.py).
    routes = [r for r in cat.routes if r.zdr_request and r.product_id in ZDR_2026_12_05]
    assert len(routes) == 7
    when = dt.datetime(2026, 12, 5, 5, 52, tzinfo=dt.UTC)
    found = verdicts(
        routes,
        entries,
        lambda r: cat.products[r.product_id].retail.in_force(when).for_input(0),
    )
    for r in routes:
        assert r.upstream_model in {e["model_id"] for e in entries}, r.route_id
        assert found[r.route_id] == (None, r.zdr_providers), r.route_id
        # Chutes and Venice are never on an allow-list (owner decision 2026-12-07: not
        # suppliers); Venice, which the 2026-12-05 reading kept for GLM 5.3, was taken off
        # its list, so the reading cannot reach it.
        assert not {"chutes", "venice"} & set(r.zdr_providers), r.route_id
    assert found["openrouter:zdr:x-ai/grok-4.7"][1] == ("amazon-bedrock",)  # xai: dearer


# Call time (review of 92660d3): the reading current at each attempt decides, never the
# catalog's list and never an older reading.


def test_a_body_never_carries_the_catalogs_list_or_an_empty_one(world):
    from fugal_gateway.suppliers.base import MSG_NO_ZDR_ENDPOINT
    from fugal_gateway.suppliers.openrouter import ZdrOutOfService

    sup = world.gw.suppliers["openrouter"]
    route = next(r for r in sup.zdr_candidates() if r.route_id == ZDR_ROUTE)
    req = UpstreamRequest(model=W.MODEL, messages=[{"role": "user", "content": "q"}], max_tokens=8)
    for out, only, fresh in [
        ({}, {}, float("inf")),  # no list for it in the reading
        ({}, {ZDR_ROUTE: ()}, float("inf")),  # an empty list
        ({}, {ZDR_ROUTE: ("amazon-bedrock",)}, float("-inf")),  # stale
        ({ZDR_ROUTE: "flagged"}, {ZDR_ROUTE: ("amazon-bedrock",)}, float("inf")),  # out
    ]:
        sup.set_zdr_reading(out, only, fresh_until=fresh)
        assert sup._declined_now(route, req) == MSG_NO_ZDR_ENDPOINT
        with pytest.raises(ZdrOutOfService):
            sup.payload(route, req)  # the catalog's list (route.zdr_providers) is never sent
    sup.set_zdr_reading({}, {ZDR_ROUTE: ("google-vertex",)}, fresh_until=float("inf"))
    assert sup._declined_now(route, req) is None
    assert sup.payload(route, req)["provider"]["only"] == ["google-vertex"]


async def test_odd_entries_for_other_models_do_not_fail_the_reading(world):
    """The real list holds about a thousand entries; one odd entry for a model we do not
    serve under Zero retention is skipped unread, and the reading stands (review of
    92660d3)."""
    odd = [
        "not an object",
        {"tag": "x/y"},  # no model id
        {"model_id": 7, "tag": "x/y"},
        {"model_id": "other/model", "tag": "x/y"},  # no safety_retention, no pricing
        {**ep("amazon-bedrock", model="other/model"), "pricing": {"prompt": "cheap"}},
        {**ep("amazon-bedrock", model="other/model"), "safety_retention": "no"},
    ]
    watch = make_watch(world, [listing(ep("amazon-bedrock"), *odd)])
    assert (await watch.run_once()) == {ZDR_ROUTE: (None, ("amazon-bedrock",))}
    assert watch.last_error is None and watch.last_ok is not None
    assert _zdr_route(world)[0].zdr_in_service(_zdr_route(world)[1])


@pytest.mark.parametrize(
    "bad, why",
    [
        ({"model_id": W.MODEL, "tag": "google-vertex/global"}, "safety_retention"),
        ({**ep("google-vertex"), "pricing": {"prompt": "cheap"}}, "decimal"),
        ({**ep("google-vertex"), "safety_retention": "no"}, "safety_retention"),
        ({**ep("google-vertex"), "tag": ""}, "tag"),
    ],
)
async def test_a_malformed_entry_for_one_of_ours_still_fails_the_reading(world, bad, why):
    watch = make_watch(world, [listing(ep("amazon-bedrock"), ep("x", model="other/m"), bad)])
    assert (await watch.run_once()) == {}
    assert why in watch.last_error and watch.last_ok is None


def test_a_body_that_cannot_be_built_declines_the_call(world):
    """The instant between the check and the body: ``_prepare_now`` declines with the
    no-zero-retention-endpoint message, not an error."""
    from fugal_gateway.suppliers.base import MSG_NO_ZDR_ENDPOINT

    sup = world.gw.suppliers["openrouter"]
    route = next(r for r in sup.zdr_candidates() if r.route_id == ZDR_ROUTE)
    req = UpstreamRequest(model=W.MODEL, messages=[{"role": "user", "content": "q"}], max_tokens=8)
    sup._declined_now = lambda route, req: None  # the check passed just before
    sup.set_zdr_reading({}, {ZDR_ROUTE: ("amazon-bedrock",)}, fresh_until=float("-inf"))
    assert sup._prepare_now(route, req, "r1", 0) == MSG_NO_ZDR_ENDPOINT
