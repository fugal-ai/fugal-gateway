"""The reservation's input never undercounts what a never-bought account can be billed,
nor a prompt that can cross a long-context threshold (2026-12-05, review of 571799e).

For an account that has never bought credit, and for any prompt that could cross a maker's
long-context threshold, the reservation counts the input at its upper bound (one token per
UTF-8 byte, plus the template allowance, at most the model's prompt limit), not the
two-bytes-a-token estimate; ``max_tokens_fit`` comes from the same worst case. Also a
handler-level property: a charge is never above the official price of the tokens used."""

from __future__ import annotations

import random

import pytest

from fugal_gateway.billing.pricing import Policy, PricingConfig
from fugal_gateway.catalog import make_price_row
from fugal_gateway.catalog.prices import with_extras
from fugal_gateway.contracts.money import PICO_PER_MICRO, LongContext, PriceRow
from fugal_gateway.contracts.types import SupplierClass

from . import world as W
from .test_never_purchased import starter
from .test_prompt_caching import SONNET, caching_model, direct
from .test_worst_case_hint import worst_case_refusal

MARKET = PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    yield w
    await w.aclose()


def one_token_per_byte(world, text: str, out: int, retail: PriceRow) -> None:
    n = len(text.encode())
    world.openrouter.usage = {"prompt_tokens": n, "completion_tokens": out}
    world.openrouter.cost_text = "%.12f" % ((n * retail.in_pico + out * retail.out_pico) / 1e12)


