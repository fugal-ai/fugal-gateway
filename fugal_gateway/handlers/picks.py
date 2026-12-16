"""Running the router off the event loop, with admission control.

``Picker.pick`` and ``Picker.ranking`` block: one forward pass of the backbone on the CPU,
behind the router's own lock (fugal-core serialises passes: torch forward is not
thread-safe there). On the production box (4 Neoverse-N1 cores) a pass costs about 10 ms
per prompt token on its 4 threads (measured 2026-12-05: about 21 s at the cap; 17 ms, 34 s
at 1,900 tokens, under the 2-core quota of 2026-11-28), and the router reads at most 2,048
tokens.

What Python allows. A forward pass running in a thread cannot be cancelled: once started
it runs to the end whether anybody still waits for it or not. So this module does not try
to cancel work; it decides what work is ever started.

- **Slots.** At most ``workers`` passes run at once (default 1: the router's lock makes a
  second thread only wait on that lock, and a thread that started waiting is a pass that
  will run even if its caller has gone). A pass whose caller has left or timed out keeps
  its slot until it really ends, so abandoned passes can never pile up: there are never
  more than ``workers`` passes in flight, whoever is waiting for them.
- **A bounded queue.** A request that finds every slot busy waits in a queue of at most
  ``max_waiting``; a request that finds the queue full is refused at once (503). A
  request that waits ``wait_s`` without getting a slot is refused (503) and never starts
  a pass. A request whose caller leaves while queued is dropped from the queue and never
  starts a pass either.
- **Short prompts are not stuck behind long ones.** The queue is not first-come first-
  served: each waiter's place is its arrival time plus an estimate of its own pass (from
  the prompt's length). A short prompt that arrives while a long one is queued goes ahead
  of it; a long one waits at most about its own pass time longer than first-come
  first-served would make it wait, so it is not starved. The pass already running cannot
  be interrupted: that wait is what the hardware forces.
- **The pass itself.** Once a pass starts, its caller waits up to ``timeout_s`` for it.
  That is set well above the longest pass the router can be asked for on this hardware,
  so a prompt at the 2,048-token cap is answered, as the old server answered it. A pass
  that overruns is answered 503 and counted (``overruns``); its thread still holds the
  slot until it ends.

- **Route-only requests** (the free, anonymous ``POST /v1/route``) have their own small
  share of the queue (``max_route_waiting``): they never take a place an answer request
  needs, and they run only when no answer request is waiting.
- **A buyer who hangs up** is noticed while queued or while the pass runs
  (``unless_gone``, raced against the ``http.disconnect`` the server delivers): a queued
  request leaves the queue and starts no pass; one whose disconnect had already arrived
  before it asked starts none either, even on an idle router; a running pass finishes (it
  cannot be stopped) and the request then goes no further.
- **Per caller** (``owner``, ``max_queued``): an account may have only so many picks
  WAITING (2 for a buyer, 1 for a free-tier or never-bought account: ``TooManyQueued``,
  a 429), so a few accounts cannot fill the queue's places. Router time per account is
  charged before a pick queues (``handlers.limits.RouterShare``).

Worst case a caller can see: ``wait_s`` in the queue, then ``timeout_s`` for the pass,
then a 503. A request that is answered waited at most ``wait_s`` plus its own pass.
``status()`` is the ``router_queue`` block of ``/health``; ``problems()`` adds a sentence
there when a pass holds the slot past its limit or the queue keeps refusing requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import logging
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger("fugal_gateway.picks")

# The estimate of a pass (queue order, Retry-After, router-time budgets; never a deadline).
# Measured on the production box on 2026-12-05 with the pass on its 4 threads (live
# previews): 0.9 s for 7 words, 4.3 s for 280 words, 21 s for 1,750 words, and about 21 s
# for about 2,048 tokens of dense text (CJK, emoji, code). So a pass is a FIXED cost (about
# 0.8 s: the 7-word pass is nearly all of it) plus about 10 ms per token read, up to the
# router's 2,048-token cap. Tokens are estimated from the UTF-8 BYTES, conservatively: two
# bytes per token. English runs about four bytes a token (so this over-estimates it about
# twice), but CJK text is three bytes a character at about one token per character or two
# (1.5 to 3 bytes a token), emoji four bytes at one to three tokens, and code, hex or
# base64 two to three bytes a token: two bytes a token is the densest common text and so
# never under-estimates it badly; the 2,048-token cap bounds the over-estimate. The
# estimate only admits a pick: once the pass has run its charge is re-sized to the
# MEASURED time (``RouterShare.settle``), so the budgets are real router seconds.
# Configurable: FUGAL_GATEWAY_ROUTER_S_PER_TOKEN (0.010), FUGAL_GATEWAY_ROUTER_PASS_FIXED_S
# (0.8), FUGAL_GATEWAY_ROUTER_BYTES_PER_TOKEN (2). The earlier 0.017 s a token (2026-11-28)
# was measured under a 2-core CPU quota the unit no longer has; until 2026-12-05 the
# estimate was characters / 4 with no fixed cost (7 words: 0.11 s against 0.9 s measured).
ROUTER_MAX_TOKENS = 2048
CHARS_PER_TOKEN = 4  # kept for older callers; the estimate reads bytes (BYTES_PER_TOKEN)
BYTES_PER_TOKEN = 2
SECONDS_PER_TOKEN = 0.010
PASS_FIXED_S = 0.8
# A pass holding the slot this long past ``timeout_s`` is reported as stuck; this many
# refusals for a full queue within REFUSAL_WINDOW_S are reported as sustained.
STUCK_MARGIN_S = 60.0
REFUSAL_WINDOW_S = 300.0
REFUSALS_REPORTED = 5

ANSWER = "answer"
ROUTE = "route"


class RouterBusy(RuntimeError):
    """The router did not answer in time, or too many requests are already waiting for
    it. The app answers 503 with ``Retry-After`` (``PickRunner.retry_after_s``).
    ``started``: whether this request's own pass had started (it overran)."""

    def __init__(self, message: str = "", *, started: bool = False) -> None:
        super().__init__(message)
        self.started = started


