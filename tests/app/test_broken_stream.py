"""A stream that breaks after text reached the buyer, the supplier giving no usage (2026-12-06,
review 2 F4, the owner's rule): billed for what was delivered, estimated in the buyer's
favour. Input: the messages' TEXT at 4 bytes a token (no JSON framing, no image data, an image
0); output: the characters that reached the buyer at 4 a token. Priced on the route's row,
capped at the official price of that estimate and at the hold. Until then the input was 4
characters a token over the messages JSON, base64 image data included, capped at the hold,
so a broken answer with an image was billed the whole hold."""

from __future__ import annotations

import base64
import random

import pytest

from fugal_gateway.billing.estimate import message_text, tokens_low
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.handlers import run as run_module

from . import world as W
from .test_absorb_brake import RETAIL
from .test_prompt_caching import MARKET, caching_model, direct

PROMPT = "Say hello for the launch rehearsal."


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    caching_model(w, "automatic", retail=RETAIL)  # $2 / $10 per million
    w.paid(credit_micro=50_000_000)
    yield w
    await w.aclose()


def image(nbytes: int) -> dict:
    data = base64.b64encode(b"\x89PNG" + b"\0" * nbytes).decode()
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + data}}


def cut(world, after: int) -> None:
    world.openrouter.chunks = ["Hello ", "there, ", "this is ", "a longer ", "answer."]
    world.openrouter.cut_after = after
    world.openrouter.send_usage = False
    world.openrouter.cost_text = None


def holds(monkeypatch) -> list:
    seen: list = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan.hold.reserved_pico)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    return seen


async def test_f4_a_broken_stream_with_an_image_is_billed_for_its_text(world, monkeypatch):
    seen = holds(monkeypatch)
    cut(world, 1)
    msg = [{"role": "user", "content": [{"type": "text", "text": PROMPT}, image(300_000)]}]
    r = await world.post(
        "/v1/chat/completions",
        {"model": W.MODEL, "messages": msg, "max_tokens": 10, "stream": True},
        direct(),
    )
    assert r.status_code == 200, r.text
    row = world.rows()[-1]
    assert row["estimated"]
    assert row["input_tokens"] == tokens_low(PROMPT)  # the text, not the image
    assert row["output_tokens"] == tokens_low("Hello ")
    official = price(
        RETAIL, Usage(input_tokens=row["input_tokens"], output_tokens=row["output_tokens"])
    )
    assert 0 < row["bill_pico"] <= official < seen[0]


async def test_a_completed_stream_is_billed_as_reported(world):
    world.openrouter.usage = {"prompt_tokens": 17, "completion_tokens": 5}
    world.openrouter.cost_text = "0.000084"
    r = await world.post(
        "/v1/chat/completions", {**_chat(PROMPT), "max_tokens": 10, "stream": True}, direct()
    )
    assert r.status_code == 200
    row = world.rows()[-1]
    assert (row["input_tokens"], row["output_tokens"], row["estimated"]) == (17, 5, 0)


def _chat(text: str) -> dict:
    return {"model": W.MODEL, "messages": [{"role": "user", "content": text}]}


async def test_property_a_broken_answer_never_bills_above_the_official_price_of_its_estimate(
    world, monkeypatch
):
    """Random prompts (ASCII and multi-byte text, 0 to 3 images) broken after 1 to 4 pieces:
    the bill is never above the official price of the text at 4 bytes a token and the
    delivered characters at 4 a token, and never above the hold."""
    seen = holds(monkeypatch)
    rng = random.Random(61206)
    for _ in range(25):
        words = rng.choice(["word ", "naïve ", "日本語 ", '{"k": 1} '])
        text = words * rng.randint(1, 400)
        parts: list = [{"type": "text", "text": text}]
        parts += [image(rng.randint(100, 50_000)) for _ in range(rng.randint(0, 3))]
        cut(world, rng.randint(1, 4))
        # Each break counts against the route's circuit; keep it closed for the next case.
        world.gw.health.mark_success("openrouter:" + W.MODEL)
        r = await world.post(
            "/v1/chat/completions",
            {
                "model": W.MODEL,
                "messages": [{"role": "user", "content": parts}],
                "max_tokens": 50,
                "stream": True,
            },
            direct(),
        )
        assert r.status_code == 200, r.text
        row = world.rows()[-1]
        delivered = "".join(world.openrouter.chunks[: world.openrouter.cut_after])
        lower = Usage(
            input_tokens=tokens_low(message_text([{"content": parts}])),
            output_tokens=tokens_low(delivered),
        )
        assert row["bill_pico"] <= price(RETAIL, lower), (text[:20], len(parts))
        assert row["bill_pico"] <= seen[-1]


def test_message_text_is_text_only():
    msgs = [
        {"role": "system", "content": "abcd"},
        {"role": "user", "content": [{"type": "text", "text": "é"}, image(1000)]},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "t", "type": "function", "function": {"name": "f", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "t", "content": "xyz"},
    ]
    assert message_text(msgs) == "abcd\né\n{}\nxyz"


# Review 3 (2026-12-06): B2, B3 and N12, inverted from the reviewer's probes.


