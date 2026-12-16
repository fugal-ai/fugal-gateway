"""The golden contract: every fixture in tests/fixtures/web/, matched by shape through
the real ASGI app, for both wire shapes, streaming frame by frame, tool calls included.

The comparison is strict: same keys, same types, frames in the fixture's order. Three
things are open by the contract's own wording and are handled in the open here:

- a stream has as many text deltas as the supplier sent (the fixtures show one or two);
- ``health.router`` is the router's identity verbatim, opaque to the gateway, and
  ``health.budget`` gains keys when the ledger is readable (as on the old server);
- a tool-call turn adds ``tool_calls`` to ``meta`` and its own frames, which the fixtures
  describe in their notes but do not list.
"""

import json
import re

import pytest

from fugal_gateway.wire import anthropic as wire_a
from fugal_gateway.wire import openai as wire_o
from tests.shape import assert_same_shape, load_fixture, same_shape

from . import world as W
from .helpers import align, chat_frames, message_frames

AUTH = {"authorization": "Bearer " + W.TOKEN}
ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
CALLS = [
    {"id": "call_1", "type": "function", "function": {"name": "ls", "arguments": '{"path": "/"}'}},
    {"id": "call_2", "type": "function", "function": {"name": "cat", "arguments": '{"f": "a"}'}},
]
TOOLS = [
    {
        "type": "function",
        "function": {"name": "ls", "description": "list", "parameters": {"type": "object"}},
    }
]
A_TOOLS = [{"name": "ls", "description": "list", "input_schema": {"type": "object"}}]


def without_tool_calls(meta: dict) -> dict:
    assert meta["tool_calls"], "expected tool calls in meta"
    for call in meta["tool_calls"]:
        assert set(call) == {"id", "type", "function"}
        assert set(call["function"]) == {"name", "arguments"}
        json.loads(call["function"]["arguments"])  # whole, not a fragment
    return {k: v for k, v in meta.items() if k != "tool_calls"}


# --------------------------------------------------------------------------- chat


async def test_chat_nonstream_matches_the_fixture(world):
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    body = r.json()
    assert_same_shape(body, load_fixture("chat_nonstream"), "chat completion")
    assert re.fullmatch(r"\d+\.\d{6}", r.headers["x-fugal-cost-usd"])
    assert r.headers["x-fugal-cost-usd"] == "0.000412" and body["fugal"]["cost"] == 0.000412
    # The model that answered, as OpenAI clients expect: the pick's model, not its entry.
    assert body["model"] == W.MODEL
    assert body["choices"][0]["message"]["content"] == "".join(W.ANSWER)
    meta = body["fugal"]
    assert meta["verified"] is False and meta["escalated"] is False
    assert ULID.match(meta["request_id"]) and body["id"] == "req_" + meta["request_id"]
    assert r.headers["x-request-id"] == meta["request_id"]
    assert meta["supplier"] == "openrouter"
    assert meta["worker_model"] == W.MODEL and meta["final_model"] == W.ENTRY
    assert meta["steps"] == [{"role": "worker", "model": W.ENTRY, "cost": 0.000412}]
    # The settled journal row is the one the buyer was shown.
    assert world.row(meta["request_id"])["state"] == "settled"


async def test_chat_stream_matches_the_fixture_frame_by_frame(world):
    r = await world.post("/v1/chat/completions", W.chat(stream=True))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache"
    frames = chat_frames(r.content)
    fixture = load_fixture("chat_stream")["frames"]
    assert align(frames, fixture) == [0, 1, 2, 2, 3, 4]
    # Real streaming: one content frame per upstream delta, in order, nothing regrouped.
    texts = [f["choices"][0]["delta"]["content"] for f in frames[2:4]]
    assert texts == W.ANSWER
    route, worker = frames[1]["fugal"]["stage"], frames[4]["fugal"]["stage"]
    assert route["stage"] == "route" and route["model"] == W.ENTRY
    assert worker == {"stage": "worker", "model": W.ENTRY, "cost": 0.000412, "cost_total": 0.000412}
    final = frames[-1]
    assert final["choices"][0]["finish_reason"] == "stop"
    assert all(f["model"] == W.MODEL for f in frames)  # from the first chunk on
    assert len({f["id"] for f in frames}) == 1
    assert frames[0]["id"] == "chatcmpl-" + final["fugal"]["meta"]["request_id"]
    assert_same_shape(
        final["fugal"]["meta"], load_fixture("chat_nonstream")["fugal"], "stream meta"
    )


