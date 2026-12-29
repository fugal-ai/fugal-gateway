"""What every OpenRouter call may reach (review 8, findings 1 and 2): a plain catalog route
never reaches a provider on ``NEVER_PROVIDERS`` (Direct only: never a reseller or
marketplace). Offline: the fake upstream only."""

from __future__ import annotations

import pytest

from fugal_gateway.catalog.prices import make_price_row
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import UpstreamRequest
from fugal_gateway.suppliers import OpenRouterSupplier, RouteSpec
from fugal_gateway.suppliers.openrouter import NEVER_PROVIDERS, max_price
from fugal_gateway.suppliers.zdr_watch import verdicts
from tests.fakes.upstream import FakeUpstream

MODEL = "openai/gpt-test"
ROW = PriceRow(in_pico=1_400_000, out_pico=4_400_000, cached_in_pico=260_000)


def make(up: FakeUpstream, key_env: str, **kw) -> OpenRouterSupplier:
    return OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL, price=ROW)],
        key_env=key_env,
        transport=up.transport(),
        rand=lambda: 0.0,
        **kw,
    )


def req(**kw) -> UpstreamRequest:
    base = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}
    base.update(kw)
    return UpstreamRequest(**base)


async def sent(sup: OpenRouterSupplier, up: FakeUpstream, rq: UpstreamRequest | None = None):
    route = sup.routes()[0]
    [d async for d in sup.stream(route, rq or req(), request_id="req-1")]
    return up.requests[-1].json


def test_the_list_is_chutes_and_venice():
    assert NEVER_PROVIDERS == ("chutes", "venice")


@pytest.mark.parametrize("stream", [True, False])
async def test_a_plain_route_ignores_chutes_and_venice(key_env, stream):
    up = FakeUpstream()
    body = await sent(make(up, key_env), up, req(stream=stream))
    assert body["provider"]["ignore"] == ["chutes", "venice"]


@pytest.mark.parametrize(
    "provider",
    [
        {"ignore": ["azure"]},
        {"ignore": "chutes"},  # not a list: replaced, never trusted
        {"ignore": ["chutes", 7]},
        {"order": ["openai"], "allow_fallbacks": False},
        {"only": ["chutes"]},
        "chutes",
    ],
)
async def test_no_extra_field_can_drop_the_ignore_list(key_env, provider):
    up = FakeUpstream()
    body = await sent(make(up, key_env), up, req(extra={"provider": provider}))
    assert set(NEVER_PROVIDERS) <= set(body["provider"]["ignore"])
    if isinstance(provider, dict) and isinstance(provider.get("ignore"), list):
        # what the request itself ignores is kept (strings only)
        asked = [x for x in provider["ignore"] if isinstance(x, str)]
        assert body["provider"]["ignore"][: len(asked)] == asked
    if isinstance(provider, dict):  # every other field of the pinned provider is kept
        for k, v in provider.items():
            if k != "ignore":
                assert body["provider"][k] == v


async def test_a_retry_keeps_the_ignore_list(key_env, sleeps):
    up = FakeUpstream(statuses=[503, 200])
    sup = make(up, key_env, sleep=sleeps)
    await sent(sup, up)
    assert up.calls == 2
    assert all(r.json["provider"]["ignore"] == ["chutes", "venice"] for r in up.requests)


def test_a_pinned_call_keeps_its_own_provider_order():
    # The router pick's pinned call is the entry's own measured request (its provider order
    # with no fallbacks): the selector builds it, and it is sent as the entry pins it.
    from dataclasses import replace

    sup = OpenRouterSupplier(routes=[RouteSpec(product_id=MODEL, price=ROW)])
    pinned = replace(sup.routes()[0], pinned=True, route_id="openrouter:pinned:e")
    pin = {"order": ["openai"], "allow_fallbacks": False}
    body = sup.payload(pinned, req(extra={"provider": pin}))
    # Owner decision 2026-12-29: plus the pick's bill cap as max_price (without a catalog,
    # the route's own price row, the menu price), never an ignore list.
    assert body["provider"] == {**pin, "max_price": max_price(ROW)}


def test_a_pinned_call_without_the_switch_is_sent_as_pinned():
    from dataclasses import replace

    sup = OpenRouterSupplier(routes=[RouteSpec(product_id=MODEL, price=ROW)], send_max_price=False)
    pinned = replace(sup.routes()[0], pinned=True, route_id="openrouter:pinned:e")
    pin = {"order": ["openai"], "allow_fallbacks": False}
    assert sup.payload(pinned, req(extra={"provider": pin}))["provider"] == pin


