"""By construction (2026-12-05, review of a5e4f28, item 0): an account that has never
bought credit is never billed more than was held for its request.

On every route class and both products, the request's bills in all are capped at its
reservation (``hold.reserved_pico``); the house absorbs the excess, recorded on the
request's log line and counted in the operator ``/health``. So such an account's balance
never goes below zero, WHATEVER a supplier reports. A purchaser is unchanged."""

from __future__ import annotations

import random

import pytest

from fugal_gateway.catalog import make_price_row
from fugal_gateway.handlers.run import RESOLD_OVER_BOUND, SUPPLIER_OVER_BOUND

from . import world as W
from .test_exposure import bearer, together
from .test_never_purchased import starter
from .test_prompt_caching import MARKET, caching_model, direct


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    yield w
    await w.aclose()


def over_report(world, rng: random.Random) -> None:
    """Every supplier reports usage far above any bound the gateway could hold, and a
    cost to match (an honest bill for what it says it ran)."""
    for up in (world.openrouter, world.cheaper, world.host):
        n_in = rng.randint(10_000, 5_000_000)
        n_out = rng.randint(5_000, 1_000_000)
        up.usage = {"prompt_tokens": n_in, "completion_tokens": n_out}
        up.cost_text = "%.12f" % ((n_in * 2_000_000 + n_out * 10_000_000) / 1e12)


# Each route class reachable here: the aggregator (a named model, Direct), the reseller (a
# named model, Best price), the attested host (the other named model) and the router's pick.
CASES = {
    "aggregator": lambda s: ({"model": W.MODEL, "max_tokens": 64, "stream": s}, direct()),
    "reseller": lambda s: ({"model": W.MODEL, "max_tokens": 64, "stream": s}, {}),
    "attested_host": lambda s: ({"model": W.OTHER_MODEL, "max_tokens": 64, "stream": s}, {}),
    "router": lambda s: (W.chat(max_tokens=64, stream=s), {}),
}


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", sorted(CASES))
async def test_a_never_bought_balance_never_goes_below_zero_whatever_is_reported(
    world, case, stream, seed
):
    rng = random.Random(f"{case}-{stream}-{seed}")
    caching_model(world, "automatic", retail=make_price_row("retail/x", 2_000_000, 10_000_000))
    credit = rng.choice([20_000, 60_000, 200_000, 1_000_000])
    starter(world, credit, bought=False)
    served = 0
    for _ in range(3):
        over_report(world, rng)
        body, headers = CASES[case](stream)
        body = {**body, "messages": [{"role": "user", "content": "q" * rng.randint(1, 4_000)}]}
        rs = await together(
            world, [("/v1/chat/completions", body, {**bearer(), **headers})] * rng.randint(1, 4)
        )
        served += sum(r.status_code == 200 for r in rs)
        assert all(r.status_code in (200, 402, 429) for r in rs), [r.text for r in rs]
        assert world.sb.balance(W.USER) >= 0, (case, stream, credit)
    assert served > 0
    anomalies = (await world.get("/health", headers=bearer())).json()
    # Since 2026-12-06 the billed usage is bounded first (input at what was held, output at
    # max_tokens), so the excess shows as usage over the bound; a bill still above the
    # reservation is held to it as before.
    counted = world.gw.stats.anomalies
    assert (
        counted.get("bill_over_reservation", 0)
        + counted.get(SUPPLIER_OVER_BOUND, 0)
        + counted.get(RESOLD_OVER_BOUND, 0)
        > 0
    ), anomalies


async def test_each_bill_is_at_most_its_reservation_and_the_excess_is_recorded(world):
    """The reviewer's probe: max_tokens 100, the supplier bills 5,000 output tokens (its
    reasoning, counted outside max_tokens), $0.003 of credit. Before: -$0.047."""
    caching_model(world, "automatic", retail=make_price_row("retail/x", 2_000_000, 10_000_000))
    starter(world, 3_000, bought=False)
    world.openrouter.usage = {
        "prompt_tokens": 10,
        "completion_tokens": 5_000,
        "completion_tokens_details": {"reasoning_tokens": 4_900},
    }
    world.openrouter.cost_text = "%.12f" % ((10 * 2_000_000 + 5_000 * 10_000_000) / 1e12)
    body = {"model": W.MODEL, "max_tokens": 100, "messages": [{"role": "user", "content": "x"}]}
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 200, r.text
    assert world.sb.balance(W.USER) >= 0
    row = world.rows()[-1]
    assert row["bill_pico"] < row["cost_pico"]  # the house absorbed the excess
    # Since 2026-12-06 the bill counts at most max_tokens (100), so it is within the
    # reservation without being held to it; the over-report is counted.
    assert row["output_tokens"] == 100
    assert row["bill_pico"] == 10 * 2_000_000 + 100 * 10_000_000
    assert world.gw.stats.anomalies[SUPPLIER_OVER_BOUND] == 1


async def test_a_purchaser_is_billed_at_most_max_tokens_too(world):
    """Until 2026-12-06 a purchaser paid the 5,000 reported tokens for max_tokens 100 (a
    documented residual). The owner's rule (launch rehearsal E3b): every account's billed
    output is at most max_tokens plus the model's documented allowance (none here)."""
    caching_model(world, "automatic", retail=make_price_row("retail/x", 2_000_000, 10_000_000))
    starter(world, 1_000_000, bought=True)
    world.openrouter.usage = {"prompt_tokens": 10, "completion_tokens": 5_000}
    world.openrouter.cost_text = "%.12f" % ((10 * 2_000_000 + 5_000 * 10_000_000) / 1e12)
    body = {"model": W.MODEL, "max_tokens": 100, "messages": [{"role": "user", "content": "x"}]}
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 200
    row = world.rows()[-1]
    assert row["output_tokens"] == 100
    assert row["bill_pico"] == 10 * 2_000_000 + 100 * 10_000_000
    assert row["cost_pico"] == 10 * 2_000_000 + 5_000 * 10_000_000  # kept: we owe it
    assert "bill_over_reservation" not in world.gw.stats.anomalies
    assert world.gw.stats.anomalies[SUPPLIER_OVER_BOUND] == 1


@pytest.mark.parametrize("bought", [False, True])
async def test_reservations_are_whole_microdollars_so_concurrent_bills_fit(
    world, monkeypatch, bought
):
    """Review of ba2fb42, item 3: balance 2 microdollars, two requests at once reserved
    500,290 and 1,499,290 picodollars; each bill is rounded up when settled (1 + 2), so
    both admitted took the balance to -1. Each reservation is now rounded up to a whole
    microdollar at admission: the second does not fit."""
    import asyncio

    from .test_never_purchased import reservations

    caching_model(world, "automatic", retail=make_price_row("retail/tiny", 1, 1_000))
    starter(world, 2, bought=bought)
    world.openrouter.usage = {"prompt_tokens": 10, "completion_tokens": 50_000}
    world.openrouter.cost_text = "0.001"
    world.openrouter.delay_s = 0.05
    seen = reservations(monkeypatch)
    small = {"model": W.MODEL, "max_tokens": 500, "messages": [{"role": "user", "content": "a"}]}
    large = {**small, "max_tokens": 1_499}
    rs = await asyncio.gather(
        world.post("/v1/chat/completions", small, direct()),
        world.post("/v1/chat/completions", large, direct()),
    )
    await world.settle()
    assert all(p.hold.reserved_pico % 1_000_000 == 0 for p in seen)
    assert sorted(r.status_code for r in rs) == [200, 402]
    if not bought:  # a purchaser is billed what the supplier reports it used
        assert world.sb.balance(W.USER) >= 0