class TooManyQueued(RuntimeError):
    """The caller (``owner``) already has its maximum of picks waiting in the queue
    (``max_queued``). Raised before it takes a place: the app answers 429."""

    def __init__(self, limit: int) -> None:
        super().__init__("too many picks waiting for this account")
        self.limit = limit


class ClientGone(Exception):
    """The caller's connection closed before the work it was waiting for finished."""


async def _disconnected(receive: Callable[[], Awaitable[Any]]) -> bool:
    """Wait for ``http.disconnect``. The request body has been read, so that is the only
    message the server can still deliver. False if ``receive`` itself fails."""
    try:
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return True
    except Exception:  # noqa: BLE001 - a broken channel proves nothing
        return False


async def unless_gone(receive: Callable[[], Awaitable[Any]], work: Awaitable[Any]) -> Any:
    """``await work``, raced against the caller hanging up. Raises ``ClientGone`` (after
    cancelling ``work``) when the disconnect comes first: a request still queued for the
    router leaves the queue and starts no pass; a pass already running finishes in its
    thread and holds its slot until then (``PickRunner.run``), but the caller goes no
    further. Neither Starlette nor uvicorn cancels a handler when its client leaves, so
    this is the only place a hang-up before the supplier call is seen.

    A disconnect the server already holds (the caller left while it was being
    authenticated) is read before ``work`` starts: with an idle router the work would
    otherwise take the slot and start its pass at once, for nobody."""
    watch = asyncio.ensure_future(_disconnected(receive))
    await asyncio.sleep(0)  # one turn: a disconnect already delivered is read now
    if watch.done() and watch.result():
        if asyncio.iscoroutine(work):
            work.close()  # never started
        raise ClientGone
    job = asyncio.ensure_future(work)
    try:
        done, _ = await asyncio.wait({job, watch}, return_when=asyncio.FIRST_COMPLETED)
        if watch in done and watch.result() and not job.done():
            job.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job
            raise ClientGone
        return await job
    finally:
        for t in (watch, job):
            if not t.done():
                t.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await watch


