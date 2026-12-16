"""No account pays for more than its request could legitimately produce (2026-12-06, launch
rehearsal E3b, the owner's rule): on every route class, every paid request's BILLED output is
at most what its reservation held: the ``max_tokens`` sent, or with reasoning on the model
family's documented reasoning floor when that is larger (Anthropic's 2048: reserved and, since
release 17b, billed up to it, as the supplier bills it), and its billed input at most what its
reservation held (one token per byte sent plus the allowances). Whatever a supplier
reports beyond that is its cost (we owe it), absorbed by the house, counted
(``supplier_usage_over_bound``) and logged; for a never-bought account it feeds the brake.
The official-price cap still applies on the bounded usage: the smaller wins."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.handlers import answer as answer_module
from fugal_gateway.handlers.info import pricing_problems
from fugal_gateway.handlers.run import RESOLD_OVER_BOUND_PROBLEM_AT, SUPPLIER_OVER_BOUND

from . import world as W
from .test_absorb_brake import RETAIL
from .test_never_purchased import starter
from .test_prompt_caching import MARKET, caching_model, direct

PROMPT = "Say hello for the launch rehearsal."
E3B = {"prompt_tokens": 17, "completion_tokens": 128_000, "total_tokens": 128_017}
E3B_COST = "0.768034"


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    caching_model(w, "automatic", retail=RETAIL)  # $2 / $10 per million, the official row
    yield w
    await w.aclose()


def body(**kw):
    return {"model": W.MODEL, "messages": [{"role": "user", "content": PROMPT}], **kw}


def reports(world, usage, cost) -> None:
    world.openrouter.usage = dict(usage)
    world.openrouter.cost_text = cost


def official(inp: int, out: int) -> int:
    return price(RETAIL, Usage(input_tokens=inp, output_tokens=out))


def last_row(world):
    return world.rows()[-1]


async def test_e3b_a_buyer_is_billed_at_most_max_tokens(world):
    world.paid(credit_micro=5_000_000)
    reports(world, E3B, E3B_COST)
    r = await world.post("/v1/chat/completions", body(max_tokens=10), direct())
    assert r.status_code == 200, r.text
    row = last_row(world)
    assert row["cost_pico"] == 768_034_000_000  # what the supplier charged: we owe it
    assert row["bill_pico"] == official(17, 10)  # 94 micro-dollars, not $0.768
    assert row["output_tokens"] == 10 and r.json()["fugal"]["output_tokens"] == 10
    assert world.gw.stats.anomalies[SUPPLIER_OVER_BOUND] == 1
    assert world.sb.settlements  # settled once, at the bound
    for _ in range(RESOLD_OVER_BOUND_PROBLEM_AT - 1):
        await world.post("/v1/chat/completions", body(max_tokens=10), direct())
    assert any("keeps reporting more tokens" in p for p in pricing_problems(world.gw))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("endpoint", ["chat", "messages"])
async def test_both_endpoints_streamed_or_not(world, stream, endpoint):
    world.paid(credit_micro=5_000_000)
    reports(world, E3B, E3B_COST)
    if endpoint == "chat":
        r = await world.post("/v1/chat/completions", body(max_tokens=10, stream=stream), direct())
    else:
        msg = {
            "model": W.MODEL,
            "max_tokens": 10,
            "stream": stream,
            "messages": [{"role": "user", "content": [{"type": "text", "text": PROMPT}]}],
        }
        r = await world.post("/v1/messages", msg, direct())
    assert r.status_code == 200, r.text
    row = last_row(world)
    assert row["output_tokens"] == 10
    assert row["bill_pico"] == official(row["input_tokens"], 10)
    assert row["cost_pico"] == 768_034_000_000


async def test_a_count_a_few_tokens_over_is_billed_at_the_cap_and_not_flagged(world):
    world.paid()
    reports(world, {"prompt_tokens": 17, "completion_tokens": 12}, "0.000154")
    await world.post("/v1/chat/completions", body(max_tokens=10), direct())
    assert last_row(world)["output_tokens"] == 10
    assert SUPPLIER_OVER_BOUND not in world.gw.stats.anomalies


async def test_an_honest_answer_within_max_tokens_bills_as_before(world):
    world.paid()
    reports(world, {"prompt_tokens": 17, "completion_tokens": 9}, "0.000124")
    await world.post("/v1/chat/completions", body(max_tokens=10), direct())
    row = last_row(world)
    assert (row["input_tokens"], row["output_tokens"]) == (17, 9)
    assert row["bill_pico"] == min(124_000_000 * 105 // 100, official(17, 9))
    assert SUPPLIER_OVER_BOUND not in world.gw.stats.anomalies


@pytest.mark.parametrize("stream", [False, True])
async def test_reasoning_is_billed_up_to_the_documented_floor(world, monkeypatch, stream):
    """A family with a documented reasoning floor (Anthropic's 2048, applied to the test
    model's family here): with reasoning on, max_tokens 10 is reserved up to the floor and,
    since release 17b, BILLED up to it as well, streamed or not: the supplier bills a
    reasoning answer at least its floor, so the buyer pays what the supplier bills, never
    more than was held. Output past the floor is billed at the floor and flagged."""
    monkeypatch.setitem(answer_module.REASONING_OUTPUT_FLOOR, W.MODEL.partition("/")[0], 2048)
    world.paid()
    seen = watch_reservations(monkeypatch)
    reasoning = {"reasoning": {"effort": "high"}, "stream": stream}
    reports(world, {"prompt_tokens": 17, "completion_tokens": 1500}, "0.015034")
    r = await world.post("/v1/chat/completions", body(max_tokens=10, **reasoning), direct())
    assert r.status_code == 200, r.text
    row = last_row(world)
    assert row["output_tokens"] == 1500  # within the floor: billed as reported
    assert row["bill_pico"] == min(15_034_000_000 * 105 // 100, official(17, 1500))
    assert row["bill_pico"] > official(row["input_tokens"], 10)  # not stopped at max_tokens
    assert row["bill_pico"] <= seen[-1]  # never above what was held
    assert row["cost_pico"] == 15_034_000_000  # what the supplier charged
    assert SUPPLIER_OVER_BOUND not in world.gw.stats.anomalies  # within the floor: normal
    reports(world, {"prompt_tokens": 17, "completion_tokens": 9000}, "0.090034")
    await world.post("/v1/chat/completions", body(max_tokens=10, **reasoning), direct())
    row = last_row(world)
    assert row["output_tokens"] == 2048 and row["cost_pico"] == 90_034_000_000
    assert row["bill_pico"] == official(row["input_tokens"], 2048)
    assert row["bill_pico"] <= seen[-1]
    assert world.gw.stats.anomalies[SUPPLIER_OVER_BOUND] == 1  # past the floor: flagged
    # Without reasoning the same model gets no allowance: billed at max_tokens.
    await world.post("/v1/chat/completions", body(max_tokens=10, stream=stream), direct())
    assert last_row(world)["output_tokens"] == 10


async def test_a_reasoning_floor_on_a_resold_route_keeps_the_max_tokens_bound(
    tmp_path, monkeypatch
):
    """The floor is an allowance for gateway-side routes that are not resold: a marketplace
    or reseller route keeps its tighter output bound, ``max_tokens`` (section 2a)."""
    monkeypatch.setitem(answer_module.REASONING_OUTPUT_FLOOR, W.MODEL.partition("/")[0], 2048)
    usage = {"prompt_tokens": 12, "completion_tokens": 1500, "total_tokens": 1512}
    w = W.build_world(tmp_path, cheaper=W.answering(cost_text=None, usage=usage))
    try:
        w.paid()
        r = await w.post(
            "/v1/chat/completions",
            W.chat(model=W.MODEL, max_tokens=10, reasoning={"effort": "high"}),
            {"x-test-all-suppliers": "1"},
        )
        assert r.status_code == 200, r.text
        meta = r.json()["fugal"]
        assert meta["supplier"] == "cheaper"
        assert meta["output_tokens"] == 10
    finally:
        await w.aclose()


async def test_input_beyond_what_was_held_is_not_billed(world):
    world.paid()
    reports(world, {"prompt_tokens": 2_000_000, "completion_tokens": 5}, "4.000060")
    r = await world.post("/v1/chat/completions", body(max_tokens=10), direct())
    assert r.status_code == 200
    row = last_row(world)
    sent = len(json.dumps([{"role": "user", "content": PROMPT}]))
    assert row["input_tokens"] < 2_000_000
    assert row["input_tokens"] <= sent + 256 + 512  # one token per byte plus the template
    assert row["bill_pico"] <= official(row["input_tokens"], 5)
    assert world.gw.stats.anomalies[SUPPLIER_OVER_BOUND] == 1


async def test_the_official_cap_still_applies_after_the_bound_and_the_smaller_wins(world):
    world.paid()
    # A cost far below the official price of even the bounded usage: cost plus the markup.
    reports(world, E3B, "0.000010")
    await world.post("/v1/chat/completions", body(max_tokens=10), direct())
    assert last_row(world)["bill_pico"] == 10_500_000  # $0.00001 x 1.05 < official(17, 10)
    # A cost far above: the official price of the bounded usage.
    reports(world, E3B, E3B_COST)
    await world.post("/v1/chat/completions", body(max_tokens=10), direct())
    assert last_row(world)["bill_pico"] == official(17, 10)


async def test_a_router_answer_is_bounded_too(world):
    world.paid(credit_micro=5_000_000)
    reports(world, E3B, E3B_COST)
    r = await world.post("/v1/chat/completions", W.chat(PROMPT, max_tokens=10))
    assert r.status_code == 200, r.text
    row = last_row(world)
    assert row["output_tokens"] == 10
    assert row["bill_pico"] < 1_000_000_000  # well under a tenth of a cent, not $0.768


async def test_a_never_bought_account_is_bounded_and_the_rest_feeds_the_brake(world):
    starter(world, 1_000_000, bought=False)
    reports(world, E3B, E3B_COST)
    r = await world.post("/v1/chat/completions", body(max_tokens=10), direct())
    assert r.status_code == 200
    row = last_row(world)
    assert row["bill_pico"] == official(17, 10)
    absorbed = await world.gw.absorbed_total(W.USER)
    assert absorbed == 768_034_000_000 - 2 * official(17, 10)  # less the tolerance (r x billed)
    r = await world.post("/v1/chat/completions", body(max_tokens=10), direct())
    assert r.status_code == 402 and r.json()["error"]["code"] == "starter_allowance_used"


# Review 2 (2026-12-06): F1 and F2, inverted from the reviewer's probes, and the property.


def watch_reservations(monkeypatch) -> list[int]:
    from fugal_gateway.handlers import run as run_module

    seen: list[int] = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan.hold.reserved_pico)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    return seen


async def test_f1_a_purchaser_with_reasoning_is_never_billed_above_its_reservation(
    world, monkeypatch
):
    monkeypatch.setitem(answer_module.REASONING_OUTPUT_FLOOR, W.MODEL.partition("/")[0], 2048)
    starter(world, 5_000_000, bought=True)
    seen = watch_reservations(monkeypatch)
    reports(world, {"prompt_tokens": 17, "completion_tokens": 6_000}, "1")
    r = await world.post(
        "/v1/chat/completions", body(max_tokens=4096, reasoning={"effort": "high"}), direct()
    )
    assert r.status_code == 200, r.text
    row = last_row(world)
    assert row["output_tokens"] == 4096  # max_tokens (above the floor here)
    assert row["bill_pico"] <= seen[0]


@pytest.mark.parametrize("free_first", [True, False])
async def test_f2_a_free_request_turned_paid_is_bounded_at_what_was_held(world, free_first):
    from .test_exposure import use_billing

    world.sb.set_credit(W.USER, 5_000_000)
    world.sb.purchased_column = True
    world.sb.purchased = {W.USER}
    if free_first:
        use_billing(world, free_monthly_pico=1)  # the free tier has no room: admit -> paid
    else:
        world.paid(credit_micro=5_000_000)
    prompt = "!?" * 2_000  # 4,000 bytes: about one token per byte on byte-level BPEs
    reports(world, {"prompt_tokens": 4_000, "completion_tokens": 5}, "1")
    r = await world.post("/v1/chat/completions", W.chat(prompt, max_tokens=10))
    assert r.status_code == 200, r.text
    row = last_row(world)
    assert row["pay_tier"] == "paid" and row["input_tokens"] == 4_000
    assert SUPPLIER_OVER_BOUND not in world.gw.stats.anomalies


async def test_property_a_fixed_price_supplier_never_bills_a_purchaser_above_its_reservation(
    world, monkeypatch
):
    """Random requests (prompt size, max_tokens, reasoning on or off with a floor) and random
    reported usage, the supplier charging exactly the official price of what it reports (a
    fixed-price supplier): the bill is never above the request's reservation."""
    import random

    monkeypatch.setitem(answer_module.REASONING_OUTPUT_FLOOR, W.MODEL.partition("/")[0], 2048)
    starter(world, 50_000_000, bought=True)
    seen = watch_reservations(monkeypatch)
    rng = random.Random(20261206)
    for _ in range(40):
        prompt = "w " * rng.randint(1, 3_000)
        max_tokens = rng.choice([1, 10, 100, 1_000, 4_096])
        reasoning = rng.random() < 0.5
        n_in = rng.randint(1, 20_000)
        n_out = rng.randint(0, 10_000)
        reports(
            world,
            {"prompt_tokens": n_in, "completion_tokens": n_out},
            "%.12f" % (official(n_in, n_out) / 1e12),
        )
        extra = {"reasoning": {"effort": "high"}} if reasoning else {}
        msg = {"model": W.MODEL, "messages": [{"role": "user", "content": prompt}]}
        r = await world.post(
            "/v1/chat/completions", {**msg, "max_tokens": max_tokens, **extra}, direct()
        )
        assert r.status_code == 200, r.text
        row = last_row(world)
        assert row["bill_pico"] <= seen[-1], (prompt[:20], max_tokens, reasoning, n_in, n_out)


async def test_the_tolerance_is_on_the_bound_not_on_max_tokens(world, monkeypatch):
    """A reasoning answer a little over the floor it was held at (2048 + 100 for max_tokens
    10): within the tolerance of what the supplier may produce (10% of 2048), so not flagged
    (kills mutant M16, the tolerance taken on max_tokens); billed at the floor (17b)."""
    monkeypatch.setitem(answer_module.REASONING_OUTPUT_FLOOR, W.MODEL.partition("/")[0], 2048)
    world.paid()
    reports(world, {"prompt_tokens": 17, "completion_tokens": 2_148}, "0.021514")
    r = await world.post(
        "/v1/chat/completions", body(max_tokens=10, reasoning={"effort": "high"}), direct()
    )
    assert r.status_code == 200, r.text
    assert last_row(world)["output_tokens"] == 2048
    assert SUPPLIER_OVER_BOUND not in world.gw.stats.anomalies
