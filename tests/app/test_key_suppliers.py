"""The API key's supplier allow list end to end (launch gate 11, 2026-12-14; docs/CONTRACTS.md
section 3b "Supplier list per key"): every supplier by default; a key that lists suppliers
is served only by them, cheapest first; none that can serve the model is a 400
``no_allowed_supplier`` with nothing called, reserved, journalled or billed; presets and
their headers are gone; and the per-key spend limits and settle detail that ride on the same
key settings.

The world (tests/app/world.py): ``openai/gpt-6.1-sol`` (``W.MODEL``) is served by OpenRouter
(supplier ``openrouter``, the pinned aggregator) and a cheaper reseller (``cheaper``);
``example/open-8b`` (``W.OTHER_MODEL``) by an attested host (``host``). Nothing reaches a
network."""

from __future__ import annotations

import pytest

from fugal_gateway.auth import Authenticator
from fugal_gateway.billing.supabase import SupabaseBilling
from fugal_gateway.config import GatewayConfig
from tests.app import world as W

NAMED = {"model": W.MODEL, "messages": [{"role": "user", "content": W.PROMPT}]}
SMALL = {"model": W.OTHER_MODEL, "messages": [{"role": "user", "content": W.PROMPT}]}
LIMITED_KEY = "sk-fugal-CANARY-API-KEY-LIMITED-444"
LISTED_KEY = "sk-fugal-CANARY-API-KEY-LISTED-555"
NO_ALLOWED = (
    "No supplier this key allows can serve this model. Nothing was called. Allow another "
    "supplier on the key, or name another model."
)


def config(tmp_path, **kw) -> GatewayConfig:
    return GatewayConfig(
        rate_limit_per_min=0, grace_s=0.3, journal_path=str(tmp_path / "journal.sqlite"), **kw
    )


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, config=config(tmp_path), reseller_off=False)
    w.paid()
    yield w
    await w.aclose()


def meta(r) -> dict:
    return r.json()["fugal"]


async def keyed_world(tmp_path, *, key_suppliers=True, settle_detail=False, **cfg):
    w = W.build_world(tmp_path, config=config(tmp_path, **cfg), reseller_off=False)
    w.gw.authenticator = Authenticator(
        w.http, w.sb.config(), key_settings=True, key_suppliers=key_suppliers
    )
    if settle_detail:
        by_kind = w.gw.settler._billing  # tests only: swap the Supabase billing underneath
        inner = SupabaseBilling(w.http, w.sb.config(), settle_detail=True)
        by_kind._billing_for = lambda kind: inner
    w.paid(W.KEY_USER)
    return w


def key_headers(key: str, **extra: str) -> dict[str, str]:
    return {"authorization": "Bearer " + key, **extra}


def nothing_happened(w) -> None:
    """Refused before anything: no supplier called, no journal row, no hold left, no
    settlement."""
    assert w.cheaper.calls == w.openrouter.calls == w.host.calls == 0
    assert w.rows() == []
    snap = w.gw.exposure.snapshot()
    assert (snap["running"], snap["reserved_pico"], snap["unsettled"]) == (0, 0, 0)
    assert w.sb.settlements == {}


# --------------------------------------------------------------------------- the default


async def test_by_default_every_supplier_may_serve_and_the_cheapest_does(world):
    r = await world.post("/v1/chat/completions", NAMED)
    assert r.status_code == 200, r.text
    assert (meta(r)["supplier"], meta(r)["served_by"]) == ("cheaper", "Reseller")
    assert world.cheaper.calls == 1 and world.openrouter.calls == 0


async def test_a_key_with_no_list_may_use_every_supplier(tmp_path):
    w = await keyed_world(tmp_path)
    try:
        r = await w.post("/v1/chat/completions", NAMED, key_headers(W.API_KEY))  # NULL list
        assert r.status_code == 200, r.text
        assert meta(r)["supplier"] == "cheaper"
    finally:
        await w.aclose()


