"""Every builder, checked against the frozen fixtures in tests/fixtures/web/ by shape."""

import json

import pytest

from fugal_gateway.contracts.money import MoneyError
from fugal_gateway.wire import anthropic as A
from fugal_gateway.wire import openai as O
from fugal_gateway.wire import sse
from fugal_gateway.wire.common import (
    META_KEYS,
    Step,
    build_meta,
    cost_header,
    display_usd,
    route_event,
    worker_event,
)
from fugal_gateway.wire.errors import ERROR_TYPES, error_body, error_response
from tests.shape import assert_same_shape, load_fixture, same_shape

RID = "01JDEXAMPLE0000000000000000"
MODEL = "openai/gpt-6.1-sol@high"
RANKED = [MODEL, "xiaomi/mimo-v2.6-flash@none", "anthropic/claude-haiku-4.5@none"]
ALT = RANKED[1:]


def meta(**kw):
    args = dict(
        cost_pico=412_000_000,
        steps=[Step("worker", MODEL, 412_000_000)],
        input_tokens=61,
        output_tokens=148,
        worker_model="openai/gpt-6.1-sol",
        p_solve=0.8731,
        ranked=RANKED,
        final_model=MODEL,
        request_id=RID,
        supplier="openrouter",
        served_by="OpenRouter",
    )
    args.update(kw)
    # A router answer's meta (the fixtures') also carries route_ms, added by the answer
    # path after build_meta (handlers.answer.served_meta, 2026-12-05).
    return {**build_meta(**args), "route_ms": 12}


CALLS = [
    {"id": "call_1", "type": "function", "function": {"name": "ls", "arguments": '{"path": "/"}'}},
    {"id": "call_2", "type": "function", "function": {"name": "cat", "arguments": '{"f": "a"}'}},
]


# ---- money ----------------------------------------------------------------------


def test_display_usd_rounds_to_six_places_from_picodollars():
    assert display_usd(412_000_000) == 0.000412
    assert display_usd(0) == 0.0
    assert display_usd(1_000_000_000_000) == 1.0
    assert display_usd(499_999) == 0.0  # below half a microdollar
    assert display_usd(500_000) == 0.000001  # half rounds up
    assert display_usd(1_234_567_890_123) == 1.234568
    assert isinstance(display_usd(0), float)


def test_display_usd_refuses_floats_and_negatives():
    for bad in (0.5, -1, True, "1"):
        with pytest.raises(MoneyError):
            display_usd(bad)


def test_cost_header_has_exactly_six_decimals():
    assert cost_header(412_000_000) == "0.000412"
    assert cost_header(0) == "0.000000"
    assert cost_header(12_345_678_900_000) == "12.345679"


# ---- meta and stage events ------------------------------------------------------


def test_meta_has_every_contract_key_in_order():
    m = meta(tool_calls=CALLS)
    m.pop("route_ms")  # added after build_meta, for router answers only
    assert list(m) == list(META_KEYS)
    assert m["verified"] is False and m["escalated"] is False


def test_meta_omits_tool_calls_when_absent_or_empty():
    assert "tool_calls" not in meta()
    assert "tool_calls" not in meta(tool_calls=[])


def test_meta_money_is_display_dollars_from_pico():
    m = meta(cost_pico=1_234_567_000_000, steps=[Step("worker", MODEL, 1_234_567_000_000)])
    assert m["cost"] == 1.234567 and m["steps"][0]["cost"] == 1.234567


def test_meta_named_model_has_no_route_numbers():
    m = meta(p_solve=None, ranked=None)
    assert m["p_solve"] is None and m["ranked"] is None


def test_meta_matches_fixture_shape():
    fx = load_fixture("chat_nonstream")["fugal"]
    assert_same_shape(meta(), fx, "meta")
    # a parity record, when present, is just null in the fixture (any type)
    assert_same_shape(meta(parity_record={"id": "pr_1"}), fx, "meta with parity record")


