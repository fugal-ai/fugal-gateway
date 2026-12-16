"""The reviewer's fuzz of the running slot (review 2, 2026-12-06), kept as a permanent test:
random starts, streamed and not, client cancels at random times, streams never read, and
slow accounting. Invariants: the account's running and paid-running counts and the supplier
calls producing at once never exceed the cap; what is reserved never exceeds the credit;
every count is back to zero at the end; the balance never goes below zero. A few seeds run
in CI; set FUGAL_GATEWAY_LONG_FUZZ=1 for 20 more."""

from __future__ import annotations

import asyncio
import os
import random as _random

import pytest

from tests.fakes.upstream import FakeUpstream

from . import world as W
from .test_absorb_brake import RETAIL
from .test_exposure import bearer
from .test_never_purchased import starter
from .test_prompt_caching import MARKET, caching_model, direct

PROMPT = "Say hello for the launch rehearsal."


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    caching_model(w, "automatic", retail=RETAIL)
    yield w
    await w.aclose()


def body(**kw):
    return {"model": W.MODEL, "messages": [{"role": "user", "content": PROMPT}], **kw}


def _make_cancellable(world) -> None:
    """The aggregator cancels on a disconnect (review 5) and reads its usage after the fact."""
    import dataclasses

    from fugal_gateway.contracts.money import Usage
    from fugal_gateway.suppliers.base import CancelCapability

    sup = world.gw.suppliers["openrouter"]
    sup.cancel_capability = CancelCapability(True, True, "test")

    async def usage_after_cancel(route, request_id):
        return Usage(input_tokens=17, output_tokens=3), "0.000064"

    sup.usage_after_cancel = usage_after_cancel
    world.gw.config = dataclasses.replace(
        world.gw.config, cancel_on_disconnect=frozenset({"openrouter"}), cancel_usage_window_s=0.3
    )


async def _fuzz(world, monkeypatch, seed, bought, cancel=False):
    rng = _random.Random(seed)
    credit = 2_000_000  # $2
    starter(world, credit, bought=bought)
    cap = 8 if bought else 4
    ex = world.gw.exposure
    inflight = {"n": 0, "max": 0, "open": 0, "open_max": 0}
    original_sse = FakeUpstream._sse

    async def counted_sse(self, model):
        inflight["n"] += 1
        inflight["open"] += 1
        inflight["open_max"] = max(inflight["open_max"], inflight["open"])
        inflight["max"] = max(inflight["max"], inflight["n"])
        done = False
        try:
            async for b in original_sse(self, model):
                if b.startswith(b"data: [DONE]"):
                    done = True
                    inflight["n"] -= 1  # the supplier has finished producing
                yield b
        finally:
            inflight["open"] -= 1
            if not done:
                inflight["n"] -= 1

    monkeypatch.setattr(FakeUpstream, "_sse", counted_sse)
    if cancel:
        _make_cancellable(world)
    world.openrouter.chunks = ["a", "b", "c", "d", "e"]
    world.openrouter.delay_s = 0.01
    world.openrouter.usage = {"prompt_tokens": 17, "completion_tokens": 9}
    world.openrouter.cost_text = "0.000124"
    settler = world.gw.settler
    original = settler.record_and_settle

    async def slow_settle(*a, **kw):
        await asyncio.sleep(rng.uniform(0, 0.25))
        return await original(*a, **kw)

    settler.record_and_settle = slow_settle
    violations: list[str] = []
    stop = asyncio.Event()

    async def monitor():
        while not stop.is_set():
            if ex.running(W.USER) > cap:
                violations.append(f"running {ex.running(W.USER)}")
            if ex.paid_running(W.USER) > cap:
                violations.append(f"paid_running {ex.paid_running(W.USER)}")
            if inflight["n"] > cap:
                violations.append(f"upstream in flight {inflight['n']}")
            if ex.reserved_pico(W.USER) > credit * 1_000_000:
                violations.append(f"reserved {ex.reserved_pico(W.USER)}")
            await asyncio.sleep(0.002)

    statuses: list[object] = []

    async def client(c, i):
        for _ in range(6):
            stream = rng.random() < 0.5
            cancel = rng.choice([None, None, rng.uniform(0.0, 0.12)])
            req = {**body(max_tokens=10), "stream": stream}

            async def go(stream=stream, req=req):
                if stream:
                    async with c.stream(
                        "POST", "/v1/chat/completions", json=req, headers={**bearer(), **direct()}
                    ) as r:
                        if rng.random() < 0.2:
                            return r.status_code  # never read the body
                        async for _ in r.aiter_bytes():
                            pass
                        return r.status_code
                r = await c.post("/v1/chat/completions", json=req, headers={**bearer(), **direct()})
                return r.status_code

            try:
                if cancel is None:
                    statuses.append(await go())
                else:
                    statuses.append(await asyncio.wait_for(go(), cancel))
            except (TimeoutError, Exception) as e:  # noqa: BLE001
                statuses.append(type(e).__name__)
            await asyncio.sleep(rng.uniform(0, 0.03))

    mon = asyncio.create_task(monitor())
    async with world.client() as c:
        await asyncio.gather(*(client(c, i) for i in range(12)))
    await world.settle()
    stop.set()
    await mon
    assert not violations, violations[:5]
    assert ex.running(W.USER) == 0 and ex.paid_running(W.USER) == 0
    assert ex.reserved_pico(W.USER) == 0
    assert not ex._running and not ex._confirmed and not ex._reserved_count
    assert not ex._ip_running
    assert world.sb.balance(W.USER) >= 0


@pytest.mark.parametrize("cancel", [False, True], ids=["read", "cancel"])
@pytest.mark.parametrize("seed", [1, 2])
@pytest.mark.parametrize("bought", [True, False])
async def test_fuzz_running_slots(world, monkeypatch, seed, bought, cancel):
    await _fuzz(world, monkeypatch, seed, bought, cancel)


@pytest.mark.skipif(
    not os.environ.get("FUGAL_GATEWAY_LONG_FUZZ"), reason="long fuzz: set FUGAL_GATEWAY_LONG_FUZZ=1"
)
@pytest.mark.parametrize("cancel", [False, True], ids=["read", "cancel"])
@pytest.mark.parametrize("seed", range(3, 23))
@pytest.mark.parametrize("bought", [True, False])
async def test_fuzz_running_slots_long(world, monkeypatch, seed, bought, cancel):
    await _fuzz(world, monkeypatch, seed, bought, cancel)
