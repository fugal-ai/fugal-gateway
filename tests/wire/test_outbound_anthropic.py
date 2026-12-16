"""Anthropic Messages outbound: request conversion, the inbound round trip, and the
event/response readers. The vectors in tests/fixtures/outbound/ are HAND-WRITTEN to
Anthropic's documented format, not captured from the real API. Nothing leaves the process."""

from __future__ import annotations

import json
import pathlib

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import DeltaKind, UpstreamRequest
from fugal_gateway.suppliers.base import (
    MSG_BAD_RESPONSE,
    MSG_INTERRUPTED,
    MSG_UPSTREAM_ERROR,
    SSEDecoder,
    StreamAccount,
)
from fugal_gateway.wire import outbound_anthropic as oa
from fugal_gateway.wire.anthropic import anthropic_request_body

FIX = pathlib.Path(__file__).parent.parent / "fixtures" / "outbound"


def fixture_bytes(name: str) -> bytes:
    return (FIX / name).read_bytes()


def fixture_json(name: str):
    return json.loads((FIX / name).read_text())


def req(messages, **kw) -> UpstreamRequest:
    kw.setdefault("max_tokens", 100)
    return UpstreamRequest(model="m", messages=messages, **kw)


def read_stream(raw: bytes, step: int = 7):
    """Feed ``raw`` through the SSE decoder in small pieces (chunk boundaries anywhere)."""
    reader, dec, out = oa.AnthropicReader(), SSEDecoder(), []
    for i in range(0, len(raw), step):
        for data in dec.feed(raw[i : i + step]):
            out += reader.event(data)
    for data in dec.flush():
        out += reader.event(data)
    if not reader.ended:
        out += reader.end()
    return reader, out


def sse(*events: dict) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def account(deltas) -> StreamAccount:
    acct = StreamAccount()
    for d in deltas:
        acct.observe(d)
    return acct


# ------------------------------------------------------------------ the request


def test_request_vector():
    vec = fixture_json("anthropic_request.json")
    r = UpstreamRequest(**vec["internal"])
    assert oa.messages_body(vec["internal"]["model"], r) == vec["expected"]


def test_system_and_developer_messages_join_into_system():
    body = oa.messages_body(
        "m",
        req(
            [
                {"role": "system", "content": "a"},
                {"role": "user", "content": "q"},
                {"role": "developer", "content": [{"type": "text", "text": "b"}]},
            ]
        ),
    )
    assert body["system"] == "a\n\nb"
    assert body["messages"] == [{"role": "user", "content": "q"}]


def test_no_system_no_tools_no_stream_fields():
    body = oa.messages_body("m", req([{"role": "user", "content": "q"}], stream=False))
    assert body == {"model": "m", "max_tokens": 100, "messages": [{"role": "user", "content": "q"}]}


def test_images_become_image_blocks():
    parts = [
        {"type": "text", "text": "what is this"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        {"type": "image_url", "image_url": {"url": "https://example.test/cat.jpg"}},
        {"type": "input_audio", "input_audio": {}},
    ]
    (msg,) = oa.messages_body("m", req([{"role": "user", "content": parts}]))["messages"]
    assert msg["content"] == [
        {"type": "text", "text": "what is this"},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
        },
        {"type": "image", "source": {"type": "url", "url": "https://example.test/cat.jpg"}},
    ]


