"""The router queue (handlers/picks.py): long prompts answered, abandoned passes bounded,
a bounded queue with a clear refusal, and short prompts not stuck behind long ones.

A fake slow router stands in for the forward pass: a function that blocks on an event, so
each test decides exactly when a pass ends."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from fugal_gateway.config import GatewayConfig
from fugal_gateway.handlers.picks import (
    REFUSAL_WINDOW_S,
    REFUSALS_REPORTED,
    ROUTE,
    ROUTER_MAX_TOKENS,
    SECONDS_PER_TOKEN,
    STUCK_MARGIN_S,
    ClientGone,
    PickRunner,
    RouterBusy,
    estimate_pass_s,
    unless_gone,
)
from tests.app import world as W


class Router:
    """Blocking passes that end when told to; records the order passes started in."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.gates: dict[str, threading.Event] = {}
        self.lock = threading.Lock()

    def gate(self, name: str) -> threading.Event:
        return self.gates.setdefault(name, threading.Event())

    def run(self, name: str) -> str:
        with self.lock:
            self.started.append(name)
        self.gate(name).wait(5.0)
        return name


async def until(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


def test_the_defaults_answer_a_prompt_at_the_cap_on_the_production_box():
    """Measured 2026-12-05 on the pass's 4 threads: about 10 ms per token, 21 s at the cap
    (it was 17 ms, 34 s at 1,900 tokens, under a 2-core quota on 2026-11-28). The default
    pass budget covers the cap with a wide margin, even at the old speed."""
    cfg = GatewayConfig.from_env({})
    at_cap = estimate_pass_s(10**9)
    assert at_cap == pytest.approx(0.8 + ROUTER_MAX_TOKENS * SECONDS_PER_TOKEN)
    assert SECONDS_PER_TOKEN == cfg.router_s_per_token == 0.010
    assert (cfg.router_pass_fixed_s, cfg.router_bytes_per_token) == (0.8, 2.0)
    assert 21 < at_cap < 22  # about 21 s measured at the cap, fixed cost included
    # The reviewer's measurements (production, 2026-12-05): 7 words 0.9 s, about 2,048
    # tokens of dense text about 21 s. The estimate covers both.
    assert estimate_pass_s(len(b"what is the capital of france today")) >= 0.9
    dense = "日本語の文章" * 400  # about 2,400 characters, 7,200 bytes: past the cap
    assert estimate_pass_s(len(dense.encode())) >= 21
    assert cfg.pick_timeout_s >= 2 * estimate_pass_s(10**9, 0.017)
    slower = GatewayConfig.from_env({"FUGAL_GATEWAY_ROUTER_S_PER_TOKEN": "0.017"})
    assert slower.router_s_per_token == 0.017
    assert cfg.pick_workers == 1 and cfg.pick_queue == 16 and cfg.pick_wait_s == 60.0
    env = {
        "FUGAL_GATEWAY_PICK_TIMEOUT_S": "120",
        "FUGAL_GATEWAY_PICK_WAIT_S": "30",
        "FUGAL_GATEWAY_PICK_QUEUE": "4",
        "FUGAL_GATEWAY_PICK_WORKERS": "2",
    }
    cfg = GatewayConfig.from_env(env)
    assert (cfg.pick_timeout_s, cfg.pick_wait_s, cfg.pick_queue, cfg.pick_workers) == (
        120.0,
        30.0,
        4,
        2,
    )


async def test_a_slow_pass_within_its_budget_is_answered():
    router = Router()
    runner = PickRunner(timeout_s=2.0, wait_s=2.0)
    task = asyncio.create_task(runner.run(router.run, "long", size=8000))
    await asyncio.sleep(0.3)  # far longer than a short pass; still within the budget
    router.gate("long").set()
    assert await task == "long"
    assert runner.status()["passes"] == 1 and runner.status()["overruns"] == 0


async def test_abandoned_passes_never_pile_up():
    """Callers that give up (or overrun) do not start passes nobody waits for: at most one
    pass is ever in flight, however many callers came and went."""
    router = Router()
    runner = PickRunner(workers=1, timeout_s=0.05, wait_s=0.05, max_waiting=8)
    first = asyncio.create_task(runner.run(router.run, "first"))
    await until(lambda: router.started == ["first"])
    with pytest.raises(RouterBusy):
        await first  # overran its pass budget; its thread keeps running
    others = [asyncio.create_task(runner.run(router.run, f"n{i}")) for i in range(5)]
    for t in others:
        with pytest.raises(RouterBusy):
            await t  # each waited 0.05 s and gave up without starting a pass
    assert router.started == ["first"] and runner.running == 1
    st = runner.status()
    assert st["overruns"] == 1 and st["refused_wait"] == 5 and st["waiting"] == 0
    router.gate("first").set()  # the orphaned pass ends by itself and frees the slot
    await until(lambda: runner.running == 0)
    router.gate("after").set()
    assert await runner.run(router.run, "after") == "after"


async def test_a_full_queue_is_refused_at_once():
    router = Router()
    runner = PickRunner(workers=1, timeout_s=2.0, wait_s=2.0, max_waiting=2)
    busy = asyncio.create_task(runner.run(router.run, "busy"))
    await until(lambda: router.started == ["busy"])
    queued = [asyncio.create_task(runner.run(router.run, f"q{i}")) for i in range(2)]
    await until(lambda: runner.waiting == 2)
    started = time.monotonic()
    with pytest.raises(RouterBusy, match="too many requests"):
        await runner.run(router.run, "one too many")
    assert time.monotonic() - started < 0.1
    assert runner.status()["refused_queue_full"] == 1
    for name in ("busy", "q0", "q1"):
        router.gate(name).set()
    assert await busy == "busy"
    assert sorted(await asyncio.gather(*queued)) == ["q0", "q1"]


async def test_a_short_prompt_goes_ahead_of_a_long_one_already_queued():
    router = Router()
    runner = PickRunner(workers=1, timeout_s=2.0, wait_s=2.0)
    busy = asyncio.create_task(runner.run(router.run, "busy", size=10))
    await until(lambda: router.started == ["busy"])
    long = asyncio.create_task(runner.run(router.run, "long", size=8000))
    await until(lambda: runner.waiting == 1)
    short = asyncio.create_task(runner.run(router.run, "short", size=40))
    await until(lambda: runner.waiting == 2)
    for name in ("busy", "short", "long"):
        router.gate(name).set()
    await asyncio.gather(busy, long, short)
    assert router.started == ["busy", "short", "long"]


async def test_a_long_prompt_is_not_starved_by_later_short_ones():
    """A waiter's place is its arrival plus its own estimated pass: a short prompt that
    arrives after that long one's estimate has elapsed queues behind it."""
    now = [0.0]
    router = Router()
    runner = PickRunner(workers=1, timeout_s=2.0, wait_s=2.0, clock=lambda: now[0])
    busy = asyncio.create_task(runner.run(router.run, "busy"))
    await until(lambda: router.started == ["busy"])
    long = asyncio.create_task(runner.run(router.run, "long", size=8000))  # place ~34.8
    await until(lambda: runner.waiting == 1)
    now[0] = 40.0
    late = asyncio.create_task(runner.run(router.run, "late short", size=40))  # place ~40.2
    await until(lambda: runner.waiting == 2)
    for name in ("busy", "long", "late short"):
        router.gate(name).set()
    await asyncio.gather(busy, long, late)
    assert router.started == ["busy", "long", "late short"]


class Channel:
    """An ASGI receive channel after the body was read: it delivers ``http.disconnect``
    when the client hangs up, as the server does (nothing cancels the handler)."""

    def __init__(self) -> None:
        self.gone = asyncio.Event()

    async def receive(self):
        await self.gone.wait()
        return {"type": "http.disconnect"}


async def test_a_caller_that_hangs_up_while_queued_starts_no_pass():
    router = Router()
    runner = PickRunner(workers=1, timeout_s=2.0, wait_s=2.0)
    busy = asyncio.create_task(runner.run(router.run, "busy"))
    await until(lambda: router.started == ["busy"])
    channel = Channel()
    gone = asyncio.create_task(unless_gone(channel.receive, runner.run(router.run, "gone")))
    stays = asyncio.create_task(runner.run(router.run, "stays"))
    await until(lambda: runner.waiting == 2)
    channel.gone.set()  # http.disconnect arrives on the receive channel
    with pytest.raises(ClientGone):
        await gone
    assert runner.waiting == 1
    router.gate("busy").set()
    router.gate("stays").set()
    assert await stays == "stays"
    assert router.started == ["busy", "stays"]
    await busy
    assert runner.running == 0


async def test_a_hang_up_during_the_pass_lets_it_finish_and_keep_its_slot():
    router = Router()
    runner = PickRunner(workers=1, timeout_s=2.0, wait_s=2.0)
    channel = Channel()
    gone = asyncio.create_task(unless_gone(channel.receive, runner.run(router.run, "gone")))
    await until(lambda: router.started == ["gone"])
    channel.gone.set()
    with pytest.raises(ClientGone):
        await gone
    assert runner.running == 1  # the thread runs on and holds the only slot
    router.gate("gone").set()
    await until(lambda: runner.running == 0)
    assert runner.status()["passes"] == 1


async def test_route_requests_have_their_own_places_behind_answers():
    router = Router()
    runner = PickRunner(workers=1, timeout_s=2.0, wait_s=2.0, max_waiting=1, max_route_waiting=1)
    busy = asyncio.create_task(runner.run(router.run, "busy"))
    await until(lambda: router.started == ["busy"])
    route = asyncio.create_task(runner.run(router.run, "route", kind=ROUTE, size=10))
    await until(lambda: runner.waiting == 1)
    with pytest.raises(RouterBusy):  # the route share is full; answers still have a place
        await runner.run(router.run, "route 2", kind=ROUTE)
    answer = asyncio.create_task(runner.run(router.run, "answer", size=8000))
    await until(lambda: runner.waiting == 2)
    for name in ("busy", "route", "answer"):
        router.gate(name).set()
    await asyncio.gather(busy, route, answer)
    # The answer arrived later and is longer, and still runs before the preview.
    assert router.started == ["busy", "answer", "route"]
    assert runner.status()["refused_queue_full"] == 1
    assert runner.problems() == []  # route refusals are not an operator problem


async def test_a_stuck_pass_and_a_queue_that_keeps_refusing_are_problems():
    now = [0.0]
    router = Router()
    runner = PickRunner(workers=1, timeout_s=10.0, wait_s=2.0, max_waiting=0, clock=lambda: now[0])
    busy = asyncio.create_task(runner.run(router.run, "busy"))
    await until(lambda: router.started == ["busy"])
    assert runner.problems() == []
    now[0] = 10.0 + STUCK_MARGIN_S + 1  # the pass has held the slot well past its limit
    assert runner.problems()[0].startswith("The router is stuck")
    for _ in range(REFUSALS_REPORTED):
        with pytest.raises(RouterBusy):
            await runner.run(router.run, "x")
    assert any("keeps filling up" in p for p in runner.problems())
    now[0] += REFUSAL_WINDOW_S + 1
    router.gate("busy").set()
    await busy
    await until(lambda: runner.running == 0)
    assert runner.problems() == []


async def test_status_is_the_router_queue_block_of_health():
    runner = PickRunner(workers=1, timeout_s=90.0, wait_s=60.0, max_waiting=16)
    st = runner.status()
    assert st["worst_case_s"] == 150.0
    assert (st["running"], st["waiting"], st["queue_max"]) == (0, 0, 16)
    assert st["last_pass_s"] is None and st["passes"] == 0


async def test_the_operator_health_shows_the_queue_and_the_public_one_does_not(tmp_path):
    world = W.build_world(tmp_path)
    try:
        local = (await world.get("/health")).json()
        assert local["router_queue"]["worst_case_s"] == (
            world.gw.config.pick_wait_s + world.gw.config.pick_timeout_s
        )
        public = (await world.get("/health", {"x-forwarded-for": "203.0.113.9"})).json()
        for key in ("router_queue", "suppliers", "problems", "routes_out"):
            assert key not in public
    finally:
        await world.aclose()
