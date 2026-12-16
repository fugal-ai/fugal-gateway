"""Generic OpenAI-compatible adapter: configuration, cost modes, allowlist, key hygiene."""

from __future__ import annotations

import logging

import httpx
import pytest

from fugal_gateway.contracts.money import MoneyError, PriceRow, Usage
from fugal_gateway.contracts.types import CostSource, DeltaKind, SupplierClass, UpstreamRequest
from fugal_gateway.suppliers import CostMode, OpenAICompatSupplier, OpenRouterSupplier, RouteSpec
from tests.fakes.upstream import FakeUpstream

from .conftest import SECRET

ROW = PriceRow(in_pico=300_000, out_pico=1_200_000)
ROW_CACHED = PriceRow(in_pico=300_000, out_pico=1_200_000, cached_in_pico=30_000)


def make(up, key_env, *, routes=None, sleeps=None, **kw):
    return OpenAICompatSupplier(
        supplier_id="host",
        cls=kw.pop("cls", SupplierClass.ATTESTED_HOST),
        base_url="https://llm.example/v1/",
        key_env=key_env,
        routes=routes or [RouteSpec(product_id="vendor/model-a", price=ROW)],
        model_map={"vendor/model-a": "Vendor/Model-A-Instruct"},
        transport=up.transport(),
        sleep=sleeps,
        rand=lambda: 0.0,
        **kw,
    )


def req(**kw):
    base = {"model": "x", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 32}
    base.update(kw)
    return UpstreamRequest(**base)


async def run(sup, rq=None):
    route = sup.routes()[0]
    out = [d async for d in sup.stream(route, rq or req(), request_id="req-2")]
    usage = next((d for d in out if d.kind is DeltaKind.USAGE), None)
    return out, usage, route


async def test_model_map_url_and_stream_options(key_env):
    up = FakeUpstream()
    sup = make(up, key_env)
    out, _, route = await run(sup)
    assert route.upstream_model == "Vendor/Model-A-Instruct"
    assert route.route_id == "host:vendor/model-a" and route.cls is SupplierClass.ATTESTED_HOST
    body = up.requests[0].json
    assert body["model"] == "Vendor/Model-A-Instruct"
    assert body["stream_options"] == {"include_usage": True}
    assert "usage" not in body
    assert up.requests[0].url == "https://llm.example/v1/chat/completions"
    assert out[-1].kind is DeltaKind.DONE


async def test_extra_field_allowlist(key_env):
    up = FakeUpstream()
    sup = make(up, key_env, extra_allowlist=["reasoning_effort"])
    extra = {"reasoning_effort": "high", "provider": {"order": ["x"]}}
    await run(sup, req(extra=extra))
    body = up.requests[0].json
    assert body["reasoning_effort"] == "high"
    assert "provider" not in body and "reasoning" not in body


REASONING_MAP = {"reasoning_effort": ["low", "medium", "high"]}


@pytest.mark.parametrize(
    ("kw", "setting", "sent"),
    [
        ({"reasoning_allowed": REASONING_MAP}, {"effort": "high"}, {"reasoning_effort": "high"}),
        ({"extra_allowlist": ["reasoning"]}, {"effort": "high"}, {"reasoning": {"effort": "high"}}),
    ],
)
async def test_one_reasoning_rule_translates_or_passes_through(key_env, kw, setting, sent):
    up = FakeUpstream()
    sup = make(up, key_env, **kw)
    await run(sup, req(extra={"reasoning": setting}))
    body = up.requests[0].json
    assert {k: body[k] for k in sent} == sent


@pytest.mark.parametrize(
    "kw",
    [
        {},  # no map, not allowlisted: cannot carry
        {"reasoning_allowed": REASONING_MAP},  # a value the map does not take
    ],
)
async def test_a_reasoning_setting_that_cannot_be_carried_declines_the_route(key_env, kw):
    """Never sent without it: the call is declined before it is made (MSG_CANNOT_CARRY),
    so the next route serves the buyer as asked."""
    from fugal_gateway.suppliers.base import MSG_CANNOT_CARRY

    up = FakeUpstream()
    sup = make(up, key_env, **kw)
    out, _, _ = await run(sup, req(extra={"reasoning": {"effort": "none"}}))
    assert up.calls == 0
    assert [d.text for d in out if d.kind is DeltaKind.ERROR] == [MSG_CANNOT_CARRY]
    assert "reasoning" in sup.uncarried(req(extra={"reasoning": {"effort": "none"}}))


async def test_priced_mode_without_cached_tokens(key_env):
    up = FakeUpstream(
        usage={"prompt_tokens": 1000, "completion_tokens": 200}, cost_text="9.99"
    )  # a reported cost is ignored in priced mode
    sup = make(up, key_env, cost_mode=CostMode.PRICED)
    _, usage, route = await run(sup)
    assert route.cost_source is CostSource.PRICED
    assert usage.raw_cost is None
    cost = sup.cost(route, usage.usage, usage.raw_cost)
    assert cost.pico == 1000 * 300_000 + 200 * 1_200_000
    assert cost.source is CostSource.PRICED


async def test_priced_mode_with_cached_tokens(key_env):
    up = FakeUpstream(
        usage={
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "prompt_tokens_details": {"cached_tokens": 400},
        },
        cost_text=None,
    )
    sup = make(up, key_env, routes=[RouteSpec(product_id="vendor/model-a", price=ROW_CACHED)])
    _, usage, route = await run(sup)
    assert usage.usage == Usage(1000, 200, 400)
    cost = sup.cost(route, usage.usage, None)
    assert cost.pico == 600 * 300_000 + 400 * 30_000 + 200 * 1_200_000


