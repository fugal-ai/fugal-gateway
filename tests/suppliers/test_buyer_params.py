"""A buyer's generation parameters reach the provider or the route declines; never
dropped silently (lab run 2026-11-29: ``stop: "5"`` was dropped on the way to Anthropic).
Per wire through the one relay builder, and on the gateway-side adapters."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.contracts.types import DeltaKind
from fugal_gateway.handlers.ask import AskError, read_params
from fugal_gateway.suppliers.base import MSG_CANNOT_CARRY
from fugal_gateway.suppliers.carry import param_problems
from fugal_gateway.wire.anthropic import anthropic_request_body
from tests.fakes.upstream import FakeUpstream
from tests.registry.test_relay_clouds_list import _req, shape

from .test_native import anthropic


def _sent(provider, extra, **over):
    shaped = shape(provider, _req(extra=extra, **over), model="m-1", target=None)
    return None if shaped is None else json.loads(shaped[0])


@pytest.mark.parametrize(
    ("provider", "where"),
    [
        ("openai", lambda b: b["stop"]),
        ("anthropic", lambda b: b["stop_sequences"]),
        ("google", lambda b: b["generationConfig"]["stopSequences"]),
    ],
)
def test_a_stop_sequence_reaches_every_wire(provider, where):
    assert where(_sent(provider, {"stop": ["5"]})) == ["5"]


def test_what_a_wire_cannot_carry_refuses_the_route_never_drops_it():
    assert _sent("anthropic", {"seed": 7}) is None  # Anthropic has no seed
    assert _sent("openai", {"top_k": 5}) is None  # not an OpenAI parameter
    assert _sent("google", {"response_format": {"type": "json_schema", "json_schema": {}}}) is None
    assert _sent("anthropic", {}, temperature=1.5) is None  # never clamped to 1
    sent = _sent(
        "google", {"seed": 7, "presence_penalty": 0.5, "response_format": {"type": "json_object"}}
    )
    gen = sent["generationConfig"]
    assert (gen["seed"], gen["presencePenalty"], gen["responseMimeType"]) == (
        7,
        0.5,
        "application/json",
    )


def test_a_gemini_image_by_url_is_refused_not_dropped():
    image = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this"},
                {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}},
            ],
        }
    ]
    assert _sent("google", {}, messages=image) is None


def test_anthropic_one_tool_call_per_turn_is_carried():
    tools = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
    sent = _sent("anthropic", {"parallel_tool_calls": False}, tools=tools, tool_choice="auto")
    assert sent["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}


def test_param_problems_per_wire():
    assert param_problems("openai", {"stop": ["x"], "seed": 1}) == []
    assert param_problems("anthropic", {"seed": 1, "presence_penalty": 0.1}) == [
        "presence_penalty",
        "seed",
    ]
    assert param_problems("openai", {"top_k": 3}, also=("top_k",)) == []


def test_read_params_validates_and_refuses_what_is_not_offered():
    assert read_params({"stop": "5"}) == {"stop": ["5"]}
    assert read_params({"parallel_tool_calls": True, "response_format": {"type": "text"}}) == {}
    for bad in ({"n": 2}, {"logprobs": True}, {"top_p": 2}, {"stop": [1]}, {"seed": 1.5}):
        with pytest.raises(AskError):
            read_params(bad)
    # No stricter than the APIs: empty means unset; the stop count is the wire's limit.
    assert read_params({"stop": "", "logprobs": False, "top_logprobs": 0, "top_k": 0}) == {}
    assert read_params({"stop": ["a"] * 5}) == {"stop": ["a"] * 5}
    assert param_problems("openai", {"stop": ["a"] * 5}) and not param_problems(
        "anthropic", {"stop": ["a"] * 5}
    )


def test_the_anthropic_endpoint_carries_its_own_parameters():
    body = anthropic_request_body(
        {
            "model": "m",
            "max_tokens": 50,
            "stop_sequences": ["5"],
            "top_k": 4,
            "tools": [{"name": "t", "input_schema": {"type": "object"}}],
            "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
            "thinking": {"type": "enabled", "budget_tokens": 2048},
            "messages": [{"role": "user", "content": "count to 10"}],
        }
    )
    assert body["stop"] == ["5"] and body["top_k"] == 4
    assert body["tool_choice"] == "required" and body["parallel_tool_calls"] is False
    assert body["reasoning"] == {"enabled": True} and body["_thinking_budget_not_carried"]


async def test_a_gateway_side_native_adapter_declines_what_its_wire_cannot_carry(monkeypatch):
    monkeypatch.setenv("TEST_KEY_NATIVE", "k-not-real")
    up = FakeUpstream()
    sup = anthropic(up, "TEST_KEY_NATIVE")
    from fugal_gateway.contracts.types import UpstreamRequest

    req = UpstreamRequest(
        model="x", messages=[{"role": "user", "content": "hi"}], max_tokens=10, extra={"seed": 1}
    )
    out = [d async for d in sup.stream(sup.routes()[0], req, request_id="r")]
    assert out[-1].kind is DeltaKind.ERROR and out[-1].text == MSG_CANNOT_CARRY
    assert up.calls == 0


def test_a_router_entrys_effort_the_model_does_not_take_is_not_carried_on_that_route():
    """The menu's "max" on an OpenAI model at its maker (refused there, 400): the pinned
    aggregator rounds it, but to what it does not document for OpenAI models, so the direct
    route does not carry the entry (the pinned call serves it); never a guess."""
    from fugal_gateway.suppliers.carry import pick_carry_problems

    caps = {"efforts": ["none", "low", "medium", "high"], "source": "observed (test)"}
    allowed = {"reasoning_effort": ["none", "low", "medium", "high", "xhigh", "max"]}
    fields = {"model": "openai/gpt-6.1-sol", "max_tokens": 100, "reasoning": {"effort": "max"}}
    problems = pick_carry_problems(
        wire="openai",
        provider="openai",
        request_fields=fields,
        temperature=None,
        reasoning_allowed=allowed,
        capabilities=caps,
    )
    assert any("max is not accepted" in p for p in problems)
    ok = dict(fields, reasoning={"effort": "high"})
    assert (
        pick_carry_problems(
            wire="openai",
            provider="openai",
            request_fields=ok,
            temperature=None,
            reasoning_allowed=allowed,
            capabilities=caps,
        )
        == []
    )
    # A documented equivalence is carried as the mapped level.
    mapped = dict(caps, effort_map={"max": "high"})
    assert (
        pick_carry_problems(
            wire="openai",
            provider="openai",
            request_fields=fields,
            temperature=None,
            reasoning_allowed=allowed,
            capabilities=mapped,
        )
        == []
    )


def test_capability_rules():
    from fugal_gateway.catalog.capabilities import probe_spec, resolve_reasoning

    luna = {"tools_need_effort": "none", "source": "observed"}
    applied = resolve_reasoning(luna, None, has_tools=True, may_apply=True)
    assert applied.setting == {"effort": "none"} and applied.applied
    assert resolve_reasoning(luna, None, has_tools=True, may_apply=False).problem
    assert resolve_reasoning(luna, {"effort": "high"}, has_tools=False, may_apply=False).setting
    assert probe_spec(None) == {"max_tokens": 16, "effort": None, "timeout_s": 30}
    assert (
        probe_spec(
            {"probe": {"max_tokens": 512, "effort": "low", "timeout_s": 120}, "source": "x"}
        )["max_tokens"]
        == 512
    )


def test_a_model_that_refuses_sampling_parameters_is_never_sent_them():
    """Claude Opus 5.5 and Sonnet 5.5 refuse temperature, top_p and top_k (from
    documentation): the capability row replaces the blanket drop. A router entry pinning
    one is not carried on that direct route; a named request is refused (app test)."""
    from fugal_gateway.catalog.capabilities import refused_params
    from fugal_gateway.suppliers.carry import pick_carry_problems, relay_request_fields

    caps = {"refuses_params": ["temperature", "top_p", "top_k"], "source": "documentation"}
    assert refused_params(caps, {"top_p": 0.5}, 0.7) == ["temperature", "top_p"]
    problems = pick_carry_problems(
        wire="anthropic",
        provider="anthropic",
        request_fields={"model": "m", "max_tokens": 9},
        temperature=0.7,
        capabilities=caps,
    )
    assert any("temperature" in p for p in problems)
    _, _, problems = relay_request_fields(
        {"top_k": 3},
        wire="anthropic",
        provider="anthropic",
        reasoning_allowed={},
        extra_allowlist=(),
        capabilities=caps,
    )
    assert any("top_k" in p for p in problems)
