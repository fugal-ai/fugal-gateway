"""Prompt-cache markers through the wires (2026-12-05; docs/WEB_CONTRACT.md "Prompt caching").

Shapes: Anthropic's Messages API (https://platform.claude.com/docs/en/build-with-claude/
prompt-caching, read 2026-12-04) and OpenRouter's chat completions (cache_control on content
parts; usage prompt_tokens_details.cached_tokens / cache_write_tokens: https://openrouter.ai/
docs/features/prompt-caching and the API reference, read 2026-12-04)."""

from __future__ import annotations

import json

from fugal_gateway.contracts.types import UpstreamRequest
from fugal_gateway.suppliers.base import usage_tokens
from fugal_gateway.suppliers.caching import KEEP, STRIP, for_adapter
from fugal_gateway.wire.anthropic import anthropic_request_body
from fugal_gateway.wire.outbound_anthropic import AnthropicReader, messages_body

MARK = {"type": "ephemeral", "ttl": "1h"}


def req(messages, **kw):
    return UpstreamRequest(model="m", messages=messages, max_tokens=10, **kw)


def test_a_marked_messages_request_keeps_its_markers_for_a_named_model_only():
    raw = {
        "model": "x",
        "system": [{"type": "text", "text": "rules", "cache_control": MARK}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "q", "cache_control": MARK}]}
        ],
    }
    body = anthropic_request_body(raw)
    assert body["messages"] == [{"role": "user", "content": "q"}]  # the router's: text
    assert body["_named_messages"][0]["content"][0]["cache_control"] == MARK
    assert body["_named_system"] == [{"type": "text", "text": "rules", "cache_control": MARK}]


def test_keep_strip_and_none():
    marked = [{"role": "user", "content": [{"type": "text", "text": "q", "cache_control": MARK}]}]
    top = {"cache_control": {"type": "ephemeral"}, "stop": ["x"]}
    as_is = req(marked, extra=top)
    assert for_adapter(as_is, False) is as_is  # None: a router pick, unchanged
    keep = req(marked, extra=top, cache_control=KEEP)
    assert for_adapter(keep, True) is keep
    dropped = for_adapter(keep, False)
    assert "cache_control" not in json.dumps(dropped.messages)
    assert dropped.extra == {"stop": ["x"]}
    assert "cache_control" not in json.dumps(
        for_adapter(req(marked, cache_control=STRIP), True).messages
    )
    assert keep.messages[0]["content"][0]["cache_control"] == MARK  # the input is unchanged


def test_the_native_anthropic_wire_carries_every_marker():
    messages = [
        {"role": "system", "content": [{"type": "text", "text": "rules", "cache_control": MARK}]},
        {"role": "user", "content": [{"type": "text", "text": "q", "cache_control": MARK}]},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "t1",
            "content": [{"type": "text", "text": "out", "cache_control": MARK}],
        },
    ]
    body = messages_body("claude", req(messages, extra={"cache_control": {"type": "ephemeral"}}))
    assert body["system"] == [{"type": "text", "text": "rules", "cache_control": MARK}]
    assert body["messages"][0]["content"] == [{"type": "text", "text": "q", "cache_control": MARK}]
    result = body["messages"][2]["content"][0]
    assert result["content"] == [{"type": "text", "text": "out", "cache_control": MARK}]
    assert body["cache_control"] == {"type": "ephemeral"}
    # Unmarked, the shapes are as before: a string system, a string user turn.
    plain = messages_body(
        "claude", req([{"role": "system", "content": "s"}, {"role": "user", "content": "q"}])
    )
    assert plain["system"] == "s" and plain["messages"][0]["content"] == "q"


