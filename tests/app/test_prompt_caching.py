"""Prompt caching on named models (2026-12-05; docs/WEB_CONTRACT.md "Prompt caching").

Every supplier is a fake from recorded or documented shapes; nothing reaches a network.
The world's named model is made a Claude-like model (``prompt_caching: explicit``) with the
official Sonnet 5.5 rates (Anthropic's page, read 2026-12-04): $2 in, $0.10 cache read,
$2.50 5-minute write, $4 1-hour write, $10 out. OpenRouter's usage frame is OpenRouter's
documented shape: ``prompt_tokens`` the whole prompt, ``prompt_tokens_details.cached_tokens``
and ``cache_write_tokens``."""

from __future__ import annotations

import dataclasses
import json

import pytest

from fugal_gateway.billing.pricing import Policy, PricingConfig
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.types import ProductKind, SupplierClass

from . import world as W

SONNET = make_price_row(
    "retail/test/sonnet/anthropic-pricing-2026-12-04",
    2_000_000,
    10_000_000,
    100_000,
    2_500_000,
    4_000_000,
)
MARK = {"type": "ephemeral"}
HOUR = {"type": "ephemeral", "ttl": "1h"}
# A prompt long enough to tokenize to the counts these tests report (2026-12-06: a paid
# answer's billed input is at most what was held, one token per byte sent plus allowances).
TERSE = "You are terse. " + "Context line. " * 800


def caching_model(w, mode: str = "explicit", retail=SONNET) -> None:
    """Make the world's named model ``W.MODEL`` cache by ``mode`` at ``retail``."""
    cat = w.gw.catalog
    p = cat.products[W.MODEL]
    products = {**cat.products, W.MODEL: dataclasses.replace(p, prompt_caching=mode, retail=retail)}
    w.gw.catalog = dataclasses.replace(cat, products=products)


MARKET = PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})


@pytest.fixture
async def world(tmp_path):
    # The owner's market pricing (deploy/env/pricing.market-2026-11-28.env): every route,
    # the aggregator's included, is cost plus the markup capped at the official price.
    w = W.build_world(tmp_path, pricing=MARKET)
    w.paid()
    caching_model(w)
    yield w
    await w.aclose()


def direct(**extra):
    """Direct only: OpenRouter serves (the reseller is not admitted)."""
    return {**extra}


def sent(up) -> dict:
    return up.requests[-1].json


def messages_body(**kw):
    return {
        "model": W.MODEL,
        "max_tokens": 64,
        "system": [
            {"type": "text", "text": TERSE},
            {"type": "text", "text": "LONG RULES " * 50, "cache_control": HOUR},
        ],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "list files"}]},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t1", "name": "ls", "input": {}}],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": "a.txt b.txt",
                        "cache_control": MARK,
                    }
                ],
            },
            {
                "role": "user",
                "content": [{"type": "text", "text": W.PROMPT, "cache_control": MARK}],
            },
        ],
        "tools": [{"name": "ls", "description": "list", "input_schema": {"type": "object"}}],
        **kw,
    }


# ------------------------------------------------------------------ forwarded


async def test_messages_markers_reach_the_aggregator(world):
    r = await world.post("/v1/messages", messages_body(), direct())
    assert r.status_code == 200, r.text
    body = sent(world.openrouter)
    system = body["messages"][0]
    assert system["role"] == "system"
    assert system["content"][1] == {
        "type": "text",
        "text": "LONG RULES " * 50,
        "cache_control": HOUR,
    }
    tool = next(m for m in body["messages"] if m["role"] == "tool")
    assert tool["content"] == [{"type": "text", "text": "a.txt b.txt", "cache_control": MARK}]
    last = body["messages"][-1]
    assert last["content"] == [{"type": "text", "text": W.PROMPT, "cache_control": MARK}]
    # A key derived from the account, never the buyer's text: per-buyer sticky routing.
    assert body["prompt_cache_key"].startswith("fgl-")
    assert "cache_control" not in json.dumps(body["tools"])


