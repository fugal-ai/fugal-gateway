"""A running slot is given back when the answer is delivered, not when it is accounted for
(2026-12-06, launch rehearsal B9a / E6): a client that never has more than its cap in
flight, one request after another, is never refused ``too_many_running``, however slow the
accounting is. The reservation, which is what bounds the money, stays held until the
accounts are written: freeing the slot early cannot let an account spend past its balance.
"""

from __future__ import annotations

import asyncio
from typing import Any

from . import world as W
from .helpers import RawCall
from .test_exposure import bearer, slow
from .test_never_purchased import starter

SETTLE_S = 0.4  # how long each settlement takes here (production: Supabase round trips)


def slow_accounting(world: W.World, seconds: float = SETTLE_S) -> list[int]:
    """Every settlement waits ``seconds`` before it is written. Returns a list the wrapper
    appends the reserved total to at each settlement's start (to watch the holds)."""
    settler = world.gw.settler
    original = settler.record_and_settle
    seen: list[int] = []

    async def record_and_settle(*a: Any, **kw: Any) -> Any:
        seen.append(world.gw.exposure.reserved_pico(W.USER))
        await asyncio.sleep(seconds)
        return await original(*a, **kw)

    settler.record_and_settle = record_and_settle  # tests only
    return seen


async def workers(
    world: W.World, n: int, per_worker: int, body: dict[str, Any], *, stream: bool = False
) -> list[int]:
    """``n`` clients, each sending ``per_worker`` requests one after another (never more
    than ``n`` in flight). Returns every status."""
    statuses: list[int] = []

    async def one(c: Any) -> None:
        for _ in range(per_worker):
            r = await c.post(
                "/v1/chat/completions", json={**body, "stream": stream}, headers=bearer()
            )
            statuses.append(r.status_code)
            assert r.status_code != 429, r.text

    async with world.client() as c:
        await asyncio.gather(*(one(c) for _ in range(n)))
    await world.settle()
    return statuses


async def test_never_bought_workers_at_the_cap_back_to_back_are_never_refused(world):
    starter(world, 1_000_000)
    slow_accounting(world)
    statuses = await workers(world, 4, 6, W.chat(model=W.MODEL, max_tokens=5))
    assert statuses == [200] * 24
    assert world.gw.exposure.running(W.USER) == 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_paid_workers_at_the_cap_back_to_back_are_never_refused(world):
    world.paid(credit_micro=50_000_000)
    slow_accounting(world)
    statuses = await workers(world, 8, 4, W.chat(model=W.MODEL, max_tokens=5))
    assert statuses == [200] * 32


async def test_streamed_workers_at_the_cap_back_to_back_are_never_refused(world):
    starter(world, 1_000_000)
    slow_accounting(world)
    statuses = await workers(world, 4, 4, W.chat(model=W.MODEL, max_tokens=5), stream=True)
    assert statuses == [200] * 16


async def test_one_over_the_cap_at_once_is_still_refused(world):
    starter(world, 1_000_000)
    slow(world)  # every answer takes 0.2 s: five sent together overlap
    slow_accounting(world)
    async with world.client() as c:
        rs = await asyncio.gather(
            *(
                c.post(
                    "/v1/chat/completions",
                    json=W.chat(model=W.MODEL, max_tokens=5),
                    headers=bearer(),
                )
                for _ in range(5)
            )
        )
    await world.settle()
    codes = sorted(r.status_code for r in rs)
    assert codes == [200, 200, 200, 200, 429]
    (refused,) = [r for r in rs if r.status_code == 429]
    assert refused.json()["error"]["code"] == "too_many_running"
    assert refused.json()["error"]["limit"] == 4


async def test_the_reservation_stays_held_until_the_accounts_are_written(world):
    world.paid()
    seen = slow_accounting(world, 0.5)
    async with world.client() as c:
        r = await c.post(
            "/v1/chat/completions", json=W.chat(model=W.MODEL, max_tokens=5), headers=bearer()
        )
        assert r.status_code == 200
        # Delivered: the slot is back, the money is still held while the settlement runs.
        assert world.gw.exposure.running(W.USER) == 0
        assert world.gw.exposure.paid_running(W.USER) == 0
        assert world.gw.exposure.reserved_pico(W.USER) > 0
    await world.settle()
    assert seen and seen[0] > 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_slow_accounting_cannot_take_an_account_below_zero(world):
    """N requests finish delivery while their accounting is slow: their reservations are
    still held, so the next requests are admitted only on what is left. The balance never
    goes below zero, and the reserved total never exceeds the balance."""
    # $0.10 of credit; each answer reserves about $0.058 (max_tokens 4096 at the router's
    # entry price): one fits at a time. Every answer really costs a few hundred micro.
    starter(world, 100_000)
    seen = slow_accounting(world, 0.3)
    statuses: list[int] = []
    reserved_max = 0

    async def one(c: Any) -> None:
        nonlocal reserved_max
        for _ in range(5):
            r = await c.post("/v1/chat/completions", json=W.chat(max_tokens=4096), headers=bearer())
            statuses.append(r.status_code)
            reserved_max = max(reserved_max, world.gw.exposure.reserved_pico(W.USER))
            if r.status_code == 402:
                assert r.json()["error"]["code"] == "worst_case_exceeds_balance"
            await asyncio.sleep(0.01)

    async with world.client() as c:
        await asyncio.gather(*(one(c) for _ in range(4)))
    await world.settle()
    assert 429 not in statuses
    assert 200 in statuses and 402 in statuses  # held money refused some, never the slots
    assert max(seen + [reserved_max]) <= 100_000 * 1_000_000  # never more held than the credit
    assert world.sb.balance(W.USER) >= 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_a_buyer_gone_mid_stream_gives_the_slot_back_after_the_supplier_read(world):
    world.paid()
    slow_accounting(world, 1.0)
    world.openrouter.delay_s = 0.3  # each chunk
    call = RawCall(
        world.app,
        "/v1/chat/completions",
        W.chat(model=W.MODEL, max_tokens=64, stream=True),
        bearer(),
    ).start()
    await call.until(lambda c: len(c.chunks) >= 2)
    assert world.gw.exposure.running(W.USER) == 1
    await call.hang_up()
    # The relay reads the upstream to its usage frame (within the grace), then the slot is
    # back while the settlement (1 s here) is still being written.
    for _ in range(100):
        if world.gw.exposure.running(W.USER) == 0:
            break
        await asyncio.sleep(0.02)
    assert world.gw.exposure.running(W.USER) == 0
    assert world.gw.exposure.reserved_pico(W.USER) > 0
    await world.settle()
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_a_failure_before_the_first_byte_gives_the_slot_back_when_answered(world):
    world.paid()
    slow_accounting(world)
    world.openrouter.statuses = [503] * 10
    async with world.client() as c:
        r = await c.post(
            "/v1/chat/completions", json=W.chat(model=W.MODEL, max_tokens=5), headers=bearer()
        )
        assert r.status_code == 503
        assert world.gw.exposure.running(W.USER) == 0
    await world.settle()
    assert world.gw.exposure.reserved_pico(W.USER) == 0
