"""Claude Code sessions that read an image or a PDF keep working (2026-12-05, review of
ba2fb42, the launch blocker).

Claude Code's Read tool returns an image as an ``image`` block, and a PDF as a
``document`` block, inside a ``tool_result``; that block stays in the history of every
later turn. Images there are carried (moved to a user message right after the tool
messages, counted at the per-image maximum); a document there becomes a short placeholder
and is listed in ``fugal.ignored_params``. A pasted image in the final turn is carried as
before. Every turn of these sessions is served, on the aggregator, the reseller and a
marketplace, for a never-bought account and a purchaser."""

from __future__ import annotations

import dataclasses
import json

import pytest

from fugal_gateway.contracts.types import SupplierClass

from . import world as W
from .test_never_purchased import starter

# The shape Claude Code sends to a gateway (its system prompt as marked blocks, its client
# tools with cache_control, thinking on, streamed, metadata): the Messages API shape it
# forwards unchanged (code.claude.com/docs/en/llm-gateway-protocol, "Feature pass-through",
# read 2026-12-05). Its Read tool's results (an image or a document block inside a
# tool_result) are the reviewer's shapes.
TOOLS = [
    {
        "name": "Read",
        "description": "Reads a file",
        "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}},
    },
    {
        "name": "Bash",
        "description": "Runs a command",
        "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
        "cache_control": {"type": "ephemeral"},
    },
]
PNG = {
    "type": "image",
    "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
}
PDF = {
    "type": "document",
    "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQK"},
}
READ = {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "a"}}


def body(messages: list) -> dict:
    return {
        "model": W.MODEL,
        "max_tokens": 8_192,
        "stream": True,
        "system": [
            {"type": "text", "text": "You are Claude Code.", "cache_control": {"type": "ephemeral"}}
        ],
        "tools": TOOLS,
        "thinking": {"type": "enabled", "budget_tokens": 4_096},
        "metadata": {"user_id": "u"},
        "messages": messages,
    }


def session(read_block: dict) -> list[list]:
    """The message lists of four consecutive requests after a Read returned ``read_block``."""
    history = [
        {"role": "user", "content": "look at the file"},
        {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": "read it", "signature": "s"}, READ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": [read_block]}],
        },
    ]
    out = [list(history)]
    for q in ("what does it say?", "and the second part?", "thanks"):
        history += [
            {"role": "assistant", "content": [{"type": "text", "text": "noted"}]},
            {"role": "user", "content": [{"type": "text", "text": q}]},
        ]
        out.append(list(history))
    return out


ROUTES = ["aggregator", "reseller", "marketplace"]


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    yield w
    await w.aclose()


def route(world, kind: str) -> tuple[dict, object]:
    """The header that sends the request to ``kind``, and the fake that serves it."""
    if kind == "aggregator":
        return {}, world.openrouter
    if kind == "marketplace":
        s = world.gw.suppliers["cheaper"]
        s.cls = SupplierClass.MARKETPLACE
        s._routes = tuple(dataclasses.replace(r, cls=SupplierClass.MARKETPLACE) for r in s._routes)
    return {"x-test-all-suppliers": "1"}, world.cheaper


@pytest.mark.parametrize("bought", [False, True])
@pytest.mark.parametrize("kind", ROUTES)
async def test_a_read_image_then_three_more_turns(world, kind, bought):
    starter(world, 50_000_000, bought=bought)
    headers, up = route(world, kind)
    for messages in session(PNG):
        r = await world.post("/v1/messages", body(messages), headers)
        assert r.status_code == 200 and "error" not in r.text, r.text
        sent = up.requests[-1].json["messages"]
        tool = next(i for i, m in enumerate(sent) if m["role"] == "tool")
        assert "follow in the next message" in json.dumps(sent[tool])
        assert sent[tool + 1]["role"] == "user"
        assert any(p.get("type") == "image_url" for p in sent[tool + 1]["content"])
    assert world.sb.balance(W.USER) >= 0


@pytest.mark.parametrize("bought", [False, True])
@pytest.mark.parametrize("kind", ROUTES)
async def test_a_read_pdf_then_three_more_turns(world, kind, bought):
    starter(world, 50_000_000, bought=bought)
    headers, up = route(world, kind)
    for messages in session(PDF):
        r = await world.post("/v1/messages", body(messages), headers)
        assert r.status_code == 200 and "error" not in r.text, r.text
        sent = json.dumps(up.requests[-1].json["messages"])
        assert "Fugal does not pass documents" in sent and "JVBERi0xLjQK" not in sent
    non_streamed = await world.post(
        "/v1/messages", {**body(session(PDF)[-1]), "stream": False}, headers
    )
    assert "document in tool_result" in non_streamed.json()["fugal"]["ignored_params"]


