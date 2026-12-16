"""A router request without max_tokens is fitted to the balance, not refused (2026-12-05,
review of 2dae554).

The gateway chooses the output budget itself: the pick's entry budget when the balance
(less the account's other holds) covers its full worst case; otherwise the largest budget
that fits, provided it is at least the entry's floor (``answer.router_fit_floor``:
``max(4096, 4 x the entry's mean output)``, at least the family's reasoning floor). That
budget is what is sent and what is held, and the answer says so (``max_tokens_applied``).
Below the floor, 402. A request that sends max_tokens is unchanged."""

from __future__ import annotations

import random

import pytest

from . import world as W
from .test_exposure import bearer, together
from .test_never_purchased import reservations, slow, starter

# The test pick: gpt-6.1-sol@high, budget 32000, mean 2500 (floor 10000), $10/M out x1.4.
FLOOR = 10_000
PER_TOKEN_MICRO = 14  # $14 per million output tokens at the 1.4 margin


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    yield w
    await w.aclose()


def honest_up_to_sent(world, rng: random.Random) -> None:
    def usage(body):
        out = rng.randint(1, int(body["max_tokens"]))
        cost = "%.12f" % ((40 * 1_250_000 + out * 10_000_000) / 1e12)
        return {"prompt_tokens": 40, "completion_tokens": out}, cost

    world.openrouter.per_request = usage


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bought", [False, True])
async def test_a_fitted_budget_is_sent_held_and_said(world, monkeypatch, bought, stream):
    seen = reservations(monkeypatch)
    starter(world, 300_000, bought=bought)  # $0.30: about 21,000 output tokens of 32000
    r = await world.post("/v1/chat/completions", W.chat(stream=stream))
    assert r.status_code == 200, r.text
    plan = seen[-1]
    assert FLOOR <= plan.max_tokens < 32_000
    assert world.openrouter.requests[-1].json["max_tokens"] == plan.max_tokens  # sent
    assert plan.max_tokens_applied == plan.max_tokens
    assert plan.hold.reserved_pico <= 300_000 * 1_000_000  # held within the balance
    if not stream:
        assert r.json()["fugal"]["max_tokens_applied"] == plan.max_tokens
    else:
        assert '"max_tokens_applied"' in r.text


async def test_the_full_budget_when_the_balance_covers_it(world, monkeypatch):
    seen = reservations(monkeypatch)
    starter(world, 5_000_000, bought=True)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    assert seen[-1].max_tokens == 32_000 and seen[-1].max_tokens_applied is None


@pytest.mark.parametrize("bought", [False, True])
async def test_below_the_floor_it_is_refused(world, bought):
    starter(world, (FLOOR - 1_000) * PER_TOKEN_MICRO, bought=bought)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 402, r.text
    err = r.json()["error"]
    assert (
        err["code"] == "worst_case_exceeds_balance"
        and f"never less than {FLOOR} tokens" in err["message"]
    )
    assert 0 <= err["max_tokens_fit"] < FLOOR and world.openrouter.calls == 0


async def test_a_sent_max_tokens_is_unchanged(world, monkeypatch):
    seen = reservations(monkeypatch)
    starter(world, 300_000, bought=True)
    r = await world.post("/v1/chat/completions", W.chat(max_tokens=30_000))
    assert r.status_code == 402  # 30000 tokens do not fit in $0.30: not fitted
    r = await world.post("/v1/chat/completions", W.chat(max_tokens=2_000))
    assert r.status_code == 200 and seen[-1].max_tokens == 2_000
    assert seen[-1].max_tokens_applied is None


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bought", [False, True])
async def test_eight_fitted_requests_at_once_never_take_the_balance_below_zero(
    world, seed, stream, bought
):
    rng = random.Random(f"{seed}-{stream}-{bought}")
    for _ in range(2):
        starter(world, rng.choice([200_000, 450_000, 900_000, 2_000_000]), bought=bought)
        honest_up_to_sent(world, rng)
        slow(world)
        rs = await together(world, [("/v1/chat/completions", W.chat(stream=stream), bearer())] * 8)
        assert all(r.status_code in (200, 402, 429) for r in rs)
        assert world.sb.balance(W.USER) >= 0
        sent = [q.json["max_tokens"] for q in world.openrouter.requests]
        assert all(FLOOR <= n <= 32_000 for n in sent)


# An even share (review of 394b210): min(budget, max(floor, share)), where share is what
# the free room leaves after this request's input, divided by the answers the account may
# still start at once (its running cap less its paid requests running).

ASTRA_FLOOR = 12_000  # max(4096, 4 x the entry's mean 3000)


@pytest.fixture
def astra(world, monkeypatch):
    """The costliest real entry's shape: 128000 tokens at $40/M out (x1.4 here: $56/M)."""
    from .test_never_purchased import ASTRA, ASTRA_ENTRY, ASTRA_PRICES

    monkeypatch.setitem(W.MENU_PRICES, ASTRA, ASTRA_PRICES)
    world.picker.entries = (*world.picker.entries, ASTRA_ENTRY)
    world.picker.always = ASTRA
    return world


