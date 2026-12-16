"""Review 4 (2026-12-06), the owner's rule, inverted from the reviewer's probes.

- C1: a buyer who leaves gets no discount: the answer is read to its end and the supplier's
  real usage billed (Thai, Chinese, emoji and English contexts alike).
- K01: a buyer who leaves and THEN the supplier errors is a buyer who left, not a supplier
  failure: what the house pays counts toward a starter's brake.
- C2: a stream that COMPLETES without a usage frame is billed on the bounded cost estimate
  (tool calls and reasoning included) and is an operator problem at once.
- K03: the house's cost estimate is bounded by what was held (no image data at four
  characters a token).
- K05: the absurd-cost alarm's boundary is 10 times what was held."""

from __future__ import annotations

import asyncio
import base64

import pytest

from fugal_gateway.billing.estimate import tokens_low
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.handlers import run as run_module
from fugal_gateway.handlers.info import pricing_problems

from . import world as W
from .test_absorb_brake import RETAIL
from .test_exposure import bearer
from .test_never_purchased import starter
from .test_prompt_caching import MARKET, caching_model, direct

THAI = "ภาษาไทยเป็นภาษาที่ไม่มีการเว้นวรรคระหว่างคำทำให้การตัดคำเป็นเรื่องยาก" * 60
CHINESE = "中华人民共和国是一个历史悠久的国家，人民勤劳勇敢。" * 120
EMOJI = "😀🎉🚀🔥👍" * 600
ENGLISH = "Tell me. " * 500


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    caching_model(w, "automatic", retail=RETAIL)  # $2 / $10 per million
    yield w
    await w.aclose()


def official(inp: int, out: int) -> int:
    return price(RETAIL, Usage(input_tokens=inp, output_tokens=out))


async def leave_mid_stream(world, prompt: str, after_s: float = 0.4, **upstream):
    """Read a little of a long answer and leave; the supplier is still generating when the
    grace (0.3 s here) would have ended."""
    world.openrouter.chunks = ["Answer: forty-two. "] + ["filler text " * 5] * 40
    world.openrouter.delay_s = 0.02
    world.openrouter.usage = {"prompt_tokens": 3_000, "completion_tokens": 2_000}
    world.openrouter.cost_text = "%.12f" % (official(3_000, 2_000) / 1e12)
    for k, v in upstream.items():
        setattr(world.openrouter, k, v)
    req = {
        "model": W.MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 4_000,
        "stream": True,
    }
    async with world.client() as c:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                c.post("/v1/chat/completions", json=req, headers={**bearer(), **direct()}),
                after_s,
            )
    await world.settle()
    return world.rows()[-1]


@pytest.mark.parametrize(
    "prompt", [THAI, CHINESE, EMOJI, ENGLISH], ids=["thai", "zh", "emoji", "en"]
)
async def test_c1_a_buyer_who_leaves_pays_the_real_usage(world, prompt):
    starter(world, 50_000_000, bought=True)
    row = await leave_mid_stream(world, prompt)
    assert not row["estimated"]
    assert (row["input_tokens"], row["output_tokens"]) == (3_000, 2_000)
    assert row["bill_pico"] == official(3_000, 2_000)  # cost x 1.05 capped at the official
    assert row["bill_pico"] >= row["cost_pico"]


async def test_c1b_a_starter_who_leaves_pays_and_nothing_is_absorbed(world):
    starter(world, 1_000_000, bought=False)
    row = await leave_mid_stream(world, EMOJI)
    assert row["bill_pico"] == official(3_000, 2_000)
    assert await world.gw.absorbed_total(W.USER) == 0


def test_k01_the_classification_itself():
    """supplier_broke is an error while the buyer was still there and within the cap."""
    import types

    from fugal_gateway.handlers.run import Run

    assert Run.brake_counts(
        types.SimpleNamespace(_gone=True),
        types.SimpleNamespace(timed_out=False, supplier_broke=False),
        types.SimpleNamespace(note="ok"),
    )
    assert not Run.brake_counts(
        types.SimpleNamespace(_gone=False),
        types.SimpleNamespace(timed_out=False, supplier_broke=True),
        types.SimpleNamespace(note="ok"),
    )