def test_stage_events_match_chat_stream_fixture():
    frames = load_fixture("chat_stream")["frames"]
    route = frames[1]["fugal"]["stage"]
    worker = frames[4]["fugal"]["stage"]
    assert_same_shape(route_event(MODEL, 0.8731, ALT, False), route, "route")
    assert_same_shape(worker_event(MODEL, 412_000_000, 412_000_000), worker, "worker")


def test_worker_event_values():
    ev = worker_event(MODEL, 300_000_000, 412_000_000)
    assert ev == {"stage": "worker", "model": MODEL, "cost": 0.0003, "cost_total": 0.000412}


def test_route_event_scores_are_odds_is_a_bool():
    assert route_event(MODEL, 0.5, ALT, True)["scores_are_odds"] is True
    assert route_event(MODEL, 0.5, ALT, 0)["scores_are_odds"] is False


# ---- chat, non-streaming --------------------------------------------------------


def test_chat_completion_matches_fixture():
    r = O.chat_completion(RID, "Hello.", meta())
    assert_same_shape(r, load_fixture("chat_nonstream"), "chat_completion")
    assert r["id"] == "req_" + RID
    assert r["model"] == MODEL  # the final model when the caller names none
    assert O.chat_completion(RID, "x", meta(), model="openai/gpt-6.1-sol")["model"] == (
        "openai/gpt-6.1-sol"
    )
    assert r["choices"][0]["finish_reason"] == "stop"


def test_chat_completion_accepts_an_id_that_already_has_the_prefix():
    assert O.chat_completion("req_" + RID, "x", meta())["id"] == "req_" + RID


def test_chat_completion_tool_calls_empty_text():
    r = O.chat_completion(RID, "", meta(tool_calls=CALLS))
    msg = r["choices"][0]["message"]
    assert msg["content"] is None  # as the old server sent it
    assert msg["tool_calls"] == CALLS
    assert r["choices"][0]["finish_reason"] == "tool_calls"
    assert r["fugal"]["tool_calls"] == CALLS
    # tool_calls is the one place the shape grows; nothing else differs from the fixture
    diff = same_shape(r, load_fixture("chat_nonstream"))
    assert sorted(diff) == [
        "$.choices[0].message.content: expected str, got null",
        "$.choices[0].message: unexpected key 'tool_calls'",
        "$.fugal: unexpected key 'tool_calls'",
    ]


def test_chat_completion_text_with_tool_calls_keeps_both():
    r = O.chat_completion(RID, "checking", meta(tool_calls=CALLS))
    msg = r["choices"][0]["message"]
    assert msg["content"] == "checking" and len(msg["tool_calls"]) == 2


# ---- chat, streaming ------------------------------------------------------------


def chat_stream(text_parts=("Hel", "lo."), tool_calls=None):
    m = meta(tool_calls=tool_calls)
    frames = [O.chat_role_chunk(RID)]
    frames.append(O.chat_stage_chunk(RID, route_event(MODEL, 0.8731, ALT, False)))
    frames += [O.chat_text_chunk(RID, t) for t in text_parts]
    if tool_calls:
        frames.append(O.chat_tool_calls_chunk(RID, tool_calls))
    frames.append(O.chat_stage_chunk(RID, worker_event(MODEL, 412_000_000, 412_000_000)))
    frames.append(O.chat_final_chunk(RID, m))
    return frames


def test_chat_stream_matches_fixture_frame_by_frame():
    fx = load_fixture("chat_stream")["frames"]
    got = chat_stream()
    assert len(got) == len(fx)
    for i, (g, f) in enumerate(zip(got, fx, strict=True)):
        assert_same_shape(g, f, f"chat frame {i}")


def test_chat_chunk_primitives():
    c = O.chat_chunk(RID, {"content": "x"})
    assert "fugal" not in c and c["choices"][0]["finish_reason"] is None
    assert c["id"] == "chatcmpl-" + RID and c["model"] == "fugal/auto"
    assert O.chat_chunk(RID, {}, model="openai/gpt-6.1-sol")["model"] == "openai/gpt-6.1-sol"
    usage = O._meta_usage({"input_tokens": 1, "output_tokens": 2})
    assert O.chat_usage_chunk(RID, usage, model="m")["model"] == "m"
    c = O.chat_chunk(RID, {}, finish_reason="stop", fugal={"meta": {}})
    assert c["choices"][0]["finish_reason"] == "stop"
    assert O.chat_chunk("req_" + RID, {})["id"] == "chatcmpl-" + RID


