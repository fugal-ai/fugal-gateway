"""A conversation stays on its route (2026-12-13, owner plan phase 3): each answer binds the
conversation's key (a hash of what stays the same every turn, never content) to the route
that served it, with how warm its prompt cache was; later turns of the same conversation
find it, another conversation does not."""

from __future__ import annotations

from . import world as W


def turn(*texts: str, **kw):
    msgs = []
    for i, t in enumerate(texts):
        msgs.append({"role": "user" if i % 2 == 0 else "assistant", "content": t})
    return {"model": W.MODEL, "messages": msgs, "max_tokens": 64, **kw}


def bindings(world) -> dict[str, str]:
    return {k: v[0] for k, v in world.gw.health._affinity.items()}


async def test_every_turn_of_a_conversation_binds_the_same_key_to_its_route(world):
    world.paid()
    r = await world.post("/v1/chat/completions", turn("first question"))
    assert r.status_code == 200, r.text
    first = bindings(world)
    assert len(first) == 1
    (key,) = first
    assert key.startswith("conv-") and "first question" not in key
    r = await world.post("/v1/chat/completions", turn("first question", "an answer", "a follow-up"))
    assert r.status_code == 200, r.text
    assert set(bindings(world)) == {key}  # the same conversation, the same key
    r = await world.post("/v1/chat/completions", turn("another conversation"))
    assert r.status_code == 200, r.text
    assert len(bindings(world)) == 2


async def test_a_buyers_prompt_cache_key_names_the_conversation(world):
    world.paid()
    for text in ("one", "two"):
        r = await world.post("/v1/chat/completions", turn(text, prompt_cache_key="session-42"))
        assert r.status_code == 200, r.text
    assert len(bindings(world)) == 1  # two different first messages, one buyer key


async def test_the_warmth_of_the_last_answer_is_kept(world):
    world.paid()
    world.openrouter.usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 10,
        "total_tokens": 1010,
        "prompt_tokens_details": {"cached_tokens": 800},
    }
    r = await world.post("/v1/chat/completions", turn("cached question"))
    assert r.status_code == 200, r.text
    (key,) = bindings(world)
    assert world.gw.health.warmth(key) == 8_000


def test_a_request_tries_at_most_four_routes():
    from fugal_gateway.handlers import run

    assert run.MAX_ATTEMPTS == 4
