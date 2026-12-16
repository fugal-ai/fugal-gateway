"""Gemini outbound: request conversion, the call path, and the response readers. The vectors
in tests/fixtures/outbound/ are HAND-WRITTEN to Google's documented format, not captured
from the real API. There is no inbound Gemini adapter, so the "round trip" here reads the
Gemini body back with a small test-only decoder. Nothing leaves the process."""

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
from fugal_gateway.wire import outbound_gemini as og

FIX = pathlib.Path(__file__).parent.parent / "fixtures" / "outbound"


def fixture_bytes(name: str) -> bytes:
    return (FIX / name).read_bytes()


def req(messages, **kw) -> UpstreamRequest:
    kw.setdefault("max_tokens", 100)
    return UpstreamRequest(model="m", messages=messages, **kw)


def read_stream(raw: bytes, step: int = 11, prefix: str = "rq1"):
    reader, dec, out = og.GeminiReader(id_prefix=prefix), SSEDecoder(), []
    for i in range(0, len(raw), step):
        for data in dec.feed(raw[i : i + step]):
            out += reader.event(data)
    for data in dec.flush():
        out += reader.event(data)
    if not reader.ended:
        out += reader.end()
    return reader, out


def sse(*objs: dict) -> bytes:
    return b"".join(b"data: " + json.dumps(o).encode() + b"\r\n\r\n" for o in objs)


def chunk(parts, usage=None, finish=None, model="gemini-example-1"):
    cand = {"content": {"role": "model", "parts": parts}, "index": 0}
    if finish:
        cand["finishReason"] = finish
    out = {"candidates": [cand], "modelVersion": model}
    if usage:
        out["usageMetadata"] = usage
    return out


def account(deltas) -> StreamAccount:
    acct = StreamAccount()
    for d in deltas:
        acct.observe(d)
    return acct


# ------------------------------------------------------------------ the call


def test_call_path_and_model():
    path = "/v1beta/models/{model}:generateContent"
    assert og.call_path(path, "gemini-x", False) == "/v1beta/models/gemini-x:generateContent"
    assert og.call_path(path, "gemini-x", True) == (
        "/v1beta/models/gemini-x:streamGenerateContent?alt=sse"
    )
    assert og.call_model("gemini-2.5-pro") == "gemini-2.5-pro"
    assert og.call_model("models/gemini-2.5-pro") == "gemini-2.5-pro"
    for bad in ("google/gemini-2.5-pro", "", "-x", "a b", "x?alt=json"):
        assert og.call_model(bad) is None


# ------------------------------------------------------------------ the request


def test_request_vector():
    vec = json.loads((FIX / "gemini_request.json").read_text())
    assert og.generate_body(UpstreamRequest(**vec["internal"])) == vec["expected"]


def test_body_never_names_the_model_or_the_stream_flag():
    body = og.generate_body(req([{"role": "user", "content": "q"}], stream=True))
    assert body == {
        "contents": [{"role": "user", "parts": [{"text": "q"}]}],
        "generationConfig": {"maxOutputTokens": 100},
    }


def test_roles_merge_and_system_joins():
    body = og.generate_body(
        req(
            [
                {"role": "system", "content": "s1"},
                {"role": "user", "content": "a"},
                {"role": "user", "content": [{"type": "text", "text": "b"}]},
                {"role": "developer", "content": "s2"},
                {"role": "assistant", "content": "c"},
            ]
        )
    )
    assert body["systemInstruction"] == {"parts": [{"text": "s1\n\ns2"}]}
    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "a"}, {"text": "b"}]},
        {"role": "model", "parts": [{"text": "c"}]},
    ]


def test_images_and_tool_name_lookup():
    parts = [
        {"type": "text", "text": "see"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9j/4AAQ"}},
        {"type": "image_url", "image_url": {"url": "https://example.test/x.png"}},
    ]
    calls = [{"id": "c1", "type": "function", "function": {"name": "look", "arguments": "nope"}}]
    body = og.generate_body(
        req(
            [
                {"role": "user", "content": parts},
                {"role": "assistant", "content": None, "tool_calls": calls},
                {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "ok"}]},
                {"role": "tool", "tool_call_id": "unknown", "name": "legacy", "content": "r"},
            ]
        )
    )
    assert body["contents"] == [
        {
            "role": "user",
            "parts": [
                {"text": "see"},
                {"inlineData": {"mimeType": "image/jpeg", "data": "/9j/4AAQ"}},
            ],
        },
        {"role": "model", "parts": [{"functionCall": {"name": "look", "args": {}}}]},
        {
            "role": "user",
            "parts": [
                {"functionResponse": {"name": "look", "response": {"content": "ok"}}},
                {"functionResponse": {"name": "legacy", "response": {"content": "r"}}},
            ],
        },
    ]


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ("auto", {"functionCallingConfig": {"mode": "AUTO"}}),
        ("none", {"functionCallingConfig": {"mode": "NONE"}}),
        ("required", {"functionCallingConfig": {"mode": "ANY"}}),
        (
            {"type": "function", "function": {"name": "f"}},
            {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["f"]}},
        ),
        (None, None),
    ],
)
def test_tool_choice_and_parameterless_tools(choice, expected):
    tools = [
        {
            "type": "function",
            "function": {"name": "f", "parameters": {"type": "object", "properties": {}}},
        },
        {"type": "function", "function": {"name": "g"}},
    ]
    body = og.generate_body(
        req([{"role": "user", "content": "q"}], tools=tools, tool_choice=choice)
    )
    assert body["tools"] == [{"functionDeclarations": [{"name": "f"}, {"name": "g"}]}]
    assert body.get("toolConfig") == expected


