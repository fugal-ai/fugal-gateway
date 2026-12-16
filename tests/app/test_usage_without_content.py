"""End to end through the app: an answer with usage but no visible content is a served,
charged request; the provider's finish reason reaches the buyer unchanged; the standard
``usage`` object is in the answer; ``X-Fugal-Charge-USD`` and ``fugal.charge`` state what
was billed (rounded up, as billing rounds)."""

from __future__ import annotations

import pytest

from fugal_gateway.wire.common import charge_header, charge_usd

from . import world as W
from .helpers import chat_frames

LUNA = {
    "prompt_tokens": 23,
    "completion_tokens": 20,
    "total_tokens": 43,
    "completion_tokens_details": {"reasoning_tokens": 20},
}


def luna(**kw):
    return W.answering(
        chunks=[],
        finish_reason="length",
        usage=dict(LUNA),
        cost_text="0.0000123",
        reasoning=[],
        **kw,
    )


@pytest.mark.parametrize("model", ["fugal/auto", W.MODEL])  # router pick and named model
async def test_a_reasoning_reply_that_hits_its_cap_is_charged(tmp_path, model):
    world = W.build_world(tmp_path, openrouter=luna())
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=model))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["choices"][0]["finish_reason"] == "length"
        assert body["choices"][0]["message"]["content"] is None
        assert body["usage"] == {
            "prompt_tokens": 23,
            "completion_tokens": 20,
            "total_tokens": 43,
            "prompt_tokens_details": {"cached_tokens": 0},
        }
        (row,) = world.rows()
        assert (row["input_tokens"], row["output_tokens"]) == (23, 20)
        assert row["state"] == "settled" and row["bill_pico"] > 0 and row["estimated"] == 0
        assert r.headers["x-fugal-charge-usd"] == charge_header(row["bill_pico"])
    finally:
        await world.aclose()


async def test_a_priced_gateway_route_with_no_content_is_charged(tmp_path):
    world = W.build_world(
        tmp_path,
        host=W.answering(chunks=[], finish_reason="length", usage=dict(LUNA), cost_text=None),
    )
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.OTHER_MODEL))
        assert r.status_code == 200, r.text
        (row,) = world.rows()
        assert row["cost_source"] == "priced" and (row["input_tokens"], row["output_tokens"]) == (
            23,
            20,
        )
        assert row["bill_pico"] > 0 and r.json()["choices"][0]["finish_reason"] == "length"
    finally:
        await world.aclose()


@pytest.mark.parametrize("include", [True, False])
async def test_the_stream_keeps_length_and_adds_usage_only_when_asked(tmp_path, include):
    world = W.build_world(tmp_path, openrouter=luna())
    try:
        world.paid()
        body = W.chat(model=W.MODEL, stream=True)
        if include:
            body["stream_options"] = {"include_usage": True}
        r = await world.post("/v1/chat/completions", body)
        frames = chat_frames(r.content)
        final = next(f for f in frames if f.get("fugal", {}).get("meta"))
        assert final["choices"][0]["finish_reason"] == "length"
        usage = [f for f in frames if "usage" in f]
        if include:
            assert usage[-1] is frames[-1] and frames[-1]["choices"] == []
            assert frames[-1]["usage"]["completion_tokens"] == 20
        else:
            assert usage == []
    finally:
        await world.aclose()


async def test_messages_answer_carries_anthropics_usage_and_max_tokens(tmp_path):
    world = W.build_world(tmp_path, openrouter=luna())
    try:
        world.paid()
        r = await world.post("/v1/messages", W.messages())
        body = r.json()
        assert body["stop_reason"] == "max_tokens"
        assert body["usage"] == {
            "input_tokens": 23,
            "output_tokens": 20,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
    finally:
        await world.aclose()


async def test_a_zero_input_usage_is_estimated_not_free(tmp_path, request_lines):
    world = W.build_world(
        tmp_path,
        openrouter=W.answering(
            chunks=[],
            finish_reason="length",
            usage={"prompt_tokens": 0, "completion_tokens": 20, "total_tokens": 20},
            cost_text="0",
        ),
    )
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=20))
        assert r.status_code == 200
        (row,) = world.rows()
        assert row["estimated"] == 1 and row["input_tokens"] > 0 and row["output_tokens"] == 20
        assert row["bill_pico"] > 0
        (line,) = request_lines()
        assert line["usage_not_credible"] is True
    finally:
        await world.aclose()


def test_the_charge_header_and_meta_state_what_was_billed():
    # The walk run's figures: 3,330,000 picodollars is billed as 4 micro-dollars.
    assert charge_header(3_330_000) == "0.000004"
    assert charge_usd(3_330_000) == 0.000004
    assert charge_header(0) == "0.000000" and charge_header(4_000_000) == "0.000004"
    assert charge_header(1_234_567_000_001) == "1.234568"