def test_a_pinned_call_is_limited_at_the_picked_models_official_row():
    """With a catalog: the picked model's official row (its product, else official_rows),
    not the menu price on the route; the menu only when the catalog prices neither."""
    import types
    from dataclasses import replace

    from fugal_gateway.suppliers.openrouter import official_in_force

    official = make_price_row("retail/x", 150_000, 500_000, 30_000)
    menu = make_price_row("menu/x", 74_000, 240_000, 0)
    cat = types.SimpleNamespace(
        products={"z/flash": types.SimpleNamespace(retail=official)}, official_rows={}
    )
    limit = official_in_force(cat)
    sup = OpenRouterSupplier(routes=[RouteSpec(product_id=MODEL, price=ROW)], official_for=limit)
    base = replace(sup.routes()[0], pinned=True, route_id="openrouter:pinned:z", price=menu)
    pin = {"order": ["baidu/fp8"], "allow_fallbacks": False}
    body = sup.payload(replace(base, upstream_model="z/flash"), req(extra={"provider": pin}))
    assert body["provider"]["max_price"] == {"prompt": 0.15, "completion": 0.5}
    body = sup.payload(replace(base, upstream_model="z/other"), req(extra={"provider": pin}))
    assert body["provider"]["max_price"] == {"prompt": 0.074, "completion": 0.24}


def test_the_watch_never_keeps_chutes_or_venice_even_with_no_allow_list():
    sup = OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL, price=ROW, zdr_request=True, zdr_providers=())]
    )
    route = sup.zdr_candidates()[0]
    entries = [
        {
            "model_id": MODEL,
            "provider": p,
            "safety_retention": False,
            "in_pico": 1,
            "out_pico": 1,
            "cached_pico": None,
        }
        for p in ("chutes", "venice", "azure")
    ]
    assert verdicts([route], entries, lambda r: ROW)[route.route_id] == (None, ("azure",))
    only_ours = [e for e in entries if e["provider"] != "azure"]
    reason, keep = verdicts([route], only_ours, lambda r: ROW)[route.route_id]
    assert keep == () and reason is not None


# ---- provider.max_price: the official row in force (review 8, finding 2)


@pytest.mark.parametrize(
    "pico, sent",
    [
        (3_000_000, "3"),
        (1_400_000, "1.4"),
        (660_000, "0.66"),
        (1_234_567, "1.234567"),
        (15, "1.5e-05"),
        (1, "1e-06"),
        (0, "0"),
        (123_456_789_012, "123456.789012"),
    ],
)
def test_a_rate_is_sent_as_its_exact_decimal_per_million(pico, sent):
    import json
    from decimal import Decimal

    from fugal_gateway.suppliers.openrouter import usd_per_million

    v = usd_per_million(pico)
    assert json.dumps(v) == sent
    assert Decimal(json.dumps(v)) == Decimal(pico) / 10**6  # exact, never rounded up


@pytest.mark.parametrize("stream", [True, False])
async def test_a_plain_route_sends_the_official_row_as_its_price_limit(key_env, stream):
    up = FakeUpstream()
    body = await sent(make(up, key_env, official_for=lambda r: ROW), up, req(stream=stream))
    assert body["provider"]["max_price"] == {"prompt": 1.4, "completion": 4.4}
    assert body["provider"]["ignore"] == ["chutes", "venice"]


async def test_no_extra_field_can_loosen_the_price_limit(key_env):
    up = FakeUpstream()
    loose = {"provider": {"max_price": {"prompt": 999, "completion": 999}, "sort": "price"}}
    body = await sent(make(up, key_env, official_for=lambda r: ROW), up, req(extra=loose))
    assert body["provider"]["max_price"] == {"prompt": 1.4, "completion": 4.4}
    assert body["provider"]["sort"] == "price"


def test_the_row_in_force_is_the_one_at_the_call():
    import datetime as dt

    from fugal_gateway.contracts.money import RateWindow
    from fugal_gateway.suppliers.openrouter import official_in_force

    peak = PriceRow(in_pico=300_000, out_pico=1_200_000)
    row = PriceRow(
        in_pico=150_000,
        out_pico=600_000,
        windows=(RateWindow(frozenset(range(5)), 60, 240, peak),),
    )
    product = type("P", (), {"retail": row})()
    catalog = type("C", (), {"products": {MODEL: product}})()
    now = [dt.datetime(2026, 12, 7, 2, 0, tzinfo=dt.UTC)]  # a Monday, 02:00 UTC: peak
    sup = OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL)],
        official_for=official_in_force(catalog, lambda: now[0]),
    )
    route = sup.routes()[0]
    assert sup.payload(route, req())["provider"]["max_price"] == {"prompt": 0.3, "completion": 1.2}
    now[0] = now[0].replace(hour=12)  # off-peak
    assert sup.payload(route, req())["provider"]["max_price"] == {
        "prompt": 0.15,
        "completion": 0.6,
    }