def test_bad_arguments_still_send_the_call():
    calls = [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{oops"}}]
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": None, "tool_calls": calls},
    ]
    body = oa.messages_body("m", req(msgs))
    assert body["messages"][1] == {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": "c1", "name": "f", "input": {}}],
    }


def test_tool_ids_are_sanitised_the_same_way_on_both_sides():
    calls = [{"id": "call.9:x", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": calls},
        {"role": "tool", "tool_call_id": "call.9:x", "content": ""},
    ]
    body = oa.messages_body("m", req(msgs))
    use = body["messages"][1]["content"][0]
    result = body["messages"][2]["content"][0]
    assert use["id"] == result["tool_use_id"] == "call_9_x"
    assert "content" not in result  # an empty result is sent without content


def test_whitespace_turns_dropped_and_prefill_trimmed():
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "   "},
        {"role": "user", "content": "again"},
        {"role": "assistant", "content": "Sure:  \n"},
    ]
    body = oa.messages_body("m", req(msgs))
    assert body["messages"] == [
        {"role": "user", "content": "q"},
        {"role": "user", "content": "again"},
        {"role": "assistant", "content": "Sure:"},
    ]


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ("auto", {"type": "auto"}),
        ("none", {"type": "none"}),
        ("required", {"type": "any"}),
        ({"type": "function", "function": {"name": "f"}}, {"type": "tool", "name": "f"}),
        (None, None),
        ("bogus", None),
    ],
)
def test_tool_choice(choice, expected):
    tools = [{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}]
    body = oa.messages_body(
        "m", req([{"role": "user", "content": "q"}], tools=tools, tool_choice=choice)
    )
    assert body.get("tool_choice") == expected
    assert body["tools"] == [{"name": "f", "input_schema": {"type": "object"}}]


def test_tool_choice_without_tools_is_not_sent():
    body = oa.messages_body("m", req([{"role": "user", "content": "q"}], tool_choice="required"))
    assert "tool_choice" not in body and "tools" not in body


def test_temperature_clamped_and_extra_mapped():
    body = oa.messages_body(
        "m",
        req(
            [{"role": "user", "content": "q"}],
            temperature=1.7,
            extra={"stop": "END", "top_p": 0.9, "top_k": 40, "reasoning": {"effort": "high"}},
        ),
    )
    assert body["temperature"] == 1.0
    assert body["stop_sequences"] == ["END"] and body["top_p"] == 0.9 and body["top_k"] == 40
    assert "reasoning" not in body


def test_version_header():
    assert oa.request_headers() == {"anthropic-version": "2023-06-01"}


# ------------------------------------------------------------------ round trip

_text = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=("Cs", "Cc")), min_size=1, max_size=30
).filter(lambda s: s.strip() == s and s)
_id = st.from_regex(r"[A-Za-z0-9_-]{1,12}", fullmatch=True)
_name = st.from_regex(r"[a-z][a-z0-9_]{0,10}", fullmatch=True)
_args = st.dictionaries(_name, st.one_of(st.integers(-5, 5), _text, st.booleans()), max_size=3)


@st.composite
def conversations(draw):
    msgs = []
    system = draw(st.one_of(st.none(), _text))
    if system:
        msgs.append({"role": "system", "content": system})
    for _ in range(draw(st.integers(1, 4))):
        msgs.append({"role": "user", "content": draw(_text)})
        if draw(st.booleans()):
            n = draw(st.integers(1, 3))
            ids = draw(st.lists(_id, min_size=n, max_size=n, unique=True))
            calls = [
                {
                    "id": i,
                    "type": "function",
                    "function": {"name": draw(_name), "arguments": json.dumps(draw(_args))},
                }
                for i in ids
            ]
            msgs.append(
                {
                    "role": "assistant",
                    "content": draw(st.one_of(st.none(), _text)),
                    "tool_calls": calls,
                }
            )
            for i in ids:
                msgs.append({"role": "tool", "tool_call_id": i, "content": draw(_text)})
        else:
            msgs.append({"role": "assistant", "content": draw(_text)})
    msgs.append({"role": "user", "content": draw(_text)})
    tools = draw(
        st.lists(
            st.builds(
                lambda n, d: {
                    "type": "function",
                    "function": {
                        "name": n,
                        "description": d,
                        "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
                    },
                },
                _name,
                _text,
            ),
            max_size=3,
        )
    )
    return msgs, tools


def _norm(messages):
    out = []
    for m in messages:
        m = dict(m)
        if m["role"] == "system":
            continue
        if m.get("tool_calls"):
            m["content"] = m.get("content") or None
            m["tool_calls"] = [
                {
                    **c,
                    "function": {
                        **c["function"],
                        "arguments": json.loads(c["function"]["arguments"]),
                    },
                }
                for c in m["tool_calls"]
            ]
        out.append(m)
    return out