async def test_k01_gone_then_error_is_not_supplier_broken(world, monkeypatch):
    """The flag the brake reads: the buyer left first, then the stream errored."""
    flags: list[bool] = []
    original = run_module.Run._on_result

    async def spy(self, attempt, result):
        await original(self, attempt, result)
        flags.append(attempt.supplier_broke)

    monkeypatch.setattr(run_module.Run, "_on_result", spy)
    world.paid(credit_micro=50_000_000)
    world.openrouter.chunks = ["Hello "] + ["more "] * 30
    world.openrouter.delay_s = 0.02
    world.openrouter.cut_after = 20
    world.openrouter.send_usage = False
    world.openrouter.cost_text = None
    req = {
        "model": W.MODEL,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 100,
        "stream": True,
    }
    async with world.client() as c:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                c.post("/v1/chat/completions", json=req, headers={**bearer(), **direct()}), 0.1
            )
    await world.settle()
    assert flags == [False]
    assert world.rows()[-1]["output_tokens"] > tokens_low("Hello ")


async def test_c2_a_completed_answer_without_usage_bills_tool_calls_and_reasoning(world):
    world.paid(credit_micro=50_000_000)
    world.openrouter.chunks = []
    world.openrouter.reasoning = ["thinking " * 500]
    args = '{"path": "a.py", "content": "' + "x = 1\\n" * 400 + '"}'
    world.openrouter.tool_calls = [
        {"id": "call_1", "function": {"name": "write_file", "arguments": args}}
    ]
    world.openrouter.send_usage = False
    world.openrouter.cost_text = None
    tool = {
        "type": "function",
        "function": {
            "name": "write_file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            },
        },
    }
    body = {
        "model": W.MODEL,
        "messages": [{"role": "user", "content": "Write the file."}],
        "max_tokens": 4000,
        "stream": True,
        "tools": [tool],
    }
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 200, r.text
    row = world.rows()[-1]
    produced = (len("thinking " * 500) + len(args)) // 4
    assert row["output_tokens"] >= produced * 0.9  # reasoning and the tool call, not 0
    assert row["bill_pico"] >= row["cost_pico"] * 0.99
    assert world.gw.stats.anomalies["completed_without_usage"] == 1
    assert any("without a usage frame" in p for p in pricing_problems(world.gw))


async def test_k03_the_cost_estimate_is_bounded_by_what_was_held(world, monkeypatch):
    """A 300 kB image in a request whose stream breaks with no usage: the relay counts its
    base64 at four characters a token (about 100,000); the recorded cost is bounded by the
    hold (the maker's maximum per image) instead."""
    seen: list = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    world.paid(credit_micro=50_000_000)
    world.openrouter.chunks = ["Hello ", "there"]
    world.openrouter.cut_after = 1
    world.openrouter.send_usage = False
    world.openrouter.cost_text = None
    data = base64.b64encode(b"\x89PNG" + b"\0" * 300_000).decode()
    msg = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe."},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + data}},
            ],
        }
    ]
    r = await world.post(
        "/v1/chat/completions",
        {"model": W.MODEL, "messages": msg, "max_tokens": 10, "stream": True},
        direct(),
    )
    assert r.status_code == 200
    row = world.rows()[-1]
    held_in = seen[-1].reserved_input_tokens
    assert row["cost_pico"] <= price(RETAIL, Usage(input_tokens=held_in, output_tokens=10))
    assert row["cost_pico"] < price(RETAIL, Usage(input_tokens=len(data) // 4, output_tokens=0))


@pytest.mark.parametrize("multiple, absurd", [(9, False), (11, True)])
async def test_k05_the_absurd_cost_boundary_is_ten_times_the_hold(
    world, monkeypatch, multiple, absurd
):
    seen: list = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan.hold)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    world.paid(credit_micro=50_000_000)
    # First learn the hold for this request, then report a cost of `multiple` x it.
    body = {"model": W.MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10}
    world.openrouter.usage = {"prompt_tokens": 5, "completion_tokens": 5}
    world.openrouter.cost_text = "0.000001"
    await world.post("/v1/chat/completions", body, direct())
    held = seen[-1].reserved_pico
    world.openrouter.cost_text = "%.12f" % (multiple * held / 1e12)
    await world.post("/v1/chat/completions", body, direct())
    assert (world.gw.stats.anomalies.get("supplier_cost_absurd", 0) == 1) is absurd