async def test_chat_tool_call_turn_nonstream_and_stream(world):
    world.openrouter.chunks = []
    world.openrouter.tool_calls = CALLS
    body = W.chat(tools=TOOLS)

    r = await world.post("/v1/chat/completions", body)
    got = r.json()
    msg = got["choices"][0]["message"]
    assert got["choices"][0]["finish_reason"] == "tool_calls"
    assert msg["content"] is None and msg["tool_calls"] == CALLS
    assert sorted(same_shape(got, load_fixture("chat_nonstream"))) == [
        "$.choices[0].message.content: expected str, got null",
        "$.choices[0].message: unexpected key 'tool_calls'",
        "$.fugal: unexpected key 'tool_calls'",
    ]
    assert_same_shape(
        without_tool_calls(got["fugal"]), load_fixture("chat_nonstream")["fugal"], "meta"
    )
    # The tools went upstream, with the client's messages verbatim after the house prompt.
    sent = world.openrouter.requests[-1].json
    assert sent["tools"] == TOOLS and sent["messages"][-1]["content"] == W.PROMPT

    r = await world.post("/v1/chat/completions", {**body, "stream": True})
    frames = chat_frames(r.content)
    fixture = load_fixture("chat_stream")["frames"]
    tool_chunk = wire_o.chat_tool_calls_chunk("x", CALLS)
    final = frames[-1]
    final_plain = json.loads(json.dumps(final))
    final_plain["fugal"]["meta"] = without_tool_calls(final["fugal"]["meta"])
    # No text this turn, so the fixture's content frame is the one frame not sent.
    with pytest.raises(AssertionError, match=r"never sent: \[2\]"):
        align([*frames[:-1], final_plain], fixture, extras=[tool_chunk])
    kinds = align([*frames[:-1], final_plain], [*fixture[:2], *fixture[4:]], extras=[tool_chunk])
    assert kinds == [0, 1, -1, 2, 3]  # role, route, tool calls, worker, final
    sent_calls = frames[2]["choices"][0]["delta"]["tool_calls"]
    assert [c["index"] for c in sent_calls] == [0, 1]
    assert [{k: v for k, v in c.items() if k != "index"} for c in sent_calls] == CALLS
    assert final["choices"][0]["finish_reason"] == "tool_calls"


# --------------------------------------------------------------------------- messages