@settings(max_examples=150, deadline=None)
@given(conversations(), st.booleans())
def test_round_trip_through_the_inbound_adapter(conv, stream):
    messages, tools = conv
    r = UpstreamRequest(
        model="m",
        messages=messages,
        max_tokens=64,
        stream=stream,
        temperature=0.5,
        tools=tools or None,
    )
    back = anthropic_request_body(oa.messages_body("m", r))
    assert _norm(back["messages"]) == _norm(messages)
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    assert back.get("system", "") == system
    assert back["stream"] is stream and back["max_tokens"] == 64 and back["temperature"] == 0.5
    assert back.get("tools", []) == tools


# ------------------------------------------------------------------ the stream


def test_multi_block_text_with_cache_usage():
    reader, out = read_stream(fixture_bytes("anthropic_stream_text.sse"))
    assert "".join(d.text for d in out if d.kind is DeltaKind.TEXT) == "Hello, world. Second block."
    usage = [d.usage for d in out if d.kind is DeltaKind.USAGE]
    # 20 fresh + 100 cache writes (ordinary input) + 300 cache reads
    assert usage == [
        Usage(input_tokens=420, output_tokens=9, cached_tokens=300, cache_write_tokens=100)
    ]
    # The relay signs the whole input (relay/clouds) and the two cache counts beside it.
    assert reader.receipt_usage() == Usage(
        input_tokens=420, output_tokens=9, cached_tokens=300, cache_write_tokens=100
    )
    assert reader.receipt_cache() == (100, 300)
    assert out[-1].kind is DeltaKind.DONE and out[-1].finish_reason == "stop"
    assert out[-1].model_echo == "claude-example-1"
    assert all(d.model_echo == "claude-example-1" for d in out)
    assert [d.kind for d in out].count(DeltaKind.DONE) == 1


def test_tool_calls_stream_as_openai_fragments():
    _reader, out = read_stream(fixture_bytes("anthropic_stream_tools.sse"), step=13)
    assert (
        "".join(d.text for d in out if d.kind is DeltaKind.TEXT) == "Let me check."
    )  # no thinking
    frags = [d.tool_call for d in out if d.kind is DeltaKind.TOOL_CALL]
    assert frags[0] == {
        "index": 0,
        "id": "toolu_01A",
        "type": "function",
        "function": {"name": "get_weather", "arguments": ""},
    }
    assert all(set(f) == {"index", "function"} for f in frags[1:3])
    calls = account(out).tool_calls()
    assert [(c["id"], c["function"]["name"]) for c in calls] == [
        ("toolu_01A", "get_weather"),
        ("toolu_01B", "get_time"),
    ]
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Paris", "unit": "c"}
    assert json.loads(calls[1]["function"]["arguments"]) == {"tz": "Europe/Paris"}
    assert out[-1].finish_reason == "tool_calls"
    assert account(out).usage == Usage(input_tokens=50, output_tokens=42)


def test_single_tool_call_with_no_input():
    raw = sse(
        {
            "type": "message_start",
            "message": {"model": "c", "usage": {"input_tokens": 3, "output_tokens": 1}},
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "t", "name": "now", "input": {}},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 4},
        },
        {"type": "message_stop"},
    )
    _r, out = read_stream(raw)
    (call,) = account(out).tool_calls()
    assert call["function"] == {"name": "now", "arguments": "{}"}


def test_mid_stream_error_event():
    _r, out = read_stream(fixture_bytes("anthropic_stream_error.sse"))
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.ERROR]
    assert out[-1].text == MSG_UPSTREAM_ERROR and out[-1].retryable is False
    assert "Overloaded" not in out[-1].text


def test_thinking_deltas_are_reasoning_like_the_openai_wire():
    """A ``thinking_delta`` is reasoning: a progress delta (never relayed, counted as work
    done and as content), and an error after thinking alone is still retryable."""
    from fugal_gateway.suppliers.base import is_progress

    _r, out = read_stream(
        sse(
            {"type": "message_start", "message": {"model": "m", "usage": {"input_tokens": 9}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "Let me think."},
            },
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta"}},
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
        )
    )
    assert is_progress(out[0]) and out[0].text == "Let me think."
    assert [(d.kind, d.retryable) for d in out[1:]] == [(DeltaKind.ERROR, True)]