async def test_the_reviewers_probe_is_refused_rather_than_settling_above(world):
    """2,000-token threshold, 3,000 bytes, 3,000 tokens reported, $0.0011 of credit: the
    reservation now counts 3,000+ tokens at the long-context rates, so it is refused."""
    base = make_price_row("retail/h", 100_000, 500_000, 10_000, 125_000, 200_000)
    lc = PriceRow(in_pico=500_000, out_pico=2_500_000, cached_in_pico=50_000)
    caching_model(world, "explicit", retail=with_extras(base, long_context=LongContext(2_000, lc)))
    starter(world, 1_100, bought=True)
    text = "x" * 3_000
    one_token_per_byte(world, text, 64, lc)
    body = {"model": W.MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": text}]}
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 402, r.text
    assert world.sb.balance(W.USER) >= 0 and world.openrouter.calls == 0


@pytest.mark.parametrize("bought", [False, True])
async def test_no_account_goes_below_zero_from_the_estimate(world, bought):
    """Random prompts of one byte a token, a supplier reporting one token per byte and
    charging the official price: the account is answered or refused, never negative. For
    a purchaser too since the review of b6625cb (its input was reserved at one token per
    two bytes; 90 kB of dense text took a balance equal to the hold to -$0.067)."""
    rng = random.Random(571799 + bought)
    retail = make_price_row("retail/x", 2_000_000, 10_000_000)
    caching_model(world, "automatic", retail=retail)
    starter(world, 60_000, bought=bought)  # $0.06
    for _ in range(25):
        text = "y" * rng.randint(1, 12_000)
        out = rng.randint(1, 400)
        one_token_per_byte(world, text, out, retail)
        body = {
            "model": W.MODEL,
            "max_tokens": out,
            "messages": [{"role": "user", "content": text}],
        }
        r = await world.post("/v1/chat/completions", body, direct())
        assert r.status_code in (200, 402), r.text
        assert world.sb.balance(W.USER) >= 0
    assert any(row["state"] == "settled" for row in world.rows())


async def test_max_tokens_fit_stays_exact_under_the_upper_bound(world):
    retail = make_price_row("retail/x", 2_000_000, 10_000_000)
    caching_model(world, "automatic", retail=retail)
    starter(world, 50_000, bought=False)  # $0.05
    text = "z" * 8_000  # reserved at about 8,256 input tokens, not 4,256
    body = {"model": W.MODEL, "max_tokens": 32_000, "messages": [{"role": "user", "content": text}]}
    fit = worst_case_refusal(await world.post("/v1/chat/completions", body, direct()))[
        "max_tokens_fit"
    ]
    assert 0 < fit < 32_000
    over = worst_case_refusal(
        await world.post("/v1/chat/completions", {**body, "max_tokens": fit + 1}, direct())
    )
    assert over["max_tokens_fit"] == fit
    one_token_per_byte(world, text, fit, retail)
    ok = await world.post("/v1/chat/completions", {**body, "max_tokens": fit}, direct())
    assert ok.status_code == 200
    assert world.sb.balance(W.USER) >= 0


@pytest.mark.parametrize("stream", [False, True])
async def test_property_through_the_handler_a_charge_never_exceeds_the_official_price(
    world, stream
):
    """A few hundred random usages through the real answer path, named and router: the
    charge (picodollars and billed microdollars) is at or below the official price of the
    tokens used."""
    rng = random.Random(1205 + stream)
    caching_model(world, "explicit", retail=SONNET)
    world.paid(credit_micro=10**9)
    named = {"model": W.MODEL, "messages": [{"role": "user", "content": W.PROMPT}]}
    for i in range(100):
        n = rng.randint(1, 50_000)
        read = rng.randint(0, n)
        write = rng.randint(0, n - read)
        world.openrouter.usage = {
            "prompt_tokens": n,
            "completion_tokens": rng.randint(1, 4_000),
            "prompt_tokens_details": {"cached_tokens": read, "cache_write_tokens": write},
        }
        world.openrouter.cost_text = "%.9f" % (rng.random() * rng.choice([0.0001, 0.01, 1]))
        body = W.chat(stream=stream) if i % 2 else {**named, "stream": stream}
        r = await world.post("/v1/chat/completions", body, direct())
        assert r.status_code == 200, r.text
        row = world.rows()[-1]
        assert row["official_pico"] is not None
        assert row["bill_pico"] <= row["official_pico"], row
        assert row["bill_micro"] * PICO_PER_MICRO <= row["official_pico"], row


# The model's prompt limit (review of 92660d3): the upper bound is never clamped at it.


def limited_long_context(world, limit: int, threshold: int = 2_000) -> PriceRow:
    import dataclasses

    base = make_price_row("retail/h", 100_000, 500_000, 10_000, 125_000, 200_000)
    lc = PriceRow(in_pico=500_000, out_pico=2_500_000, cached_in_pico=50_000)
    caching_model(
        world, "explicit", retail=with_extras(base, long_context=LongContext(threshold, lc))
    )
    cat = world.gw.catalog
    world.gw.catalog = dataclasses.replace(
        cat, max_input_tokens={**cat.max_input_tokens, W.MODEL: limit}
    )
    return lc


@pytest.mark.parametrize("bought", [False, True])
@pytest.mark.parametrize("credit", [1_100, 1_400, 1_800, 2_200])
async def test_the_reviewers_limit_probe_never_goes_below_zero(world, bought, credit):
    """Limit and threshold 2,000; 3,400 bytes (estimate 1,956: within the limit), 3,400
    tokens reported. Before 92660d3: reserved at 2,000 tokens (clamped), settled at 3,400:
    -$0.00064 on $0.0011. Now every account's crossing prompt is reserved at its upper bound,
    unclamped, at the long-context rates: served when the balance covers it, else 402
    (review of ce72337: a never-bought account is reserved, not refused 400)."""
    lc = limited_long_context(world, 2_000)
    starter(world, credit, bought=bought)
    text = "x" * 3_400
    one_token_per_byte(world, text, 16, lc)
    body = {"model": W.MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": text}]}
    r = await world.post("/v1/chat/completions", body, direct())
    await world.settle()
    assert world.sb.balance(W.USER) >= 0
    if credit < 2_200:
        assert r.status_code == 402 and world.openrouter.calls == 0
    else:
        assert r.status_code == 200, r.text
        assert world.rows()[-1]["bill_micro"] <= credit


@pytest.mark.parametrize("credit, served", [(1_000_000, True), (30_000, False)])
async def test_a_long_prompt_from_a_never_bought_account_is_reserved_not_refused(
    world, credit, served
):
    """Review of ce72337 (E): 150 kB of text on a model whose list price holds to 100,000
    tokens (about 40,000 real tokens; 75,256 by the estimate, within the limit). Reserved at
    150,000+ tokens at the long-context rates: served on $1, 402 with max_tokens_fit on 3
    cents; never a 400."""
    lc = limited_long_context(world, 100_000, threshold=100_000)
    starter(world, credit, bought=False)
    text = "word " * 30_000
    world.openrouter.usage = {"prompt_tokens": 40_000, "completion_tokens": 64}
    world.openrouter.cost_text = "%.12f" % ((40_000 * 100_000 + 64 * 500_000) / 1e12)
    body = {"model": W.MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": text}]}
    r = await world.post("/v1/chat/completions", body, direct())
    await world.settle()
    if served:
        assert r.status_code == 200, r.text
    else:
        err = worst_case_refusal(r)
        assert "max_tokens_fit" in err and world.openrouter.calls == 0
    assert world.sb.balance(W.USER) >= 0
    assert lc.in_pico > 0


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_property_a_never_bought_account_never_goes_below_zero_under_a_limit(world, seed):
    """Random byte lengths around a model's prompt limit and a long-context threshold, a
    supplier reporting one token per byte (the most a byte-level tokenizer can count) and
    charging the official price: answered or refused 402; never negative. (Until
    2026-12-13 a prompt whose estimate was above the limit was refused 400; it is now
    served at the long-context rates.)
    Residual (documented in CONTRACTS 2a): a supplier that reports MORE input tokens than
    the prompt's bytes, or more output than max_tokens, on an aggregator route."""
    rng = random.Random(9266 + seed)
    lc = limited_long_context(world, 6_000, threshold=3_000)
    starter(world, 8_000, bought=False)  # $0.008
    seen = set()
    for _ in range(30):
        text = "w" * rng.randint(1, 13_000)
        out = rng.randint(1, 200)
        one_token_per_byte(world, text, rng.randint(1, out), lc)
        body = {
            "model": W.MODEL,
            "max_tokens": out,
            "messages": [{"role": "user", "content": text}],
        }
        before = world.openrouter.calls
        r = await world.post("/v1/chat/completions", body, direct())
        await world.settle()
        seen.add(r.status_code)
        assert r.status_code in (200, 402), r.text
        if r.status_code != 200:
            assert world.openrouter.calls == before  # refused before any supplier call
        assert world.sb.balance(W.USER) >= 0
    assert 200 in seen