@pytest.mark.parametrize("bought", [False, True])
@pytest.mark.parametrize("kind", ROUTES)
async def test_a_pasted_image_is_carried(world, kind, bought):
    starter(world, 50_000_000, bought=bought)
    headers, up = route(world, kind)
    pasted = [{"role": "user", "content": [PNG, {"type": "text", "text": "what is this"}]}]
    r = await world.post("/v1/messages", body(pasted), headers)
    assert r.status_code == 200 and "error" not in r.text, r.text
    assert any(
        p.get("type") == "image_url" for p in up.requests[-1].json["messages"][-1]["content"]
    )


async def test_a_pdf_in_the_final_turn_is_still_refused(world):
    """The buyer is asking about it now: dropping it would answer a different question."""
    starter(world, 50_000_000, bought=True)
    final = [{"role": "user", "content": [PDF, {"type": "text", "text": "summarise"}]}]
    r = await world.post("/v1/messages", {**body(final), "stream": False})
    assert r.status_code == 400 and r.json()["error"]["code"] == "unsupported_content"


async def test_a_pdf_pasted_earlier_in_the_history_becomes_a_placeholder(world):
    starter(world, 50_000_000, bought=True)
    history = [
        {"role": "user", "content": [PDF, {"type": "text", "text": "summarise"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "I cannot read it"}]},
        {"role": "user", "content": [{"type": "text", "text": "ok, then hello"}]},
    ]
    r = await world.post("/v1/messages", {**body(history), "stream": False}, {})
    assert r.status_code == 200, r.text
    assert "document in history" in r.json()["fugal"]["ignored_params"]


# /v1/chat/completions (Cursor, Cline, OpenCode): the same rule.


@pytest.mark.parametrize(
    "part",
    [
        {
            "type": "file",
            "file": {"filename": "a.pdf", "file_data": "data:application/pdf;base64,JVBE"},
        },
        {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}},
        {"type": "video_url", "video_url": {"url": "https://e.test/v.mp4"}},
    ],
)
async def test_chat_media_in_history_is_a_placeholder_and_in_the_final_turn_a_400(world, part):
    starter(world, 50_000_000, bought=False)
    first = {"role": "user", "content": [part, {"type": "text", "text": "what is this?"}]}
    r = await world.post("/v1/chat/completions", {"model": W.MODEL, "messages": [first]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "unsupported_content"
    later = [
        first,
        {"role": "assistant", "content": "I cannot see it."},
        {"role": "user", "content": "fine, hello then"},
    ]
    r = await world.post("/v1/chat/completions", {"model": W.MODEL, "messages": later})
    assert r.status_code == 200, r.text
    assert f"{part['type']} in history" in r.json()["fugal"]["ignored_params"]


# The same sessions on fugal/auto (review of 2dae554): the router answers text only, but a
# non-text part in history or a tool result becomes a placeholder in its view, so the
# session goes on; asking about an image in the final turn is still refused.


@pytest.mark.parametrize("bought", [False, True])
@pytest.mark.parametrize("read", ["image", "pdf"])
async def test_on_the_router_a_read_then_three_more_turns(world, read, bought):
    starter(world, 50_000_000, bought=bought)
    for messages in session(PNG if read == "image" else PDF):
        b = {**body(messages), "model": "fugal/auto"}
        r = await world.post("/v1/messages", b)
        assert r.status_code == 200 and "error" not in r.text, r.text
        sent = json.dumps(world.openrouter.requests[-1].json["messages"])
        assert "iVBORw0KGgo=" not in sent and "JVBERi0xLjQK" not in sent
    assert world.sb.balance(W.USER) >= 0


async def test_on_the_router_a_pasted_image_is_still_refused(world):
    starter(world, 50_000_000, bought=True)
    pasted = [{"role": "user", "content": [PNG, {"type": "text", "text": "what is this"}]}]
    r = await world.post("/v1/messages", {**body(pasted), "model": "fugal/auto", "stream": False})
    assert r.status_code == 400 and r.json()["error"]["code"] == "router_needs_named_model"
