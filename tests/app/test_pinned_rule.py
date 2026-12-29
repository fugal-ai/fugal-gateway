"""The pinned-call rule, end to end (CLAUDE.md rule 4, docs/CONTRACTS.md sections 3, 6).

A cheaper reseller sells the very model the router picks. ``fugal/auto`` still goes to
the pinned OpenRouter call, unless that reseller route holds a passing, signed parity
record for the entry's request hash. A buyer who NAMES the model is making no claim about
the router's odds, so they get the cheaper route when their trust tier admits it."""

import pytest

from fugal_gateway.contracts.types import canonical_json, request_sha256
from fugal_gateway.selection.parity import record_path, write_record
from tests.selection.helpers import (
    UNTRUSTED,
    UNTRUSTED_ID,
    break_signature,
    doc_for,
    grant,
    signed,
)

from . import world as W
from .helpers import chat_frames

ALL = {"x-test-all-suppliers": "1"}
PINNED_ROUTE = f"openrouter:pinned:{W.ENTRY}"
CHEAPER_ROUTE = f"cheaper:{W.MODEL}"


def the_pick(world, max_tokens=None):
    return world.picker.pick("q", max_tokens=max_tokens, client_system=None)


def cheaper_route(world):
    (route,) = world.gw.suppliers["cheaper"].routes()
    return route


async def ask_auto(world, headers=ALL, **body):
    r = await world.post("/v1/chat/completions", W.chat(**body), headers)
    assert r.status_code == 200, r.text
    return r.json()["fugal"]


async def test_auto_stays_on_the_pinned_route_though_a_cheaper_supplier_sells_the_model(world):
    world.paid()
    # Without max_tokens the entry's own pinned call is sent, its budget included.
    meta = await ask_auto(world)
    assert meta["supplier"] == "openrouter"
    assert meta["parity_record"] is None
    assert world.openrouter.calls == 1 and world.cheaper.calls == 0
    (row,) = world.rows()
    assert row["route_id"] == PINNED_ROUTE and row["route_pinned"] == 1
    # The pinned call is sent as the router pinned it: every field, verbatim, with the
    # pick's bill cap added as provider.max_price (owner decision 2026-12-29).
    sent = world.openrouter.requests[0].json
    entry = world.picker.entry_request(W.ENTRY)
    limit = sent["provider"].pop("max_price")
    assert set(limit) == {"prompt", "completion"}
    assert {k: sent[k] for k in entry} == entry
    assert sent["usage"] == {"include": True} and sent["stream"] is True
    assert sent["max_tokens"] == entry["max_tokens"] == 32000
    # On the free tier too, but with the free tier's output cap (release 17b): every other
    # field of the pinned call is sent verbatim.
    await world.settle()
    world.sb.set_usage(W.USER, 0, 0)
    world.sb.set_credit(W.USER, 0)
    meta = await ask_auto(world)
    sent = world.openrouter.requests[1].json
    free_cap = world.gw.exposure.limits.free_max_tokens
    assert set(sent["provider"].pop("max_price")) == {"prompt", "completion"}
    assert {k: sent[k] for k in entry} == {**entry, "max_tokens": free_cap}
    await world.settle()
    assert world.rows()[-1]["pay_tier"] == "free"


async def test_with_a_passing_signed_record_auto_may_use_the_other_route(world):
    path = grant(world.parity_root, cheaper_route(world), the_pick(world))
    assert path == record_path(
        world.parity_root, request_sha256(world.picker.entry_request(W.ENTRY)), CHEAPER_ROUTE
    )
    meta = await ask_auto(world)
    assert meta["supplier"] == "cheaper"
    assert meta["parity_record"] == "parity-0001"
    assert meta["final_model"] == W.ENTRY and meta["worker_model"] == "gpt-6.1-sol"
    assert world.cheaper.calls == 1 and world.openrouter.calls == 0
    (row,) = world.rows()
    assert (row["route_id"], row["route_pinned"], row["entry_id"]) == (CHEAPER_ROUTE, 0, W.ENTRY)
    # The reseller's adapter takes the fields it accepts and drops OpenRouter's own.
    sent = world.cheaper.requests[0].json
    assert sent["model"] == "gpt-6.1-sol" and sent["reasoning"] == {"effort": "high"}
    assert "provider" not in sent and "usage" not in sent

    # The record does not widen the buyer's supplier list: a list without the reseller
    # (the world's default buyer) never reaches it.
    meta = await ask_auto(world, headers={})
    assert meta["supplier"] == "openrouter" and meta["parity_record"] is None


