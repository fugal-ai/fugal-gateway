"""The admission cap: requests in flight across the whole gateway (load test 2026-12-07).

On the production box (4 ARM cores; the gateway is one Python process, DEPLOY 2.4) good
throughput held at about 33 answers a second up to 100 in flight and fell to 12.6 a second
at 200; past 300 the HTTP pools locked (``httpclient.py``). Waiting requests past about 85
streams only added latency. So above ``FUGAL_GATEWAY_MAX_IN_FLIGHT`` (128 by default: above
the 100 in flight the box served at full rate, under the 200 where it fell apart) a new
request is refused AT ONCE: 503 ``service_error``, ``error.code`` and ``X-Fugal-Error-Code``
``at_capacity``, ``Retry-After`` 2. The service then degrades by turning the excess away
instead of slowing everyone.

What counts: every request but ``GET /health``, from the moment it arrives until its ASGI
call returns; an answer also until its run gives back its running slot (``Run._free_slot``:
its supplier read is over and its answer delivered, or its buyer gone), so a stream counts
while it is open and an answer read to its end after the buyer left counts until it ends.
A refused request is refused before anything else happens: it is not authenticated, holds
no slot, no reservation and no rate-limit count, and is not billed.

Two guards on the count itself (review 7, finding 1). A request body must arrive within
``body_read_s`` (``FUGAL_GATEWAY_BODY_READ_S``, 15 s; ``wire/middleware.read_body``), else
408 ``body_timeout``: a client that sends headers and no body cannot keep a slot. And a
gateway held at its cap for more than ``AT_CAP_ALARM_S`` without a break says so: the public
``/health`` is ``degraded`` and the operator view has a ``problems`` line, so the check
timer alerts (refusals write no request line); both clear when in-flight drops below the cap.

The same for the other direction (review 7 follow-up): a buyer that stops READING kept its
place for as long as its socket stayed open (nothing in front sets a write timeout). Every
write to the buyer is bounded: a ``send`` that makes no progress for ``send_stall_s``
(``FUGAL_GATEWAY_SEND_STALL_S``, 60 s; each completed write is progress and restarts the
clock) raises ``BuyerStalled``, an ``OSError``: the handlers' existing "the client went away
mid-write" path (``answer.EventStream``, ``answer.RunResponse``) then tells the run the buyer
is gone, exactly as a disconnect does. The request ends, so uvicorn closes the connection.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fugal_gateway.wire.errors import H_ERROR_CODE, H_RETRY_AFTER, error_body
from fugal_gateway.wire.middleware import DEFAULT_BODY_READ_S

log = logging.getLogger("fugal_gateway.admission")

DEFAULT_MAX_IN_FLIGHT = 128
CODE_AT_CAPACITY = "at_capacity"
MSG_AT_CAPACITY = (
    "the gateway is at capacity; nothing was sent or charged. Try again after the number of "
    "seconds in Retry-After"
)
RETRY_AFTER_S = 2
DEFAULT_SEND_STALL_S = 60.0
# In flight at the cap continuously for longer than this: /health degraded, a problem.
AT_CAP_ALARM_S = 30.0
MSG_AT_CAP_PROBLEM = (
    "The gateway has been at its cap of requests in flight for over "
    f"{AT_CAP_ALARM_S:.0f} seconds: new requests get 503 at_capacity. Look for stalled or "
    "slow clients or a load spike (the operator runbook, 'Lock-up runbook')."
)
EXEMPT = frozenset({("GET", "/health"), ("HEAD", "/health")})
LOG_EVERY_S = 60.0


class Ticket:
    """One admitted request's place. ``release`` (the ASGI call's) and each ``extend``-ed
    holder's release give it back once all are done; each is idempotent."""

    def __init__(self, admission: Admission) -> None:
        self._admission = admission
        self._holders = 1
        self._done = False

    def extend(self) -> Callable[[], None]:
        """Another holder (a run that outlives the ASGI call); returns its release."""
        self._holders += 1
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                self._drop()

        return release

    def _drop(self) -> None:
        self._holders -= 1
        if self._holders <= 0 and not self._done:
            self._done = True
            self._admission._leave()