async def test_messages_nonstream_matches_the_fixture(world):
    r = await world.post("/v1/messages", W.messages(system=W.SYSTEM))
    assert r.status_code == 200
    body = r.json()
    assert_same_shape(body, load_fixture("messages_nonstream"), "message")
    assert re.fullmatch(r"\d+\.\d{6}", r.headers["x-fugal-cost-usd"])
    assert body["model"] == W.MODEL and body["stop_reason"] == "end_turn"
    assert body["content"] == [{"type": "text", "text": "".join(W.ANSWER)}]
    assert body["usage"] == {
        "input_tokens": 12,
        "output_tokens": 5,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    assert body["id"] == "msg_" + body["fugal"]["request_id"]
    # The caller's system prompt follows the house prompt in ONE system message.
    sent = world.openrouter.requests[-1].json["messages"]
    assert [m["role"] for m in sent] == ["system", "user"]
    assert sent[0]["content"].endswith(W.SYSTEM) and sent[0]["content"] != W.SYSTEM
    assert sent[1]["content"] == W.PROMPT


async def test_messages_stream_matches_the_fixture_frame_by_frame(world):
    r = await world.post("/v1/messages", W.messages(stream=True))
    assert r.status_code == 200 and b"[DONE]" not in r.content
    frames = message_frames(r.content)
    fixture = load_fixture("messages_stream")["frames"]
    kinds = align(frames, fixture)
    # start, block start, route ping, two text deltas, block stop, worker ping, delta, stop
    assert kinds == [0, 1, 2, 3, 3, 4, 5, 6, 7]
    assert len(fixture) == 8  # the fixture lists every kind of frame, nothing is extra
    assert [f["data"]["delta"]["text"] for f in frames[3:5]] == W.ANSWER
    assert frames[0]["data"]["message"]["model"] == W.MODEL  # the pick's model, not fugal/auto
    assert frames[2]["data"]["fugal"]["stage"] == "route"
    assert frames[6]["data"]["fugal"]["stage"] == "worker"
    delta = frames[7]["data"]
    assert delta["delta"]["stop_reason"] == "end_turn"
    assert delta["usage"] == {
        "input_tokens": 12,
        "output_tokens": 5,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    assert frames[0]["data"]["message"]["id"] == "msg_" + delta["fugal"]["request_id"]


async def test_messages_tool_call_turn_nonstream_and_stream(world):
    world.openrouter.chunks = ["ANSWER-CANARY on it"]
    world.openrouter.tool_calls = CALLS
    body = W.messages(tools=A_TOOLS)

    r = await world.post("/v1/messages", body)
    got = r.json()
    assert got["stop_reason"] == "tool_use"
    assert [b["type"] for b in got["content"]] == ["text", "tool_use", "tool_use"]
    assert got["content"][1] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "ls",
        "input": {"path": "/"},
    }
    plain = {**got, "content": got["content"][:1], "fugal": without_tool_calls(got["fugal"])}
    assert_same_shape(plain, load_fixture("messages_nonstream"), "message without tool blocks")
    # Anthropic tool definitions were translated to the OpenAI shape for the supplier.
    assert world.openrouter.requests[-1].json["tools"][0]["function"]["name"] == "ls"

    r = await world.post("/v1/messages", {**body, "stream": True})
    frames = message_frames(r.content)
    fixture = load_fixture("messages_stream")["frames"]
    tool_templates = [{"event": e["type"], "data": e} for e in wire_a.tool_use_events(CALLS)[:3]]
    delta = frames[-2]
    plain_delta = json.loads(json.dumps(delta))
    plain_delta["data"]["fugal"] = without_tool_calls(delta["data"]["fugal"])
    kinds = align([*frames[:-2], plain_delta, frames[-1]], fixture, extras=tool_templates)
    # ..., text, block stop, then per call: start, one input_json_delta, stop; worker ping.
    assert kinds == [0, 1, 2, 3, 4, -1, -2, 4, -1, -2, 4, 5, 6, 7]
    starts = [f["data"] for f in frames if f["event"] == "content_block_start"]
    assert [s["index"] for s in starts] == [0, 1, 2]
    assert starts[1]["content_block"] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "ls",
        "input": {},
    }
    args = [
        f["data"]["delta"]
        for f in frames
        if f["data"].get("delta", {}).get("type") == "input_json_delta"
    ]
    assert [json.loads(a["partial_json"]) for a in args] == [{"path": "/"}, {"f": "a"}]
    assert delta["data"]["delta"]["stop_reason"] == "tool_use"


# --------------------------------------------------------------------------- the rest


