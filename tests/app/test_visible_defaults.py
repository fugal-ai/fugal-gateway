"""What the gateway does to a request is visible (2026-12-04).

- A named model sent without ``max_tokens`` gets its whole ceiling, fitted down to the
  balance and never below 4096 (``ask.DEFAULT_MAX_TOKENS``; 2026-12-13, before which it was
  sent 4096). The answer's ``fugal`` object says so (``max_tokens_applied``), the public
  ``/health`` publishes the floor (``limits.default_max_tokens``), and an answer cut there
  ends with the standard length reason (chat ``length``, messages ``max_tokens``).
- A router request keeps the contract's rule (docs/CONTRACTS.md section 2b): image and
  document content the router's call cannot carry is dropped, the request answered, and
  ``fugal.ignored_params`` names it. These tests pin today's behaviour, which the contract
  owner is asked to change (docs/WEB_CONTRACT.md, "Generation parameters").
"""

from __future__ import annotations

import pytest

from fugal_gateway.handlers.ask import DEFAULT_MAX_TOKENS

from . import world as W
from .helpers import chat_frames, message_frames

PNG = "iVBORw0KGgo="


def named_chat(**kw):
    return W.chat(model=W.MODEL, **kw)


@pytest.mark.parametrize("stream", [False, True])
async def test_a_named_model_without_max_tokens_says_what_it_was_sent(world, stream):
    world.paid()
    world.openrouter.finish_reason = "length"  # the answer ran into the cap
    r = await world.post("/v1/chat/completions", named_chat(stream=stream))
    assert r.status_code == 200
    assert DEFAULT_MAX_TOKENS == 4096  # the floor; a funded account gets the ceiling
    assert world.openrouter.requests[-1].json["max_tokens"] == 32_000
    if stream:
        final = chat_frames(r.content)[-1]
        meta, reason = final["fugal"]["meta"], final["choices"][0]["finish_reason"]
    else:
        meta, reason = r.json()["fugal"], r.json()["choices"][0]["finish_reason"]
    assert meta["max_tokens_applied"] == 32_000
    assert reason == "length"  # the standard reason: clients can tell it was cut


@pytest.mark.parametrize("stream", [False, True])
async def test_the_messages_endpoint_says_it_too(world, stream):
    world.paid()
    world.openrouter.finish_reason = "length"
    body = W.messages(model=W.MODEL, stream=stream)
    del body["max_tokens"]
    r = await world.post("/v1/messages", body)
    assert r.status_code == 200
    assert world.openrouter.requests[-1].json["max_tokens"] == 32_000
    if stream:
        delta = message_frames(r.content)[-2]["data"]
        meta, reason = delta["fugal"], delta["delta"]["stop_reason"]
    else:
        meta, reason = r.json()["fugal"], r.json()["stop_reason"]
    assert meta["max_tokens_applied"] == 32_000 and reason == "max_tokens"


async def test_a_buyers_own_max_tokens_is_not_flagged(world):
    world.paid()
    r = await world.post("/v1/chat/completions", named_chat(max_tokens=100))
    assert world.openrouter.requests[-1].json["max_tokens"] == 100
    assert "max_tokens_applied" not in r.json()["fugal"]


async def test_a_value_above_the_models_ceiling_is_flagged_with_what_was_sent(world):
    world.paid()
    r = await world.post("/v1/chat/completions", named_chat(max_tokens=10_000_000))
    sent = world.openrouter.requests[-1].json["max_tokens"]
    assert sent < 10_000_000 and r.json()["fugal"]["max_tokens_applied"] == sent


async def test_a_router_answer_is_not_flagged(world):
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200 and "max_tokens_applied" not in r.json()["fugal"]


async def test_public_health_publishes_the_default(world):
    r = await world.get("/health", {"x-forwarded-for": "203.0.113.9"})
    assert r.json()["limits"]["default_max_tokens"] == 4096


# --------------------------------------------------------------------------- router + images


def image_chat(**kw):
    return W.chat(
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": W.PROMPT},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + PNG}},
                ],
            }
        ],
        **kw,
    )


@pytest.mark.parametrize("tools", [False, True])
async def test_an_image_sent_to_the_router_is_refused_with_or_without_tools(world, tools):
    # Since 2026-12-05 (owner decision; it was dropped without tools and forwarded with
    # them): no path forwards or silently drops it (test_router_media.py has every shape).
    tool = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
    body = image_chat(tools=[tool]) if tools else image_chat()
    r = await world.post("/v1/chat/completions", body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "router_needs_named_model"
    assert world.openrouter.calls == 0


async def test_an_image_block_on_messages_to_the_router_is_refused(world):
    body = W.messages()
    body["messages"][0]["content"].append(
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}
    )
    r = await world.post("/v1/messages", body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "router_needs_named_model"
    assert world.openrouter.calls == 0