def test_chat_stream_tool_calls_final_chunk_says_tool_calls():
    got = chat_stream(text_parts=(), tool_calls=CALLS)
    assert got[-1]["choices"][0]["finish_reason"] == "tool_calls"
    tc = next(f for f in got if "tool_calls" in f["choices"][0]["delta"])
    assert [c["index"] for c in tc["choices"][0]["delta"]["tool_calls"]] == [0, 1]
    assert [c["id"] for c in tc["choices"][0]["delta"]["tool_calls"]] == ["call_1", "call_2"]
    # the originals are not mutated
    assert "index" not in CALLS[0]


def test_chat_tool_calls_chunk_keeps_an_index_it_was_given():
    c = O.chat_tool_calls_chunk(RID, [{"index": 3, "id": "x"}])
    assert c["choices"][0]["delta"]["tool_calls"] == [{"index": 3, "id": "x"}]


def test_chat_framing_and_done():
    raw = sse.data_frame(O.chat_text_chunk(RID, "hi"))
    assert raw.startswith(b"data: {") and raw.endswith(b"}\n\n")
    assert json.loads(raw[6:]) == O.chat_text_chunk(RID, "hi")
    assert O.chat_done() == b"data: [DONE]\n\n"
    body = b"".join(sse.data_frame(f) for f in chat_stream()) + O.chat_done()
    frames = sse.parse_frames(body)
    assert all(e is None for e, _ in frames)
    assert frames[-1][1] == "[DONE]"
    assert len(frames) == len(chat_stream()) + 1


# ---- messages, non-streaming ----------------------------------------------------


def test_anthropic_message_matches_fixture():
    r = A.anthropic_message(RID, "Hello.", meta())
    assert_same_shape(r, load_fixture("messages_nonstream"), "anthropic_message")
    assert r["id"] == "msg_" + RID
    assert r["model"] == MODEL
    assert A.anthropic_message(RID, "x", meta(), model="anthropic/x")["model"] == "anthropic/x"
    assert r["stop_reason"] == "end_turn"


def test_anthropic_message_empty_text_with_tool_calls():
    r = A.anthropic_message(RID, "", meta(tool_calls=CALLS))
    assert [b["type"] for b in r["content"]] == ["tool_use", "tool_use"]
    assert r["content"][0] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "ls",
        "input": {"path": "/"},
    }
    assert r["stop_reason"] == "tool_use"


def test_anthropic_message_text_then_multiple_tool_calls():
    r = A.anthropic_message(RID, "on it", meta(tool_calls=CALLS))
    assert [b["type"] for b in r["content"]] == ["text", "tool_use", "tool_use"]
    assert [b["name"] for b in r["content"][1:]] == ["ls", "cat"]
    assert_same_shape(r["content"][0], load_fixture("messages_nonstream")["content"][0])
    for b in r["content"][1:]:  # `input` is free-form, so only the envelope keys are fixed
        assert set(b) == {"type", "id", "name", "input"}


def test_anthropic_message_empty_text_no_calls_is_one_empty_text_block():
    r = A.anthropic_message(RID, "", meta())
    assert r["content"] == [{"type": "text", "text": ""}]
    assert_same_shape(r, load_fixture("messages_nonstream"))


# ---- messages, streaming --------------------------------------------------------


def messages_stream(text_parts=("Hello.",), tool_calls=None):
    m = meta(tool_calls=tool_calls)
    evs = [
        A.message_start(RID),
        A.content_block_start(0),
        A.ping(route_event(MODEL, 0.8731, ALT, False)),
    ]
    evs += [A.text_delta(0, t) for t in text_parts]
    evs.append(A.content_block_stop(0))
    evs += A.tool_use_events(tool_calls)
    evs.append(A.ping(worker_event(MODEL, 412_000_000, 412_000_000)))
    evs.append(A.message_delta(A.stop_reason(tool_calls), 148, m))
    evs.append(A.message_stop())
    return evs


