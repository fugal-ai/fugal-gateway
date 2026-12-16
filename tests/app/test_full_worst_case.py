"""One reservation rule (2026-12-05, review of ba2fb42, the lead's decision): every account
is admitted on its FULL worst case, so nobody goes below zero from the estimate. A
purchaser's bill stays what it used (no cap); the running cap stays 8."""

from __future__ import annotations

import random

import pytest

from . import world as W
from .test_exposure import bearer, together
from .test_never_purchased import slow, starter


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    yield w
    await w.aclose()


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
@pytest.mark.parametrize("stream", [False, True])
async def test_a_purchasers_balance_never_goes_below_zero_for_usage_up_to_the_budget(
    world, seed, stream
):
    """Eight router requests at once, each reporting random usage up to the budget it was
    sent (the entry's 32000, or fitted to the balance) and an honest cost, against random
    small balances."""
    rng = random.Random(seed * 10 + stream)
    for _ in range(3):
        starter(world, rng.choice([200_000, 500_000, 1_000_000, 3_000_000]), bought=True)

        def up_to_what_was_sent(body, rng=rng):
            # The supplier uses any output up to the max_tokens it was SENT (the entry's
            # budget, or what the gateway fitted to the balance).
            out = rng.randint(1, int(body["max_tokens"]))
            cost = "%.12f" % ((40 * 1_250_000 + out * 10_000_000) / 1e12)
            return {"prompt_tokens": 40, "completion_tokens": out}, cost

        world.openrouter.per_request = up_to_what_was_sent
        slow(world)
        rs = await together(world, [("/v1/chat/completions", W.chat(stream=stream), bearer())] * 8)
        assert all(r.status_code in (200, 402) for r in rs)
        assert world.sb.balance(W.USER) >= 0


async def test_twenty_dollars_still_runs_eight_router_requests_at_once(world):
    """A typical pick (budget 32000 output tokens at $10 per million, x1.4: about $0.45 at
    full budget): 8 at once fit in $20."""
    starter(world, 20_000_000, bought=True)
    slow(world)
    rs = await together(world, [("/v1/chat/completions", W.chat(), bearer())] * 8)
    assert [r.status_code for r in rs] == [200] * 8