def estimate_pass_s(
    size_bytes: int,
    seconds_per_token: float = SECONDS_PER_TOKEN,
    *,
    fixed_s: float = PASS_FIXED_S,
    bytes_per_token: float = BYTES_PER_TOKEN,
) -> float:
    """The estimated cost of one pass over a prompt of ``size_bytes`` UTF-8 bytes, in
    seconds: the fixed cost plus the estimated tokens (bytes / ``bytes_per_token``, rounded
    up, at most the router's 2,048) times ``seconds_per_token``."""
    tokens = min(math.ceil(max(int(size_bytes), 0) / bytes_per_token) + 1, ROUTER_MAX_TOKENS)
    return fixed_s + tokens * seconds_per_token


def prompt_bytes(text: str | None) -> int:
    """The size the pass estimate reads: UTF-8 bytes."""
    return len((text or "").encode("utf-8", "replace"))


class PickRunner:
    def __init__(
        self,
        *,
        workers: int = 1,
        timeout_s: float = 90.0,
        max_waiting: int = 16,
        wait_s: float = 60.0,
        max_route_waiting: int = 4,
        seconds_per_token: float = SECONDS_PER_TOKEN,
        fixed_s: float = PASS_FIXED_S,
        bytes_per_token: float = BYTES_PER_TOKEN,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if workers < 1 or timeout_s <= 0 or max_waiting < 0 or wait_s <= 0 or max_route_waiting < 0:
            raise ValueError(
                "workers >= 1, timeout_s > 0, wait_s > 0, max_waiting and max_route_waiting >= 0"
            )
        self.workers = workers
        self.timeout_s = timeout_s
        self.wait_s = wait_s
        self.max_waiting = max_waiting
        self.max_route_waiting = max_route_waiting
        self.seconds_per_token = seconds_per_token
        self.fixed_s = fixed_s
        self.bytes_per_token = bytes_per_token
        self._clock = clock
        self._running = 0
        # (class, place, sequence, future, enqueued at, estimated pass s): class 0 for
        # answers, 1 for route-only requests, so a route request runs only when no answer
        # waits. A future is resolved when it is handed a slot; a waiter that gives up
        # cancels it.
        self._queue: list[tuple[int, float, int, asyncio.Future[None], float, float]] = []
        self._seq = itertools.count()
        self._waiting = 0
        self._route_waiting = 0
        self._queued_by: dict[str, int] = {}  # owner -> its picks waiting (not running)
        self._started: dict[int, float] = {}  # pass id -> when it started (running passes)
        self._estimate: dict[int, float] = {}  # pass id -> its estimated length
        self._refusals: deque[float] = deque()  # when a full queue refused a request
        # Counters since start, for /health.
        self.passes = 0
        self.overruns = 0
        self.refused_full = 0
        self.refused_wait = 0
        self.last_pass_s: float | None = None
        self.slowest_pass_s: float | None = None

    @property
    def running(self) -> int:
        """Passes in flight, including any whose caller has gone."""
        return self._running

    @property
    def waiting(self) -> int:
        return self._waiting

    def status(self) -> dict[str, Any]:
        """The ``router_queue`` block of ``/health``. Numbers only."""
        now = self._clock()
        live = [e[4] for e in self._queue if not e[3].done()]
        return {
            "workers": self.workers,
            "running": self._running,
            "waiting": self._waiting,
            "queue_max": self.max_waiting,
            "route_waiting": self._route_waiting,
            "route_queue_max": self.max_route_waiting,
            "longest_running_s": round(self._longest_running(now), 1),
            "wait_s": self.wait_s,
            "timeout_s": self.timeout_s,
            "worst_case_s": self.wait_s + self.timeout_s,
            "oldest_wait_s": round(now - min(live), 1) if live else 0,
            "passes": self.passes,
            "last_pass_s": None if self.last_pass_s is None else round(self.last_pass_s, 2),
            "slowest_pass_s": (
                None if self.slowest_pass_s is None else round(self.slowest_pass_s, 2)
            ),
            "overruns": self.overruns,
            "refused_queue_full": self.refused_full,
            "refused_wait": self.refused_wait,
        }

    def retry_after_s(self) -> int:
        """A truthful ``Retry-After`` for a 503 ``router_busy``, in whole seconds: the
        estimated router time ahead of a newcomer (what is left of the passes running, and
        the passes of the answers waiting), shared over the workers; at least 1, at most
        ``wait_s`` (beyond that a retry would only wait in the queue and give up again)."""
        now = self._clock()
        ahead = sum(
            max(0.0, self._estimate.get(i, 0.0) - (now - t)) for i, t in self._started.items()
        )
        ahead += sum(e[5] for e in self._queue if e[0] == 0 and not e[3].done())
        return max(1, min(int(self.wait_s), math.ceil(ahead / self.workers)))

    def queued(self, owner: str) -> int:
        """Picks ``owner`` has waiting in the queue right now (running ones not counted)."""
        return self._queued_by.get(owner, 0)

    def _longest_running(self, now: float) -> float:
        return max((now - t for t in self._started.values()), default=0.0)

    def problems(self) -> list[str]:
        """Plain sentences for ``/health`` ``problems``: a pass holding the slot well past
        its limit (the router is stuck), or a queue that keeps refusing requests. No
        counts in them, so an alert fires on a change of state, not on every number."""
        now = self._clock()
        out = []
        if self._longest_running(now) > self.timeout_s + STUCK_MARGIN_S:
            out.append(
                "The router is stuck: one pass has held the slot well past its time limit, "
                "and every router request is waiting or refused."
            )
        while self._refusals and now - self._refusals[0] > REFUSAL_WINDOW_S:
            self._refusals.popleft()
        if len(self._refusals) >= REFUSALS_REPORTED:
            out.append(
                "The router queue keeps filling up: requests were refused as too many "
                "waiting in the last 5 minutes."
            )
        return out

    async def run(
        self,
        fn: Callable[..., Any],
        /,
        *args: Any,
        size: int = 0,
        kind: str = ANSWER,
        owner: str | None = None,
        max_queued: int = 0,
        on_start: Callable[[], None] | None = None,
        on_done: Callable[[float], None] | None = None,
        **kwargs: Any,
    ) -> Any:
        """``fn(*args, **kwargs)`` in a thread, once a slot is free. ``size`` is the size
        of the prompt in UTF-8 bytes (it orders the queue); ``kind`` is ``ANSWER`` or
        ``ROUTE`` (a route-only request: its own small share, behind answers). ``on_done`` is
        called with the pass's measured seconds when its thread ends (even after its caller
        left or timed out: the router time was spent). ``owner``
        and ``max_queued`` (above 0): the caller may have at most that many picks WAITING
        in the queue (``TooManyQueued`` otherwise, before it takes a place); picks running
        do not count. ``on_start`` is called just before the pass starts. Raises
        ``RouterBusy`` when the queue is full, the wait runs out, or the pass overruns
        ``timeout_s``; an exception from ``fn`` itself propagates unchanged."""
        await self._acquire(size, kind, owner, max_queued)
        started = self._clock()
        pass_id = next(self._seq)
        self._started[pass_id] = started
        self._estimate[pass_id] = self.estimate(size)
        try:
            if on_start is not None:
                on_start()
            task = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
        except BaseException:
            self._started.pop(pass_id, None)
            self._estimate.pop(pass_id, None)
            self._release()
            raise
        task.add_done_callback(lambda t: self._finished(t, started, pass_id, on_done))
        try:
            return await asyncio.wait_for(asyncio.shield(task), self.timeout_s)
        except TimeoutError:
            self.overruns += 1
            log.warning(
                "router pass exceeded %.1fs; its thread keeps the slot until it ends",
                self.timeout_s,
            )
            raise RouterBusy("the router did not answer in time", started=True) from None

    # ---- slots

    async def _acquire(
        self, size: int, kind: str = ANSWER, owner: str | None = None, max_queued: int = 0
    ) -> None:
        if self._running < self.workers and not self._live_waiters():
            self._running += 1
            return
        if owner is not None and max_queued > 0 and self.queued(owner) >= max_queued:
            raise TooManyQueued(max_queued)
        route = kind == ROUTE
        if (
            (self._route_waiting >= self.max_route_waiting)
            if route
            else (self._waiting - self._route_waiting >= self.max_waiting)
        ):
            self.refused_full += 1
            if not route:
                self._refusals.append(self._clock())
            raise RouterBusy("too many requests are waiting for the router")
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        now = self._clock()
        est = self.estimate(size)
        heapq.heappush(self._queue, (int(route), now + est, next(self._seq), fut, now, est))
        self._waiting += 1
        self._route_waiting += int(route)
        if owner is not None:
            self._queued_by[owner] = self.queued(owner) + 1
        try:
            await asyncio.wait_for(asyncio.shield(fut), self.wait_s)
        except TimeoutError:
            if self._handed(fut):  # the slot arrived as the wait ran out: use it
                return
            self.refused_wait += 1
            raise RouterBusy("no router slot came free in time") from None
        except BaseException:  # the caller went away while queued
            if self._handed(fut):
                self._release()  # pass the slot on; no pass is started for nobody
            raise
        finally:
            self._waiting -= 1
            self._route_waiting -= int(route)
            if owner is not None:
                left = self.queued(owner) - 1
                if left > 0:
                    self._queued_by[owner] = left
                else:
                    self._queued_by.pop(owner, None)

    @staticmethod
    def _handed(fut: asyncio.Future[None]) -> bool:
        """True if ``fut`` was handed a slot; otherwise cancel it so it never is."""
        if fut.done() and not fut.cancelled():
            return True
        fut.cancel()
        return False

    def _live_waiters(self) -> bool:
        while self._queue and self._queue[0][3].done():
            heapq.heappop(self._queue)
        return bool(self._queue)

    def _release(self) -> None:
        """A slot came free: hand it to the first live waiter, or put it back."""
        while self._queue:
            fut = heapq.heappop(self._queue)[3]
            if not fut.done():
                fut.set_result(None)  # the slot moves to that waiter; running is unchanged
                return
        self._running -= 1

    def estimate(self, size_bytes: int) -> float:
        """``estimate_pass_s`` with this runner's constants."""
        return estimate_pass_s(
            size_bytes,
            self.seconds_per_token,
            fixed_s=self.fixed_s,
            bytes_per_token=self.bytes_per_token,
        )

    def _finished(
        self,
        task: asyncio.Future[Any],
        started: float,
        pass_id: int,
        on_done: Callable[[float], None] | None = None,
    ) -> None:
        self._started.pop(pass_id, None)
        self._estimate.pop(pass_id, None)
        took = self._clock() - started
        if on_done is not None:
            try:
                on_done(took)
            except Exception:  # an account's budget; never in the way of the slot
                log.exception("router pass: settling its time failed")
        self.passes += 1
        self.last_pass_s = took
        if self.slowest_pass_s is None or took > self.slowest_pass_s:
            self.slowest_pass_s = took
        self._release()
        if not task.cancelled():
            task.exception()  # mark it retrieved: a caller that timed out never will