async def test_the_switch_off_sends_no_price_limit_but_still_ignores(key_env):
    up = FakeUpstream()
    body = await sent(make(up, key_env, official_for=lambda r: ROW, send_max_price=False), up)
    assert "max_price" not in body["provider"]
    assert body["provider"]["ignore"] == ["chutes", "venice"]


async def test_a_plain_route_with_no_official_row_is_never_sent_unlimited(key_env):
    from fugal_gateway.suppliers.base import MSG_NO_ENDPOINT_AT_PRICE

    up = FakeUpstream()
    sup = make(up, key_env, official_for=lambda r: None)
    out = [d async for d in sup.stream(sup.routes()[0], req(), request_id="r")]
    assert up.calls == 0
    assert out[-1].text == MSG_NO_ENDPOINT_AT_PRICE and out[-1].retryable is True


@pytest.mark.parametrize("stream", [True, False])
async def test_a_404_under_the_price_limit_declines_the_route(key_env, sleeps, stream):
    from fugal_gateway.suppliers.base import (
        MSG_NO_ENDPOINT_AT_PRICE,
        MSG_UNAVAILABLE,
        ErrorKind,
        buyer_message,
        error_kind,
    )

    up = FakeUpstream(statuses=[404] * 3)
    sup = make(up, key_env, sleep=sleeps, official_for=lambda r: ROW)
    route = sup.routes()[0]
    out = [d async for d in sup.stream(route, req(stream=stream), request_id="r")]
    assert len(out) == 1 and out[0].text == MSG_NO_ENDPOINT_AT_PRICE
    assert out[0].retryable is True  # the next route is tried
    assert error_kind(out[0].text) == ErrorKind.SKIP  # nothing marked
    assert buyer_message(out[0].text) == MSG_UNAVAILABLE
    assert up.calls == 1 and sleeps.waits == []  # not retried at OpenRouter
    assert sup.price_refusals == {route.route_id: 1}


async def test_a_404_without_the_price_limit_is_the_buyers_error_as_before(key_env, sleeps):
    from fugal_gateway.suppliers import MSG_REJECTED

    up = FakeUpstream(statuses=[404])
    sup = make(up, key_env, sleep=sleeps, official_for=lambda r: ROW, send_max_price=False)
    out = [d async for d in sup.stream(sup.routes()[0], req(), request_id="r")]
    assert out[0].text == MSG_REJECTED and out[0].retryable is False
    assert sup.price_refusals == {}


def test_a_zero_retention_route_is_unchanged():
    from fugal_gateway.suppliers.openrouter import ZDR_PROVIDER

    sup = OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL, price=ROW, zdr_request=True, zdr_providers=("azure",))],
        official_for=lambda r: ROW,
    )
    route = sup.zdr_candidates()[0]
    sup.set_zdr_reading({}, {route.route_id: ("azure",)}, fresh_until=float("inf"))
    assert sup.payload(route, req())["provider"] == {**ZDR_PROVIDER, "only": ["azure"]}


# ---- X-OpenRouter-Metadata and served-provider verification (review 8, finding 6)


