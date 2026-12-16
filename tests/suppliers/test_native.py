"""Gateway-side native wires: Anthropic Messages and Gemini generateContent, against the
fake upstreams (never a real API)."""

from __future__ import annotations

import pytest

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import CostSource, DeltaKind, SupplierClass, UpstreamRequest
from fugal_gateway.suppliers.base import RouteSpec
from fugal_gateway.suppliers.native import NativeWireSupplier
from fugal_gateway.suppliers.rules import RequestRules
from tests.fakes.upstream import FakeAnthropicUpstream, FakeGeminiUpstream

from .conftest import SECRET

ROW = PriceRow(in_pico=2_000_000, out_pico=10_000_000, cached_in_pico=100_000)


def _req(stream: bool = True, **kw) -> UpstreamRequest:
    return UpstreamRequest(
        model="x",
        messages=[{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}],
        max_tokens=64,
        stream=stream,
        temperature=0.3,
        **kw,
    )


def anthropic(up, key_env, **kw):
    return NativeWireSupplier(
        wire="anthropic",
        supplier_id="anthropic",
        cls=SupplierClass.MAKER,
        base_url="https://api.anthropic.example/v1",
        key_env=key_env,
        routes=[RouteSpec(product_id="anthropic/claude", upstream_model="claude-x", price=ROW)],
        transport=up.transport(),
        max_retries=1,
        sleep=_nosleep,
        **kw,
    )


async def _nosleep(_s: float) -> None:
    return None


@pytest.mark.parametrize("stream", [True, False])
async def test_anthropic_messages_url_auth_body_and_usage(key_env, stream):
    up = FakeAnthropicUpstream()
    sup = anthropic(up, key_env, rules=RequestRules(drop_body=("metadata",)))
    route = sup.routes()[0]
    assert route.cost_source is CostSource.PRICED
    out = [d async for d in sup.stream(route, _req(stream), request_id="r")]
    assert out[-1].kind is DeltaKind.DONE
    sent = up.requests[0]
    assert sent.url == "https://api.anthropic.example/v1/messages"
    assert sent.headers["x-api-key"] == SECRET and "authorization" not in sent.headers
    assert sent.headers["anthropic-version"] == "2023-06-01"
    assert sent.json["model"] == "claude-x" and sent.json["system"] == "be brief"
    assert sent.json["temperature"] == 0.3  # carried (a rule dropping it would decline)
    assert bool(sent.json.get("stream")) is stream
    text = "".join(d.text for d in out if d.kind is DeltaKind.TEXT)
    assert text == "Hello, world"
    usage = next(d.usage for d in out if d.kind is DeltaKind.USAGE and d.usage is not None)
    assert usage.input_tokens > 0 and usage.output_tokens > 0
    assert any(d.model_echo == "claude-x" for d in out)


async def test_anthropic_retries_an_overload_before_the_first_byte(key_env):
    up = FakeAnthropicUpstream(statuses=[529])
    sup = anthropic(up, key_env)
    out = [d async for d in sup.stream(sup.routes()[0], _req(), request_id="r")]
    assert up.requests and len(up.requests) == 1  # 529 is not retryable: masked error
    assert out[-1].kind is DeltaKind.ERROR
    up = FakeAnthropicUpstream(statuses=[503])
    sup = anthropic(up, key_env)
    out = [d async for d in sup.stream(sup.routes()[0], _req(), request_id="r")]
    assert len(up.requests) == 2 and out[-1].kind is DeltaKind.DONE


def gemini(up, key_env, model="gemini-3.8-flash"):
    return NativeWireSupplier(
        wire="gemini",
        supplier_id="google",
        cls=SupplierClass.MAKER,
        base_url="https://generativelanguage.example/v1beta",
        key_env=key_env,
        routes=[RouteSpec(product_id="google/flash", upstream_model=model, price=ROW)],
        transport=up.transport(),
        max_retries=0,
    )


@pytest.mark.parametrize("stream", [True, False])
async def test_gemini_url_auth_and_usage(key_env, stream):
    up = FakeGeminiUpstream()
    sup = gemini(up, key_env)
    out = [d async for d in sup.stream(sup.routes()[0], _req(stream), request_id="r")]
    assert out[-1].kind is DeltaKind.DONE
    sent = up.requests[0]
    method = "streamGenerateContent?alt=sse" if stream else "generateContent"
    assert sent.url == f"https://generativelanguage.example/v1beta/models/gemini-3.8-flash:{method}"
    assert sent.headers["x-goog-api-key"] == SECRET and "authorization" not in sent.headers
    assert sent.json["generationConfig"]["maxOutputTokens"] == 64
    assert "model" not in sent.json
    assert "".join(d.text for d in out if d.kind is DeltaKind.TEXT) == "Hello, world"
    assert any(d.kind is DeltaKind.USAGE and d.usage is not None for d in out)


def test_a_native_supplier_is_priced_and_needs_a_path_safe_gemini_model(key_env):
    with pytest.raises(ValueError, match="priced"):
        NativeWireSupplier(
            wire="anthropic",
            supplier_id="a",
            cls=SupplierClass.MAKER,
            base_url="https://a.example/v1",
            key_env=key_env,
            cost_mode="reported",
        )
    with pytest.raises(ValueError, match="Gemini model"):
        gemini(FakeGeminiUpstream(), key_env, model="../evil")


async def test_a_rule_that_drops_a_buyers_parameter_declines_the_call(key_env):
    """A supplier whose request rules drop a parameter does not carry it: the call is
    declined before it is made (another route serves, or the buyer is told), never sent
    without it. One decision with the carry check."""
    from fugal_gateway.suppliers.base import MSG_CANNOT_CARRY

    up = FakeAnthropicUpstream()
    sup = anthropic(up, key_env, rules=RequestRules(drop_body=("temperature",)))
    out = [d async for d in sup.stream(sup.routes()[0], _req(), request_id="r")]
    assert out[-1].kind is DeltaKind.ERROR and out[-1].text == MSG_CANNOT_CARRY
    assert up.requests == []


def test_the_production_anthropic_entry_no_longer_drops_sampling_parameters():
    """Loaded with the real loader: no blanket drop. The models that refuse sampling
    parameters say so in the catalog (``refuses_params``)."""
    import json
    import pathlib

    from fugal_gateway.supplier_config import build_adapter

    doc = json.loads(
        (
            pathlib.Path(__file__).resolve().parents[2] / "deploy/suppliers.production.json"
        ).read_text()
    )
    entry = next(e for e in doc["suppliers"] if e["supplier_id"] == "anthropic")
    assert "request_rules" not in entry
    sup = build_adapter(
        entry,
        [RouteSpec(product_id="anthropic/claude", upstream_model="claude-x", price=ROW)],
        secrets_dir="/nonexistent",
    )
    assert sup.rules.drop_body == ()