def test_generation_config_from_extra():
    body = og.generate_body(
        req(
            [{"role": "user", "content": "q"}],
            temperature=1.5,
            extra={"stop": ["A", "B"], "top_p": 0.5, "top_k": 3, "seed": 7, "provider": {}},
        )
    )
    assert body["generationConfig"] == {
        "maxOutputTokens": 100,
        "temperature": 1.5,
        "stopSequences": ["A", "B"],
        "topP": 0.5,
        "topK": 3,
        "seed": 7,
    }


_text = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=("Cs", "Cc")), min_size=1, max_size=20
).filter(lambda s: s.strip() == s and s)
_id = st.from_regex(r"[A-Za-z0-9_-]{1,10}", fullmatch=True)
_name = st.from_regex(r"[a-z][a-z0-9_]{0,8}", fullmatch=True)


def decode(body):
    """Test-only reader of a Gemini body: (system, [(role, kind, payload)])."""
    system = "".join(p["text"] for p in body.get("systemInstruction", {}).get("parts", []))
    items = []
    for c in body["contents"]:
        for p in c["parts"]:
            if "text" in p:
                items.append((c["role"], "text", p["text"]))
            elif "functionCall" in p:
                items.append(
                    (c["role"], "call", (p["functionCall"]["name"], p["functionCall"]["args"]))
                )
            elif "functionResponse" in p:
                fr = p["functionResponse"]
                items.append((c["role"], "result", (fr["name"], fr["response"]["content"])))
    return system, items


@settings(max_examples=100, deadline=None)
@given(st.data())
def test_round_trip_keeps_text_calls_and_results(data):
    msgs, expect = [], []
    system = data.draw(st.one_of(st.none(), _text))
    if system:
        msgs.append({"role": "system", "content": system})
    for _ in range(data.draw(st.integers(1, 3))):
        u = data.draw(_text)
        msgs.append({"role": "user", "content": u})
        expect.append(("user", "text", u))
        n = data.draw(st.integers(0, 2))
        ids = data.draw(st.lists(_id, min_size=n, max_size=n, unique=True))
        names = [data.draw(_name) for _ in ids]
        args = [data.draw(st.dictionaries(_name, st.integers(0, 9), max_size=2)) for _ in ids]
        a = data.draw(_text)
        calls = [
            {"id": i, "type": "function", "function": {"name": nm, "arguments": json.dumps(ar)}}
            for i, nm, ar in zip(ids, names, args, strict=True)
        ]
        msgs.append({"role": "assistant", "content": a, **({"tool_calls": calls} if calls else {})})
        expect.append(("model", "text", a))
        expect += [("model", "call", (nm, ar)) for nm, ar in zip(names, args, strict=True)]
        for i, nm in zip(ids, names, strict=True):
            r = data.draw(_text)
            msgs.append({"role": "tool", "tool_call_id": i, "content": r})
            expect.append(("user", "result", (nm, r)))
    body = og.generate_body(req(msgs))
    got_system, got = decode(body)
    assert got_system == (system or "")
    assert got == expect
    roles = [c["role"] for c in body["contents"]]
    assert all(a != b for a, b in zip(roles, roles[1:], strict=False))  # turns alternate


# ------------------------------------------------------------------ the stream


def test_text_stream_with_cache_and_thoughts():
    reader, out = read_stream(fixture_bytes("gemini_stream_text.sse"))
    assert "".join(d.text for d in out if d.kind is DeltaKind.TEXT) == "Hello, world. Done."
    usage = [d.usage for d in out if d.kind is DeltaKind.USAGE]
    assert usage == [Usage(input_tokens=400, output_tokens=26, cached_tokens=300)]
    assert reader.receipt_usage() == usage[0]  # the relay signs the same numbers
    assert out[-1].kind is DeltaKind.DONE and out[-1].finish_reason == "stop"
    assert out[-1].model_echo == "gemini-example-1"


def test_function_calls_arrive_whole():
    _r, out = read_stream(fixture_bytes("gemini_stream_tools.sse"), prefix="01JREQ")
    assert "".join(d.text for d in out if d.kind is DeltaKind.TEXT) == "Let me check."  # no thought
    calls = account(out).tool_calls()
    assert [(c["id"], c["function"]["name"]) for c in calls] == [
        ("call_01JREQ_0", "get_weather"),
        ("call_01JREQ_1", "get_time"),
    ]
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Paris", "unit": "c"}
    assert out[-1].finish_reason == "tool_calls"
    assert account(out).usage == Usage(input_tokens=60, output_tokens=25)


