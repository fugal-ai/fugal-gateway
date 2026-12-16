"""A request body that never arrives (review 7, finding 1). A client that sends its headers
and a Content-Length, then no body, and does not hang up, held one of the gateway's
admission slots for as long as it liked: ``POST /v1/route`` needs no sign-in, so a few
addresses could fill all 128 and every customer got 503 ``at_capacity`` while the public
``/health`` said ``ok``. Every body read is now bounded (``FUGAL_GATEWAY_BODY_READ_S``, 15 s
by default): past it the answer is 408 ``body_timeout`` and everything the request held is
given back; nothing is billed. And a gateway held at its cap for more than
``AT_CAP_ALARM_S`` says so: public ``status: degraded``, an operator ``problems`` line."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from tests.shape import assert_same_shape

from . import world as W
from .test_contract import load_fixture
from .test_exposure import bearer

DEADLINE_S = 0.3
CODE_BODY_TIMEOUT = "body_timeout"
AT_CAP_ALARM_S = 30.0  # handlers/admission.py


class StalledBody:
    """An HTTP client that sends its headers (with a Content-Length) and then never sends
    the body, nor hangs up: uvicorn has no body-read timeout, so ``receive()`` just waits."""

    def __init__(self, app: Any, path: str, headers: dict[str, str], peer: str) -> None:
        self.app = app
        self.scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"localhost"),
                (b"content-type", b"application/json"),
                (b"content-length", b"200"),
                *((k.lower().encode(), v.encode()) for k, v in headers.items()),
            ],
            "client": (peer, 50001),
            "server": ("localhost", 8090),
        }
        self.forever = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.body = b""

    async def _receive(self):
        await self.forever.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message):
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {k.decode(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")

    def start(self) -> StalledBody:
        self.task = asyncio.create_task(self.app(self.scope, self._receive, self._send))
        return self

    @property
    def answered(self) -> bool:
        return self.task is not None and self.task.done()

    async def stop(self) -> None:
        self.forever.set()
        assert self.task is not None
        await asyncio.wait_for(self.task, 5)


async def _all_answered(stalled: list[StalledBody], timeout: float = 5.0) -> None:
    async def wait():
        while not all(s.answered for s in stalled):
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait(), timeout)


def _assert_body_timeout(s: StalledBody) -> None:
    assert s.status == 408, s.status
    assert s.headers["x-fugal-error-code"] == CODE_BODY_TIMEOUT
    assert s.headers["connection"] == "close"  # the unread body is never a next request
    body = json.loads(s.body)
    assert body["error"]["code"] == CODE_BODY_TIMEOUT
    assert body["error"]["type"] == "invalid_request_error"
    assert_same_shape(body, load_fixture("error_body_timeout"), "408 body_timeout")


async def test_stalled_bodies_on_route_are_answered_408_and_give_their_slots_back(world):
    """POST /v1/route: no sign-in, only the per-address rate limit runs before the body read.
    Six stalled bodies fill a cap of six; each is answered 408 at the deadline, while its
    client still holds the connection, and a paying customer is served after."""
    world.paid()
    world.gw.admission.cap = 6
    world.gw.admission.body_read_s = DEADLINE_S
    # One address runs at most two route previews at once (security review 2026-12-16):
    # six addresses.
    stalled = [
        StalledBody(world.app, "/v1/route", {}, f"203.0.113.{i + 1}").start() for i in range(6)
    ]
    try:
        for _ in range(50):
            await asyncio.sleep(0.01)
            if world.gw.admission.in_flight == 6:
                break
        assert world.gw.admission.in_flight == 6  # they did take the slots
        await _all_answered(stalled)
        for s in stalled:
            _assert_body_timeout(s)
        assert world.gw.admission.in_flight == 0  # given back; nobody hung up
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200
    finally:
        for s in stalled:
            await s.stop()
    assert world.gw.admission.in_flight == 0


async def test_one_api_keys_stalled_bodies_give_back_their_running_slots_and_bill_nothing(world):
    """POST /v1/chat/completions and /v1/messages with a key: the running slot is taken
    before the body read; at the deadline the 408 gives it back with the admission ticket,
    and nothing is reserved, journalled or charged."""
    world.paid()
    world.gw.admission.body_read_s = DEADLINE_S
    balance = world.sb.balance(W.USER)
    stalled = [
        StalledBody(world.app, path, bearer(), "127.0.0.1").start()
        for path in ("/v1/chat/completions", "/v1/messages", "/chat/completions")
    ]
    try:
        await _all_answered(stalled)
        for s in stalled:
            _assert_body_timeout(s)
        assert world.gw.admission.in_flight == 0
        assert world.gw.exposure.running(W.USER) == 0
        assert world.gw.exposure.reserved_pico(W.USER) == 0
        assert world.rows() == []  # no journal row: nothing was sent
        assert world.settlements() == {}
        assert world.sb.balance(W.USER) == balance
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200
    finally:
        for s in stalled:
            await s.stop()


async def test_a_body_that_arrives_in_time_is_read_as_before(world):
    world.paid()
    world.gw.admission.body_read_s = DEADLINE_S
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    assert world.gw.config.body_read_s == 15.0  # the default (FUGAL_GATEWAY_BODY_READ_S)


async def test_an_honest_slow_upload_succeeds_while_a_trickle_past_total_cap_gets_408(world):
    """Review 8, finding 5: body_read_s is an idle bound per chunk (with an 8x whole-body cap),
    so a multi-chunk body taking longer than body_read_s in total — while keeping each chunk
    gap under body_read_s — succeeds (200), whereas a trickle exceeding 8 * body_read_s gets
    408 body_timeout and releases every slot."""
    world.paid()
    world.gw.admission.body_read_s = 0.25  # 0.25 s idle, 2.0 s whole-body cap
    raw = json.dumps(W.chat()).encode()
    padded = raw[:-1] + (b" " * 10_000) + raw[-1:]
    parts = [padded[i : i + 1000] for i in range(0, len(padded), 1000)]  # 11 chunks

    class PacedBody(StalledBody):
        def __init__(self, chunks: list[bytes], gap_s: float, complete: bool) -> None:
            super().__init__(world.app, "/v1/chat/completions", bearer(), "127.0.0.1")
            self.scope["headers"] = [
                (k, str(len(padded)).encode() if k == b"content-length" else v)
                for k, v in self.scope["headers"]
            ]
            self._chunks = list(chunks)
            self._gap_s = gap_s
            self._complete = complete

        async def _receive(self):
            if self._chunks:
                await asyncio.sleep(self._gap_s)
                chunk = self._chunks.pop(0)
                more = bool(self._chunks) or not self._complete
                return {"type": "http.request", "body": chunk, "more_body": more}
            return await super()._receive()

    # 11 chunks x 0.06 s = 0.66 s total (> 0.25 s idle bound, < 2.0 s total cap) -> 200 OK
    honest = PacedBody(parts, gap_s=0.06, complete=True).start()
    try:
        await _all_answered([honest], timeout=5.0)
        assert honest.status == 200, honest.body[:200]
    finally:
        await honest.stop()

    # Trickle: 1-byte chunks every 0.15 s (< 0.25 s idle, but hits 2.0 s total cap) -> 408
    trickle = PacedBody([b" "] * 30, gap_s=0.15, complete=False).start()
    try:
        await _all_answered([trickle], timeout=5.0)
        _assert_body_timeout(trickle)
        assert world.gw.admission.in_flight == 0
        assert world.gw.exposure.running(W.USER) == 0
    finally:
        await trickle.stop()


async def test_held_at_the_cap_for_30_s_the_health_says_degraded_until_it_drops(world):
    """Refusals are not request lines, so a gateway held at its cap was invisible to the
    check timer. Continuously at the cap for more than AT_CAP_ALARM_S: public ``degraded``
    and an operator problem (the check alerts); it clears when in-flight drops."""
    now = [1000.0]
    adm = world.gw.admission
    adm._clock = lambda: now[0]
    adm.cap = 2
    tickets = [adm.enter(), adm.enter()]
    assert adm.enter() is None  # at the cap

    async def views() -> tuple[str, list[str]]:
        async with world.client() as c:
            public = await c.get("/health", headers={"x-forwarded-for": "203.0.113.9"})
            local = await c.get("/health")
        return public.json()["status"], local.json()["problems"]

    now[0] += AT_CAP_ALARM_S - 1
    status, problems = await views()
    assert status == "ok" and problems == []
    now[0] += 2
    status, problems = await views()
    assert status == "degraded"
    assert len([p for p in problems if "at its cap" in p]) == 1, problems
    tickets[0]._drop()  # one request ends: below the cap
    status, problems = await views()
    assert status == "ok" and problems == []
    tickets.append(adm.enter())  # at the cap again: the clock starts over
    now[0] += AT_CAP_ALARM_S - 1
    assert (await views())[0] == "ok"
    for t in tickets:
        t._drop()
    assert adm.in_flight == 0
