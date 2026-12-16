"""A buyer who hangs up before the supplier call (review of pull request #4).

Neither Starlette nor uvicorn cancels a handler when its client leaves: the server only
delivers ``http.disconnect`` on the ASGI receive channel. Each test here drives the app
through that channel (``RawCall``), as the real server does, with a router that blocks
until the test releases it.

- Hang up while WAITING for the router: out of the queue, no pass, no supplier call, no
  journal row, no charge, the exposure hold released.
- Hang up while the pass RUNS: the pass finishes (it cannot be stopped), then no supplier
  call, no row, no charge, the hold released.
- Hang up after the supplier call started: unchanged (finished and charged once).
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from tests.app import world as W
from tests.app.helpers import RawCall

AUTH = {"authorization": "Bearer " + W.TOKEN}
PATHS = [
    ("/v1/chat/completions", lambda: W.chat(stream=True)),
    ("/v1/chat/completions", lambda: W.chat(stream=False)),
    ("/v1/messages", lambda: W.messages(stream=True)),
]


class GatedRouter:
    """Wraps the world's picker: ``pick`` and ``ranking`` block until released."""

    def __init__(self, world) -> None:
        self.gate = threading.Event()
        self.picks = 0
        self.rankings = 0
        pick, ranking = world.picker.pick, world.picker.ranking

        def gated_pick(*a, **k):
            self.picks += 1
            self.gate.wait(5.0)
            return pick(*a, **k)

        def gated_ranking(*a, **k):
            self.rankings += 1
            self.gate.wait(5.0)
            return ranking(*a, **k)

        world.picker.pick = gated_pick
        world.picker.ranking = gated_ranking
        world.gw._pick_takes_temperature = False


async def until(cond, timeout=3.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, openrouter=W.answering(chunks=["hello ", "world"]))
    w.paid()
    yield w
    await w.aclose()


@pytest.mark.parametrize(("path", "body"), PATHS)
async def test_a_buyer_who_hangs_up_while_queued_is_never_served_or_charged(world, path, body):
    router = GatedRouter(world)
    first = RawCall(world.app, path, body(), AUTH).start()
    await until(lambda: world.gw.picks.running == 1)
    gone = RawCall(world.app, path, body(), AUTH).start()
    await until(lambda: world.gw.picks.waiting == 1)
    assert world.gw.exposure.snapshot()["running"] == 2

    await gone.hang_up()  # http.disconnect while waiting for the router
    assert world.gw.picks.waiting == 0  # out of the queue at once
    assert world.gw.exposure.snapshot()["running"] == 1  # its hold released

    router.gate.set()
    await first.finish()
    await world.settle()
    assert router.picks == 1  # the gone buyer's pass never started
    assert world.openrouter.calls == 1
    rows = world.rows()
    assert len(rows) == 1 and rows[0]["state"] == "settled"
    assert len(world.settlements()) == 1
    assert world.gw.exposure.snapshot()["running"] == 0


@pytest.mark.parametrize(("path", "body"), PATHS)
async def test_a_buyer_who_hangs_up_during_the_pass_gets_no_supplier_call(world, path, body):
    router = GatedRouter(world)
    gone = RawCall(world.app, path, body(), AUTH).start()
    await until(lambda: world.gw.picks.running == 1)
    await gone.hang_up()  # the pass is running in its thread
    assert world.gw.picks.running == 1  # it cannot be stopped: it keeps its slot
    assert world.gw.exposure.snapshot()["running"] == 0
    router.gate.set()
    await until(lambda: world.gw.picks.running == 0)  # it finished by itself
    await world.settle()
    assert router.picks == 1
    assert world.openrouter.calls == 0 and world.rows() == [] and world.settlements() == {}


async def test_a_hang_up_after_the_supplier_call_started_is_still_charged_once(world):
    """The existing rule, unchanged: the answer is finished upstream and charged."""
    GatedRouter(world).gate.set()
    world.openrouter.delay_s = 0.2
    call = RawCall(world.app, "/v1/chat/completions", W.chat(stream=True), AUTH).start()
    await until(lambda: world.openrouter.calls == 1)
    await call.hang_up()
    await world.settle()
    rows = world.rows()
    assert len(rows) == 1 and rows[0]["state"] == "settled"
    assert len(world.settlements()) == 1


async def test_the_preview_hung_up_while_queued_runs_no_ranking(world):
    router = GatedRouter(world)
    first = RawCall(world.app, "/v1/route", {"query": "first"}, {}).start()
    await until(lambda: world.gw.picks.running == 1)
    gone = RawCall(world.app, "/v1/route", {"query": "gone"}, {}).start()
    await until(lambda: world.gw.picks.waiting == 1)
    await gone.hang_up()
    assert world.gw.picks.waiting == 0
    router.gate.set()
    await first.finish()
    assert first.status == 200 and router.rankings == 1