class Admission:
    """The gateway-wide count. Single event loop: no lock needed."""

    def __init__(
        self,
        cap: int = DEFAULT_MAX_IN_FLIGHT,
        *,
        body_read_s: float = DEFAULT_BODY_READ_S,
        send_stall_s: float = DEFAULT_SEND_STALL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if cap < 1:
            raise ValueError("the admission cap must be at least 1")
        self.cap = cap
        self.body_read_s = body_read_s  # read by wire/middleware.body_read_s
        self.send_stall_s = send_stall_s  # a write to the buyer without progress (gate)
        self.in_flight = 0
        self._full_since: float | None = None  # in flight at the cap without a break since
        self.peak = 0
        self.refused = 0
        self._clock = clock
        self._logged_at = float("-inf")
        self._logged_refused = 0

    def enter(self) -> Ticket | None:
        if self.in_flight >= self.cap:
            self.refused += 1
            now = self._clock()
            if now - self._logged_at >= LOG_EVERY_S:  # one line a minute at most
                log.warning(
                    "admission: at the cap of %d requests in flight; %d refused (503 "
                    "at_capacity) since the last line",
                    self.cap,
                    self.refused - self._logged_refused,
                )
                self._logged_at, self._logged_refused = now, self.refused
            return None
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        self._note_full()
        return Ticket(self)

    def _leave(self) -> None:
        self.in_flight = max(0, self.in_flight - 1)
        self._note_full()

    def _note_full(self) -> None:
        if self.in_flight < self.cap:
            self._full_since = None
        elif self._full_since is None:
            self._full_since = self._clock()

    def stuck_at_cap(self) -> bool:
        """In flight has been at the cap, without a break, for more than AT_CAP_ALARM_S."""
        self._note_full()
        since = self._full_since
        return since is not None and self._clock() - since > AT_CAP_ALARM_S

    def problems(self) -> list[str]:
        """Operator /health problems: held at the cap (a stable sentence: one alert)."""
        return [MSG_AT_CAP_PROBLEM] if self.stuck_at_cap() else []

    def snapshot(self) -> dict[str, int]:
        """For the operator /health."""
        return {
            "max_in_flight": self.cap,
            "in_flight": self.in_flight,
            "peak": self.peak,
            "refused": self.refused,
        }


def ticket_of(scope: dict[str, Any]) -> Ticket | None:
    """The request's ticket, from its ASGI scope (``request.scope``)."""
    state = scope.get("state")
    return state.get("admission") if isinstance(state, dict) else None


def _refusal() -> tuple[bytes, list[tuple[bytes, bytes]]]:
    body = json.dumps(
        error_body(MSG_AT_CAPACITY, "service_error", status=503, code=CODE_AT_CAPACITY)
    ).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (H_RETRY_AFTER.encode(), str(RETRY_AFTER_S).encode()),
        (H_ERROR_CODE.encode(), CODE_AT_CAPACITY.encode()),
    ]
    return body, headers


class BuyerStalled(OSError):
    """A write to the buyer made no progress for ``send_stall_s``: treated as the buyer
    gone (an ``OSError``, as a failed write is)."""


def bounded_send(send: Any, admission: Admission) -> Any:
    """``send`` with every call bounded by ``admission.send_stall_s``. The wait is on the
    CLIENT's socket (the server's write buffer draining), never on an HTTP client call, so
    it cannot leave a connection pool slot behind (``tests/test_no_outside_cancel.py``)."""

    async def bounded(message: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(admission.send_stall_s):
                await send(message)
        except TimeoutError:
            log.info(
                "admission: a buyer read nothing for %.0fs; treated as gone",
                admission.send_stall_s,
            )
            raise BuyerStalled("the buyer stopped reading") from None

    return bounded


def admission_gate(
    app: Callable[..., Awaitable[None]], admission: Admission
) -> Callable[..., Awaitable[None]]:
    """ASGI wrapper: count each HTTP request (``EXEMPT`` aside), refuse past the cap."""
    body, headers = _refusal()

    async def gate(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await app(scope, receive, send)
            return
        path = scope.get("path", "").rstrip("/") or "/"
        if (scope.get("method", "GET"), path) in EXEMPT:
            await app(scope, receive, send)
            return
        ticket = admission.enter()
        if ticket is None:
            await send({"type": "http.response.start", "status": 503, "headers": headers})
            await send({"type": "http.response.body", "body": body})
            return
        scope.setdefault("state", {})["admission"] = ticket
        try:
            await app(scope, receive, bounded_send(send, admission))
        except BuyerStalled:
            pass  # the handler has told its run; the response stays unfinished: uvicorn closes
        finally:
            ticket._drop()

    return gate