async def test_a_lone_request_on_a_rich_balance_gets_the_full_budget(astra, monkeypatch):
    seen = reservations(monkeypatch)
    starter(astra, 200_000_000, bought=True)  # $200: an eighth is $25, above $7.17
    r = await astra.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200 and seen[-1].max_tokens == 128_000
    assert seen[-1].max_tokens_applied is None


@pytest.mark.parametrize("stream", [False, True])
async def test_alone_and_with_three_running_each_gets_an_even_share(astra, monkeypatch, stream):
    """$6.50 on the $56/M pick (its full budget, $7.17, does not fit): an eighth each,
    about 14,500 tokens (above the 12000 floor), alone or with 3 running."""
    seen = reservations(monkeypatch)
    starter(astra, 6_500_000, bought=True)
    r = await astra.post("/v1/chat/completions", W.chat(stream=stream))
    assert r.status_code == 200
    alone = seen[-1].max_tokens
    assert 13_000 < alone < 15_500 and seen[-1].max_tokens_applied == alone
    slow(astra)
    rs = await together(astra, [("/v1/chat/completions", W.chat(stream=stream), bearer())] * 4)
    assert [x.status_code for x in rs] == [200] * 4
    got = [p.max_tokens for p in seen[-4:]]
    # The 4th, with 3 running: the same share (to within the others' input holds).
    assert all(abs(n - alone) <= alone // 50 for n in got), got


async def test_eight_at_once_on_twenty_dollars_at_forty_per_million_are_all_served(
    astra, monkeypatch
):
    seen = reservations(monkeypatch)
    starter(astra, 20_000_000, bought=True)
    slow(astra)
    rs = await together(astra, [("/v1/chat/completions", W.chat(), bearer())] * 8)
    assert [x.status_code for x in rs] == [200] * 8
    assert all(ASTRA_FLOOR <= p.max_tokens <= 128_000 for p in seen)
    assert sorted(p.max_tokens for p in seen)[-1] == 128_000  # the first, alone: full


async def test_a_starter_dollar_on_the_dear_pick_gets_the_floor_then_a_402(astra, monkeypatch):
    """$1 on the $56/M pick: an even share (a quarter, about 4,400 tokens) is under the
    12000 floor, so the first gets the floor ($0.67); the second does not fit: 402."""
    seen = reservations(monkeypatch)
    starter(astra, 1_000_000, bought=False)
    slow(astra)
    rs = await together(astra, [("/v1/chat/completions", W.chat(), bearer())] * 2)
    assert sorted(x.status_code for x in rs) == [200, 402]
    assert [p.max_tokens for p in seen] == [ASTRA_FLOOR]
    assert astra.sb.balance(W.USER) >= 0


@pytest.mark.parametrize("seed", range(6))
async def test_the_sum_of_holds_never_exceeds_the_balance_and_each_gets_the_floor(
    astra, monkeypatch, seed
):
    rng = random.Random(seed)
    seen = reservations(monkeypatch)
    bought = rng.random() < 0.5
    credit = rng.randint(500_000, 30_000_000)
    starter(astra, credit, bought=bought)
    slow(astra)
    n = rng.randint(1, 8)
    rs = await together(astra, [("/v1/chat/completions", W.chat(), bearer())] * n)
    admitted = [p for p in seen if p.hold.admitted]
    # All overlapped (slow answers): every hold was taken while the others were held.
    assert sum(p.hold.reserved_pico for p in admitted) <= credit * 1_000_000
    assert all(p.max_tokens >= ASTRA_FLOOR for p in admitted)
    assert len(admitted) == sum(x.status_code == 200 for x in rs)


# A lone request gets the full budget when it fits (review of b6625cb).


@pytest.mark.parametrize(
    "credit, expect",
    [(2_000_000, 32_000), (450_000, 32_000), (300_000, None)],  # the reviewer's balances
)
async def test_a_lone_request_gets_the_full_budget_when_it_fits(world, monkeypatch, credit, expect):
    seen = reservations(monkeypatch)
    starter(world, credit, bought=True)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200, r.text
    if expect is not None:
        assert seen[-1].max_tokens == expect and seen[-1].max_tokens_applied is None
    else:  # the full budget (~$0.45) does not fit: an eighth, at least the floor
        assert FLOOR <= seen[-1].max_tokens < 32_000


async def test_a_second_request_while_the_first_holds_the_full_budget(astra, monkeypatch):
    """$10 on the $56/M pick: the first, alone, holds the full budget ($7.17); the next
    get their share of what is left, here under the floor, so the floor, while it fits."""
    seen = reservations(monkeypatch)
    starter(astra, 10_000_000, bought=True)
    slow(astra)
    rs = await together(astra, [("/v1/chat/completions", W.chat(), bearer())] * 6)
    got = sorted((p.max_tokens for p in seen), reverse=True)
    assert got[0] == 128_000 and all(n == ASTRA_FLOOR for n in got[1:])
    assert sum(x.status_code == 200 for x in rs) == len(seen)
    assert sum(p.hold.reserved_pico for p in seen) <= 10_000_000 * 1_000_000
