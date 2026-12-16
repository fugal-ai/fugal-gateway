"""End to end: with FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY on, a router pick is served by a
vetted reseller (it passed the re-check where the call is made), billed like a named model
(market policy, capped at the entry's menu price), and the router's own numbers are shown
as they were scored."""

from __future__ import annotations

from fugal_gateway.billing.pricing import PricingConfig

from . import world as W

REASONING = {
    "reasoning_effort": ["low", "medium", "high"],
    "reasoning.effort": ["low", "medium", "high"],
}


def vetted_world(tmp_path, vetted: bool):
    w = W.build_world(
        tmp_path, pricing=PricingConfig.from_env({"FUGAL_PRICING_POLICY": "aggregator=market"})
    )
    cheaper = w.gw.suppliers["cheaper"]
    cheaper.vetted = vetted  # tests only: as build_suppliers sets it from the entry
    cheaper.reasoning_allowed = REASONING
    w.gw.selector._router_vetted_supply = True  # tests only: the variable's effect
    w.paid()
    return w


async def test_a_router_pick_is_bought_from_the_vetted_reseller(tmp_path):
    w = vetted_world(tmp_path, vetted=True)
    try:
        r = await w.post("/v1/chat/completions", W.chat(), {"x-test-all-suppliers": "1"})
        assert r.status_code == 200, r.text
        meta = r.json()["fugal"]
        assert meta["supplier"] == "cheaper" and meta["final_model"] == W.ENTRY
        assert meta["p_solve"] is not None  # the router's own estimate, on list prices
        assert meta["parity_record"] is None
        (row,) = w.rows()
        menu = w.picker.pinned_price(w.picker.pick("x", max_tokens=None, client_system=None))
        cap = menu.in_pico * row["input_tokens"] + menu.out_pico * row["output_tokens"]
        assert row["pricing_policy"] == "market" and 0 < row["bill_pico"] <= cap
        sent = w.cheaper.requests[0].json
        # The entry's reasoning setting, translated through the supplier's reasoning map
        # (the map wins over an allowlisted reasoning object); its OpenRouter routing is
        # not sent.
        assert sent["reasoning_effort"] == "high"
        assert "reasoning" not in sent and "provider" not in sent
    finally:
        await w.aclose()


async def test_not_vetted_the_pick_stays_on_the_pinned_call(tmp_path):
    w = vetted_world(tmp_path, vetted=False)
    try:
        r = await w.post("/v1/chat/completions", W.chat(), {"x-test-all-suppliers": "1"})
        assert r.json()["fugal"]["supplier"] == "openrouter"
        assert w.cheaper.calls == 0
    finally:
        await w.aclose()


async def test_refusals_on_vetted_routes_fall_through_to_the_pinned_call(tmp_path):
    """Two vetted routes refuse (400, 404): the pinned call, last, still serves the pick."""
    import dataclasses

    w = vetted_world(tmp_path, vetted=True)
    try:
        cheaper = w.gw.suppliers["cheaper"]
        (route,) = cheaper._routes
        cheaper._routes = (route, dataclasses.replace(route, route_id="cheaper:second"))
        w.cheaper.statuses = [400, 404]
        r = await w.post("/v1/chat/completions", W.chat(), {"x-test-all-suppliers": "1"})
        assert r.status_code == 200, r.text
        assert r.json()["fugal"]["supplier"] == "openrouter"
        assert w.cheaper.calls == 2 and w.openrouter.calls == 1
    finally:
        await w.aclose()


async def test_a_vetted_makers_refusal_falls_through_to_the_pinned_call(tmp_path):
    """A maker's 400 is the buyer's at once for a named model, but a router pick still
    falls through to its pinned call."""
    import dataclasses

    from fugal_gateway.contracts.types import SupplierClass

    w = vetted_world(tmp_path, vetted=True)
    try:
        cheaper = w.gw.suppliers["cheaper"]
        cheaper.cls = SupplierClass.MAKER  # tests only: the same host as a maker
        cheaper._routes = tuple(
            dataclasses.replace(r, cls=SupplierClass.MAKER) for r in cheaper._routes
        )
        w.cheaper.statuses = [400]
        r = await w.post("/v1/chat/completions", W.chat(), {"x-test-all-suppliers": "1"})
        assert r.status_code == 200, r.text
        assert r.json()["fugal"]["supplier"] == "openrouter" and w.cheaper.calls == 1
        # Named model: unchanged, the maker's refusal is the buyer's 400 at once.
        w.cheaper.statuses = [400, 400]  # indexed by call: the second call refuses too
        r = await w.post(
            "/v1/chat/completions", W.chat(model=W.MODEL), {"x-test-all-suppliers": "1"}
        )
        assert r.status_code == 400 and w.openrouter.calls == 1
    finally:
        await w.aclose()


async def test_a_named_model_buyers_reasoning_is_translated_or_the_route_is_refused(tmp_path):
    w = vetted_world(tmp_path, vetted=True)
    try:
        body = W.chat(model=W.MODEL, reasoning={"effort": "high"})
        r = await w.post("/v1/chat/completions", body, {"x-test-all-suppliers": "1"})
        assert r.status_code == 200 and r.json()["fugal"]["supplier"] == "cheaper"
        assert w.cheaper.requests[-1].json["reasoning_effort"] == "high"
        # A value the reseller's map does not take: not sent without it; the next route.
        body = W.chat(model=W.MODEL, reasoning={"effort": "xhigh"})
        r = await w.post("/v1/chat/completions", body, {"x-test-all-suppliers": "1"})
        assert r.status_code == 200, r.text
        assert r.json()["fugal"]["supplier"] == "openrouter" and w.cheaper.calls == 1
    finally:
        await w.aclose()
