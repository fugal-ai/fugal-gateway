"""What the provider reports as used is what is billed, with or without visible content
(walk run 2026-11-28: ``openai/gpt-6-luna``, reasoning high, ``max_tokens`` 20, settled at
0 tokens). The OpenRouter fixtures follow the recorded reply structure of that run (the
``run3_marker_*`` captures: keys, chunk positions, ``openrouter_metadata``) with the
counts of the reproduction (content null, finish ``length``, 23 in / 20 out, all 20
reasoning). The Anthropic and Gemini shapes are written to each provider's documented
format (no capture of these cases exists). Fakes only."""

from __future__ import annotations

import json
import pathlib

import httpx
import pytest

from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    Delta,
    DeltaKind,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
)
from fugal_gateway.stream.relay import Relay
from fugal_gateway.suppliers.base import SSEDecoder, StreamAccount, _StreamState
from fugal_gateway.suppliers.openrouter import OpenRouterSupplier
from fugal_gateway.wire import outbound_anthropic as oa
from fugal_gateway.wire import outbound_gemini as og

FIX = pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "outbound"
ROUTE = SupplierRoute(
    "openrouter:openai/gpt-6-luna",
    "openrouter",
    SupplierClass.AGGREGATOR,
    "openai/gpt-6-luna",
    "openai/gpt-6-luna",
    CostSource.REPORTED,
    price=PriceRow(100_000, 500_000),
)
ZERO = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def account(deltas):
    acct = StreamAccount()
    for d in deltas:
        acct.observe(d)
    return acct


async def read_sse(raw: bytes):
    sup = OpenRouterSupplier()
    st = _StreamState()
    return [d async for d in sup._read_sse(httpx.Response(200, content=raw), ROUTE, st)]


async def test_openai_wire_stream_with_no_content_reports_its_usage_and_length():
    out = await read_sse((FIX / "openrouter_reasoning_length_stream.sse").read_bytes())
    assert not any(d.kind is DeltaKind.TEXT for d in out)
    acct = account(out)
    assert acct.usage == Usage(input_tokens=23, output_tokens=20)
    assert acct.raw_cost is not None and out[-1].kind is DeltaKind.DONE
    assert out[-1].finish_reason == "length"


async def test_placeholder_zero_frames_never_erase_the_real_count():
    raw = (FIX / "openrouter_reasoning_length_stream.sse").read_text()
    frames = [f for f in raw.split("\n\n") if f.startswith("data: {")]
    first = json.loads(frames[0][6:])
    first["usage"] = ZERO  # a placeholder before the real frame
    tail = dict(first, usage=ZERO, choices=[])  # and one after it
    rebuilt = raw.replace(frames[0], "data: " + json.dumps(first)).replace(
        "data: [DONE]", "data: " + json.dumps(tail) + "\n\ndata: [DONE]"
    )
    acct = account(await read_sse(rebuilt.encode()))
    assert acct.usage == Usage(input_tokens=23, output_tokens=20)


async def test_openai_wire_whole_reply_with_null_content():
    sup = OpenRouterSupplier()
    raw = (FIX / "openrouter_reasoning_length.json").read_bytes()
    out = [d async for d in sup._read_json(httpx.Response(200, content=raw), ROUTE, _StreamState())]
    assert account(out).usage == Usage(input_tokens=23, output_tokens=20)
    assert out[-1].kind is DeltaKind.DONE and out[-1].finish_reason == "length"


class _Scripted:
    """A supplier that streams given deltas (for the relay's accounting)."""

    supplier_id = "openrouter"
    cls = SupplierClass.AGGREGATOR

    def __init__(self, deltas):
        self._deltas = deltas

    def routes(self):
        return (ROUTE,)

    def cost(self, route, usage, raw_cost):
        return Cost(
            pico=usage.input_tokens * 100_000 + usage.output_tokens * 500_000,
            source=CostSource.PRICED,
        )

    async def stream(self, route, req, *, request_id):
        for d in self._deltas:
            yield d


async def _relay(deltas, max_tokens=20):
    req = UpstreamRequest(
        model="m", messages=[{"role": "user", "content": "Is 91 prime?"}], max_tokens=max_tokens
    )
    relay = Relay(_Scripted(deltas), ROUTE, req, request_id="r")
    async for _ in relay.deltas():
        pass
    return await relay.result()


def _u(i, o):
    return Delta(kind=DeltaKind.USAGE, usage=Usage(input_tokens=i, output_tokens=o))