async def test_priced_mode_cached_tokens_without_cached_price_bill_at_input(key_env):
    up = FakeUpstream(
        usage={"prompt_tokens": 1000, "completion_tokens": 0, "cache_read_input_tokens": 400},
        cost_text=None,
    )
    sup = make(up, key_env)
    _, usage, route = await run(sup)
    assert sup.cost(route, usage.usage, None).pico == 1000 * 300_000


async def test_priced_mode_needs_only_token_counts(key_env):
    up = FakeUpstream(usage={"prompt_tokens": 3, "completion_tokens": 4}, cost_text=None)
    sup = make(up, key_env)
    _, usage, route = await run(sup)
    assert sup.cost(route, usage.usage, usage.raw_cost).pico == 3 * 300_000 + 4 * 1_200_000


async def test_reported_mode_under_named_key(key_env):
    up = FakeUpstream(cost_key="total_cost", cost_text="0.1")
    sup = make(up, key_env, cost_mode="reported", cost_key="total_cost", cls=SupplierClass.RESELLER)
    _, usage, route = await run(sup)
    assert route.cost_source is CostSource.REPORTED and route.cls is SupplierClass.RESELLER
    cost = sup.cost(route, usage.usage, usage.raw_cost)
    assert cost.pico == 100_000_000_000 and cost.source is CostSource.REPORTED


async def test_reported_mode_falls_back_to_price_when_host_sends_no_cost(key_env):
    up = FakeUpstream(usage={"prompt_tokens": 10, "completion_tokens": 1}, cost_text=None)
    sup = make(up, key_env, cost_mode="reported")
    _, usage, route = await run(sup)
    cost = sup.cost(route, usage.usage, usage.raw_cost)
    assert cost.source is CostSource.PRICED and cost.pico == 10 * 300_000 + 1_200_000


async def test_stream_usage_option_can_be_switched_off(key_env):
    up = FakeUpstream()
    await run(make(up, key_env, stream_usage_option=False))
    assert "stream_options" not in up.requests[0].json


def test_from_config(key_env):
    sup = OpenAICompatSupplier.from_config(
        {
            "supplier_id": "chutes",
            "class": "attested_host",
            "base_url": "https://llm.example/v1",
            "key_env": key_env,
            "model_map": {"deepseek/v4": "deepseek-ai/DeepSeek-V4"},
            "extra_allowlist": ["reasoning_effort"],
            "cost": {"mode": "priced"},
            "routes": [
                {
                    "product_id": "deepseek/v4",
                    "price": {"in_pico": 1, "out_pico": 2, "row_id": "r1"},
                    "caps": ["tools", "stream"],
                }
            ],
        }
    )
    (route,) = sup.routes()
    assert route.upstream_model == "deepseek-ai/DeepSeek-V4"
    assert route.price.row_id == "r1" and route.caps == {"tools", "stream"}
    assert sup.cost_mode is CostMode.PRICED and sup.extra_allowlist == {"reasoning_effort"}


def test_from_config_refuses_float_prices(key_env):
    with pytest.raises(MoneyError):
        OpenAICompatSupplier.from_config(
            {
                "supplier_id": "x",
                "class": "reseller",
                "base_url": "https://llm.example/v1",
                "key_env": key_env,
                "routes": [{"product_id": "p", "price": {"in_pico": 0.5, "out_pico": 2}}],
            }
        )


def test_priced_route_without_price_is_refused(key_env):
    with pytest.raises(ValueError):
        make(FakeUpstream(), key_env, routes=[RouteSpec(product_id="p")])


# --------------------------------------------------------------------------- key hygiene


async def test_no_key_in_logs_deltas_or_exception_text(key_env, sleeps, caplog):
    caplog.set_level(logging.DEBUG)
    deltas = []
    scenarios = [
        FakeUpstream(),
        FakeUpstream(statuses=[401]),
        FakeUpstream(statuses=[429, 503, 503], error_headers={"retry-after": "1"}),
        FakeUpstream(chunks=["a", "b"], cut_after=1),
        FakeUpstream(connect_error=f"connect failed; headers had Authorization: Bearer {SECRET}"),
    ]
    for up in scenarios:
        for sup in (
            make(up, key_env, sleeps=sleeps),
            OpenRouterSupplier(key_env=key_env, transport=up.transport(), sleep=sleeps),
        ):
            route = sup.routes()[0] if sup.routes() else make(up, key_env).routes()[0]
            async for d in sup.stream(route, req(), request_id="req-3"):
                deltas.append(d)
            assert SECRET not in repr(sup)
            assert all(SECRET not in str(v) for v in vars(sup).values())
    # the key really was sent, so its absence elsewhere means something
    assert scenarios[0].requests[0].headers["authorization"] == f"Bearer {SECRET}"
    assert any(d.kind is DeltaKind.ERROR for d in deltas)
    for d in deltas:
        assert SECRET not in d.text and SECRET not in repr(d)
    text = "\n".join(
        r.getMessage() + (str(r.exc_info) if r.exc_info else "") for r in caplog.records
    )
    assert caplog.records  # something was logged
    assert SECRET not in text and "Bearer" not in text


async def test_no_key_when_transport_raises_unexpected_error(key_env, caplog):
    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request):
        raise RuntimeError(f"unexpected: {request.headers['authorization']}")

    sup = OpenAICompatSupplier(
        supplier_id="h",
        cls=SupplierClass.RESELLER,
        base_url="https://llm.example/v1",
        key_env=key_env,
        routes=[RouteSpec(product_id="p", price=ROW)],
        transport=httpx.MockTransport(handler),
    )
    out = [d async for d in sup.stream(sup.routes()[0], req(), request_id="r")]
    assert out[-1].kind is DeltaKind.ERROR and SECRET not in out[-1].text
    assert all(SECRET not in r.getMessage() for r in caplog.records)
