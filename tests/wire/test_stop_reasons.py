"""/v1/messages stop reasons from each wire (lab re-test 2026-11-29: a stop-sequence end
came back as ``end_turn``). A stop-sequence end keeps its matched text where the provider
gives it; ``max_tokens``, ``tool_use`` and ``refusal`` map from every wire that has them."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.suppliers.base import SSEDecoder, choice_stop_sequence
from fugal_gateway.wire import anthropic as wa
from fugal_gateway.wire import outbound_anthropic as oa
from fugal_gateway.wire import outbound_gemini as og


def _anthropic_stream(stop_reason: str, stop_sequence) -> bytes:
    events = [
        {
            "type": "message_start",
            "message": {"id": "msg_1", "model": "claude-x", "usage": {"input_tokens": 9}},
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "a"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": stop_sequence},
            "usage": {"output_tokens": 2},
        },
        {"type": "message_stop"},
    ]
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def _done(raw: bytes):
    reader, dec, out = oa.AnthropicReader(), SSEDecoder(), []
    for data in dec.feed(raw):
        out += reader.event(data)
    (done,) = [d for d in out if d.kind.value == "done"]
    return done


def test_anthropic_wire_keeps_the_matched_stop_sequence():
    done = _done(_anthropic_stream("stop_sequence", "END"))
    assert (done.finish_reason, done.stop_sequence) == ("stop", "END")
    assert wa.stop_reason(None, done.finish_reason, done.stop_sequence) == "stop_sequence"
    done = _done(_anthropic_stream("end_turn", None))
    assert (done.finish_reason, done.stop_sequence) == ("stop", None)
    assert wa.stop_reason(None, done.finish_reason, done.stop_sequence) == "end_turn"


def test_anthropic_wire_non_streamed_keeps_it_too():
    obj = {
        "id": "msg_1",
        "model": "claude-x",
        "content": [{"type": "text", "text": "a"}],
        "stop_reason": "stop_sequence",
        "stop_sequence": "END",
        "usage": {"input_tokens": 9, "output_tokens": 2},
    }
    out = oa.AnthropicReader().whole(json.dumps(obj).encode())
    (done,) = [d for d in out if d.kind.value == "done"]
    assert (done.finish_reason, done.stop_sequence) == ("stop", "END")


@pytest.mark.parametrize(
    ("choice", "matched"),
    [
        ({"finish_reason": "stop", "native_finish_reason": "stop_sequence"}, ""),  # OpenRouter
        ({"finish_reason": "stop", "stop_reason": "END"}, "END"),  # vLLM
        ({"finish_reason": "stop"}, None),  # OpenAI: cannot tell
        ({"finish_reason": "length", "native_finish_reason": "stop_sequence"}, None),
    ],
)
def test_openai_wire_reads_a_stop_sequence_end_where_the_provider_says(choice, matched):
    assert choice_stop_sequence(choice) == matched


@pytest.mark.parametrize(
    ("wire_finish", "calls", "expected"),
    [
        # OpenAI-shaped wires (OpenRouter, makers, hosts, relays)
        ("stop", None, "end_turn"),
        ("length", None, "max_tokens"),
        ("tool_calls", [{"id": "c"}], "tool_use"),
        ("content_filter", None, "refusal"),
        # Anthropic wire, through its own mapping
        (oa.finish_reason("max_tokens"), None, "max_tokens"),
        (oa.finish_reason("model_context_window_exceeded"), None, "max_tokens"),
        (oa.finish_reason("tool_use"), [{"id": "c"}], "tool_use"),
        (oa.finish_reason("refusal"), None, "refusal"),
        (oa.finish_reason("end_turn"), None, "end_turn"),
        # Gemini wire (STOP cannot tell a stop sequence from a natural end)
        (og.finish_reason("STOP"), None, "end_turn"),
        (og.finish_reason("MAX_TOKENS"), None, "max_tokens"),
        (og.finish_reason("SAFETY"), None, "refusal"),
        (og.finish_reason("STOP", made_calls=True), [{"id": "c"}], "tool_use"),
    ],
)
def test_every_wire_maps_to_anthropics_stop_reasons(wire_finish, calls, expected):
    assert wa.stop_reason(calls, wire_finish) == expected


def test_the_envelopes_carry_the_matched_text():
    body = wa.anthropic_message("req_1", "a", {}, finish_reason="stop", stop_sequence="END")
    assert (body["stop_reason"], body["stop_sequence"]) == ("stop_sequence", "END")
    body = wa.anthropic_message("req_1", "a", {}, finish_reason="stop", stop_sequence="")
    assert (body["stop_reason"], body["stop_sequence"]) == ("stop_sequence", None)
    body = wa.anthropic_message("req_1", "a", {}, finish_reason="stop")
    assert (body["stop_reason"], body["stop_sequence"]) == ("end_turn", None)
    ev = wa.message_delta("stop_sequence", 2, stop_sequence="END")
    assert ev["delta"] == {"stop_reason": "stop_sequence", "stop_sequence": "END"}
