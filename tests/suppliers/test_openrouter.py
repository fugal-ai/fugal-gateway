"""OpenRouter adapter against the fake upstream (no network, no money)."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import (
    CostSource,
    DeltaKind,
    Supplier,
    SupplierClass,
    UpstreamRequest,
)
from fugal_gateway.suppliers import (
    MSG_RATE_LIMITED,
    MSG_REJECTED,
    MSG_UNAVAILABLE,
    OpenRouterSupplier,
    RouteSpec,
)
from fugal_gateway.suppliers.base import MSG_INTERRUPTED, MSG_NOT_CONFIGURED, MSG_UNREACHABLE
from tests.fakes.upstream import FakeUpstream

MODEL = "openai/gpt-test"


def make(up: FakeUpstream, key_env: str, sleeps=None, **kw) -> OpenRouterSupplier:
    return OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL, price=PriceRow(in_pico=100, out_pico=400))],
        key_env=key_env,
        transport=up.transport(),
        sleep=sleeps,
        rand=lambda: 0.0,
        **kw,
    )


def req(**kw) -> UpstreamRequest:
    base = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 64}
    base.update(kw)
    return UpstreamRequest(**base)


async def collect(sup, r=None, rq=None):
    route = sup.routes()[0]
    return [d async for d in sup.stream(route, rq or req(), request_id="req-1")]


def test_is_a_supplier(key_env):
    sup = make(FakeUpstream(), key_env)
    assert isinstance(sup, Supplier)
    assert sup.cls is SupplierClass.AGGREGATOR
    route = sup.routes()[0]
    assert route.cost_source is CostSource.REPORTED
    assert route.upstream_model == MODEL and route.route_id == f"openrouter:{MODEL}"


async def test_streams_text_usage_and_exact_cost(key_env):
    up = FakeUpstream(chunks=["Hel", "lo"], cost_text="0.1")
    sup = make(up, key_env)
    out = await collect(sup)
    assert [d.kind for d in out] == [
        DeltaKind.TEXT,
        DeltaKind.TEXT,
        DeltaKind.USAGE,
        DeltaKind.DONE,
    ]
    assert "".join(d.text for d in out) == "Hello"
    usage = out[2]
    assert usage.usage == Usage(12, 5, 0)
    assert usage.raw_cost == "0.100000000000"
    cost = sup.cost(sup.routes()[0], usage.usage, usage.raw_cost)
    assert cost.pico == 100_000_000_000 and cost.source is CostSource.REPORTED
    assert out[-1].finish_reason == "stop" and out[-1].model_echo == MODEL


async def test_cost_from_bytes_where_a_float_would_corrupt_it(key_env):
    # 0.1 is not representable in binary; nor is this amount, whose digits a float drops.
    text = "1234567.891234567891"
    up = FakeUpstream(cost_text=text)
    sup = make(up, key_env)
    out = await collect(sup)
    usage = next(d for d in out if d.kind is DeltaKind.USAGE)
    cost = sup.cost(sup.routes()[0], usage.usage, usage.raw_cost)
    assert cost.pico == 1_234_567_891_234_567_891
    via_float = Decimal(json.loads(up.usage_frame_bytes(MODEL))["usage"]["cost"]) * 10**12
    assert via_float != cost.pico  # the float path would have been wrong
    assert Decimal(json.loads(b'{"c":0.1}')["c"]) != Decimal("0.1")


async def test_payload_usage_include_and_extra_verbatim(key_env):
    up = FakeUpstream()
    sup = make(up, key_env)
    extra = {
        "reasoning": {"effort": "high"},
        "provider": {"order": ["openai"], "allow_fallbacks": False},
        "model": "attacker/override",
        "usage": {"include": False},
    }
    await collect(sup, rq=req(extra=extra, temperature=0.2))
    body = up.requests[0].json
    assert body["usage"] == {"include": True}
    assert body["reasoning"] == extra["reasoning"]
    # The pinned provider fields go through as they are; a plain route adds its own limits
    # (review 8: never Chutes or Venice), which no extra field can drop.
    # The route's price row stands in for the official row here (100 / 400 pico per token
    # = $0.0001 / $0.0004 per million).
    assert body["provider"] == {
        **extra["provider"],
        "ignore": ["chutes", "venice"],
        "max_price": {"prompt": 0.0001, "completion": 0.0004},
    }
    assert body["model"] == MODEL and body["stream"] is True and body["max_tokens"] == 64
    assert body["temperature"] == 0.2
    assert "stream_options" not in body
    assert up.requests[0].url == "https://openrouter.ai/api/v1/chat/completions"
    assert up.requests[0].headers["authorization"].startswith("Bearer ")


async def test_temperature_omitted_when_none(key_env):
    up = FakeUpstream()
    await collect(make(up, key_env))
    assert "temperature" not in up.requests[0].json


async def test_tool_call_fragments(key_env):
    tc = {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": '{"a": 1}'}}
    up = FakeUpstream(chunks=[], tool_calls=[tc])
    sup = make(up, key_env)
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    out = await collect(sup, rq=req(tools=tools, tool_choice="auto"))
    frags = [d.tool_call for d in out if d.kind is DeltaKind.TOOL_CALL]
    assert len(frags) == 3 and frags[0]["id"] == "call_1"
    assert "".join(f["function"]["arguments"] for f in frags) == '{"a": 1}'
    assert out[-1].finish_reason == "tool_calls"
    assert up.requests[0].json["tools"] == tools and up.requests[0].json["tool_choice"] == "auto"


async def test_non_streaming(key_env):
    up = FakeUpstream(chunks=["Whole", " answer"], cost_text="0.25")
    sup = make(up, key_env)
    out = await collect(sup, rq=req(stream=False))
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.USAGE, DeltaKind.DONE]
    assert out[0].text == "Whole answer"
    assert out[1].raw_cost == "0.250000000000"
    assert up.requests[0].json["stream"] is False


@pytest.mark.parametrize("status", [401, 402, 403, 429, 503])
async def test_masked_statuses(key_env, sleeps, status):
    up = FakeUpstream(statuses=[status] * 5)
    out = await collect(make(up, key_env, sleeps, max_retries=0))
    assert len(out) == 1 and out[0].kind is DeltaKind.ERROR
    # A 429 has its own internal text (saturated, not failed); the buyer sees it masked.
    assert out[0].text == (MSG_RATE_LIMITED if status == 429 else MSG_UNAVAILABLE)
    assert str(status) not in out[0].text and "insufficient_quota" not in out[0].text
    assert out[0].retryable is True


# 404 on a plain route sent with its price limit is the limit's refusal (review 8):
# tests/suppliers/test_openrouter_provider_limits.py.
@pytest.mark.parametrize("status", [400, 413, 422])
async def test_a_buyer_error_status_is_not_retried_and_says_nothing_upstream_said(
    key_env, sleeps, status
):
    up = FakeUpstream(statuses=[status] * 3)
    out = await collect(make(up, key_env, sleeps))
    assert len(out) == 1 and out[0].kind is DeltaKind.ERROR
    assert out[0].text == MSG_REJECTED and out[0].retryable is False
    assert str(status) not in out[0].text and "insufficient_quota" not in out[0].text
    assert up.calls == 1 and sleeps.waits == []


async def test_unmasked_status_names_code_not_body(key_env, sleeps):
    up = FakeUpstream(statuses=[409] * 5)
    out = await collect(make(up, key_env, sleeps, max_retries=0))
    assert out[0].kind is DeltaKind.ERROR and "409" in out[0].text
    assert "insufficient_quota" not in out[0].text


async def test_retry_with_backoff_before_first_byte(key_env, sleeps):
    up = FakeUpstream(statuses=[503, 502, 200])
    out = await collect(make(up, key_env, sleeps, backoff_s=0.5))
    assert out[-1].kind is DeltaKind.DONE
    assert up.calls == 3
    assert sleeps.waits == [0.5, 1.0]  # backoff * 2**attempt (jitter fixed at 0)


async def test_retries_exhausted(key_env, sleeps):
    up = FakeUpstream(statuses=[503] * 10)
    out = await collect(make(up, key_env, sleeps, max_retries=2))
    assert up.calls == 3 and len(sleeps.waits) == 2
    assert out[-1].kind is DeltaKind.ERROR and out[-1].text == MSG_UNAVAILABLE


async def test_retry_after_honoured(key_env, sleeps):
    up = FakeUpstream(statuses=[429, 200], error_headers={"retry-after": "7"})
    out = await collect(make(up, key_env, sleeps))
    assert out[-1].kind is DeltaKind.DONE and sleeps.waits == [7.0]


async def test_retry_after_beyond_budget_is_not_waited(key_env, sleeps):
    up = FakeUpstream(statuses=[429, 200], error_headers={"retry-after": "120"})
    out = await collect(make(up, key_env, sleeps, retry_max_wait_s=30))
    assert out[-1].kind is DeltaKind.ERROR and sleeps.waits == [] and up.calls == 1


async def test_no_retry_after_first_byte(key_env, sleeps):
    up = FakeUpstream(chunks=["a", "b", "c"], cut_after=1)
    out = await collect(make(up, key_env, sleeps))
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.ERROR]
    assert out[-1].text == MSG_INTERRUPTED and out[-1].retryable is False
    assert up.calls == 1 and sleeps.waits == []


async def test_cut_after_200_before_any_delta_is_not_retried_here(key_env, sleeps):
    up = FakeUpstream(chunks=["a"], cut_after=0)
    out = await collect(make(up, key_env, sleeps))
    assert [d.kind for d in out] == [DeltaKind.ERROR]
    assert out[0].retryable is True  # nothing yielded: another route may be tried
    assert up.calls == 1


async def test_transport_failure_retried_then_masked(key_env, sleeps):
    up = FakeUpstream(connect_error="refused")
    out = await collect(make(up, key_env, sleeps))
    assert up.calls == 3 and out[-1].text == MSG_UNREACHABLE and out[-1].retryable is True


async def test_missing_key_makes_no_request(monkeypatch):
    monkeypatch.delenv("G6_ABSENT_KEY", raising=False)
    up = FakeUpstream()
    out = await collect(make(up, "G6_ABSENT_KEY"))
    assert out[0].text == MSG_NOT_CONFIGURED and up.calls == 0


async def test_stream_without_done_but_finished_is_done(key_env):
    up = FakeUpstream(send_done=False)
    out = await collect(make(up, key_env))
    assert out[-1].kind is DeltaKind.DONE
    assert any(d.kind is DeltaKind.USAGE for d in out)


async def test_mid_stream_error_frame(key_env):
    class ErrUp(FakeUpstream):
        async def _sse(self, model):
            yield self._chunk(model, {"content": "partial"})
            yield b'data: {"error": {"code": 502, "message": "provider died"}}\n\n'

    up = ErrUp()
    out = await collect(make(up, key_env))
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.ERROR]
    assert "provider died" not in out[-1].text and out[-1].retryable is False


def test_key_env_must_be_a_name():
    with pytest.raises(ValueError):
        OpenRouterSupplier(key_env="sk-or-v1-abc")