async def test_a_top_level_cache_control_is_carried_and_streaming_keeps_markers(world):
    r = await world.post("/v1/messages", messages_body(cache_control=MARK, stream=True), direct())
    assert r.status_code == 200
    body = sent(world.openrouter)
    assert body["cache_control"] == MARK
    assert body["messages"][-1]["content"][0]["cache_control"] == MARK


async def test_chat_completions_passes_marked_parts_and_the_system_parts(world):
    chat = {
        "model": W.MODEL,
        "messages": [
            {
                "role": "system",
                "content": [{"type": "text", "text": "RULES " * 50, "cache_control": MARK}],
            },
            {
                "role": "user",
                "content": [{"type": "text", "text": W.PROMPT, "cache_control": HOUR}],
            },
        ],
        "prompt_cache_key": "buyer-session-123",
    }
    r = await world.post("/v1/chat/completions", chat, direct())
    assert r.status_code == 200, r.text
    body = sent(world.openrouter)
    assert body["messages"][0]["content"][0]["cache_control"] == MARK
    assert body["messages"][1]["content"][0]["cache_control"] == HOUR
    assert body["prompt_cache_key"].startswith("fgl-")
    assert "buyer-session-123" not in json.dumps(body)


async def test_an_automatic_caching_model_gets_no_markers(world):
    caching_model(world, "automatic")
    r = await world.post("/v1/messages", messages_body(cache_control=MARK), direct())
    assert r.status_code == 200
    assert "cache_control" not in json.dumps(sent(world.openrouter))


async def test_a_route_whose_wire_does_not_carry_markers_removes_them(world):
    """The reseller (no ``prompt_caching`` in its entry): markers removed, request served."""
    r = await world.post(
        "/v1/messages",
        messages_body(),
        {"x-fugal-providers": "reseller", "x-test-all-suppliers": "1"},
    )
    assert r.status_code == 200, r.text
    assert "cache_control" not in json.dumps(sent(world.cheaper))
    assert world.openrouter.calls == 0


async def test_a_marked_request_prefers_the_route_that_caches(world):
    """Best price: the reseller is cheaper per token, but it would drop the markers; the
    aggregator, which carries them, serves. Unmarked, the cheapest serves as before."""
    r = await world.post("/v1/messages", messages_body(), {"x-test-all-suppliers": "1"})
    assert r.status_code == 200 and r.json()["fugal"]["supplier"] == "openrouter"
    plain = messages_body()
    plain["system"] = "terse"
    plain["messages"] = [{"role": "user", "content": W.PROMPT}]
    r = await world.post("/v1/messages", plain, {"x-test-all-suppliers": "1"})
    assert r.status_code == 200 and r.json()["fugal"]["supplier"] == "cheaper"


async def test_the_router_product_is_unchanged(world):
    """fugal/auto: text only, uncached; its call carries no marker and no cache key."""
    body = W.messages()
    body["messages"][0]["content"][0]["cache_control"] = MARK
    r = await world.post("/v1/messages", body)
    assert r.status_code == 200
    out = sent(world.openrouter)
    assert "cache_control" not in json.dumps(out) and "prompt_cache_key" not in out


# ------------------------------------------------------------------ counted and reported


def cached_usage(world, *, prompt, read, write, out=50, cost="0.0"):
    world.openrouter.usage = {
        "prompt_tokens": prompt,
        "completion_tokens": out,
        "total_tokens": prompt + out,
        "prompt_tokens_details": {"cached_tokens": read, "cache_write_tokens": write},
    }
    world.openrouter.cost_text = cost