async def test_error_envelope_matches_the_fixture_at_every_status(world):
    fixture = load_fixture("error")
    allowed = set(re.findall(r"[a-z_]+_error|insufficient_credit|not_configured", fixture["_note"]))
    cases = [
        (await world.post("/v1/chat/completions", W.chat(), anonymous=True), 401),
        (await world.post("/v1/chat/completions", {"messages": []}), 400),
        (await world.post("/v1/auth/google", {}, anonymous=True), 503),
        (await world.post("/v1/auth/logout", {}, anonymous=True), 503),
        (await world.get("/v1/nothing-here"), 404),
        (await world.post("/v1/nothing-here", {}), 404),
        (await world.get("/v1/me"), 401),
    ]
    async with world.client() as c:
        cases.append((await c.put("/v1/models"), 405))
    for r, status in cases:
        assert r.status_code == status, r.text
        assert_same_shape(r.json(), fixture, f"error {status}")
        assert r.json()["error"]["type"] in allowed
    assert cases[0][0].json()["error"]["type"] == "authentication_error"
    assert cases[2][0].json()["error"]["type"] == "not_configured"
    assert cases[3][0].json()["error"]["type"] == "not_configured"


PUBLIC_HEALTH_KEYS = {"status", "router", "limits", "price_cap"}  # plus "served" when on
# Keys only the operator view has beyond the fixture's (the fixture is the old public body).
OPERATOR_ONLY = {
    "admission",
    "http_clients",
    "router_queue",
    "sticky_picks",
    "memory",
    "suppliers",
    "routes_out",
    "input_ratios",
    "router_scores",
    "problems",
}


async def test_the_public_health_has_exactly_the_documented_keys(world):
    """Review of b7b439c, finding G (the lead's decision): through the proxy /health holds
    only what the public site reads (docs/WEB_CONTRACT.md "Public /health"); no money or
    traffic counter. The operator view, from the box itself, keeps the full fixture."""
    await world.post("/v1/chat/completions", W.chat())
    public = {"x-forwarded-for": "203.0.113.9"}
    health = (await world.get("/health", public)).json()
    assert set(health) == PUBLIC_HEALTH_KEYS
    assert health["status"] == "ok"
    assert health["router"] == dict(world.picker.identity)
    assert set(health["limits"]) == {
        "answers_per_min",
        "answers_per_min_new_account",
        "answers_per_min_free",
        "router_seconds_per_min",
        "router_seconds_per_min_new_account",
        "queued_picks",
        "queued_picks_new_account",
        "running",
        "running_new_account",
        "default_max_tokens",
        "max_in_flight",
    }
    text = json.dumps(health)
    for word in ("spend", "queries", "budget", "journal", "free_spent", "reserved", "refused"):
        assert word not in text, word


async def test_the_operator_health_matches_the_fixture_journal_counts_included(world):
    await world.post("/v1/chat/completions", W.chat())
    health = (await world.get("/health")).json()  # from the box itself
    fixture = load_fixture("health")
    # The two open objects are compared by the keys the fixture lists; everything else,
    # the journal block included, is strict.
    router, budget = health["router"], health["budget"]
    closed = {
        **{k: v for k, v in health.items() if k not in OPERATOR_ONLY},
        "router": {},
        "budget": {k: budget[k] for k in fixture["budget"]},
    }
    assert_same_shape(closed, fixture, "health")
    assert set(fixture["budget"]) <= set(budget)
    assert router == dict(world.picker.identity)
    assert health["status"] == "ok" and health["queries"] == 1
    assert health["spend_usd"] == 0.000412 and health["ledger"] is True
    assert health["signin_required"] is True and health["public_tier"] is False
    journal = health["journal"]
    for key in ("open", "unsettled", "rejected", "unsettled_stuck"):
        assert journal[key] == 0
    assert journal["reconciler"]["runs"] == 0
    # After a reconciler pass the two nullable fields are filled in, and still fit.
    await world.gw.reconciler.run_once()
    health = (await world.get("/health")).json()
    assert health["journal"]["reconciler"]["runs"] == 1
    assert_same_shape(health["journal"], fixture["journal"], "health.journal")


