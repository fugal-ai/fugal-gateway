"""No prompt-cache marker ever reaches a miner's provider (2026-12-20, owner decision,
tokenomics v8 follow-up). A named model's request has a marker mode (``"keep"`` or
``"strip"``) and the relay removed its markers already; a router pick's has none (None:
"sent as built"), and a pick with tools carries the buyer's messages and tool definitions
verbatim, markers included. The relay now strips them on every request
(``MinerRelaySupplier._shape``), so a miner's provider is never asked for a cache write:
the premise of the miner cache-write rule (``registry.offers.evaluate``)."""

from __future__ import annotations

import dataclasses
import json

import pytest

from tests.suppliers.test_miner_relay import two_provider_setup
from tests.suppliers.test_miner_relay_helpers import collect
from tests.suppliers.test_miner_relay_helpers import request as openai_request
from tests.suppliers.test_miner_relay_wire_anthropic import World, request

MARK = {"type": "ephemeral"}
MARK_1H = {"type": "ephemeral", "ttl": "1h"}
TOOLS = [
    {
        "type": "function",
        "function": {"name": "f", "parameters": {"type": "object"}},
        "cache_control": MARK,
    }
]


def marked_messages():
    """A marker everywhere one can sit: the system prompt, a user part, an assistant
    content part (beside a tool call) and a tool result's part."""
    return [
        {"role": "system", "content": [{"type": "text", "text": "sys", "cache_control": MARK}]},
        {"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": MARK_1H}]},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "calling", "cache_control": MARK}],
            "tool_calls": [
                {"id": "toolu_0", "type": "function", "function": {"name": "f", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "toolu_0",
            "content": [{"type": "text", "text": "tool-out", "cache_control": MARK_1H}],
        },
    ]


MODES = [None, "keep", "strip"]  # None: a router pick; "keep" / "strip": a named model


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("stream", [True, False])
async def test_no_marker_reaches_an_anthropic_provider(tmp_path, mode, tools, stream):
    world = World(tmp_path)
    req = request(
        stream=stream,
        messages=marked_messages(),
        tools=TOOLS if tools else None,
        cache_control=mode,
        extra={"cache_control": MARK},  # Anthropic's top-level switch: dropped as before
    )
    await collect(world.supplier, world.route(), req)
    (sent,) = world.upstream.requests
    assert "cache_control" not in json.dumps(sent.json)
    assert "sys" in json.dumps(sent.json["system"])  # the content itself is carried
    carried = json.dumps(sent.json["messages"])
    assert all(text in carried for text in ("hi", "calling", "tool-out", "toolu_0"))
    if tools:
        # The definition exactly, its marker gone.
        assert sent.json["tools"] == [{"name": "f", "input_schema": {"type": "object"}}]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("stream", [True, False])
async def test_no_marker_reaches_an_openai_provider(tmp_path, mode, tools, stream):
    supplier, relay, _health, routes = two_provider_setup(tmp_path)
    req = dataclasses.replace(
        openai_request(),
        stream=stream,
        messages=marked_messages(),
        tools=TOOLS if tools else None,
        cache_control=mode,
    )
    await collect(supplier, routes["openai"], req)
    sent = relay.upstreams["openai"].requests[-1].json
    assert "cache_control" not in json.dumps(sent)
    carried = json.dumps(sent["messages"])
    assert all(text in carried for text in ("hi", "calling", "tool-out", "toolu_0"))
    if tools:
        assert sent["tools"] == [
            {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
        ]