async def test_a_zero_input_frame_is_estimated_keeping_its_output_count():
    result = await _relay([_u(0, 18), Delta(kind=DeltaKind.DONE, finish_reason="stop")])
    assert result.usage_not_credible and result.estimated
    assert result.usage.input_tokens > 0
    assert result.usage.output_tokens == 18  # the reported reasoning, not only visible text
    assert result.cost.pico > 0


async def test_a_length_estimate_is_from_what_was_counted_never_above_the_cap():
    # No output was counted: not assumed to have reached the cap.
    result = await _relay([_u(0, 0), Delta(kind=DeltaKind.DONE, finish_reason="length")])
    assert result.estimated and result.usage.output_tokens == 0
    # A frame claiming more than the cap is bounded by it (what was reserved).
    result = await _relay([_u(0, 500), Delta(kind=DeltaKind.DONE, finish_reason="length")])
    assert result.usage.output_tokens == 20


async def test_a_zero_input_frame_never_discards_an_earlier_credible_frame():
    result = await _relay([_u(23, 20), _u(0, 0), Delta(kind=DeltaKind.DONE)])
    assert not result.estimated and result.usage == Usage(input_tokens=23, output_tokens=20)


async def test_a_total_only_frame_is_never_split_by_guess():
    from fugal_gateway.suppliers.base import USAGE_TOTAL_ONLY

    total = Delta(kind=DeltaKind.USAGE, usage=Usage(input_tokens=43), text=USAGE_TOTAL_ONLY)
    # Followed by the real split: the split is billed, not total + output.
    acct = account([total, _u(23, 20)])
    assert acct.usage == Usage(input_tokens=23, output_tokens=20)
    # Alone: estimated, the total a floor for input + output, the output capped.
    result = await _relay([total, Delta(kind=DeltaKind.DONE)], max_tokens=1000)
    assert result.estimated and result.usage_not_credible
    assert result.usage.input_tokens + result.usage.output_tokens >= 43


def test_property_the_bill_never_exceeds_the_final_credible_frame():
    """The reviewer's simulation: random frame sequences (placeholders of zeros, earlier
    larger frames, total-only frames, zero-input frames with output) ending in the true
    final frame. The account always bills exactly the final frame, and so never more."""
    import random

    from fugal_gateway.suppliers.base import USAGE_TOTAL_ONLY

    rng = random.Random(20261128)
    for _ in range(20_000):
        frames = []
        for _ in range(rng.randint(0, 6)):
            kind = rng.choice(("zero", "larger", "total", "out_only", "smaller"))
            if kind == "zero":
                frames.append(_u(0, 0))
            elif kind == "larger":
                frames.append(_u(rng.randint(1, 5000), rng.randint(0, 5000)))
            elif kind == "smaller":
                frames.append(_u(rng.randint(1, 30), rng.randint(0, 30)))
            elif kind == "total":
                frames.append(
                    Delta(
                        kind=DeltaKind.USAGE,
                        text=USAGE_TOTAL_ONLY,
                        usage=Usage(input_tokens=rng.randint(1, 9000)),
                    )
                )
            else:
                frames.append(_u(0, rng.randint(1, 5000)))
        final = Usage(
            input_tokens=rng.randint(1, 2000), output_tokens=rng.randint(0, 2000), cached_tokens=0
        )
        frames.append(Delta(kind=DeltaKind.USAGE, usage=final, raw_cost="0.000123"))
        acct = account(frames)
        assert acct.usage == final and acct.raw_cost == "0.000123"


def test_reasoning_above_completion_is_recorded_never_billed_above_completion():
    """The sweep's deepseek row (cap 16): reasoning 19, completion 16. On the OpenAI wire
    completion includes reasoning by convention, so the bill is the provider's own
    completion count; the inconsistent detail is recorded, not a fault."""
    from fugal_gateway.suppliers.base import details_inconsistent, usage_tokens

    obj = {
        "usage": {
            "prompt_tokens": 156,
            "completion_tokens": 16,
            "completion_tokens_details": {"reasoning_tokens": 19},
        }
    }
    assert usage_tokens(obj) == Usage(input_tokens=156, output_tokens=16)
    assert details_inconsistent(obj)
    # Without an output count, the reasoning count is the output the provider made.
    assert usage_tokens(
        {"usage": {"prompt_tokens": 9, "completion_tokens_details": {"reasoning_tokens": 7}}}
    ) == (Usage(input_tokens=9, output_tokens=7))


