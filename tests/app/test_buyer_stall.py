"""A buyer that stops reading (review 7 follow-up; the same class as a stalled request body).
Nothing in front of the gateway sets a write timeout, so a buyer that stopped reading kept
its admission place, running slot and hold for as long as its socket stayed open. Every
write to the buyer is now bounded (``FUGAL_GATEWAY_SEND_STALL_S``, 60 s; each completed write
restarts the clock): past it the buyer is treated as gone and the EXISTING buyer-left path
runs: a stream is read to its end and billed what the supplier reports (the leaver pays,
review 4 C1); a finished non-streaming answer is already accounted, billed in full. A reader
whose individual ASGI writes each complete within ``send_stall_s`` is not cut (on a real TCP
socket, falling behind the kernel send buffer at < ~15 KiB/s can block one ``send`` past 60 s;
review 8, finding 4)."""

from __future__ import annotations

import asyncio

from . import world as W
from .helpers import RawCall
from .test_exposure import bearer, slow

STALL_S = 0.3


class Reader(RawCall):
    """A buyer whose writes take ``per_write_s`` each, or who stops reading for good after
    ``stop_after`` body writes."""

    def __init__(self, *a, per_write_s: float = 0.0, stop_after: int | None = None, **kw):
        super().__init__(*a, **kw)
        self.per_write_s = per_write_s
        self.stop_after = stop_after
        self.writes = 0

    async def _send(self, message):
        if message["type"] == "http.response.body":
            if self.stop_after is not None and self.writes >= self.stop_after:
                await asyncio.Event().wait()  # never reads again
            self.writes += 1
            if self.per_write_s:
                await asyncio.sleep(self.per_write_s)
        await super()._send(message)


async def _normal_charge(world: W.World, body: dict) -> int:
    before = world.sb.balance(W.USER)
    r = await world.post("/v1/chat/completions", body)
    assert r.status_code == 200
    return before - world.sb.balance(W.USER)


async def _released(world: W.World, call: Reader, within: float = 5.0) -> None:
    async def wait():
        while not (
            call.task.done()
            and world.gw.admission.in_flight == 0
            and world.gw.exposure.running(W.USER) == 0
        ):
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait(), within)


async def test_a_streaming_buyer_that_stops_reading_is_let_go_and_billed_as_a_leaver(world):
    world.paid()
    world.gw.admission.send_stall_s = STALL_S
    charge = await _normal_charge(world, W.chat(stream=True))
    assert charge > 0
    slow(world, 0.5)  # the buyer stops while the answer is still coming
    before = world.sb.balance(W.USER)
    call = Reader(
        world.app, "/v1/chat/completions", W.chat(stream=True), bearer(), stop_after=1
    ).start()
    await _released(world, call)
    assert not call.ended  # the buyer never got the end: it read nothing more
    await world.settle()
    assert world.gw.exposure.reserved_pico(W.USER) == 0  # the hold is released
    rows = [r for r in world.rows() if r["state"] != "settled"]
    assert rows == []
    assert before - world.sb.balance(W.USER) == charge  # read to the end, billed as reported


async def test_a_non_streaming_buyer_that_stops_reading_is_let_go(world):
    world.paid()
    world.gw.admission.send_stall_s = STALL_S
    charge = await _normal_charge(world, W.chat())
    before = world.sb.balance(W.USER)
    call = Reader(world.app, "/v1/chat/completions", W.chat(), bearer(), stop_after=0).start()
    await _released(world, call)
    assert not call.ended
    await world.settle()
    assert world.gw.exposure.reserved_pico(W.USER) == 0
    assert before - world.sb.balance(W.USER) == charge  # the answer was complete: billed


async def test_a_slow_reader_that_keeps_reading_is_never_cut(world):
    """Each write takes 0.2 s (under the 0.3 s bound), the whole answer well over 0.3 s:
    progress restarts the clock."""
    world.paid()
    world.gw.admission.send_stall_s = STALL_S
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    call = Reader(
        world.app, "/v1/chat/completions", W.chat(stream=True), bearer(), per_write_s=0.2
    ).start()
    await call.until(lambda c: c.ended, timeout=10)
    assert call.writes >= 3 and loop.time() - t0 > 2 * STALL_S
    assert b"[DONE]" in call.body
    await world.settle()
    assert world.gw.admission.in_flight == 0


async def test_the_default_bound_is_60_s(world):
    assert world.gw.config.send_stall_s == 60.0 == world.gw.admission.send_stall_s