def test_cache_writes_are_read_from_each_usage_shape():
    openrouter = {
        "usage": {
            "prompt_tokens": 10_000,
            "completion_tokens": 5,
            "prompt_tokens_details": {"cached_tokens": 6_000, "cache_write_tokens": 3_000},
        }
    }
    u = usage_tokens(openrouter)
    assert (u.input_tokens, u.cached_tokens, u.cache_write_tokens) == (10_000, 6_000, 3_000)
    anthropic_style = {
        "usage": {
            "prompt_tokens": 500,
            "completion_tokens": 1,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 300,
            "cache_creation": {"ephemeral_1h_input_tokens": 200},
        }
    }
    u = usage_tokens(anthropic_style)
    assert (u.cached_tokens, u.cache_write_tokens, u.cache_write_1h_tokens) == (100, 300, 200)
    # Writes beyond what is left of the prompt: the prompt excluded them (review item 5).
    over = {
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 1,
            "prompt_tokens_details": {"cached_tokens": 80, "cache_write_tokens": 90},
        }
    }
    assert (usage_tokens(over).input_tokens, usage_tokens(over).cache_write_tokens) == (190, 90)
    r = AnthropicReader()
    r.event(
        json.dumps(
            {
                "type": "message_start",
                "message": {
                    "model": "c",
                    "usage": {
                        "input_tokens": 2048,
                        "cache_read_input_tokens": 1800,
                        "cache_creation_input_tokens": 248,
                        "output_tokens": 1,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 148,
                            "ephemeral_1h_input_tokens": 100,
                        },
                    },
                },
            }
        ).encode()
    )
    u = r.usage()
    assert (u.input_tokens, u.cached_tokens, u.cache_write_tokens, u.cache_write_1h_tokens) == (
        2048 + 1800 + 248,
        1800,
        248,
        100,
    )


def test_both_prompt_count_conventions_are_billed_on_the_whole_input():
    """Review of 89ca858, item 5: a supplier whose prompt_tokens excludes its cache writes
    (10,000 written, a 3-token tail) is read as 10,003 input tokens, not clamped to 3; the
    inclusive convention (prompt 10,003) reads the same."""
    exclusive = {
        "usage": {
            "prompt_tokens": 3,
            "completion_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 10_000},
        }
    }
    inclusive = {
        "usage": {
            "prompt_tokens": 10_003,
            "completion_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 10_000},
        }
    }
    for frame in (exclusive, inclusive):
        u = usage_tokens(frame)
        assert (u.input_tokens, u.cache_write_tokens, u.uncached_tokens) == (10_003, 10_000, 3)


def test_stripping_touches_only_real_marker_positions():
    """Review item 9: a JSON-schema property NAMED cache_control is a schema, not a marker."""
    schema = {
        "type": "object",
        "properties": {"cache_control": {"type": "object", "properties": {}}},
    }
    tool = {
        "type": "function",
        "function": {"name": "f", "parameters": schema},
        "cache_control": {"type": "ephemeral"},
    }
    m = {"role": "user", "content": [{"type": "text", "text": "q", "cache_control": MARK}]}
    out = for_adapter(req([m], tools=[tool], cache_control=STRIP), True)
    assert out.tools[0] == {"type": "function", "function": {"name": "f", "parameters": schema}}
    assert out.messages[0]["content"] == [{"type": "text", "text": "q"}]


def test_a_marker_on_a_tool_definition_counts_as_asking_for_caching():
    from fugal_gateway.handlers.ask import read_ask

    tool = {"type": "function", "function": {"name": "f"}, "cache_control": {"type": "ephemeral"}}
    body = {"model": "m", "messages": [{"role": "user", "content": "q"}], "tools": [tool]}
    assert read_ask(body, anthropic=False).cache_markers
    schema_named = {
        "type": "function",
        "function": {"name": "f", "parameters": {"properties": {"cache_control": {"ttl": "1h"}}}},
    }
    plain = {**body, "tools": [schema_named]}
    ask = read_ask(plain, anthropic=False)
    assert not ask.cache_markers and not ask.cache_any_1h


def test_cache_reads_reported_anthropic_style_are_counted():
    """Review of 571799e, item 5: reads excluded from prompt_tokens (Anthropic style) are
    added to it; the inclusive convention reads the same."""
    exclusive = {
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 5,
            "cache_read_input_tokens": 9_000,
        }
    }
    inclusive = {
        "usage": {
            "prompt_tokens": 9_100,
            "completion_tokens": 5,
            "prompt_tokens_details": {"cached_tokens": 9_000},
        }
    }
    for frame in (exclusive, inclusive):
        u = usage_tokens(frame)
        assert (u.input_tokens, u.cached_tokens, u.uncached_tokens) == (9_100, 9_000, 100)
    both = {
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 400,
        }
    }
    u = usage_tokens(both)
    assert (u.input_tokens, u.cached_tokens, u.cache_write_tokens) == (1_310, 900, 400)