def _metadata_transport(reported_provider: str, *, use_metadata: bool = True):
    import json

    import httpx

    seen_headers: list[dict[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        body = json.loads(request.content)
        extra = (
            {
                "openrouter_metadata": {
                    "summary": f"available=1, selected={reported_provider}",
                    "endpoints": {
                        "total": 1,
                        "available": [
                            {
                                "model": body["model"],
                                "provider": reported_provider,
                                "selected": True,
                            }
                        ],
                    },
                }
            }
            if use_metadata
            else {"provider": reported_provider}
        )
        if body.get("stream"):
            chunk1 = json.dumps(
                {
                    "model": body["model"],
                    "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}],
                }
            )
            chunk2 = json.dumps(
                {
                    "model": body["model"],
                    "choices": [],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0.00001},
                    **extra,
                }
            )
            sse = f"data: {chunk1}\n\ndata: {chunk2}\n\ndata: [DONE]\n\n".encode()
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        payload = {
            "model": body["model"],
            "choices": [
                {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0.00001},
            **extra,
        }
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handle), seen_headers


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("use_metadata", [True, False])
async def test_zdr_route_accepts_allowlisted_provider_and_refutes_unlisted_one(
    key_env, tmp_path, stream, use_metadata
):
    from fugal_gateway.suppliers.base import USAGE_RECEIPT_ZDR_REFUTED
    from fugal_gateway.suppliers.zdr_state import refuted

    # 1. "Google" maps to "google-vertex", which IS in provider.only -> accepted, not refuted.
    tr_ok, hdrs = _metadata_transport("Google", use_metadata=use_metadata)
    sup_ok = OpenRouterSupplier(
        routes=[
            RouteSpec(
                product_id=MODEL, price=ROW, zdr_request=True, zdr_providers=("google-vertex",)
            )
        ],
        key_env=key_env,
        transport=tr_ok,
        official_for=lambda r: ROW,
    )
    route_ok = sup_ok.zdr_candidates()[0]
    sup_ok.set_zdr_reading({}, {route_ok.route_id: ("google-vertex",)}, fresh_until=float("inf"))
    deltas_ok = [d async for d in sup_ok.stream(route_ok, req(stream=stream), request_id="zdr-ok")]
    assert hdrs[0]["x-openrouter-metadata"] == "enabled"
    assert sup_ok.last_provider == "Google"
    assert not sup_ok.zdr_refuted and sup_ok.zdr_in_service(route_ok)
    assert all(d.text != USAGE_RECEIPT_ZDR_REFUTED for d in deltas_ok)

    # 2. "OpenAI" maps to "openai", which is NOT in provider.only ("azure") -> refuted & persisted!
    state_file = str(tmp_path / "zdr_refuted.json")
    tr_bad, _ = _metadata_transport("OpenAI", use_metadata=use_metadata)
    sup_bad = OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL, price=ROW, zdr_request=True, zdr_providers=("azure",))],
        key_env=key_env,
        transport=tr_bad,
        official_for=lambda r: ROW,
    )
    sup_bad.zdr_state_path = state_file
    route_bad = sup_bad.zdr_candidates()[0]
    sup_bad.set_zdr_reading({}, {route_bad.route_id: ("azure",)}, fresh_until=float("inf"))
    deltas_bad = [
        d async for d in sup_bad.stream(route_bad, req(stream=stream), request_id="zdr-bad")
    ]
    assert any(d.text == USAGE_RECEIPT_ZDR_REFUTED for d in deltas_bad)
    assert sup_bad.zdr_refuted and not sup_bad.zdr_in_service(route_bad)
    assert sup_bad.routes() == ()
    assert "openrouter" in refuted(state_file)


@pytest.mark.parametrize("stream", [False, True])
async def test_a_refuted_zdr_answer_is_counted_once_and_never_billed(key_env, tmp_path, stream):
    """Review 2026-12-10 (04, money risk): on the served-host-refuted path the adapter sends a
    second USAGE delta (the receipt marker) carrying the same counts. Settlement does not sum
    USAGE deltas: StreamAccount keeps the last credible frame, and the marker is not a frame
    at all; it marks the answer receipt_rejected, which charge.decide bills at zero
    (POLICY_RECEIPT_REJECTED; end to end in tests/app/test_receipt_refuted.py)."""
    from fugal_gateway.contracts.types import DeltaKind
    from fugal_gateway.suppliers.base import USAGE_RECEIPT_ZDR_REFUTED, StreamAccount

    tr_bad, _ = _metadata_transport("OpenAI", use_metadata=True)
    sup = OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL, price=ROW, zdr_request=True, zdr_providers=("azure",))],
        key_env=key_env,
        transport=tr_bad,
        official_for=lambda r: ROW,
    )
    sup.zdr_state_path = str(tmp_path / "zdr_refuted.json")
    route = sup.zdr_candidates()[0]
    sup.set_zdr_reading({}, {route.route_id: ("azure",)}, fresh_until=float("inf"))
    deltas = [d async for d in sup.stream(route, req(stream=stream), request_id="zdr-bad")]
    usages = [d for d in deltas if d.kind is DeltaKind.USAGE and d.usage is not None]
    assert [d.text for d in usages].count(USAGE_RECEIPT_ZDR_REFUTED) == 1
    assert len(usages) == 2  # the frame and the marker, same counts
    acct = StreamAccount()
    for d in deltas:
        acct.observe(d)
    assert acct.frames == 1  # the marker is not counted as usage
    assert (acct.usage.input_tokens, acct.usage.output_tokens) == (10, 1)
    assert acct.receipt_rejected and acct.zdr_refuted