def test_gemini_call_ids_are_kept_when_sent():
    raw = sse(
        chunk(
            [{"functionCall": {"id": "g-1", "name": "f", "args": {}}}],
            {"promptTokenCount": 1},
            "STOP",
        )
    )
    _r, out = read_stream(raw)
    assert account(out).tool_calls()[0]["id"] == "g-1"


def test_mid_stream_error():
    _r, out = read_stream(fixture_bytes("gemini_stream_error.sse"))
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.ERROR]
    assert out[-1].text == MSG_UPSTREAM_ERROR and out[-1].retryable is False


def test_error_first_is_retryable():
    _r, out = read_stream(sse({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}))
    assert [(d.kind, d.retryable) for d in out] == [(DeltaKind.ERROR, True)]


def test_cut_stream_without_finish_reason():
    _r, out = read_stream(sse(chunk([{"text": "par"}], {"promptTokenCount": 3})))
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.ERROR]
    assert out[-1].text == MSG_INTERRUPTED


def test_usage_after_the_finish_chunk_is_sent_again():
    raw = sse(
        chunk([{"text": "a"}], {"promptTokenCount": 3, "candidatesTokenCount": 1}, "STOP"),
        {"usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2}, "modelVersion": "g"},
    )
    _r, out = read_stream(raw)
    usage = [d.usage for d in out if d.kind is DeltaKind.USAGE]
    assert usage[-1] == Usage(input_tokens=3, output_tokens=2)
    assert out[-1].kind is DeltaKind.DONE


def test_blocked_prompt_and_empty_reply():
    raw = sse(
        {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 8}}
    )
    _r, out = read_stream(raw)
    assert [d.kind for d in out] == [DeltaKind.USAGE, DeltaKind.DONE]
    assert out[-1].finish_reason == "content_filter"
    _r, out = read_stream(
        sse(chunk([], {"promptTokenCount": 2, "candidatesTokenCount": 0}, "STOP"))
    )
    assert [d.kind for d in out] == [DeltaKind.USAGE, DeltaKind.DONE]


@pytest.mark.parametrize(
    ("raw", "calls", "internal"),
    [
        ("STOP", False, "stop"),
        ("STOP", True, "tool_calls"),
        ("MAX_TOKENS", False, "length"),
        ("SAFETY", False, "content_filter"),
        ("RECITATION", False, "content_filter"),
        ("PROHIBITED_CONTENT", False, "content_filter"),
        ("MALFORMED_FUNCTION_CALL", False, "stop"),
        ("OTHER", False, "stop"),
        (None, False, None),
    ],
)
def test_finish_reasons(raw, calls, internal):
    assert og.finish_reason(raw, calls) == internal


def test_usage_without_cache_fields():
    assert og.usage_from({"promptTokenCount": 7, "candidatesTokenCount": 2}) == Usage(7, 2, 0)
    assert og.usage_from({"totalTokenCount": 9}) is None
    assert og.usage_from({"promptTokenCount": 2, "cachedContentTokenCount": 5}) == Usage(2, 0, 2)


def test_tool_use_prompt_tokens_are_input_counted_once():
    # Outside promptTokenCount, charged at the input rate; the relay's receipt adds them too.
    meta = {
        "promptTokenCount": 100,
        "toolUsePromptTokenCount": 40,
        "candidatesTokenCount": 5,
        "cachedContentTokenCount": 60,
    }
    assert og.usage_from(meta) == Usage(input_tokens=140, output_tokens=5, cached_tokens=60)


# ------------------------------------------------------------------ whole reply


def test_whole_reply():
    reader = og.GeminiReader(id_prefix="r")
    out = reader.whole(fixture_bytes("gemini_response.json"))
    assert [d.kind for d in out] == [
        DeltaKind.TEXT,
        DeltaKind.TOOL_CALL,
        DeltaKind.USAGE,
        DeltaKind.DONE,
    ]
    assert out[0].text == "Checking now."
    assert out[1].tool_call["function"] == {"name": "get_weather", "arguments": '{"city": "Oslo"}'}
    assert out[2].usage == Usage(input_tokens=230, output_tokens=17, cached_tokens=200)
    assert (out[3].finish_reason, out[3].model_echo) == ("tool_calls", "gemini-example-1")


def test_whole_array_form():
    body = json.dumps(
        [chunk([{"text": "a"}]), chunk([{"text": "b"}], {"promptTokenCount": 1}, "STOP")]
    )
    out = og.GeminiReader().whole(body.encode())
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.USAGE, DeltaKind.DONE]
    assert out[0].text == "ab"


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (b"<html>", MSG_BAD_RESPONSE),
        (b'{"error":{"code":400,"message":"secret detail"}}', MSG_UPSTREAM_ERROR),
        (b"{}", MSG_UPSTREAM_ERROR),
        (b"[]", MSG_UPSTREAM_ERROR),
    ],
)
def test_whole_failures(raw, text):
    out = og.GeminiReader().whole(raw)
    assert [(d.kind, d.text, d.retryable) for d in out] == [(DeltaKind.ERROR, text, True)]