async def test_a_buyer_who_leaves_and_no_usage_ever_comes_pays_the_bounded_cost_estimate(
    world, monkeypatch
):
    """Review 4 (C1, the owner's rule): a buyer who leaves gets no discount. The answer is
    read to its end; when even then no usage comes, the bill is the relay's estimate of what
    was produced, bounded by what was held (images at the maker's maximum) and capped at the
    official price of that, never the low delivered estimate (review 3's B2 rule, replaced)."""
    import asyncio

    from .test_exposure import bearer

    seen = holds(monkeypatch)
    world.openrouter.chunks = ["Hello "] * 30
    world.openrouter.delay_s = 0.02
    world.openrouter.send_usage = False
    world.openrouter.cost_text = None
    msg = [{"role": "user", "content": [{"type": "text", "text": PROMPT}, image(300_000)]}]
    req = {"model": W.MODEL, "messages": msg, "max_tokens": 1000, "stream": True}
    async with world.client() as c:
        try:
            await asyncio.wait_for(
                c.post("/v1/chat/completions", json=req, headers={**bearer(), **direct()}), 0.2
            )
        except TimeoutError:
            pass
    await world.settle()
    row = world.rows()[-1]
    assert row["estimated"]
    assert row["input_tokens"] > tokens_low(PROMPT)  # not the low estimate
    assert row["output_tokens"] >= len("Hello " * 30) // 4  # all that was produced
    assert row["bill_pico"] <= seen[-1]  # within the hold


async def test_b3_n12_a_broken_stream_costs_the_reasoning_and_bills_only_the_delivered(world):
    world.openrouter.reasoning = ["r" * 4_000]  # produced, never delivered
    world.openrouter.chunks = ["Hello ", "there"]
    world.openrouter.cut_after = 1
    world.openrouter.send_usage = False
    world.openrouter.cost_text = None
    r = await world.post(
        "/v1/chat/completions",
        {
            "model": W.MODEL,
            "messages": [{"role": "user", "content": PROMPT}],
            "max_tokens": 4000,
            "stream": True,
        },
        direct(),
    )
    assert r.status_code == 200
    row = world.rows()[-1]
    # The bill: only "Hello " was delivered (N12: never the reasoning received).
    assert row["output_tokens"] == tokens_low("Hello ") == 1
    # The cost: the reasoning the supplier produced is on the books (B3).
    assert row["cost_pico"] >= price(RETAIL, Usage(input_tokens=0, output_tokens=1_000))
    assert row["cost_pico"] > row["bill_pico"]


async def test_a_cjk_broken_stream_is_billed_at_two_characters_a_token_at_most(world):
    world.openrouter.chunks = ["好", "的"]
    world.openrouter.cut_after = 1
    world.openrouter.send_usage = False
    world.openrouter.cost_text = None
    text = "日本語のテキスト" * 500  # 4,000 characters
    r = await world.post(
        "/v1/chat/completions",
        {
            "model": W.MODEL,
            "messages": [{"role": "user", "content": text}],
            "max_tokens": 100,
            "stream": True,
        },
        direct(),
    )
    assert r.status_code == 200, r.text
    assert world.rows()[-1]["input_tokens"] == 1_000  # min(4000 // 4, 4000 // 2)


async def test_a_stream_the_supplier_broke_never_counts_toward_a_starters_brake(world):
    from .test_never_purchased import starter

    starter(world, 1_000_000, bought=False)
    world.openrouter.reasoning = ["r" * 40_000]  # ~10,000 tokens produced: $0.10 at $10/M
    world.openrouter.chunks = ["Hello ", "there"]
    world.openrouter.cut_after = 1
    world.openrouter.send_usage = False
    world.openrouter.cost_text = None
    r = await world.post(
        "/v1/chat/completions",
        {
            "model": W.MODEL,
            "messages": [{"role": "user", "content": PROMPT}],
            "max_tokens": 20_000,
            "stream": True,
        },
        direct(),
    )
    assert r.status_code == 200
    assert world.gw.absorbed_in_window(3600) > 50_000_000_000  # the house paid it
    assert await world.gw.absorbed_total(W.USER) == 0  # the starter's brake did not


async def test_an_absurd_supplier_cost_is_a_health_problem_at_once(world):
    from fugal_gateway.handlers.info import pricing_problems

    world.openrouter.usage = {"prompt_tokens": 17, "completion_tokens": 5}
    world.openrouter.cost_text = "5"  # $5 for a request that held well under a cent
    r = await world.post("/v1/chat/completions", {**_chat(PROMPT), "max_tokens": 10}, direct())
    assert r.status_code == 200
    assert world.gw.stats.anomalies["supplier_cost_absurd"] == 1
    assert any("over 10 times" in p for p in pricing_problems(world.gw))


def test_the_low_estimate_counts_tool_calls_only_of_a_completed_stream():
    """Kills L04 and L08: tool calls are sent whole at the end, so they were delivered only
    when the stream completed."""
    import types

    from fugal_gateway.handlers.run import Run

    run = Run.__new__(Run)
    run.plan = types.SimpleNamespace(messages=[{"role": "user", "content": "hi"}])
    attempt = types.SimpleNamespace(sent_text=[])
    call = {"function": {"name": "write_file", "arguments": "word " * 400}}
    done = types.SimpleNamespace(completed=True, tool_calls=[call])
    cut = types.SimpleNamespace(completed=False, tool_calls=[call])
    assert run.delivered_estimate(attempt, done).output_tokens > 300
    assert run.delivered_estimate(attempt, cut).output_tokens == 0