async def test_a_capped_request_still_matches_its_entrys_record(world):
    # The record is keyed on the entry's own request. A buyer who sets max_tokens sends a
    # different call but is served by the same entry, so the same record applies.
    grant(world.parity_root, cheaper_route(world), the_pick(world))
    meta = await ask_auto(world, max_tokens=64)
    assert meta["supplier"] == "cheaper" and meta["parity_record"] == "parity-0001"
    assert world.cheaper.requests[0].json["max_tokens"] == 64
    # ...and on the pinned route the cap is sent too, with every other field unchanged.
    meta = await ask_auto(world, headers={}, max_tokens=64)
    sent = world.openrouter.requests[0].json
    entry = world.picker.entry_request(W.ENTRY)
    assert sent["max_tokens"] == 64 and entry["max_tokens"] == 32000
    assert set(sent["provider"].pop("max_price")) == {"prompt", "completion"}
    assert {k: sent[k] for k in entry if k != "max_tokens"} == {
        k: v for k, v in entry.items() if k != "max_tokens"
    }


def bad_records(world):
    route, pick = cheaper_route(world), the_pick(world)
    here = (pick.request_sha256, route.route_id)
    stale = request_sha256({**pick.request_fields, "reasoning": {"effort": "low"}})
    capped = request_sha256({**pick.request_fields, "max_tokens": 64})
    yield "mock", signed(doc_for(route, pick, verdict="mock", mode="mock")), here
    yield "failed", signed(doc_for(route, pick, verdict="fail", passed=False)), here
    yield "wrongly-signed", break_signature(signed(doc_for(route, pick))), here
    yield "signed-by-an-unpinned-key", signed(doc_for(route, pick), UNTRUSTED, UNTRUSTED_ID), here
    yield "stale-hash-copied-here", signed(doc_for(route, pick, request_hash=stale)), here
    yield (
        "stale-hash-in-its-own-directory",
        signed(doc_for(route, pick, request_hash=stale)),
        (stale, route.route_id),
    )
    yield (
        "keyed-on-a-capped-call",
        signed(doc_for(route, pick, request_hash=capped)),
        (capped, route.route_id),
    )
    yield "for-another-entry", signed(doc_for(route, pick, entry_id="openai/gpt-6.1-sol@low")), here


BAD = [
    "mock",
    "failed",
    "wrongly-signed",
    "signed-by-an-unpinned-key",
    "stale-hash-copied-here",
    "stale-hash-in-its-own-directory",
    "keyed-on-a-capped-call",
    "for-another-entry",
]


def test_the_bad_record_list_is_complete(tmp_path):
    w = W.build_world(tmp_path)
    assert [name for name, _, _ in bad_records(w)] == BAD
    w.journal.close()


@pytest.mark.parametrize("kind", BAD)
async def test_a_record_that_is_not_a_genuine_pass_keeps_auto_pinned(world, kind):
    doc, at = next((d, at) for name, d, at in bad_records(world) if name == kind)
    path = record_path(world.parity_root, *at)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json(doc))
    for body in ({}, {"max_tokens": 64}, {"stream": True}):
        r = await world.post("/v1/chat/completions", W.chat(**body), ALL)
        assert r.status_code == 200
        meta = (
            chat_frames(r.content)[-1]["fugal"]["meta"] if body.get("stream") else r.json()["fugal"]
        )
        assert meta["supplier"] == "openrouter" and meta["parity_record"] is None
    assert world.cheaper.calls == 0 and world.openrouter.calls == 3
    assert {row["route_id"] for row in world.rows()} == {PINNED_ROUTE}
    # The same slot holding a genuine record does admit the route: the test bites.
    write_record(world.parity_root, signed(doc_for(cheaper_route(world), the_pick(world))))
    assert (await ask_auto(world))["supplier"] == "cheaper"