async def test_the_meta_carries_no_preset_fields(world):
    r = await world.post("/v1/chat/completions", NAMED)
    m = meta(r)
    for gone in ("preset", "supplier_class", "supply_tier", "zero_retention_refuted"):
        assert gone not in m
    assert m["supplier"] == "cheaper" and m["served_by"]


# --------------------------------------------------------------------------- a key's list


async def test_a_key_allowing_one_supplier_is_served_by_it(tmp_path):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["openrouter"])
    try:
        r = await w.post("/v1/chat/completions", NAMED, key_headers(LISTED_KEY))
        assert r.status_code == 200, r.text
        assert (meta(r)["supplier"], meta(r)["served_by"]) == ("openrouter", "OpenRouter")
        assert w.openrouter.calls == 1 and w.cheaper.calls == 0  # dearer, but the one allowed
    finally:
        await w.aclose()


async def test_a_key_allowing_several_is_served_by_the_cheapest_of_them(tmp_path):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["openrouter", "cheaper"])
    try:
        r = await w.post("/v1/chat/completions", NAMED, key_headers(LISTED_KEY))
        assert meta(r)["supplier"] == "cheaper"
    finally:
        await w.aclose()


@pytest.mark.parametrize(
    "allowed",
    [["host"], [], ["no-such-supplier"]],
    ids=["another-models-supplier", "empty-list", "unknown-id"],
)
async def test_a_key_allowing_none_that_serve_the_model_is_400_and_costs_nothing(tmp_path, allowed):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=allowed)
    try:
        r = await w.post("/v1/chat/completions", NAMED, key_headers(LISTED_KEY))
        assert r.status_code == 400, r.text
        assert r.json()["error"] == {
            "message": NO_ALLOWED,
            "type": "invalid_request_error",
            "code": "no_allowed_supplier",
        }
        assert r.headers["x-fugal-error-code"] == "no_allowed_supplier"
        nothing_happened(w)
    finally:
        await w.aclose()


async def test_the_same_key_is_served_for_a_model_its_list_can_serve(tmp_path):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["host"])
    try:
        r = await w.post("/v1/chat/completions", SMALL, key_headers(LISTED_KEY))
        assert r.status_code == 200, r.text
        assert meta(r)["supplier"] == "host"
    finally:
        await w.aclose()


async def test_the_anthropic_path_refuses_the_same_way(tmp_path):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["host"])
    body = {"model": W.MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
    try:
        r = await w.post("/v1/messages", body, key_headers(LISTED_KEY))
        assert r.status_code == 400, r.text
        assert r.headers["x-fugal-error-code"] == "no_allowed_supplier"
        nothing_happened(w)
    finally:
        await w.aclose()


async def test_allowed_suppliers_that_are_only_failing_are_an_outage_not_a_400(tmp_path):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["openrouter"])
    try:
        (route,) = w.gw.suppliers["openrouter"].routes()
        w.gw.health.mark_down(route.route_id)  # its circuit is open
        r = await w.post("/v1/chat/completions", NAMED, key_headers(LISTED_KEY))
        assert r.status_code == 503, r.text  # retryable: the route comes back
        assert "code" not in r.json()["error"]
        assert w.cheaper.calls == w.openrouter.calls == 0  # never a supplier not allowed
    finally:
        await w.aclose()


async def test_with_the_switch_off_the_list_is_not_read(tmp_path):
    w = await keyed_world(tmp_path, key_suppliers=False)
    w.sb.key_suppliers_column = False  # a database before the column: still works
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["openrouter"])
    try:
        r = await w.post("/v1/chat/completions", NAMED, key_headers(LISTED_KEY))
        assert r.status_code == 200 and meta(r)["supplier"] == "cheaper"
    finally:
        await w.aclose()


# --------------------------------------------------------------------------- the router


async def test_a_router_request_whose_key_leaves_out_the_pinned_supplier_runs_no_pass(tmp_path):
    """No parity record and vetted supply off: only the pinned OpenRouter call can serve a
    pick, so a key without OpenRouter is refused before the router's pass."""
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["cheaper"])
    try:
        r = await w.post("/v1/chat/completions", W.chat(), key_headers(LISTED_KEY))
        assert r.status_code == 400 and r.json()["error"]["code"] == "no_allowed_supplier"
        assert w.picker.calls == [] and w.gw.picks.status()["passes"] == 0
        assert w.gw.router_share.paid.spent("a|" + W.KEY_USER) == 0.0
        nothing_happened(w)
    finally:
        await w.aclose()


