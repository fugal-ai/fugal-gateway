"""What a named model's request may carry (2026-12-05, review of ce72337, item A).

Text parts, image parts (each counted at the model's maximum), tool calls and tool results
(text or images inside them, counted the same way) and thinking history reach a named
model. Any other content part or block (file, document, video, audio, an unknown type, a
part without a type) is refused 400 ``unsupported_content`` naming the type, before any
reservation or call, on both endpoints and every route. Before this, a file part reached
the aggregator unbounded: a $0.05 never-bought account went to -$0.35."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.catalog import make_price_row
from fugal_gateway.suppliers.carry import image_tokens_per
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .test_never_purchased import reservations, starter
from .test_prompt_caching import MARKET, caching_model, direct

CHAT_PARTS = {
    "file": {"type": "file", "file": {"filename": "a.pdf", "file_data": "https://e.test/a.pdf"}},
    "input_file": {"type": "input_file", "file_id": "file_abc"},
    "video_url": {"type": "video_url", "video_url": {"url": "https://e.test/v.mp4"}},
    "input_audio": {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}},
    "document": {"type": "document", "source": {"type": "url", "url": "https://e.test/a.pdf"}},
    "hologram": {"type": "hologram", "data": "x"},
    "untyped": {"data": "x"},
}
MESSAGES_BLOCKS = {
    "document": {
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="},
    },
    "search_result": {"type": "search_result", "source": "s", "title": "t", "content": []},
    "container_upload": {"type": "container_upload", "file_id": "file_abc"},
    "untyped": {"text": "x"},
}


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    yield w
    await w.aclose()


def chat_body(part, stream: bool, nested: bool = False) -> dict:
    if nested:
        # Inside a tool result: an assistant call, then the tool's message carrying it.
        messages = [
            {"role": "user", "content": "look"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": [part]},
        ]
    else:
        messages = [{"role": "user", "content": [{"type": "text", "text": "summarise"}, part]}]
    return {"model": W.MODEL, "max_tokens": 16, "stream": stream, "messages": messages}


def messages_body(block, stream: bool, nested: bool = False) -> dict:
    if nested:
        messages = [
            {"role": "user", "content": "look"},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t1", "name": "f", "input": {}}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [block]}],
            },
        ]
    else:
        messages = [{"role": "user", "content": [{"type": "text", "text": "summarise"}, block]}]
    return {"model": W.MODEL, "max_tokens": 16, "stream": stream, "messages": messages}


def assert_refused(world, r, kind: str, credit: int) -> None:
    assert r.status_code == 400, r.text
    assert_same_shape(r.json(), load_fixture("error_unsupported_content"), "400")
    err = r.json()["error"]
    assert (err["type"], err["code"]) == ("invalid_request_error", "unsupported_content")
    assert r.headers["x-fugal-error-code"] == "unsupported_content"
    assert f"type {kind}" in err["message"] and W.MODEL in err["message"]
    assert world.openrouter.calls == 0 and world.cheaper.calls == 0
    assert world.sb.balance(W.USER) == credit and world.rows() == []


@pytest.mark.parametrize("nested", [False])  # in the FINAL user turn (history: below)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bought", [False, True])
@pytest.mark.parametrize("kind", sorted(CHAT_PARTS))
async def test_chat_refuses_every_part_it_cannot_bound(world, kind, bought, stream, nested):
    starter(world, 50_000, bought=bought)
    r = await world.post("/v1/chat/completions", chat_body(CHAT_PARTS[kind], stream, nested))
    assert_refused(world, r, kind, 50_000)


@pytest.mark.parametrize("nested", [False])  # in the FINAL user turn (history: below)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bought", [False, True])
@pytest.mark.parametrize("kind", sorted(MESSAGES_BLOCKS))
async def test_messages_refuses_every_block_it_cannot_bound(world, kind, bought, stream, nested):
    starter(world, 50_000, bought=bought)
    r = await world.post("/v1/messages", messages_body(MESSAGES_BLOCKS[kind], stream, nested))
    assert_refused(world, r, kind, 50_000)


async def test_the_reviewers_probe_a_file_part_never_reaches_a_supplier(world):
    """A $0.05 never-bought account sends a PDF by URL; the supplier would honestly report
    200,000 input tokens. Before: served, reserved about $0.00095, balance -$0.3501."""
    retail = make_price_row("retail/x", 2_000_000, 10_000_000)
    caching_model(world, "automatic", retail=retail)
    starter(world, 50_000, bought=False)
    world.openrouter.usage = {"prompt_tokens": 200_000, "completion_tokens": 10}
    r = await world.post("/v1/chat/completions", chat_body(CHAT_PARTS["file"], False), direct())
    assert_refused(world, r, "file", 50_000)


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
async def test_text_images_tools_and_thinking_still_pass(world, monkeypatch, path):
    seen = reservations(monkeypatch)
    starter(world, 1_000_000, bought=False)
    if path == "/v1/chat/completions":
        image = {"type": "image_url", "image_url": {"url": "https://e.test/i.png"}}
        body = chat_body(image, False)
    else:
        image = {"type": "image", "source": {"type": "url", "url": "https://e.test/i.png"}}
        body = messages_body(image, False)
        body["messages"].insert(
            0, {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm"}]}
        )
        body["messages"].insert(0, {"role": "user", "content": "before"})
    r = await world.post(path, body, direct())
    assert r.status_code == 200, r.text
    assert seen[-1].reserved_input_tokens >= image_tokens_per(W.MODEL, None)


async def test_an_image_inside_a_tool_result_is_counted(world, monkeypatch):
    """An image nested in a tool result's own content is counted at the maximum, as a
    top-level one is (``media_counts`` reads every depth)."""
    seen = reservations(monkeypatch)
    starter(world, 1_000_000, bought=True)
    image = {"type": "image_url", "image_url": {"url": "https://e.test/i.png"}}
    text = {"type": "text", "text": "x"}
    reserved = []
    for inner in (text, image):
        part = {"type": "tool_result", "tool_use_id": "t1", "content": [inner]}
        r = await world.post("/v1/chat/completions", chat_body(part, False), direct())
        assert r.status_code == 200, r.text
        reserved.append(seen[-1].reserved_input_tokens)
    assert reserved[1] - reserved[0] >= image_tokens_per(W.MODEL, None) - 64


# History and tool results (2026-12-05, review of ba2fb42): what a named model is not sent
# is replaced by a placeholder there, so a session goes on; images in an Anthropic tool
# result are carried (moved to a user message right after the tool messages), counted.


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bought", [False, True])
@pytest.mark.parametrize("kind", sorted(CHAT_PARTS))
async def test_chat_a_part_in_a_tool_result_becomes_a_placeholder(world, kind, bought, stream):
    starter(world, 1_000_000, bought=bought)
    r = await world.post("/v1/chat/completions", chat_body(CHAT_PARTS[kind], stream, True))
    assert r.status_code == 200, r.text
    tool = world.openrouter.requests[-1].json["messages"][-1]
    assert tool["role"] == "tool" and "Fugal does not pass" in json.dumps(tool)
    assert CHAT_PARTS[kind] not in tool["content"]
    if not stream:
        assert f"{kind} in tool_result" in r.json()["fugal"]["ignored_params"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bought", [False, True])
@pytest.mark.parametrize("kind", sorted(MESSAGES_BLOCKS))
async def test_messages_a_block_in_a_tool_result_becomes_a_placeholder(world, kind, bought, stream):
    starter(world, 1_000_000, bought=bought)
    r = await world.post("/v1/messages", messages_body(MESSAGES_BLOCKS[kind], stream, True))
    assert r.status_code == 200, r.text
    sent = json.dumps(world.openrouter.requests[-1].json["messages"])
    assert "Fugal does not pass" in sent and "JVBERi0=" not in sent


@pytest.mark.parametrize("stream", [False, True])
async def test_messages_images_inside_a_tool_result_are_carried_and_counted(
    world, monkeypatch, stream
):
    seen = reservations(monkeypatch)
    starter(world, 1_000_000, bought=False)
    image = {"type": "image", "source": {"type": "url", "url": "https://e.test/i.png"}}
    r = await world.post("/v1/messages", messages_body(image, stream, nested=True), direct())
    assert r.status_code == 200, r.text
    sent = world.openrouter.requests[-1].json["messages"]
    roles = [m["role"] for m in sent]
    assert roles[-2:] == ["tool", "user"]
    assert "follow in the next message" in json.dumps(sent[-2])
    assert {"type": "image_url", "image_url": {"url": "https://e.test/i.png"}} in sent[-1][
        "content"
    ]
    assert seen[-1].reserved_input_tokens >= image_tokens_per(W.MODEL, None)