async def test_a_named_model_request_uses_the_cheaper_route_under_all_only(world):
    world.paid()
    named = W.chat(model=W.MODEL)

    r = await world.post("/v1/chat/completions", named, ALL)
    meta = r.json()["fugal"]
    assert meta["supplier"] == "cheaper"
    assert meta["final_model"] == W.MODEL and meta["p_solve"] is None and meta["ranked"] is None
    assert r.json()["model"] == W.MODEL
    row = world.row(meta["request_id"])
    assert (row["route_id"], row["entry_id"], row["product_id"]) == (CHEAPER_ROUTE, None, W.MODEL)
    # Market pricing against the catalog's retail row: cost from the route's price row
    # (12 in, 5 out), billed at cost + 5%, which is under retail.
    cost = 12 * 500_000 + 5 * 4_000_000
    assert (row["cost_pico"], row["cost_source"], row["pricing_policy"]) == (
        cost,
        "priced",
        "market",
    )
    assert row["bill_pico"] == 27_300_000 and row["retail_row_id"] == W.RETAIL.row_id
    assert meta["cost"] == 0.000026

    for headers in ({},):
        r = await world.post("/v1/chat/completions", named, headers)
        meta = r.json()["fugal"]
        assert meta["supplier"] == "openrouter"
        row = world.row(meta["request_id"])
        assert row["route_id"] == f"openrouter:{W.MODEL}" and row["route_pinned"] == 0
        assert row["pricing_policy"] == "legacy_margin"
    # No router was consulted for a named model, and the house prompt was not added.
    assert world.picker.calls == []
    assert world.cheaper.requests[0].json["messages"] == [{"role": "user", "content": W.PROMPT}]


async def test_a_named_model_stream_has_no_route_event(world):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, stream=True))
    frames = chat_frames(r.content)
    stages = [f["fugal"]["stage"]["stage"] for f in frames if "stage" in f.get("fugal", {})]
    assert stages == ["worker"]
    assert frames[-1]["fugal"]["meta"]["final_model"] == W.MODEL
    r = await world.post("/v1/messages", W.messages(model=W.MODEL, stream=True))
    assert b'"stage": "route"' not in r.content and b'"stage": "worker"' in r.content
    assert b'"model": "' + W.MODEL.encode() + b'"' in r.content and b'"fugal/' not in r.content


async def test_the_buyers_provider_list_narrows_and_never_widens(world):
    world.paid()
    named = W.chat(model=W.MODEL)

    async def supplier(headers):
        r = await world.post("/v1/chat/completions", named, headers)
        return r.json()["fugal"]["supplier"] if r.status_code == 200 else r.status_code

    assert await supplier({**ALL, "x-fugal-providers": "reseller"}) == "cheaper"
    assert await supplier({**ALL, "x-fugal-providers": "aggregator"}) == "openrouter"
    assert await supplier({**ALL, "x-fugal-providers": "openrouter"}) == "openrouter"  # by id
    assert await supplier({**ALL, "x-fugal-providers": "Cheaper , maker"}) == "cheaper"
    # Listing a reseller does not admit it when the buyer's supplier list leaves it out (the
    # world's default buyer): the list is the reason, so 400 no_allowed_supplier.
    assert await supplier({"x-fugal-providers": "reseller"}) == 400
    assert await supplier({**ALL, "x-fugal-providers": "cloud"}) == 503
    # For a router pick the restriction applies to the pinned route as well.
    r = await world.post("/v1/chat/completions", W.chat(), {"x-fugal-providers": "maker"})
    assert r.status_code == 503 and r.json()["error"]["type"] == "service_error"