async def test_a_router_request_whose_key_allows_the_pinned_supplier_is_served_there(tmp_path):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["openrouter"])
    try:
        r = await w.post("/v1/chat/completions", W.chat(), key_headers(LISTED_KEY))
        assert r.status_code == 200, r.text
        assert meta(r)["supplier"] == "openrouter" and w.cheaper.calls == 0
    finally:
        await w.aclose()


# --------------------------------------------------------------------------- old headers


@pytest.mark.parametrize(
    ("header", "value"),
    [("x-fugal-preset", "best"), ("x-fugal-preset", " BEST "), ("x-fugal-supply", "all")],
)
async def test_the_header_values_that_meant_every_supplier_are_accepted_without_effect(
    tmp_path, header, value
):
    w = await keyed_world(tmp_path)
    w.paid()  # the session's user too
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["openrouter"])
    try:
        r = await w.post("/v1/chat/completions", NAMED, {header: value})  # a session
        assert r.status_code == 200 and meta(r)["supplier"] == "cheaper"
        # It can never widen a key's list.
        r = await w.post("/v1/chat/completions", NAMED, key_headers(LISTED_KEY, **{header: value}))
        assert r.status_code == 200 and meta(r)["supplier"] == "openrouter"
    finally:
        await w.aclose()


@pytest.mark.parametrize(
    ("header", "value", "name"),
    [
        ("x-fugal-preset", "verified", "X-Fugal-Preset"),
        ("x-fugal-preset", "zdr", "X-Fugal-Preset"),
        ("x-fugal-preset", "direct", "X-Fugal-Preset"),
        ("x-fugal-preset", "fastest", "X-Fugal-Preset"),
        ("x-fugal-preset", "", "X-Fugal-Preset"),
        ("x-fugal-supply", "direct", "X-Fugal-Supply"),
        ("x-fugal-supply", "everything", "X-Fugal-Supply"),
    ],
)
async def test_any_other_preset_header_is_refused_and_calls_nobody(world, header, value, name):
    """A client that asked for a narrower supply is never silently served wider."""
    r = await world.post("/v1/chat/completions", NAMED, {header: value})
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert (err["type"], err["code"]) == ("invalid_request_error", "preset_removed")
    assert err["message"].startswith(f"{name} is no longer supported")
    assert "Nothing was called" in err["message"]
    assert r.headers["x-fugal-error-code"] == "preset_removed"
    nothing_happened(world)


async def test_a_router_request_with_a_removed_preset_runs_no_pass(world):
    r = await world.post("/v1/chat/completions", W.chat(), {"x-fugal-preset": "verified"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "preset_removed"
    assert world.picker.calls == []


async def test_the_old_headers_stay_allowed_by_cors_so_a_browser_sees_the_400():
    from fugal_gateway.wire.middleware import ALLOW_HEADERS

    assert "X-Fugal-Preset" in ALLOW_HEADERS and "X-Fugal-Supply" in ALLOW_HEADERS


async def test_x_fugal_providers_narrows_within_the_keys_list_and_never_widens(tmp_path):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["openrouter"])
    try:
        r = await w.post(
            "/v1/chat/completions",
            NAMED,
            key_headers(LISTED_KEY, **{"x-fugal-providers": "cheaper"}),
        )
        assert r.status_code in (400, 503), r.text  # the header cannot add a supplier
        assert w.cheaper.calls == w.openrouter.calls == 0
    finally:
        await w.aclose()


# --------------------------------------------------------------------------- spend limits


async def test_a_key_at_its_limit_is_refused_before_any_call(tmp_path):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LIMITED_KEY, W.KEY_USER, spend_limit_micro=1000, spent_micro=1000)
    try:
        r = await w.post("/v1/chat/completions", NAMED, key_headers(LIMITED_KEY))
        assert r.status_code == 402
        err = r.json()["error"]
        assert (err["type"], err["code"]) == ("insufficient_credit", "key_limit_reached")
        assert r.headers["x-fugal-error-code"] == "key_limit_reached"
        assert w.cheaper.calls == w.openrouter.calls == 0 and w.rows() == []
    finally:
        await w.aclose()