@pytest.mark.parametrize("stream", [False, True])
async def test_usage_fields_in_both_formats(world, stream):
    cached_usage(world, prompt=10_000, read=6_000, write=3_000, cost="0.0105")
    r = await world.post("/v1/messages", messages_body(stream=stream), direct())
    assert r.status_code == 200
    if stream:
        events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
        delta = next(e for e in events if e["type"] == "message_delta")
        usage, meta = delta["usage"], delta["fugal"]
    else:
        usage, meta = r.json()["usage"], r.json()["fugal"]
    # Every marker was 1-hour? No: 5-minute markers too, so writes stay 5-minute.
    assert usage == {
        "input_tokens": 1_000,
        "output_tokens": 50,
        "cache_read_input_tokens": 6_000,
        "cache_creation_input_tokens": 3_000,
        "cache_creation": {"ephemeral_5m_input_tokens": 3_000, "ephemeral_1h_input_tokens": 0},
    }
    assert (meta["cached_read_tokens"], meta["cached_write_tokens"]) == (6_000, 3_000)
    chat = {
        "model": W.MODEL,
        "messages": [{"role": "system", "content": TERSE}, {"role": "user", "content": W.PROMPT}],
        "stream": stream,
    }
    if stream:
        chat["stream_options"] = {"include_usage": True}
    r = await world.post("/v1/chat/completions", chat, direct())
    if stream:
        chunks = [
            json.loads(line[6:])
            for line in r.text.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        usage = next(c for c in chunks if c.get("usage"))["usage"]
    else:
        usage = r.json()["usage"]
    assert usage["prompt_tokens"] == 10_000
    assert usage["prompt_tokens_details"] == {"cached_tokens": 6_000, "cache_write_tokens": 3_000}


# ------------------------------------------------------------------ billed and capped


def last_row(world):
    return world.rows()[-1]


async def test_billed_at_cost_plus_fee_within_the_official_cached_price(world):
    # 1,000 uncached, 6,000 read, 3,000 written (5 min), 50 out, at Sonnet's official rates:
    official = 1_000 * 2_000_000 + 6_000 * 100_000 + 3_000 * 2_500_000 + 50 * 10_000_000
    cached_usage(world, prompt=10_000, read=6_000, write=3_000, cost="0.0050")
    r = await world.post("/v1/messages", messages_body(), direct())
    assert r.status_code == 200
    row = last_row(world)
    assert (row["cached_tokens"], row["cache_write_tokens"], row["cache_write_1h_tokens"]) == (
        6_000,
        3_000,
        0,
    )
    assert row["official_pico"] == official == 10_600_000_000
    # cost $0.0050 + 5% = $0.00525: under the official price, so not capped.
    assert row["bill_pico"] == 5_250_000_000 and row["capped"] == 0 and row["markup_bp"] == 500


async def test_capped_at_the_official_price_of_what_was_used(world):
    """A supplier charging more than the official cached price: the bill is that price,
    not cost plus the fee (it would have been more than going direct)."""
    official = 1_000 * 2_000_000 + 6_000 * 100_000 + 3_000 * 2_500_000 + 50 * 10_000_000
    cached_usage(world, prompt=10_000, read=6_000, write=3_000, cost="0.0106")
    r = await world.post("/v1/messages", messages_body(), direct())
    assert r.status_code == 200
    row = last_row(world)
    assert row["cost_pico"] == 10_600_000_000
    assert row["bill_pico"] == official and row["capped"] == 1
    # Before this build the cap was the uncached list price: 10,000 x $2 + 50 x $10.
    assert official < 10_000 * 2_000_000 + 50 * 10_000_000


async def test_one_hour_markers_bill_writes_at_the_one_hour_rate(world):
    body = messages_body()
    for m in body["messages"]:
        for b in m["content"] if isinstance(m["content"], list) else []:
            if "cache_control" in b:
                b["cache_control"] = HOUR
    cached_usage(world, prompt=4_000, read=0, write=3_000, cost="1")
    r = await world.post("/v1/messages", body, direct())
    assert r.status_code == 200
    row = last_row(world)
    assert row["cache_write_1h_tokens"] == 3_000  # every marker asked for 1 hour
    assert row["official_pico"] == 1_000 * 2_000_000 + 3_000 * 4_000_000 + 50 * 10_000_000
    assert row["bill_pico"] == row["official_pico"]


async def test_a_write_nobody_asked_for_is_capped_as_plain_input(world):
    """An unmarked request to a model that caches only by marker: a supplier reporting
    cache writes is capped at the input rate for them, never at a write premium."""
    cached_usage(world, prompt=4_000, read=0, write=3_000, cost="1")
    plain = {
        "model": W.MODEL,
        "messages": [{"role": "system", "content": TERSE}, {"role": "user", "content": W.PROMPT}],
    }
    r = await world.post("/v1/chat/completions", plain, direct())
    assert r.status_code == 200
    row = last_row(world)
    assert row["official_pico"] == 4_000 * 2_000_000 + 50 * 10_000_000
    assert row["bill_pico"] == row["official_pico"]


async def test_the_reservation_covers_a_full_cache_write(world):
    """A marked request whose prompt could all be written at the 1-hour rate is reserved
    at that (2x input on Sonnet), so a balance that covers only the uncached worst case is
    refused before any call."""
    from fugal_gateway.billing.exposure import prompt_tokens, worst_case
    from fugal_gateway.contracts.money import Usage

    routes = [r for r in world.gw.selector.candidates(W.MODEL) if r.supplier_id == "openrouter"]
    usage = Usage(input_tokens=10_000, output_tokens=64)
    plain = worst_case(routes, SONNET, usage, world.gw.pricing)[1]
    hour = worst_case(routes, SONNET, usage, world.gw.pricing, cache_writes="1h")[1]
    five = worst_case(routes, SONNET, usage, world.gw.pricing, cache_writes="5m")[1]
    assert hour >= 10_000 * 4_000_000 + 64 * 10_000_000
    assert five >= 10_000 * 2_500_000 + 64 * 10_000_000
    assert plain < five < hour
    assert prompt_tokens(1) > 0


async def test_a_router_answer_records_no_cache_write_and_its_pick_time(world):
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    row = last_row(world)
    assert row["cache_write_tokens"] == 0 and row["preset"] is None  # presets removed 2026-12-14
    assert row["route_ms"] is not None and row["route_ms"] >= 0
    assert world.gw.catalog.products[W.MODEL].kind is ProductKind.MODEL


async def test_mixed_lifetimes_unsplit_writes_bill_at_the_five_minute_rate(world):
    """Review item 9: markers of both lifetimes and writes reported without their split:
    the 5-minute (lower) official rate, never above the official price of what was
    written."""
    body = messages_body()  # its system block asks 1 hour, its message blocks 5 minutes
    cached_usage(world, prompt=4_000, read=0, write=3_000, cost="1")
    r = await world.post("/v1/messages", body, direct())
    assert r.status_code == 200
    row = last_row(world)
    assert row["cache_write_1h_tokens"] == 0
    assert row["official_pico"] == 1_000 * 2_000_000 + 3_000 * 2_500_000 + 50 * 10_000_000


async def test_one_hour_writes_nobody_asked_for_bill_at_the_five_minute_rate(world):
    """A supplier reporting 1-hour writes for a request whose markers asked only 5 minutes:
    billed as 5-minute writes, inside the reservation (review of 89ca858)."""
    world.openrouter.usage = {
        "prompt_tokens": 4_000,
        "completion_tokens": 50,
        "cache_creation_input_tokens": 3_000,
        "cache_creation": {"ephemeral_1h_input_tokens": 3_000},
    }
    world.openrouter.cost_text = "1"
    body = messages_body()
    body["system"] = [
        {"type": "text", "text": TERSE},
        {"type": "text", "text": "RULES " * 50, "cache_control": MARK},
    ]
    r = await world.post("/v1/messages", body, direct())
    assert r.status_code == 200
    row = last_row(world)
    assert row["cache_write_1h_tokens"] == 0
    assert row["official_pico"] == 1_000 * 2_000_000 + 3_000 * 2_500_000 + 50 * 10_000_000