async def test_me_matches_the_fixture_for_a_token_and_for_an_api_key(world):
    fixture = load_fixture("me")
    r = await world.get("/v1/me", {"authorization": "Bearer " + W.TOKEN})
    assert r.status_code == 200
    assert_same_shape(r.json(), fixture, "me")
    assert r.json()["user_id"] == W.USER
    r = await world.get("/v1/me", {"x-api-key": W.API_KEY})
    assert_same_shape(r.json(), fixture, "me by key")
    assert r.json()["user_id"] == W.KEY_USER


async def test_auth_me_matches_the_fixture(world):
    r = await world.get("/v1/auth/me")
    assert r.status_code == 200 and r.json() == load_fixture("auth_me")


async def test_models_lists_the_router_first_then_the_named_products(world):
    fixture = load_fixture("models")
    got = (await world.get("/v1/models")).json()
    assert_same_shape(got, fixture, "models")
    assert got["data"][:1] == fixture["data"][:1]
    assert [m["id"] for m in got["data"][1:]] == sorted([W.MODEL, W.OTHER_MODEL, W.SOL_PRO])
    assert all(set(m) == {"id", "object", "owned_by"} for m in got["data"][1:])
    # The pre-rename router ids are not listed (2026-12-04).
    assert not {"openfugu/auto", "fugu2"} & {m["id"] for m in got["data"]}


@pytest.mark.parametrize("path", ["/v1/route", "/route", "/v1/route/"])
async def test_route_matches_the_fixture_and_calls_only_the_picker(world, path):
    r = await world.post(path, {"query": W.PROMPT}, anonymous=True)
    assert r.status_code == 200
    body = r.json()
    assert_same_shape(body, load_fixture("route"), "route")
    assert body["worker"] == W.ENTRY and body["object"] == "fugal.route"
    assert not {"cascade", "would_verify", "verify_threshold"} & set(body)
    assert body["scores_are_odds"] is True and body["protocol"] == 4
    assert body["p_solve"] == body["ranked"][0]["p_solve"]
    assert len(body["ranked"]) == 3
    # Free: the router ranked, and nothing else happened anywhere.
    assert world.picker.calls == [("ranking", W.PROMPT)]
    assert world.openrouter.calls == 0 and world.sb.calls == [] and world.rows() == []


@pytest.mark.parametrize(
    "path", ["/v1/chat/completions", "/chat/completions", "/v1/messages", "/messages"]
)
async def test_both_path_spellings_answer(world, path):
    body = W.messages() if "messages" in path else W.chat()
    r = await world.post(path, body)
    assert r.status_code == 200
    fixture = "messages_nonstream" if "messages" in path else "chat_nonstream"
    assert_same_shape(r.json(), load_fixture(fixture), path)


async def test_fugal_auto_and_no_model_mean_the_router_picks(world):
    for model in ("fugal/auto", None, ""):
        body = W.chat()
        if model is None:
            del body["model"]
        else:
            body["model"] = model
        r = await world.post("/v1/chat/completions", body)
        assert r.status_code == 200 and r.json()["fugal"]["final_model"] == W.ENTRY
    assert len([c for c in world.picker.calls if c[0] == "pick"]) == 3


async def test_an_api_key_works_in_either_header(world):
    for headers in ({"x-api-key": W.API_KEY}, {"authorization": "Bearer " + W.API_KEY}):
        async with world.client() as c:
            r = await c.post("/v1/chat/completions", json=W.chat(), headers=headers)
        assert r.status_code == 200
        # A free router request is reserved at its entry's statistical bound (10000 tokens
        # here, above the $0.05 daily free budget): the next one fits once it has settled.
        await world.settle()
    await world.settle()
    assert {row["principal_kind"] for row in world.rows()} == {"api_key"}
    # The key's last-used stamp was written (best effort, in the background).
    assert world.sb.keys["key-0001"].last_used_at is not None