def _anthropic(stop_reason, blocks):
    ev = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-x",
                "content": [],
                "stop_reason": None,
                "usage": {"input_tokens": 23, "output_tokens": 1},
            },
        }
    ]
    for i, (start, deltas) in enumerate(blocks):
        ev.append({"type": "content_block_start", "index": i, "content_block": start})
        ev += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
        ev.append({"type": "content_block_stop", "index": i})
    ev.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"output_tokens": 20},
        }
    )
    ev.append({"type": "message_stop"})
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in ev)


def _read_anthropic(raw: bytes):
    reader, dec, out = oa.AnthropicReader(), SSEDecoder(), []
    for data in dec.feed(raw) + dec.flush():
        out += reader.event(data)
    if not reader.ended:
        out += reader.end()
    return out


THINKING = (
    {"type": "thinking", "thinking": ""},
    [{"type": "thinking_delta", "thinking": "Let me check"}],
)
TOOL = (
    {"type": "tool_use", "id": "toolu_1", "name": "get_time", "input": {}},
    [{"type": "input_json_delta", "partial_json": "{}"}],
)


@pytest.mark.parametrize(
    ("stop", "blocks", "finish", "calls"),
    [
        ("max_tokens", [THINKING], "length", 0),  # reasoning only, cap reached
        ("refusal", [], "content_filter", 0),  # a refusal with no text
        ("tool_use", [TOOL], "tool_calls", 1),  # tool call only
    ],
)
def test_anthropic_wire_without_text(stop, blocks, finish, calls):
    out = _read_anthropic(_anthropic(stop, blocks))
    assert not any(d.kind is DeltaKind.TEXT for d in out)
    assert account(out).usage == Usage(input_tokens=23, output_tokens=20)
    assert out[-1].kind is DeltaKind.DONE and out[-1].finish_reason == finish
    assert len(account(out).tool_calls()) == calls  # fragments joined into whole calls


def _gemini(finish, parts):
    ev = {
        "candidates": [
            {"content": {"parts": parts, "role": "model"}, "finishReason": finish, "index": 0}
        ],
        "usageMetadata": {
            "promptTokenCount": 23,
            "candidatesTokenCount": 0,
            "thoughtsTokenCount": 20,
            "totalTokenCount": 43,
        },
        "modelVersion": "gemini-x",
    }
    return f"data: {json.dumps(ev)}\n\n".encode()


@pytest.mark.parametrize(
    ("finish", "parts", "want", "calls"),
    [
        ("MAX_TOKENS", [], "length", 0),  # thinking only, cap reached
        ("SAFETY", [], "content_filter", 0),
        ("STOP", [{"functionCall": {"name": "get_time", "args": {}}}], "tool_calls", 1),
    ],
)
def test_gemini_wire_without_text(finish, parts, want, calls):
    reader, dec, out = og.GeminiReader(id_prefix="r"), SSEDecoder(), []
    for data in dec.feed(_gemini(finish, parts)) + dec.flush():
        out += reader.event(data)
    if not reader.ended:
        out += reader.end()
    assert not any(d.kind is DeltaKind.TEXT for d in out)
    assert account(out).usage == Usage(input_tokens=23, output_tokens=20)
    assert out[-1].kind is DeltaKind.DONE and out[-1].finish_reason == want
    assert len(account(out).tool_calls()) == calls


async def test_a_partial_usage_object_is_not_credible_and_never_settles_at_zero():
    """Item 0's best current explanation (unconfirmed): the build that settled 0/0 turned a
    partial usage object such as ``{"completion_tokens": 0}`` into a 0/0 frame and, as the
    last frame, billed it. Now such a frame has no positive input, so it is not credible:
    it never replaces a real frame, and alone it leads to an estimate, never 0/0."""
    from fugal_gateway.suppliers.base import usage_tokens

    partial = usage_tokens({"usage": {"completion_tokens": 0}})
    assert partial == Usage(input_tokens=0, output_tokens=0)  # what the frame reads as
    acct = account([_u(159, 16), Delta(kind=DeltaKind.USAGE, usage=partial)])
    assert acct.usage == Usage(input_tokens=159, output_tokens=16)
    result = await _relay(
        [
            Delta(kind=DeltaKind.USAGE, usage=partial),
            Delta(kind=DeltaKind.DONE, finish_reason="length"),
        ]
    )
    assert result.estimated and result.usage_not_credible and result.usage.input_tokens > 0