def test_error_before_any_output_is_retryable():
    _r, out = read_stream(
        sse({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    )
    assert [(d.kind, d.retryable) for d in out] == [(DeltaKind.ERROR, True)]


def test_usage_without_cache_fields_and_updated_in_message_delta():
    raw = sse(
        {
            "type": "message_start",
            "message": {"model": "c", "usage": {"input_tokens": 12, "output_tokens": 1}},
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "max_tokens"},
            "usage": {"output_tokens": 5, "input_tokens": 13, "cache_read_input_tokens": 2},
        },
        {"type": "message_stop"},
    )
    _r, out = read_stream(raw)
    assert account(out).usage == Usage(input_tokens=15, output_tokens=5, cached_tokens=2)
    assert out[-1].finish_reason == "length"


def test_empty_reply():
    raw = sse(
        {
            "type": "message_start",
            "message": {"model": "c", "usage": {"input_tokens": 4, "output_tokens": 0}},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 0},
        },
        {"type": "message_stop"},
    )
    _r, out = read_stream(raw)
    assert [d.kind for d in out] == [DeltaKind.USAGE, DeltaKind.DONE]


def test_stream_ending_after_message_delta_is_complete_and_bare_cut_is_not():
    head = sse(
        {
            "type": "message_start",
            "message": {"model": "c", "usage": {"input_tokens": 4, "output_tokens": 1}},
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
    )
    _r, out = read_stream(head)
    assert out[-1].kind is DeltaKind.ERROR and out[-1].text == MSG_INTERRUPTED
    assert out[-1].retryable is False
    tail = sse(
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 2},
        }
    )
    _r, out = read_stream(head + tail)
    assert out[-1].kind is DeltaKind.DONE and out[-1].finish_reason == "stop"


def test_unknown_events_and_ping_ignored():
    raw = sse({"type": "ping"}, {"type": "something_new", "x": 1})
    reader = oa.AnthropicReader()
    assert [reader.event(d) for d in SSEDecoder().feed(raw)] == [[], []]


@pytest.mark.parametrize(
    ("raw", "internal"),
    [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("pause_turn", "stop"),
        ("max_tokens", "length"),
        ("model_context_window_exceeded", "length"),
        ("tool_use", "tool_calls"),
        ("refusal", "content_filter"),
        ("brand_new_reason", "stop"),
        (None, None),
    ],
)
def test_stop_reasons(raw, internal):
    assert oa.finish_reason(raw) == internal


# ------------------------------------------------------------------ whole reply


def test_whole_message():
    reader = oa.AnthropicReader()
    out = reader.whole(fixture_bytes("anthropic_message.json"))
    assert [d.kind for d in out] == [
        DeltaKind.TEXT,
        DeltaKind.TOOL_CALL,
        DeltaKind.USAGE,
        DeltaKind.DONE,
    ]
    assert out[0].text == "Checking now."
    assert out[1].tool_call == {
        "index": 0,
        "id": "toolu_01C",
        "type": "function",
        "function": {"name": "get_weather", "arguments": '{"city": "Oslo"}'},
    }
    assert out[2].usage == Usage(input_tokens=230, output_tokens=17, cached_tokens=200)
    assert reader.receipt_usage() == Usage(input_tokens=230, output_tokens=17, cached_tokens=200)
    assert reader.receipt_cache() == (0, 200)
    assert (out[3].finish_reason, out[3].model_echo) == ("tool_calls", "claude-example-1")


def test_whole_empty_reply():
    body = {
        "type": "message",
        "model": "c",
        "content": [],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 0},
    }
    out = oa.AnthropicReader().whole(json.dumps(body).encode())
    assert [d.kind for d in out] == [DeltaKind.USAGE, DeltaKind.DONE]


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (b"not json", MSG_BAD_RESPONSE),
        (
            b'{"type":"error","error":{"type":"api_error","message":"secret detail"}}',
            MSG_UPSTREAM_ERROR,
        ),
        (b'{"type":"message"}', MSG_UPSTREAM_ERROR),
    ],
)
def test_whole_failures(raw, text):
    out = oa.AnthropicReader().whole(raw)
    assert [(d.kind, d.text, d.retryable) for d in out] == [(DeltaKind.ERROR, text, True)]
