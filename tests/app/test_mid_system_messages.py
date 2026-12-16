"""Mid-conversation system messages are carried, not dropped (2026-12-05, review of
2dae554, item 3).

Claude Code sends some reminder and attachment text as ``role: "system"`` entries inside
``messages`` (code.claude.com/docs/en/llm-gateway-protocol, "Feature pass-through", read
2026-12-05: for Claude Opus 4.8, later models and unrecognized model ids); the Messages API
types them as ``SystemMessageParam`` (platform.claude.com/docs/en/api/messages). A named
model's request carries them IN PLACE as system messages (counted like any text); a
supplier's native Anthropic or Gemini wire folds them into its system prompt, as those
wires already do with every system message."""

from __future__ import annotations

import pytest

from . import world as W
from .test_never_purchased import reservations, starter
from .test_prompt_caching import caching_model, direct

REMINDER = "<system-reminder>The user changed a file.</system-reminder>"


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    starter(w, 50_000_000, bought=True)
    yield w
    await w.aclose()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("marked", [False, True])
async def test_messages_carries_a_mid_conversation_system_message_in_place(world, stream, marked):
    if marked:
        caching_model(world, "explicit")  # a model that takes cache_control markers
    content = (
        [{"type": "text", "text": REMINDER, "cache_control": {"type": "ephemeral"}}]
        if marked
        else REMINDER
    )
    body = {
        "model": W.MODEL,
        "max_tokens": 64,
        "stream": stream,
        "system": "You are Claude Code.",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
            {"role": "system", "content": content},
            {"role": "user", "content": "go on"},
        ],
    }
    r = await world.post("/v1/messages", body, direct())
    assert r.status_code == 200 and "error" not in r.text, r.text
    sent = world.openrouter.requests[-1].json["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "system", "user"]
    assert sent[0]["content"] == "You are Claude Code."
    if marked:
        assert sent[3]["content"] == content
    else:
        assert sent[3]["content"] == REMINDER


async def test_chat_carries_a_mid_conversation_system_message_in_place(world):
    body = {
        "model": W.MODEL,
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "system", "content": REMINDER},
            {"role": "user", "content": "go on"},
        ],
    }
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 200, r.text
    sent = world.openrouter.requests[-1].json["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "system", "user"]
    assert sent[0]["content"] == "be brief" and sent[3]["content"] == REMINDER


async def test_a_reminder_is_counted_in_the_reservation(world, monkeypatch):
    seen = reservations(monkeypatch)
    base = {
        "model": W.MODEL,
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
            {"role": "user", "content": "go on"},
        ],
    }
    await world.post("/v1/messages", base, direct())
    plain = seen[-1].reserved_input_tokens
    big = {
        **base,
        "messages": [
            *base["messages"][:2],
            {"role": "system", "content": "r" * 20_000},
            base["messages"][2],
        ],
    }
    await world.post("/v1/messages", big, direct())
    assert seen[-1].reserved_input_tokens - plain >= 10_000


async def test_the_router_request_is_unchanged(world):
    """fugal/auto: the pick's request is built as before (its golden bytes)."""
    body = {
        "model": "fugal/auto",
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
            {"role": "system", "content": REMINDER},
            {"role": "user", "content": "go on"},
        ],
    }
    r = await world.post("/v1/messages", body)
    assert r.status_code == 200, r.text
    sent = world.openrouter.requests[-1].json["messages"]
    assert REMINDER not in str(sent)