def test_messages_stream_matches_fixture_frame_by_frame():
    fx = load_fixture("messages_stream")["frames"]
    got = messages_stream()
    # the fixture carries both pings: route before the text, worker after the text block
    assert len(got) == len(fx)
    for i, (g, f) in enumerate(zip(got, fx, strict=True)):
        assert g["type"] == f["event"], i
        assert_same_shape(g, f["data"], f"messages event {i}")


def test_worker_ping_has_the_same_shape_as_the_fixture_ping_modulo_event_keys():
    ping = A.ping(worker_event(MODEL, 1, 2))
    assert ping["type"] == "ping" and ping["fugal"]["stage"] == "worker"
    assert A.ping() == {"type": "ping"}


def test_tool_use_events_follow_text_block_one_delta_each():
    evs = A.tool_use_events(CALLS)
    assert [e["type"] for e in evs] == [
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
    ] * 2
    assert [e["index"] for e in evs] == [1, 1, 1, 2, 2, 2]
    assert evs[0]["content_block"] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "ls",
        "input": {},
    }
    assert evs[1]["delta"] == {"type": "input_json_delta", "partial_json": '{"path": "/"}'}
    assert json.loads(evs[4]["delta"]["partial_json"]) == {"f": "a"}
    assert A.tool_use_events(None) == [] and A.tool_use_events([]) == []


def test_tool_use_events_malformed_arguments_keep_the_block():
    evs = A.tool_use_events([{"id": "c", "function": {"name": "f", "arguments": "{nope"}}])
    assert evs[1]["delta"]["partial_json"] == "{}"


def test_messages_stream_with_tool_calls_and_empty_text():
    evs = messages_stream(text_parts=(), tool_calls=CALLS)
    types = [e["type"] for e in evs]
    assert types[:3] == ["message_start", "content_block_start", "ping"]
    assert types[-2:] == ["message_delta", "message_stop"]
    delta = evs[-2]
    assert delta["delta"]["stop_reason"] == "tool_use"
    assert delta["fugal"]["tool_calls"] == CALLS
    starts = [e for e in evs if e["type"] == "content_block_start"]
    assert [s["index"] for s in starts] == [0, 1, 2]


def test_messages_framing_has_event_lines_and_no_done():
    body = b"".join(sse.event_frame(e["type"], e) for e in messages_stream())
    frames = sse.parse_frames(body)
    assert [k for k, _ in frames][0] == "message_start"
    assert [k for k, _ in frames][-1] == "message_stop"
    for kind, data in frames:
        assert json.loads(data)["type"] == kind
    assert b"[DONE]" not in body
    assert sse.event_frame("ping", {"type": "ping"}) == b'event: ping\ndata: {"type": "ping"}\n\n'


def test_event_frame_refuses_a_multiline_kind():
    with pytest.raises(ValueError):
        sse.event_frame("a\nb", {})


def test_message_start_model_defaults_to_auto():
    assert A.message_start(RID)["message"]["model"] == "fugal/auto"
    assert A.message_start("req_" + RID)["message"]["id"] == "msg_" + RID


# ---- errors ---------------------------------------------------------------------


def test_error_body_matches_fixture():
    assert_same_shape(
        error_body("sign in or pass an API key", "authentication_error"), load_fixture("error")
    )


@pytest.mark.parametrize(
    ("status", "type"),
    [
        (400, "invalid_request_error"),
        (401, "authentication_error"),
        (402, "insufficient_credit"),
        (404, "not_found_error"),
        (429, "rate_limit_error"),
        (500, "service_error"),
        (502, "service_error"),
        (503, "not_configured"),
    ],
)
def test_error_response_status_and_default_type(status, type):
    r = error_response(status, "nope")
    assert r.status_code == status
    body = json.loads(r.body)
    assert_same_shape(body, load_fixture("error"))
    assert body == {"error": {"message": "nope", "type": type}}
    assert type in ERROR_TYPES
    assert r.headers["content-type"].startswith("application/json")


def test_error_response_explicit_type_wins():
    body = json.loads(error_response(503, "x", "service_error").body)
    assert body["error"]["type"] == "service_error"
