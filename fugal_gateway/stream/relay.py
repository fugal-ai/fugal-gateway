"""Relay one supplier stream to one buyer while keeping exact accounts.

The upstream is read in its own asyncio task, so closing or cancelling the buyer's side
(a client disconnect closes the response generator) never stops the read that carries the
usage frame. After a disconnect the relay stops forwarding but keeps reading the upstream
for up to ``grace_s`` (10 s by default) to catch that frame; if none arrives, usage is
estimated from what was relayed and the result is marked ``estimated``.

Two ways to use it:

- ``await relay(supplier, route, req, request_id=..., send=send)``: ``send(delta)`` forwards
  one TEXT or TOOL_CALL delta to the buyer and raises when the buyer is gone. Returns the
  ``StreamResult``. If the calling task is cancelled, ``on_result`` still receives it.
- ``Relay(...)``: iterate ``deltas()`` inside a response generator (for a streaming HTTP
  response); ``await result()`` or ``on_result`` gives the ``StreamResult``. The result is
  final once the upstream read has ended AND the buyer side has finished or gone, so
  ``first_byte_sent`` is accurate.

Put settlement in ``on_result``: it runs in the relay's own task and is reached even when
the buyer's generator is closed or cancelled.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fugal_gateway.contracts.money import MoneyError, Usage, ceil_div
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    Delta,
    DeltaKind,
    Supplier,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
)
from fugal_gateway.suppliers.base import (
    ACCEPTED_ERRORS,
    MSG_INTERNAL,
    MSG_WRONG_MODEL,
    StreamAccount,
    UnpricedError,
    is_progress,
)

log = logging.getLogger("fugal_gateway.stream")

DEFAULT_GRACE_S = 10.0
# How long the rest of a complete answer's response body may take to arrive (normally it is
# already there: the chunk marker after [DONE]); past it the connection is closed instead.
DRAIN_S = 0.5
CHARS_PER_TOKEN = 4  # estimate only; rounded up, so an estimate errs in the platform's favour

_FORWARD = (DeltaKind.TEXT, DeltaKind.TOOL_CALL)
_END = object()
_TASKS: set[asyncio.Task[Any]] = set()  # strong references to running relay tasks


@dataclass
class StreamResult:
    """The accounts of one relayed request.

    ``usage``/``cost`` are None only when nothing billable happened (the call failed before
    the upstream accepted it and the buyer was still there) or, for ``cost``, when the
    route could not be priced (``error`` then says ``unpriced``). ``chars_relayed`` is what
    reached the buyer; ``chars_received`` is what the upstream produced, reasoning
    included (it keeps counting after a disconnect), and is what an estimate is based on.
    ``accepted`` means the upstream answered 200 (it produced something, finished, or
    failed only after accepting the call): it may have charged us, so the call has a cost.
    """

    usage: Usage | None = None
    usage_detected: Usage | None = None  # the same usage as detection read it (pinned only)
    cost: Cost | None = None
    raw_cost: str | None = None
    model_echo: str | None = None
    expected_model: str = ""
    model_mismatch: bool = False
    first_byte_sent: bool = False
    estimated: bool = False
    error: str | None = None
    retryable: bool = False
    completed: bool = False  # the upstream ended with DONE
    accepted: bool = False  # the upstream answered 200 (see the class docstring)
    client_disconnected: bool = False
    chars_relayed: int = 0
    chars_received: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str | None = None
    stop_sequence: str | None = None  # a stop-sequence end (``Delta.stop_sequence``)
    # A usage frame arrived but could not be a count of what was used (no input tokens):
    # the call was estimated instead.
    usage_not_credible: bool = False
    # The billed frame's reasoning detail exceeded its own output count (recorded only).
    usage_details_inconsistent: bool = False
    # The supplier's usage frame said, explicitly and with a zero cost, that nothing was
    # used (``USAGE_ZERO_REPORTED``) and nothing else was reported. ``nothing_used``: no
    # content came either, and no error: settled at zero (``supplier_reported_nothing_used``);
    # on a miner route reasoning alone counts as no content here.
    # ``zero_with_content``: text, a tool call or (not on a miner route) reasoning came: an
    # anomaly, the buyer not billed; the call is estimated (``usage``/``cost``) for what we
    # may owe.
    # ``upstream_error_finish``: the upstream ended the reply with finish reason ``error``
    # and that explicit zero report (OpenRouter after Google's RECITATION filter stopped an
    # answer part way, 2026-12-15): it charged nothing. An ordinary failed request, never
    # the supplier's anomaly: ``nothing_used`` is set too (settled at zero), whatever
    # content came before the error, and the buyer is told ``error``.
    nothing_used: bool = False
    zero_with_content: bool = False
    upstream_error_finish: bool = False
    # The supplier's end-of-stream receipt broke a promise (``suppliers/receipts.py``):
    # not billed (policy ``receipt_rejected``); ``zdr_refuted``: the broken promise was
    # zero retention on a zero-retention route (the buyer is told, ``meta``).
    receipt_rejected: bool = False
    zdr_refuted: bool = False


# A trailing date or version stamp: -2026-05-01, -20260501, -0613 / -2407 (MMDD, YYMM),
# -001 (a numbered snapshot), -latest; also after "@" or ":" (gpt-x@20260501).
_STAMP = re.compile(r"[-@:](?:\d{4}-\d{2}-\d{2}|\d{8}|\d{3,4}|latest)$")


def model_matches(asked: str, echo: str) -> bool:
    """Whether the upstream's model echo names the model that was asked for.

    Accepted besides an exact match, all case-insensitive: a vendor prefix present on only
    one side (``openai/gpt-x`` vs ``gpt-x``, either way round), and a date or version stamp
    present on only one side (``gpt-x`` vs ``gpt-x-2026-05-01``, ``gpt-x-20260501``,
    ``gpt-x-0613``, ``gpt-x-001``, ``gpt-x@20260501``, ``gpt-x-latest``, either way round),
    and one stamp written with two separators (``claude-x@20251001`` vs ``claude-x-20251001``).
    Two different vendor prefixes, two different stamps, or any other difference in the
    name is a mismatch, so two different models never match: a stamp names a snapshot of
    the one model, never another model.
    """
    a, e = asked.strip().lower(), echo.strip().lower()
    if not a or not e:
        return False
    if a == e:
        return True
    if ("/" in a) != ("/" in e):
        a, e = a.rsplit("/", 1)[-1], e.rsplit("/", 1)[-1]
        if a == e:
            return True
    ma, me = _STAMP.search(a), _STAMP.search(e)
    if ma is not None and me is not None and a[: ma.start()] == e[: me.start()]:
        # The same stamp written with another separator (Vertex names a Claude snapshot
        # ``claude-x@20251001`` where Anthropic writes ``claude-x-20251001``).
        if a[ma.start() + 1 :] == e[me.start() + 1 :]:
            return True
    for bare, stamped in ((a, e), (e, a)):
        m = _STAMP.search(stamped)
        if m is not None and stamped[: m.start()] == bare and _STAMP.search(bare) is None:
            return True
    return False


def _tool_chars(tc: Any) -> int:
    fn = tc.get("function") if isinstance(tc, dict) else None
    if not isinstance(fn, dict):
        return 0
    return sum(len(v) for v in (fn.get("name"), fn.get("arguments")) if isinstance(v, str))


def _delta_chars(d: Delta) -> int:
    if d.kind is DeltaKind.TEXT or is_progress(d):  # text, or reasoning (never relayed)
        return len(d.text)
    if d.kind is DeltaKind.TOOL_CALL and d.tool_call is not None:
        return _tool_chars(dict(d.tool_call))
    return 0


def estimate_usage(req: UpstreamRequest, chars_out: int, chars_per_token: int = CHARS_PER_TOKEN):
    """Usage from character counts, rounded up: the prompt's TEXT (``billing.estimate.
    message_text``: no image or file data, which tokenizes as images, never as characters;
    review 5, D1) and the tools as JSON, and the output the upstream produced."""
    from fugal_gateway.billing.estimate import message_text

    chars_in = len(message_text(req.messages))
    if req.tools:
        chars_in += len(json.dumps([dict(t) for t in req.tools], ensure_ascii=False))
    return Usage(
        input_tokens=ceil_div(chars_in, chars_per_token),
        output_tokens=ceil_div(chars_out, chars_per_token),
    )


OnResult = Callable[["StreamResult"], Awaitable[None]]


class Relay:
    def __init__(
        self,
        supplier: Supplier,
        route: SupplierRoute,
        req: UpstreamRequest,
        *,
        request_id: str,
        grace_s: float = DEFAULT_GRACE_S,
        expected_model: str | None = None,
        on_result: OnResult | None = None,
        chars_per_token: int = CHARS_PER_TOKEN,
        hold_until: float | None = None,
        echo_gate: bool = False,
    ) -> None:
        self.supplier = supplier
        # Check the upstream's model echo before the first byte is forwarded: a different
        # model stops the call with MSG_WRONG_MODEL (retryable, so the run tries the next
        # route). Without an echo by then the post-hoc rule (``model_mismatch``) applies.
        self.echo_gate = echo_gate
        self.route = route
        self.req = req
        self.request_id = request_id
        self.grace_s = grace_s
        self.expected_model = expected_model or route.upstream_model
        self.on_result = on_result
        self.chars_per_token = chars_per_token
        # A verdict route: after a disconnect, read on until this loop time (the attempt's
        # own deadline) instead of ``grace_s``, because only the relay's verdict ([DONE] or
        # its cut marker) makes the answer payable.
        self.hold_until = hold_until
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._future: asyncio.Future[StreamResult] | None = None
        self._consumer_done = asyncio.Event()
        self._gone = False
        self._deadline: float | None = None
        self._timeout: asyncio.Timeout | None = None
        self._first_byte_sent = False
        self._chars_relayed = 0
        self._content = False  # the upstream sent text, a tool call or reasoning
        self._answered = False  # the upstream sent text or a tool call (not only reasoning)
        self._acct = StreamAccount()

    # ---- control

    def start(self) -> None:
        if self._task is None:
            loop = asyncio.get_running_loop()
            self._future = loop.create_future()
            self._task = loop.create_task(self._drive(), name=f"relay-{self.request_id}")
            _TASKS.add(self._task)
            self._task.add_done_callback(_TASKS.discard)

    def client_gone(self) -> None:
        """The buyer is gone: stop forwarding; read the upstream at most ``grace_s`` more
        (on a verdict route, until ``hold_until``)."""
        if self._gone:
            return
        self._gone = True
        now = asyncio.get_running_loop().time()
        self._deadline = self.hold_until if self.hold_until is not None else now + self.grace_s
        if self._timeout is not None:
            self._timeout.reschedule(self._deadline)
        ended = False
        while not self._queue.empty():  # undelivered deltas are dropped, not counted
            ended = self._queue.get_nowait() is _END or ended
        if ended:
            # The upstream had already finished: the end marker goes back, or the consumer
            # (Run._call) would wait for it forever (review 3: a run that never ends keeps
            # its running slot and its reservation until a restart).
            self._queue.put_nowait(_END)
        self._consumer_done.set()

    @property
    def model_echo(self) -> str | None:
        return self._acct.model_echo

    @property
    def model_mismatch(self) -> bool:
        echo = self._acct.model_echo
        return echo is not None and not model_matches(self.expected_model, echo)

    async def deltas(self) -> AsyncIterator[Delta]:
        """The TEXT and TOOL_CALL deltas for the buyer, as they arrive. Closing or
        cancelling this generator early counts as a client disconnect."""
        self.start()
        clean = False
        try:
            while True:
                d = await self._queue.get()
                if d is _END:
                    clean = True
                    return
                if self._gone:
                    continue
                self._first_byte_sent = True
                self._chars_relayed += _delta_chars(d)
                yield d
        finally:
            if not clean:
                self.client_gone()
            self._consumer_done.set()

    def not_delivered(self, d: Delta) -> None:
        """A delta taken from ``deltas()`` could not be delivered (the send failed): do not
        count its characters as relayed. ``first_byte_sent`` stays true, because part of
        it may have reached the buyer, so no fallback route is tried after it."""
        self._chars_relayed -= _delta_chars(d)

    async def result(self) -> StreamResult:
        self.start()
        assert self._future is not None
        return await asyncio.shield(self._future)

    # ---- the upstream read

    async def _drive(self) -> None:
        acct = self._acct
        chars_received = 0
        error: str | None = None
        retryable = False
        completed = False
        cancelled = False
        agen = self.supplier.stream(self.route, self.req, request_id=self.request_id)
        try:
            # ``_deadline`` is a loop time (absolute): set before the read when the buyer left
            # before it started (review 3: ``asyncio.timeout`` took it as a delay).
            async with asyncio.timeout_at(self._deadline) as cm:
                self._timeout = cm
                async for d in agen:
                    acct.observe(d)
                    chars = _delta_chars(d)  # text, a tool call or reasoning
                    chars_received += chars
                    self._content = self._content or chars > 0
                    if d.kind in _FORWARD:
                        if (
                            self.echo_gate
                            and not self._answered
                            and acct.model_echo is not None
                            and not model_matches(self.expected_model, acct.model_echo)
                        ):
                            error, retryable = MSG_WRONG_MODEL, True
                            break
                        self._answered = self._answered or chars > 0
                        if not self._gone:
                            self._queue.put_nowait(d)
                    elif d.kind is DeltaKind.DONE:
                        completed = True
                        break
                    elif d.kind is DeltaKind.ERROR:
                        error, retryable = d.text, d.retryable
                        break
        except TimeoutError:
            log.info(
                "request %s: no end of stream by the deadline after the client left",
                self.request_id,
            )
        except asyncio.CancelledError:
            cancelled = True
            error = "relay cancelled"
        except Exception as exc:  # a broken adapter; never str(exc)
            log.warning(
                "request %s: supplier stream raised %s", self.request_id, type(exc).__name__
            )
            error = MSG_INTERNAL
            retryable = True
        finally:
            self._timeout = None
            self._queue.put_nowait(_END)  # the buyer's answer ends here, whatever follows
            if not completed:
                with contextlib.suppress(Exception):
                    await agen.aclose()

        # A complete answer's stream stays open (suspended after its end marker) until the
        # read-on below; ``open_tail`` closes it if anything stops this task before that.
        open_tail = completed
        try:
            if not cancelled:
                try:
                    await self._consumer_done.wait()
                except asyncio.CancelledError:
                    # Review 8, finding 8: a cancel after upstream [DONE] while waiting for
                    # the consumer still resolves result() and runs on_result once.
                    cancelled = True
                    if not completed:
                        error = "relay cancelled"
            result = self._finish(chars_received, error, retryable, completed)
            assert self._future is not None
            if not self._future.done():
                self._future.set_result(result)
            if self.on_result is not None:
                try:
                    await asyncio.shield(self.on_result(result))
                except asyncio.CancelledError:
                    cancelled = True
                except Exception as exc:
                    log.error(
                        "request %s: on_result failed (%s)", self.request_id, type(exc).__name__
                    )
            if completed and not cancelled:
                # Only now, with the answer delivered and accounted (review 7, findings 3
                # and 4): the rest of the body, for the connection's reuse.
                open_tail = False
                await self._read_on(agen)
        finally:
            if open_tail:
                with contextlib.suppress(Exception):
                    await agen.aclose()
        if cancelled:
            raise asyncio.CancelledError

    async def _read_on(self, agen: AsyncIterator[Delta]) -> None:
        """After a complete answer has been delivered and accounted: read the rest of its
        body (``_drain``), then close the stream. Nothing here can change the result or the
        accounts, which are written already: an exception is logged and the connection is
        closed instead of reused; a cancellation closes it the same way and then
        propagates."""
        try:
            await self._drain(agen)
        except Exception as e:
            log.debug("request %s: read-on failed (%s)", self.request_id, type(e).__name__)
        finally:
            with contextlib.suppress(Exception):
                await agen.aclose()

    async def _drain(self, agen: AsyncIterator[Delta]) -> None:
        """After a complete answer, delivered and accounted: let the adapter read the rest
        of the response body (its end marker), so its connection is reused for the next call
        instead of closed (load test 2026-12-07: one new TLS connection per call). Nothing
        after the end marker is parsed (``suppliers.base``: ``_read_sse`` and
        ``read_shaped`` read raw bytes, ``drain_body``), and whatever the adapter yields is
        discarded. Bounded by ``DRAIN_S`` (and the adapter's ``DRAIN_MAX_BYTES``); it only
        ever interrupts a body read, which closes that connection cleanly (httpclient.py).
        The buyer's end, the settlement, the running slot and the admission ticket never
        wait for it."""
        try:
            async with asyncio.timeout(DRAIN_S):
                async for _ in agen:
                    pass
        except Exception as e:  # TimeoutError included: the connection is closed instead
            log.debug("request %s: body not drained (%s)", self.request_id, type(e).__name__)

    def _finish(
        self, chars_received: int, error: str | None, retryable: bool, completed: bool
    ) -> StreamResult:
        acct = self._acct
        r = StreamResult(
            raw_cost=acct.raw_cost,
            model_echo=acct.model_echo,
            expected_model=self.expected_model,
            model_mismatch=self.model_mismatch,
            receipt_rejected=acct.receipt_rejected,
            zdr_refuted=acct.zdr_refuted,
            first_byte_sent=self._first_byte_sent,
            error=error,
            retryable=retryable and not self._first_byte_sent,
            completed=completed,
            accepted=completed or chars_received > 0 or error in ACCEPTED_ERRORS,
            client_disconnected=self._gone,
            chars_relayed=self._chars_relayed,
            chars_received=chars_received,
            tool_calls=acct.tool_calls(),
            finish_reason=acct.finish_reason,
            stop_sequence=acct.stop_sequence if acct.finish_reason == "stop" else None,
        )
        if r.model_mismatch:
            log.warning(
                "request %s route %s: upstream model echo does not match the model asked for",
                self.request_id,
                self.route.route_id,
            )
        if r.receipt_rejected:
            log.warning(
                "request %s route %s: the supplier's receipt broke a promise%s",
                self.request_id,
                self.route.route_id,
                " (zero retention not confirmed)" if r.zdr_refuted else "",
            )
        r.usage_details_inconsistent = acct.details_inconsistent
        usage = acct.usage  # the last credible frame (input above zero), whole
        r.usage_detected = acct.usage_detected if usage is not None else None
        if (
            usage is None
            and acct.zero_reported
            and not acct.output_hint
            and not acct.total_only
            and (r.accepted or self._gone)
        ):
            # The supplier said, explicitly and with a zero cost, that nothing was used,
            # and reported nothing else. With no content (text, a tool call or reasoning)
            # and no error after it, that is settled at zero (no charge, no earning, no
            # anomaly). Content with such a report cannot be true: the call is estimated
            # below like any frame that is not credible (what we may owe the supplier),
            # and the caller bills the buyer nothing and counts it against the supplier.
            # An error after the frame: estimated below, as before the rule.
            # Except on a miner route, reasoning alone with such a report is the upstream's
            # glitch (OpenRouter, 2026-11-29), not the worker's: settled at zero as if no
            # content came, never a fault.
            # The upstream ended the reply in its own error (finish reason ``error``) and
            # reported, with it, that nothing was used and nothing charged (OpenRouter after
            # Google's RECITATION filter, 2026-12-15: the text it had, then the error, the
            # zero frame and [DONE]). Taken as given, as for no content: an ordinary failed
            # request, settled at zero, not the supplier's anomaly and not a worker's fault
            # (a buyer could otherwise provoke it on purpose to strike a miner for free).
            # Only without an error of the stream's own; with one, the rules below apply.
            upstream_failed = acct.finish_reason == "error" and error is None
            answered = self._answered or bool(r.tool_calls)
            miner = self.route.cls is SupplierClass.MINER
            if upstream_failed:
                r.usage = Usage(input_tokens=0, output_tokens=0)
                r.cost = Cost(0, CostSource.REPORTED)
                r.nothing_used = True
                r.upstream_error_finish = True
                log.info(
                    "request %s route %s: the upstream ended in an error and reported nothing "
                    "used; settled at zero",
                    self.request_id,
                    self.route.route_id,
                )
                return r
            if answered or (self._content and not miner):
                r.zero_with_content = True
                log.warning(
                    "request %s route %s: content with an explicit zero usage report",
                    self.request_id,
                    self.route.route_id,
                )
            elif error is None:
                r.usage = Usage(input_tokens=0, output_tokens=0)
                r.cost = Cost(0, CostSource.REPORTED)
                r.nothing_used = True
                return r
        if usage is None and acct.frames:
            # Frames came, but none with a credible split (zero input, or a total only):
            # never settled as a free call, and never split by guess. Estimated.
            log.warning(
                "request %s route %s: no credible usage frame; estimated",
                self.request_id,
                self.route.route_id,
            )
            r.usage_not_credible = True
        if usage is None:
            # The upstream accepted the call (it may have charged for the prompt and any
            # reasoning even if no text came), or the buyer left: estimate from what was
            # counted, with any output a frame did report (reasoning included) as a floor,
            # and never above the output cap sent (what the request reserved).
            if not (r.accepted or self._gone):
                return r  # failed before the upstream accepted it: nothing to charge
            usage = estimate_usage(self.req, chars_received, self.chars_per_token)
            floor = acct.output_hint
            if acct.total_only:
                floor = max(floor, acct.total_only - usage.input_tokens)
            out = min(max(usage.output_tokens, floor), self.req.max_tokens)
            usage = dataclasses.replace(usage, output_tokens=max(0, out))
            r.estimated = True
        r.usage = usage
        try:
            cost = self.supplier.cost(self.route, usage, None if r.estimated else acct.raw_cost)
        except (UnpricedError, MoneyError) as exc:
            log.error(
                "request %s route %s: cost unknown (%s)",
                self.request_id,
                self.route.route_id,
                type(exc).__name__,
            )
            r.error = r.error or "unpriced"
            return r
        r.cost = Cost(cost.pico, CostSource.ESTIMATED) if r.estimated else cost
        return r


Send = Callable[[Delta], Awaitable[None]]


async def relay(
    supplier: Supplier,
    route: SupplierRoute,
    req: UpstreamRequest,
    *,
    request_id: str,
    send: Send,
    grace_s: float = DEFAULT_GRACE_S,
    expected_model: str | None = None,
    on_result: OnResult | None = None,
    chars_per_token: int = CHARS_PER_TOKEN,
) -> StreamResult:
    """Drive one supplier stream for one request; forward each TEXT and TOOL_CALL delta
    with ``send`` (which raises when the buyer is gone); return the ``StreamResult``."""
    r = Relay(
        supplier,
        route,
        req,
        request_id=request_id,
        grace_s=grace_s,
        expected_model=expected_model,
        on_result=on_result,
        chars_per_token=chars_per_token,
    )
    async with contextlib.aclosing(r.deltas()) as gen:
        async for d in gen:
            try:
                await send(d)
            except Exception as exc:
                log.info("request %s: client gone (%s)", request_id, type(exc).__name__)
                r.not_delivered(d)
                r.client_gone()
                break
    return await r.result()