@pytest.mark.parametrize(("month", "refused"), [("this", True), ("last", False), (None, True)])
async def test_the_limit_is_monthly(tmp_path, month, refused):
    from datetime import UTC, datetime, timedelta

    first = datetime.now(UTC).date().replace(day=1)
    spent_month = {
        "this": first.isoformat(),
        "last": (first - timedelta(days=1)).replace(day=1).isoformat(),
        None: None,
    }[month]
    w = await keyed_world(tmp_path, settle_detail=True)
    w.sb.add_api_key(
        LIMITED_KEY, W.KEY_USER, spend_limit_micro=1000, spent_micro=5000, spent_month=spent_month
    )
    try:
        r = await w.post("/v1/chat/completions", NAMED, key_headers(LIMITED_KEY))
        if refused:
            assert r.status_code == 402 and r.json()["error"]["code"] == "key_limit_reached"
        else:
            assert r.status_code == 200, r.text  # last month's spend does not count
            key = next(k for k in w.sb.keys.values() if k.spend_limit_micro == 1000)
            assert key.spent_month == first.isoformat()  # the counter started again
            assert key.spent_micro == next(iter(w.sb.settlements.values())).bill_micro
    finally:
        await w.aclose()


async def test_a_key_under_its_limit_is_served_and_its_spend_counts(tmp_path):
    w = await keyed_world(tmp_path, settle_detail=True)
    w.sb.add_api_key(LIMITED_KEY, W.KEY_USER, spend_limit_micro=10_000_000, spent_micro=0)
    try:
        r = await w.post("/v1/chat/completions", NAMED, key_headers(LIMITED_KEY))
        assert r.status_code == 200, r.text
        (ref, detail), *_ = w.sb.details.items()
        key = next(k for k in w.sb.keys.values() if k.spend_limit_micro == 10_000_000)
        assert key.spent_micro == w.sb.settlements[ref].bill_micro > 0
    finally:
        await w.aclose()


# --------------------------------------------------------------------------- settle detail


async def test_settle_detail_names_key_model_label_and_tokens(tmp_path):
    w = await keyed_world(tmp_path, settle_detail=True)
    try:
        r = await w.post("/v1/chat/completions", NAMED, key_headers(W.API_KEY))
        assert r.status_code == 200, r.text
        m = meta(r)
        (ref, detail), *_ = w.sb.details.items()
        assert ref == "gw:" + m["request_id"]
        assert detail == {
            "p_key_id": next(iter(w.sb.keys)),
            "p_model": W.MODEL,
            "p_supplier": "Reseller",  # no company name for this fake supplier: its class
            "p_supplier_class": "reseller",
            "p_input_tokens": m["input_tokens"],
            "p_output_tokens": m["output_tokens"],
        }
        assert "cheaper" not in str(detail)  # never a supplier id
    finally:
        await w.aclose()


async def test_settle_detail_on_a_router_pick_names_the_entry(tmp_path):
    w = await keyed_world(tmp_path, settle_detail=True)
    try:
        r = await w.post("/v1/chat/completions", W.chat(), key_headers(W.API_KEY))
        assert r.status_code == 200, r.text
        (_, detail), *_ = w.sb.details.items()
        assert (detail["p_model"], detail["p_supplier"]) == (W.ENTRY, "OpenRouter")
    finally:
        await w.aclose()


async def test_settle_detail_off_sends_the_original_five_parameters(world):
    r = await world.post("/v1/chat/completions", NAMED)
    assert r.status_code == 200
    assert world.sb.details == {}
    body = [c.body for c in world.sb.calls if c.path.endswith("/rpc/settle_request")][-1]
    assert set(body) == {"p_ref", "p_user", "p_cost_micro", "p_bill_micro", "p_tier"}
