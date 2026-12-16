"""Everything forwarded is counted (2026-12-05, review of a5e4f28, item 1).

The prompt estimate and the upper bound count the JSON bytes of every field of the request
a supplier is sent (``answer.SENT_COUNTED``: messages, tools, tool_choice and every key of
``extra``: response_format, stop, any allow-listed field), not only messages and tools.
Every ``UpstreamRequest`` field must be classified, so a field added later is counted or
deliberately not."""

from __future__ import annotations

import dataclasses
import json

import pytest

from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.types import UpstreamRequest
from fugal_gateway.handlers.answer import SENT_COUNTED, SENT_NOT_CONTENT

from . import world as W
from .test_never_purchased import reservations, starter
from .test_prompt_caching import MARKET, caching_model, direct


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    yield w
    await w.aclose()


def test_every_field_sent_upstream_is_counted_or_named_as_not_content():
    fields = {f.name for f in dataclasses.fields(UpstreamRequest)}
    assert fields == set(SENT_COUNTED) | set(SENT_NOT_CONTENT), (
        "a field of UpstreamRequest is neither counted nor named as not buyer content: "
        "add it to answer.SENT_COUNTED (or SENT_NOT_CONTENT if the gateway sets it)"
    )
    assert not set(SENT_COUNTED) & set(SENT_NOT_CONTENT)


async def test_each_counted_field_is_what_the_supplier_is_sent(world, monkeypatch):
    seen = reservations(monkeypatch)
    starter(world, 1_000_000, bought=True)
    tool = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
    body = {
        "model": W.MODEL,
        "max_tokens": 16,
        "tools": [tool],
        "tool_choice": "auto",
        "stop": ["END"],
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": "x"}],
    }
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 200, r.text
    plan = seen[-1]
    req = plan.upstream_request(plan.routes[0])
    for name in SENT_COUNTED:
        assert getattr(req, name) == getattr(plan, name), name
    sent = world.openrouter.requests[-1].json
    assert sent["stop"] == ["END"] and sent["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("bought", [False, True])
async def test_a_large_response_format_is_reserved(world, monkeypatch, bought):
    """The reviewer's probe: a 1 MB json_schema was reserved as 296 input tokens while the
    supplier reported about 256,000 (balance -$0.49 on $0.02). Now it is counted: the
    reservation covers it, so $0.02 is refused 402 before any call."""
    seen = reservations(monkeypatch)
    caching_model(world, "automatic", retail=make_price_row("retail/x", 2_000_000, 10_000_000))
    props = {f"p{i}": {"type": "string", "description": "d" * 80} for i in range(8_000)}
    fmt = {"type": "json_schema", "json_schema": {"name": "s", "schema": {"properties": props}}}
    size = len(json.dumps(fmt).encode())
    body = {
        "model": W.MODEL,
        "max_tokens": 16,
        "response_format": fmt,
        "messages": [{"role": "user", "content": "fill it"}],
    }
    starter(world, 20_000, bought=bought)
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 402 and world.openrouter.calls == 0
    starter(world, 10**9, bought=bought)
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 200, r.text
    floor = size if not bought else size // 2  # one token per byte, or per two bytes
    assert seen[-1].reserved_input_tokens >= floor


async def test_tool_choice_and_stop_are_counted(world, monkeypatch):
    seen = reservations(monkeypatch)
    starter(world, 10**9, bought=True)
    tool = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
    base = {
        "model": W.MODEL,
        "max_tokens": 16,
        "tools": [tool],
        "messages": [{"role": "user", "content": "x"}],
    }
    r = await world.post("/v1/chat/completions", base, direct())
    assert r.status_code == 200
    plain = seen[-1].reserved_input_tokens
    big = {
        **base,
        "tool_choice": {"type": "function", "function": {"name": "f"}, "pad": "z" * 200_000},
        "stop": ["s" * 100_000, "t" * 100_000],
    }
    r = await world.post("/v1/chat/completions", big, direct())
    assert r.status_code == 200, r.text
    assert seen[-1].reserved_input_tokens - plain >= 400_000 // 2
