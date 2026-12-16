"""Security review 2026-12-16: ``/v1/route`` takes no credential, so what one address can
hold is bounded. Its body is small and must arrive within ``ROUTE_BODY_TOTAL_S``, and one
address runs at most ``ROUTE_MAX_RUNNING_PER_ADDRESS`` at once."""

from __future__ import annotations

import asyncio

import pytest

from fugal_gateway.handlers import info

from . import world as W


class Trickle:
    """A raw ASGI POST /v1/route whose body arrives one byte at a time, never idle long
    enough for the per-chunk deadline."""

    def __init__(self, app, peer: str, gap_s: float = 0.05) -> None:
        self.app, self.gap_s = app, gap_s
        self.scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/route",
            "raw_path": b"/v1/route",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"localhost"),
                (b"content-type", b"application/json"),
                (b"content-length", b"100000"),
            ],
            "client": (peer, 50001),
            "server": ("localhost", 8090),
        }
        self.status: int | None = None
        self.stop = False

    async def receive(self):
        if self.stop:
            return {"type": "http.disconnect"}
        await asyncio.sleep(self.gap_s)
        return {"type": "http.request", "body": b" ", "more_body": True}

    async def send(self, m):
        if m["type"] == "http.response.start":
            self.status = m["status"]

    def start(self) -> Trickle:
        self.task = asyncio.create_task(self.app(self.scope, self.receive, self.send))
        return self


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    yield w
    await w.aclose()


async def _stop(conns):
    for c in conns:
        c.stop = True
    await asyncio.gather(*(c.task for c in conns), return_exceptions=True)


async def test_one_address_holds_at_most_two_route_bodies(world):
    conns = [Trickle(world.app, "203.0.113.9").start() for _ in range(5)]
    await asyncio.sleep(0.5)
    try:
        refused = [c for c in conns if c.status == 429]
        assert len(refused) == 3
        assert all(c.status is None for c in conns if c not in refused)
    finally:
        await _stop(conns)
    assert not info._route_running(world.gw)  # every slot given back


async def test_a_trickled_route_body_ends_408_at_the_whole_body_deadline(world, monkeypatch):
    monkeypatch.setattr(info, "ROUTE_BODY_TOTAL_S", 0.4)
    c = Trickle(world.app, "203.0.113.10").start()
    await asyncio.wait_for(c.task, 5)
    assert c.status == 408


async def test_trickled_route_bodies_from_many_addresses_leave_room_for_paying_requests(world):
    world.paid()
    cap = world.gw.admission.cap
    per_min = world.gw.config.route_rate_limit_per_min
    conns = [
        Trickle(world.app, f"203.0.113.{a + 1}").start()
        for a in range(-(-cap // per_min))
        for _ in range(per_min)
    ]
    await asyncio.sleep(0.5)
    try:
        assert world.gw.admission.in_flight < cap
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200, r.text
    finally:
        await _stop(conns)


async def test_an_honest_route_request_still_answers(world):
    async with world.client() as c:
        r = await c.post("/v1/route", json={"query": "what is 2+2?"})
    assert r.status_code == 200, r.text
