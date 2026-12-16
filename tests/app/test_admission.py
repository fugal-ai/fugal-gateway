"""The gateway-wide admission cap (load test 2026-12-07, ``handlers/admission.py``): past
``FUGAL_GATEWAY_MAX_IN_FLIGHT`` requests in flight a new one is refused at once with 503
``at_capacity`` and ``Retry-After``, holding nothing and counting against nothing."""

from __future__ import annotations

from tests.shape import assert_same_shape

from . import world as W
from .helpers import RawCall
from .test_contract import load_fixture
from .test_exposure import bearer, slow


def _stream(world: W.World) -> RawCall:
    return RawCall(world.app, "/v1/chat/completions", W.chat(stream=True), bearer()).start()


async def test_past_the_cap_a_request_is_refused_at_once_and_holds_nothing(world):
    world.paid()
    world.gw.admission.cap = 2
    slow(world, 0.5)
    a, b = _stream(world), _stream(world)
    await a.until(lambda c: c.status == 200)
    await b.until(lambda c: c.status == 200)
    assert world.gw.admission.in_flight == 2
    calls_before = len(world.sb.calls)
    running_before = world.gw.exposure.running(W.USER)

    async with world.client() as c:
        refused = await c.post("/v1/chat/completions", json=W.chat(), headers=bearer())
    calls_after = len(world.sb.calls)
    async with world.client() as c:
        health = await c.get("/health")  # never refused
    assert refused.status_code == 503
    assert refused.headers["retry-after"] == "2"
    assert refused.headers["x-fugal-error-code"] == "at_capacity"
    body = refused.json()
    assert body["error"]["code"] == "at_capacity" and body["error"]["type"] == "service_error"
    assert_same_shape(body, load_fixture("error_at_capacity"), "503 at_capacity")
    # Refused before anything: no sign-in, no ledger read, no slot, no journal row.
    assert calls_after == calls_before
    assert world.gw.exposure.running(W.USER) == running_before
    assert len(world.rows()) == 2

    assert health.status_code == 200
    op = health.json()
    assert op["admission"] == {"max_in_flight": 2, "in_flight": 2, "peak": 2, "refused": 1}

    await a.finish()
    await b.finish()
    await world.settle()
    assert world.gw.admission.in_flight == 0
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    assert world.gw.admission.in_flight == 0


async def test_an_answer_read_to_its_end_after_the_buyer_left_counts_until_it_ends(world):
    world.paid()
    slow(world, 0.3)
    call = _stream(world)
    await call.until(lambda c: c.status == 200)
    await call.hang_up()  # the handler returns; the supplier read goes on (read to the end)
    assert world.gw.admission.in_flight == 1
    await world.settle()
    assert world.gw.admission.in_flight == 0


async def test_the_cap_is_published_in_the_public_limits(world):
    async with world.client() as c:
        r = await c.get("/health", headers={"x-forwarded-for": "203.0.113.9"})
    assert r.json()["limits"]["max_in_flight"] == world.gw.config.max_in_flight == 128
    assert "admission" not in r.json()  # counters are the operator's


async def test_a_refusal_carries_the_cors_headers_a_page_needs(world):
    """Inside the browser defences: a page on an allowed origin can read the 503."""
    world.gw.admission.cap = 1
    held = world.gw.admission.enter()
    try:
        async with world.client() as c:
            r = await c.post(
                "/v1/chat/completions",
                json=W.chat(),
                headers={**bearer(), "origin": "https://fugalai.com"},
            )
        assert r.status_code == 503 and r.headers["x-fugal-error-code"] == "at_capacity"
    finally:
        assert held is not None
        held._drop()


async def test_a_supplier_that_keeps_its_body_open_after_done_does_not_delay_the_end(world):
    """Review 7, finding 3: the relay read the rest of the supplier's body (up to 0.5 s)
    BEFORE the buyer's last frame, the settlement, the running slot and the admission ticket.
    With a supplier that keeps the body open after [DONE], every answer ended 0.5 s late.
    Now the end is delivered first and the body read on afterwards."""
    import asyncio
    import time

    world.paid()
    for up in (world.openrouter, world.cheaper, world.host):
        orig = up._sse

        async def sse(model, _orig=orig):
            async for b in _orig(model):
                yield b
            await asyncio.sleep(3.0)  # the body stays open after [DONE]

        up._sse = sse
    t0 = time.monotonic()
    call = _stream(world)
    await call.until(lambda c: c.ended)
    took = time.monotonic() - t0
    assert b"[DONE]" in call.body
    assert took < 0.25, took  # the read-on is bounded at 0.5 s: it no longer counts here
    for _ in range(20):  # the slot and the ticket are given back with the end
        if world.gw.admission.in_flight == 0 and world.gw.exposure.running(W.USER) == 0:
            break
        await asyncio.sleep(0.01)
    assert world.gw.admission.in_flight == 0 and world.gw.exposure.running(W.USER) == 0
    await world.settle()
    assert len(world.settlements()) == 1  # billed once


async def test_a_buyer_that_stops_reading_does_not_hold_the_supplier_connection(world):
    """Review 7 follow-up: the read-on runs after the relay's consumer is done. In the
    gateway that consumer is the run (``Run._call``), which moves deltas into an in-memory
    queue and never waits for the buyer's socket; so a buyer that stops reading does not
    keep the supplier's response open: the answer is settled and the supplier stream
    closed while the buyer still reads nothing. (The buyer's own request keeps its admission
    place while its response is unwritten, as before.)"""
    import asyncio

    from fugal_gateway.stream.relay import _TASKS

    class StalledReader(RawCall):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.unblock = asyncio.Event()

        async def _send(self, message):
            if message["type"] == "http.response.body" and self.chunks:
                await self.unblock.wait()  # the buyer stopped reading
            await super()._send(message)

    world.paid()
    before = set(_TASKS)
    call = StalledReader(world.app, "/v1/chat/completions", W.chat(stream=True), bearer())
    call.start()
    for _ in range(200):
        if len(world.settlements()) == 1 and not (set(_TASKS) - before):
            break
        await asyncio.sleep(0.01)
    assert len(world.settlements()) == 1  # settled while the buyer reads nothing
    assert not (set(_TASKS) - before)  # the relay (and its supplier stream) has ended
    assert not call.ended
    call.unblock.set()
    await call.until(lambda c: c.ended)
    await world.settle()
    assert world.gw.admission.in_flight == 0 and len(world.settlements()) == 1
