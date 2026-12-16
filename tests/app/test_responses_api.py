"""``POST /v1/responses``, the OpenAI Responses API (launch gate 10c, 2026-12-14; docs/
WEB_CONTRACT.md "POST /v1/responses"), end to end through the real ASGI app with fake
upstreams: non-streamed and streamed text, a function call round trip (the call, then its
``function_call_output`` on the next turn), ``fugal/auto`` and a named model, the same
bill as the chat wire for the same tokens, and the refusals (``previous_response_id``,
``store: true``, built-in tools only, ``no_allowed_supplier``), each before anything is
called, reserved or billed. Nothing reaches a network."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.wire.sse import parse_frames
from tests.shape import assert_same_shape, load_fixture, same_shape

from . import world as W
from .test_key_suppliers import LISTED_KEY, NO_ALLOWED, key_headers, keyed_world, nothing_happened

FN = {
    "type": "function",
    "name": "ls",
    "description": "list a directory",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
    "strict": False,
}
CALLS = [
    {"id": "call_1", "type": "function", "function": {"name": "ls", "arguments": '{"path": "/"}'}},
    {"id": "call_2", "type": "function", "function": {"name": "ls", "arguments": '{"path": "a"}'}},
]


@pytest.fixture
async def world(tmp_path):
    """The application world, with credit (a named model is paid)."""
    w = W.build_world(tmp_path)
    w.paid()
    yield w
    await w.aclose()


def resp(model: str = "fugal/auto", **kw) -> dict:
    return {"model": model, "input": W.PROMPT, **kw}


def events(r) -> list[dict]:
    """The events of a Responses stream; every ``event:`` line names its data's type, the
    sequence numbers count up from 0, and there is no ``[DONE]``."""
    assert r.headers["content-type"].startswith("text/event-stream")
    out = []
    for event, data in parse_frames(r.content):
        assert event is not None and data != "[DONE]"
        obj = json.loads(data)
        assert obj["type"] == event
        out.append(obj)
    assert [e["sequence_number"] for e in out] == list(range(len(out)))
    return out


def assert_matches_stream_fixture(evs: list[dict]) -> None:
    """Every event has the shape of a fixture frame of the same type."""
    fixture = load_fixture("responses_stream")["frames"]
    for e in evs:
        same = [f for f in fixture if f["type"] == e["type"]]
        assert same, e["type"]
        problems = [same_shape(e, f) for f in same]
        assert any(not p for p in problems), (e["type"], problems)


def kinds(evs: list[dict]) -> list[str]:
    return [e["type"] for e in evs]


def without_calls(response: dict) -> dict:
    """A finished response with its meta's ``tool_calls`` taken out (the fixtures describe
    them in their notes, as the chat fixtures do)."""
    assert response["fugal"]["tool_calls"]
    # ``ignored_params`` too: a router answer lists parallel_tool_calls, which it does not send.
    meta = {k: v for k, v in response["fugal"].items() if k not in ("tool_calls", "ignored_params")}
    return {**response, "fugal": meta}


# --------------------------------------------------------------------------- text


async def test_a_named_model_answers_in_responses_shape(world):
    r = await world.post(
        "/v1/responses", resp(W.MODEL, instructions=W.SYSTEM, max_output_tokens=300)
    )
    assert r.status_code == 200, r.text
    body = r.json()
    fixture = load_fixture("responses_nonstream")
    assert_same_shape({**body, "fugal": None}, {**fixture, "fugal": None}, "response")
    meta = body["fugal"]
    assert body["object"] == "response" and body["status"] == "completed"
    assert body["id"] == "resp_" + meta["request_id"] == "resp_" + r.headers["x-request-id"]
    assert body["model"] == W.MODEL and body["store"] is False
    assert body["previous_response_id"] is None and body["error"] is None
    [item] = body["output"]
    assert item["type"] == "message" and item["role"] == "assistant"
    assert item["content"] == [
        {"type": "output_text", "text": "".join(W.ANSWER), "annotations": []}
    ]
    assert body["usage"] == {
        "input_tokens": 12,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 5,
        "total_tokens": 17,
    }
    assert (meta["input_tokens"], meta["output_tokens"]) == (12, 5)
    assert meta["p_solve"] is None and meta["final_model"] == W.MODEL
    # The upstream got the chat shape: the instructions as the system prompt, the input as
    # the user turn, max_output_tokens as max_tokens.
    sent = world.openrouter.requests[-1].json
    assert sent["messages"] == [
        {"role": "system", "content": W.SYSTEM},
        {"role": "user", "content": W.PROMPT},
    ]
    assert sent["max_tokens"] == 300
    assert world.row(meta["request_id"])["state"] == "settled"


async def test_fugal_auto_routes_once_and_reports_the_model_that_answered(world):
    r = await world.post("/v1/responses", resp())
    assert r.status_code == 200, r.text
    body = r.json()
    assert_same_shape(body, load_fixture("responses_nonstream"), "response")
    meta = body["fugal"]
    assert body["model"] == W.MODEL  # the pick's model, never fugal/auto
    assert meta["final_model"] == W.ENTRY and meta["ranked"]
    assert len(world.picker.calls) == 1 and world.openrouter.calls == 1
    assert world.openrouter.requests[-1].json["messages"][-1]["content"] == W.PROMPT


async def test_a_streamed_answer_sends_the_responses_events_in_order(world):
    r = await world.post("/v1/responses", resp(stream=True))
    assert r.status_code == 200, r.text
    evs = events(r)
    assert kinds(evs) == [
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_text.delta",
        "response.output_text.done",
        "response.content_part.done",
        "response.output_item.done",
        "response.completed",
    ]
    assert_matches_stream_fixture(evs)
    # Real streaming: one delta per upstream delta, nothing regrouped.
    assert [e["delta"] for e in evs if e["type"].endswith("text.delta")] == W.ANSWER
    route = evs[1]["fugal"]["stage"]
    assert route["stage"] == "route" and route["model"] == W.ENTRY
    assert evs[0]["response"]["status"] == "in_progress" and evs[0]["response"]["usage"] is None
    done = evs[-1]["response"]
    assert done["status"] == "completed" and done["model"] == W.MODEL
    assert done["output"][0]["content"][0]["text"] == "".join(W.ANSWER)
    assert evs[-2]["item"] == done["output"][0]
    assert done["usage"]["input_tokens"] == 12 and done["fugal"]["final_model"] == W.ENTRY
    assert len({e["response"]["id"] for e in evs if "response" in e}) == 1


async def test_a_named_stream_has_no_route_stage(world):
    r = await world.post("/v1/responses", resp(W.MODEL, stream=True))
    evs = events(r)
    assert "fugal" not in evs[1]
    assert evs[-1]["type"] == "response.completed"


async def test_an_answer_cut_at_the_budget_is_incomplete(world):
    world.openrouter.finish_reason = "length"
    r = await world.post("/v1/responses", resp(W.MODEL, max_output_tokens=5))
    body = r.json()
    assert body["status"] == "incomplete"
    assert body["incomplete_details"] == {"reason": "max_output_tokens"}
    assert body["output"][0]["status"] == "incomplete"
    r = await world.post("/v1/responses", resp(W.MODEL, max_output_tokens=5, stream=True))
    evs = events(r)
    assert evs[-1]["type"] == "response.incomplete"
    assert evs[-1]["response"]["incomplete_details"] == {"reason": "max_output_tokens"}


# --------------------------------------------------------------------------- tools


@pytest.mark.parametrize("model", [W.MODEL, "fugal/auto"])
async def test_a_function_call_round_trip(world, model):
    """Turn 1: the model calls two functions (non-streamed and streamed). Turn 2: the
    caller sends the whole conversation again with each call's output; the upstream gets
    the calls and their results linked by call id, in the chat shape."""
    world.openrouter.chunks = []
    world.openrouter.tool_calls = CALLS
    first = resp(model, tools=[FN], tool_choice="auto", parallel_tool_calls=True)

    r = await world.post("/v1/responses", first)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["type"] for i in body["output"]] == ["function_call", "function_call"]
    assert [(i["call_id"], i["name"], i["arguments"]) for i in body["output"]] == [
        ("call_1", "ls", '{"path": "/"}'),
        ("call_2", "ls", '{"path": "a"}'),
    ]
    assert all(i["status"] == "completed" for i in body["output"])
    assert body["status"] == "completed"
    sent = world.openrouter.requests[-1].json
    assert [t["function"]["name"] for t in sent["tools"]] == ["ls"]
    assert sent["tools"][0]["function"]["parameters"] == FN["parameters"]

    r = await world.post("/v1/responses", {**first, "stream": True})
    evs = events(r)
    assert kinds(evs) == [
        "response.created",
        "response.in_progress",
        *[
            "response.output_item.added",
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
            "response.output_item.done",
        ]
        * 2,
        "response.completed",
    ]
    if model == "fugal/auto":  # the fixture is a router answer (a route stage, odds)
        assert_matches_stream_fixture(
            [
                {**e, "response": without_calls(e["response"])}
                if e["type"] == "response.completed"
                else e
                for e in evs
            ]
        )
    done_items = [e["item"] for e in evs if e["type"] == "response.output_item.done"]
    assert done_items == evs[-1]["response"]["output"]
    assert [e["output_index"] for e in evs if e["type"].endswith("item.added")] == [0, 1]
    assert [e["delta"] for e in evs if e["type"].endswith("arguments.delta")] == [
        '{"path": "/"}',
        '{"path": "a"}',
    ]

    # Turn 2: Codex's shape, the whole conversation each time (store false).
    world.openrouter.chunks = list(W.ANSWER)
    world.openrouter.tool_calls = []
    world.openrouter.finish_reason = None
    second = {
        "model": model,
        "instructions": W.SYSTEM,
        "store": False,
        "tools": [FN],
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": W.PROMPT}],
            },
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"},
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "ls",
                "arguments": '{"path": "/"}',
            },
            {
                "type": "function_call",
                "call_id": "call_2",
                "name": "ls",
                "arguments": '{"path": "a"}',
            },
            {"type": "function_call_output", "call_id": "call_1", "output": "bin etc"},
            {"type": "function_call_output", "call_id": "call_2", "output": "b.txt"},
        ],
        "include": ["reasoning.encrypted_content"],
    }
    r = await world.post("/v1/responses", second)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["output"][0]["content"][0]["text"] == "".join(W.ANSWER)
    assert "input[]: reasoning" in body["fugal"]["ignored_params"]
    assert "include" in body["fugal"]["ignored_params"]
    sent = world.openrouter.requests[-1].json["messages"]
    tail = [m for m in sent if m["role"] != "system"]
    assert tail[0] == {"role": "user", "content": W.PROMPT}
    assert tail[1]["role"] == "assistant" and tail[1]["content"] is None
    assert [c["id"] for c in tail[1]["tool_calls"]] == ["call_1", "call_2"]
    assert tail[2:] == [
        {"role": "tool", "tool_call_id": "call_1", "content": "bin etc"},
        {"role": "tool", "tool_call_id": "call_2", "content": "b.txt"},
    ]


async def test_built_in_tools_beside_functions_are_left_out_and_listed(world):
    body = resp(W.MODEL, tools=[FN, {"type": "web_search"}, {"type": "custom", "name": "x"}])
    r = await world.post("/v1/responses", body)
    assert r.status_code == 200, r.text
    ignored = r.json()["fugal"]["ignored_params"]
    assert "tools[]: web_search" in ignored and "tools[]: custom" in ignored
    sent = world.openrouter.requests[-1].json["tools"]
    assert [t["type"] for t in sent] == ["function"]


@pytest.mark.parametrize("model", [W.MODEL, "fugal/auto"])
@pytest.mark.parametrize(
    "tool", [{"type": "web_search"}, {"type": "file_search"}, {"type": "computer_use_preview"}]
)
async def test_only_built_in_tools_is_unsupported_tool(world, model, tool):
    r = await world.post("/v1/responses", resp(model, tools=[tool]))
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert (err["type"], err["code"]) == ("invalid_request_error", "unsupported_tool")
    assert f"type {tool['type']}" in err["message"]
    assert r.headers["x-fugal-error-code"] == "unsupported_tool"
    assert world.picker.calls == [] and world.openrouter.calls == world.cheaper.calls == 0
    assert world.rows() == []


# --------------------------------------------------------------------------- billing


async def test_the_bill_equals_the_chat_wire_for_the_same_tokens(world):
    chat = {"model": W.MODEL, "messages": [{"role": "user", "content": W.PROMPT}]}
    a = await world.post("/v1/chat/completions", chat)
    b = await world.post("/v1/responses", resp(W.MODEL))
    assert a.status_code == b.status_code == 200
    ma, mb = a.json()["fugal"], b.json()["fugal"]
    for key in ("cost", "charge", "input_tokens", "output_tokens", "supplier", "served_by"):
        assert ma[key] == mb[key], key
    for h in ("x-fugal-cost-usd", "x-fugal-charge-usd"):
        assert a.headers[h] == b.headers[h], h
    ra, rb = world.row(ma["request_id"]), world.row(mb["request_id"])
    for col in ("state", "cost_pico", "bill_pico", "input_tokens", "output_tokens"):
        if col in ra:
            assert ra[col] == rb[col], col
    sa = world.settlements()["gw:" + ma["request_id"]]
    sb = world.settlements()["gw:" + mb["request_id"]]
    assert sa == sb and sa.bill_micro > 0  # who, what it cost, what was billed, the tier
    # The same upstream request, too.
    ua, ub = (world.openrouter.requests[i].json for i in (-2, -1))
    assert ua == ub


# --------------------------------------------------------------------------- refusals


def assert_refused(world, r, code: str, says: str) -> None:
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert (err["type"], err["code"]) == ("invalid_request_error", code)
    assert says in err["message"] and "Nothing was called" in err["message"]
    assert r.headers["x-fugal-error-code"] == code
    assert world.picker.calls == [] and world.openrouter.calls == world.cheaper.calls == 0
    assert world.rows() == []
    snap = world.gw.exposure.snapshot()
    assert (snap["running"], snap["reserved_pico"]) == (0, 0)


@pytest.mark.parametrize("stream", [False, True])
async def test_previous_response_id_is_refused(world, stream):
    r = await world.post("/v1/responses", resp(previous_response_id="resp_abc", stream=stream))
    assert_refused(world, r, "previous_response_not_supported", "previous_response_id")


@pytest.mark.parametrize(
    "field,value",
    [
        ("store", True),
        ("background", True),
        ("conversation", "conv_1"),
        ("prompt", {"id": "pmpt_1"}),
    ],
)
async def test_anything_that_needs_storage_is_refused(world, field, value):
    r = await world.post("/v1/responses", resp(**{field: value}))
    assert_refused(world, r, "store_not_supported", field)


async def test_an_item_reference_is_refused(world):
    body = resp(input=[{"type": "item_reference", "id": "msg_1"}])
    r = await world.post("/v1/responses", body)
    assert_refused(world, r, "store_not_supported", "item_reference")


async def test_store_false_or_left_out_is_served(world):
    for body in (resp(store=False), resp()):
        r = await world.post("/v1/responses", body)
        assert r.status_code == 200, r.text
        assert r.json()["store"] is False


async def test_an_unknown_model_is_the_gateway_404(world):
    r = await world.post("/v1/responses", resp("openai/no-such-model"))
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "model_not_found"


async def test_no_input_is_a_400(world):
    r = await world.post("/v1/responses", {"model": W.MODEL})
    assert r.status_code == 400
    assert world.openrouter.calls == 0


async def test_an_image_asked_of_the_router_is_refused_as_on_chat(world):
    image = {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="}
    body = resp(input=[{"role": "user", "content": [{"type": "input_text", "text": "hi"}, image]}])
    r = await world.post("/v1/responses", body)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "router_needs_named_model"


async def test_both_path_spellings_answer(world):
    for path in ("/v1/responses", "/responses", "/v1/responses/"):
        r = await world.post(path, resp(W.MODEL))
        assert r.status_code == 200, (path, r.text)


async def test_without_a_credential_it_is_the_usual_401(world):
    r = await world.post("/v1/responses", resp(W.MODEL), anonymous=True)
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "authentication_error"


# --------------------------------------------------------------------------- supplier list


@pytest.mark.parametrize("stream", [False, True])
async def test_a_key_whose_suppliers_cannot_serve_is_no_allowed_supplier(tmp_path, stream):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["host"])
    try:
        r = await w.post("/v1/responses", resp(W.MODEL, stream=stream), key_headers(LISTED_KEY))
        assert r.status_code == 400, r.text
        assert r.json()["error"] == {
            "message": NO_ALLOWED,
            "type": "invalid_request_error",
            "code": "no_allowed_supplier",
        }
        assert r.headers["x-fugal-error-code"] == "no_allowed_supplier"
        nothing_happened(w)
    finally:
        await w.aclose()


async def test_a_key_is_served_by_the_supplier_it_allows(tmp_path):
    w = await keyed_world(tmp_path)
    w.sb.add_api_key(LISTED_KEY, W.KEY_USER, allowed_suppliers=["openrouter"])
    try:
        r = await w.post("/v1/responses", resp(W.MODEL), key_headers(LISTED_KEY))
        assert r.status_code == 200, r.text
        assert r.json()["fugal"]["supplier"] == "openrouter"
        assert w.openrouter.calls == 1 and w.cheaper.calls == 0
    finally:
        await w.aclose()


async def test_the_request_log_line_says_responses_and_holds_no_body(world, request_lines):
    await world.post("/v1/responses", resp(W.MODEL))
    [line] = request_lines()
    assert line["shape"] == "responses"
    assert W.PROMPT not in json.dumps(line)


# --------------------------------------------------------------------------- Codex, failures


def codex_body(model: str) -> dict:
    """The shape Codex sends with ``wire_api = "responses"`` (its config's custom provider;
    request fields read from the Codex CLI 0.155 binary's request struct): base
    instructions, a developer turn, the user's turns, function tools beside a built-in one,
    ``store: false``, always streamed, the whole conversation every turn."""
    shell = {
        "type": "function",
        "name": "shell",
        "description": "Runs a shell command",
        "strict": False,
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "array", "items": {"type": "string"}}},
            "required": ["command"],
        },
    }
    plan = {"type": "function", "name": "update_plan", "parameters": {"type": "object"}}
    return {
        "model": model,
        "instructions": "You are a coding agent. " + W.SYSTEM,
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "<permissions>workspace</permissions>"}],
            },
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "<environment_context>cwd</environment_context>"}
                ],
            },
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": W.PROMPT}],
            },
        ],
        "tools": [shell, plan, {"type": "web_search"}],
        "tool_choice": "auto",
        "parallel_tool_calls": False,
        "store": False,
        "stream": True,
        "include": [],
        "prompt_cache_key": "0193f2c4-codex-conversation",
    }


@pytest.mark.parametrize("model", [W.MODEL, "fugal/auto"])
async def test_a_codex_shaped_request_streams_to_completion(world, model):
    r = await world.post("/v1/responses", codex_body(model), {"originator": "codex_cli_rs"})
    assert r.status_code == 200, r.text
    evs = events(r)
    assert evs[-1]["type"] == "response.completed"
    done = evs[-1]["response"]
    assert done["output"][0]["content"][0]["text"] == "".join(W.ANSWER)
    assert "tools[]: web_search" in done["fugal"]["ignored_params"]
    sent = world.openrouter.requests[-1].json
    assert [t["function"]["name"] for t in sent["tools"]] == ["shell", "update_plan"]
    roles = [m["role"] for m in sent["messages"]]
    assert roles[0] == "system" and roles[-1] == "user"
    assert sent["messages"][-1]["content"] == W.PROMPT
    if model == "fugal/auto":
        # The router read the user's own question, not the environment block.
        assert world.picker.calls[-1] == ("pick", W.PROMPT)
    else:
        assert "You are a coding agent." in sent["messages"][0]["content"]
        assert {"role": "developer", "content": "<permissions>workspace</permissions>"} in sent[
            "messages"
        ]


async def test_a_failure_after_the_stream_opened_is_response_failed(world):
    world.openrouter.statuses = [500]
    r = await world.post("/v1/responses", resp(W.MODEL, stream=True))
    assert r.status_code == 200
    evs = events(r)
    assert kinds(evs) == ["response.created", "response.in_progress", "response.failed"]
    failed = evs[-1]["response"]
    assert failed["status"] == "failed" and failed["output"] == []
    assert failed["error"]["type"] == "service_error" and failed["error"]["message"]
    assert world.settlements() == {}


async def test_every_route_failing_unstreamed_is_the_gateway_error(world):
    world.openrouter.statuses = [500]
    r = await world.post("/v1/responses", resp(W.MODEL))
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "service_error"
    assert world.settlements() == {}
