"""Settlement: turn a request whose usage is durable into exactly one billing effect.

The order is fixed and it is the whole point:

    Journal.usage_known (committed, fsynced) -> Billing.settle(ref=request_id) -> Journal.settled

`Settler.settle` never takes amounts from its caller. It reads the journal row, refuses
anything that is not USAGE_KNOWN, and converts that row's picodollars at the boundary
(`money.pico_to_micro_charge` for the bill, `money.pico_to_micro_cost` for the cost; both
round up, in the platform's favour). So a billing call always carries the journal's
amounts, and can only happen for usage that is already durable.

A transient billing failure (down, slow, a lost response, a malformed balance: anything
but `SettleRejected`) leaves the row USAGE_KNOWN and returns `SettleStatus.PENDING`.
Nothing is raised to the buyer path; the reconciler replays the row later, and because
billing is idempotent on the request id the buyer is charged once however many times that
takes. Free-tier requests (bill 0) go through the same call: they are metered.

`SettleRejected` means billing will never accept this request (the account is gone, or
the replay does not match what was settled). The row moves to REJECTED, which is terminal:
it keeps its usage and amounts for audit and is never sent to billing again.

The work runs in its own task and the caller awaits it shielded, so a buyer who
disconnects (cancelling the request task) does not cancel the charge half way.

What was collected. The journal records ``collected_micro`` from the balance billing
returns (see ``journal``). Billing answers a replay of a ref it already applied with the
account's CURRENT balance, not the one right after that charge, so a balance is believed
only when no earlier billing call for the row may have been applied: each call is counted
in the row first (``Journal.begin_billing``), a call that certainly changed nothing (an
argument refused before sending, a connection never made, or an HTTP refusal: the ledger
function's transaction rolled back; ``not_applied`` on the error) is uncounted, and a
settlement made while another call is in doubt is recorded as collecting nothing
(``Journal.settled(exact=False)``). Conservative: a miner never earns on more than was
collected; the cost is that a row whose first answer was lost earns nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any

from ..billing.allowance import StakeSettle
from ..contracts import money
from ..contracts.money import Usage
from ..contracts.types import (
    Billing,
    Charge,
    Cost,
    JournalState,
    PayTier,
    Principal,
    PrincipalKind,
    SettleRejected,
    TrustTier,
)
from ..httpclient import wait_without_cancelling
from .journal import LedgerJournal, billed_micro

log = logging.getLogger("fugal_gateway.ledger")

DEFAULT_BILLING_TIMEOUT_S = 15.0


class SettleStatus(StrEnum):
    SETTLED = "settled"  # billing confirmed by this call and the journal marked
    ALREADY_SETTLED = "already_settled"  # the journal already said so; billing not called
    PENDING = "pending"  # usage is durable but billing is not confirmed; will be replayed
    REJECTED = "rejected"  # billing refused for good; recorded, never replayed
    NOT_BILLABLE = "not_billable"  # no durable usage: unknown id, OPEN or ABANDONED


@dataclass(frozen=True)
class SettleResult:
    request_id: str
    status: SettleStatus
    bill_micro: int | None = None  # what billing was (or will be) asked to charge
    cost_micro: int | None = None
    balance_micro: int | None = None
    error: str | None = None  # an exception class name, never a message


def settle_info(row: Mapping[str, Any]) -> Any:
    """What the settlement was for (``billing.supabase.SettleInfo``), from the journal row
    alone, so a replay after a restart sends exactly what the first attempt sent: the key,
    the model the buyer was given (the router's entry, else the product), the supplier's
    public label (``labels.served_by``: a company, or "Independent operator (TEE) via
    <company>"; never an id or a hotkey) and class, and the usage tokens."""
    from fugal_gateway.billing.supabase import SettleInfo
    from fugal_gateway.labels import served_by

    try:
        supplier = served_by(row["supplier_id"], row["supplier_class"], row["route_id"])
    except ValueError:  # a class this code does not know: no label rather than no key
        supplier = None
    return SettleInfo(
        key_id=row["principal_key_id"],
        model=row["entry_id"] or row["product_id"],
        supplier=supplier,
        supplier_class=row["supplier_class"],
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
    )


DETAIL_VERSION = 1
# Usage-detail calls (2026-12-05, review of 571799e): a bounded queue served by a few
# workers, so ordinary load never drops one and a slow web database never holds what the
# money path needs. Only a full queue drops (counted: ``Settler.details_dropped``); a
# settlement never waits on it; shutdown drains it for at most DETAIL_DRAIN_S.
DETAIL_WORKERS = 4
DETAIL_QUEUE = 1000
DETAIL_DRAIN_S = 2.0


def _per_mtok(pico_per_token: int | None) -> float | None:
    """Picodollars per token as US dollars per million tokens (a display figure, rounded to
    six places; never an amount anything is computed from)."""
    if pico_per_token is None:
        return None
    return float(round(Decimal(int(pico_per_token)) / Decimal(10**6), 6))


def _effective(rate: int | None, bill: int, official: int | None) -> float | None:
    """What the customer was charged per million tokens of a class whose official rate is
    ``rate``: that rate times the bill over the request's tokens at the official rates
    (the bill spread over the token classes in proportion to their official prices, so the
    classes add up to the bill, and each is at or below its official rate whenever the
    short-context rates applied)."""
    if rate is None or official is None or official <= 0:
        return None
    return float(round(Decimal(int(rate)) * Decimal(int(bill)) / Decimal(int(official)) / 10**6, 6))


def settlement_detail(row: Mapping[str, Any]) -> dict[str, Any]:
    """The Usage page's detail for one settled request (``record_settlement_detail``), from
    its journal row ALONE: every figure was fixed when the usage became known, so a replay
    sends the same and nothing is recomputed later. Keys (docs/WEB_CONTRACT.md "Usage
    detail"): ``v``; ``preset``; ``cached_read_tokens``, ``cached_write_tokens``;
    ``price_in_per_mtok_usd``, ``price_out_per_mtok_usd``, ``price_cached_in_per_mtok_usd``,
    ``price_cache_write_per_mtok_usd`` (the CUSTOMER's effective unit prices for this
    request, ``_effective``); ``official_in_per_mtok_usd``, ``official_out_per_mtok_usd``,
    ``official_cached_in_per_mtok_usd``, ``official_cache_write_per_mtok_usd``;
    ``cost_basis`` (``reported``, ``priced`` or ``estimated``); ``capped_at_official``;
    ``markup_bp``; ``route_ms`` (router answers); ``cost_usd`` (the supplier's cost for this
    request: public to its own customer by design, as ``fugal.cost``). Nothing about the
    upstream account or any other customer. A value the row does not hold (older rows) is
    null."""
    get = row.get if hasattr(row, "get") else (lambda k, d=None: row[k] if k in row.keys() else d)
    inp, out = get("retail_in_pico"), get("retail_out_pico")
    cached = get("retail_cached_in_pico")
    write = get("retail_cache_write_pico")
    write_1h = get("retail_cache_write_1h_pico")
    cached_rate = inp if cached is None else cached
    write_rate = inp if write is None else write
    write_1h_rate = write_rate if write_1h is None else write_1h
    bill, official = int(get("bill_pico") or 0), get("official_pico")
    basis = "estimated" if get("estimated") else (get("cost_source") or None)
    capped = get("capped")
    # The classes' tokens at the recorded official rates: the bill is spread over them in
    # proportion, so the per-class prices always add up to the bill (2026-12-05).
    n_in = int(get("input_tokens") or 0)
    n_read, n_write = int(get("cached_tokens") or 0), int(get("cache_write_tokens") or 0)
    n_hour = int(get("cache_write_1h_tokens") or 0)
    n_out = int(get("output_tokens") or 0)
    spread = None
    if official is not None and inp is not None and out is not None:
        spread = (
            (n_in - n_read - n_write) * inp
            + n_read * cached_rate
            + (n_write - n_hour) * write_rate
            + n_hour * write_1h_rate
            + n_out * out
        )
    long_context = official is not None and spread is not None and official > spread
    return {
        "v": DETAIL_VERSION,
        "preset": get("preset"),
        "cached_read_tokens": int(get("cached_tokens") or 0),
        "cached_write_tokens": int(get("cache_write_tokens") or 0),
        "price_in_per_mtok_usd": _effective(inp, bill, spread),
        "price_out_per_mtok_usd": _effective(out, bill, spread),
        "price_cached_in_per_mtok_usd": _effective(cached_rate, bill, spread),
        "price_cache_write_per_mtok_usd": _effective(write_rate, bill, spread),
        "price_cache_write_1h_per_mtok_usd": _effective(write_1h_rate, bill, spread),
        "official_in_per_mtok_usd": _per_mtok(inp),
        "official_out_per_mtok_usd": _per_mtok(out),
        "official_cached_in_per_mtok_usd": _per_mtok(cached_rate),
        "official_cache_write_per_mtok_usd": _per_mtok(write_rate),
        "official_cache_write_1h_per_mtok_usd": _per_mtok(write_1h_rate),
        "cached_write_1h_tokens": n_hour,
        # The maker's long-context rates applied (the official_* fields are its short ones).
        "long_context": long_context,
        "cost_basis": basis,
        "capped_at_official": None if capped is None else bool(capped),
        "markup_bp": get("markup_bp"),
        "route_ms": get("route_ms"),
        "cost_usd": float(round(Decimal(int(get("cost_pico") or 0)) / Decimal(10**12), 12)),
    }


def principal_from_row(row: Mapping[str, Any]) -> Principal:
    """Rebuild the principal a journal row was opened for."""
    return Principal(
        user_id=row["principal_id"],
        kind=PrincipalKind(row["principal_kind"]),
        key_id=row["principal_key_id"],
        tier=TrustTier(row["principal_tier"]),
    )


class Settler:
    def __init__(
        self,
        journal: LedgerJournal,
        billing: Billing,
        *,
        billing_timeout_s: float = DEFAULT_BILLING_TIMEOUT_S,
    ) -> None:
        self._journal = journal
        self._billing = billing
        self._timeout_s = billing_timeout_s
        self._inflight: dict[str, asyncio.Task[SettleResult]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._detail_queue: asyncio.Queue[tuple[Any, ...]] | None = None
        self._detail_workers: list[asyncio.Task[Any]] = []
        self.detail_workers_restarted = 0  # usage-detail workers found ended and replaced
        self.details_dropped = 0  # usage-detail calls dropped because the queue was full

    # ------------------------------------------------------------------ public

    async def record_and_settle(
        self, request_id: str, usage: Usage, cost: Cost, charge: Charge
    ) -> SettleResult:
        """The request path's one call when usage arrives: make it durable, then bill.

        Raises only if the usage could not be made durable (a float amount, an id that was
        never opened, a disk that will not take the write): then nothing was billed and
        the caller must know. Once the usage is durable this never raises for a billing
        problem; it returns PENDING and the reconciler finishes the job."""
        return await self._shielded(self._record_then_settle(request_id, usage, cost, charge))

    async def settle(self, request_id: str) -> SettleResult:
        """Bill one request whose usage is already durable. Never raises for a billing or
        journal failure. Concurrent calls for one id share a single attempt."""
        task = self._inflight.get(request_id)
        if task is None:
            task = asyncio.create_task(self._settle(request_id))
            self._inflight[request_id] = task
            task.add_done_callback(lambda t, rid=request_id: self._forget(rid, t))
        return await asyncio.shield(task)

    @property
    def in_flight(self) -> int:
        return len(self._inflight) + len(self._tasks)

    async def drain(self, timeout_s: float | None = None) -> bool:
        """Wait for settlements still running (call at shutdown). True if all finished.
        Anything that did not finish is still USAGE_KNOWN in the journal."""
        pending = set(self._tasks) | set(self._inflight.values())
        not_done: set[Any] = set()
        if pending:
            _, not_done = await asyncio.wait(pending, timeout=timeout_s)
        await self._drain_details(
            DETAIL_DRAIN_S if timeout_s is None else min(timeout_s, DETAIL_DRAIN_S)
        )
        return not not_done

    async def _drain_details(self, timeout_s: float) -> None:
        """Let the usage-detail queue empty for at most ``timeout_s``, then stop its workers
        (they start again with the next detail). What is left is given up, logged."""
        q = self._detail_queue
        if q is None:
            return
        try:
            await asyncio.wait_for(q.join(), timeout_s)  # at once when nothing is pending
        except TimeoutError:
            log.warning("usage detail: %d not sent at shutdown (given up)", q.qsize())
        for t in self._detail_workers:
            t.cancel()
        for t in self._detail_workers:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._detail_workers = []
        self._detail_queue = None

    # ---------------------------------------------------------------- internal

    def _forget(self, request_id: str, task: asyncio.Task[SettleResult]) -> None:
        if self._inflight.get(request_id) is task:
            del self._inflight[request_id]
        _retrieve(task)

    async def _shielded(self, coro: Coroutine[Any, Any, SettleResult]) -> SettleResult:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(_retrieve)
        return await asyncio.shield(task)

    async def _record_then_settle(
        self, request_id: str, usage: Usage, cost: Cost, charge: Charge
    ) -> SettleResult:
        await asyncio.to_thread(self._journal.usage_known, request_id, usage, cost, charge)
        return await self.settle(request_id)

    async def _settle(self, request_id: str) -> SettleResult:
        try:
            row = await asyncio.to_thread(self._journal.get, request_id)
        except Exception as e:
            log.error("ledger read failed request=%s error=%s", request_id, type(e).__name__)
            return SettleResult(request_id, SettleStatus.PENDING, error=type(e).__name__)
        if row is None:
            return SettleResult(request_id, SettleStatus.NOT_BILLABLE)

        try:
            bill_micro = billed_micro(row)
            cost_micro = money.pico_to_micro_cost(row["cost_pico"])
        except money.MoneyError:
            # No amounts on the row: usage was never made durable (OPEN or ABANDONED).
            return SettleResult(request_id, SettleStatus.NOT_BILLABLE)

        state = row["state"]
        if state == JournalState.SETTLED.value:
            return SettleResult(
                request_id,
                SettleStatus.ALREADY_SETTLED,
                bill_micro=bill_micro,
                cost_micro=cost_micro,
                balance_micro=row["balance_micro"],
            )
        if state == JournalState.REJECTED.value:
            return SettleResult(
                request_id, SettleStatus.REJECTED, bill_micro=bill_micro, cost_micro=cost_micro
            )
        if state != JournalState.USAGE_KNOWN.value:
            return SettleResult(request_id, SettleStatus.NOT_BILLABLE)

        # The settle detail (when billing takes it) carries the key the spend counts
        # against, so it is built before anything is sent: if it cannot be, the row stays
        # USAGE_KNOWN and the reconciler retries, rather than settling without the key.
        info = None
        detail = getattr(self._billing, "settle_detail", None)
        if detail is not None and getattr(self._billing, "takes_settle_info", False) is True:
            try:
                info = settle_info(row)
            except Exception as e:
                return await self._pending(request_id, bill_micro, cost_micro, e, "detail")
        try:
            exact = await asyncio.to_thread(self._journal.begin_billing, request_id)
        except Exception as e:
            return await self._pending(request_id, bill_micro, cost_micro, e, "journal")
        kw = dict(
            ref=request_id,
            principal=principal_from_row(row),
            cost_micro=cost_micro,
            bill_micro=bill_micro,
            pay_tier=PayTier(row["pay_tier"]),
        )
        if info is not None:
            kw["info"] = info
        if (
            kw["pay_tier"] is PayTier.STAKE
            and detail is not None
            and getattr(self._billing, "takes_stake_settle", False) is True
        ):
            # Tokenomics v8: whether the row is paid from the allowance alone (its account
            # had never bought credit at admission) and whether an earlier call may have
            # been applied, both from the journal row, so the billing never guesses them.
            kw["stake"] = StakeSettle(
                allowance_only=row.get("purchased_ever") != 1, in_doubt=not exact
            )
        try:
            stake = 0
            paid: int | None = None
            # The billing call runs in its own task and is never cancelled from here: past
            # the timeout it is left to finish on its own (its HTTP calls end by their own
            # timeouts) and this attempt is in doubt, as a lost answer is (load test
            # 2026-12-07: a call cancelled from outside could lock the HTTP pool for good).
            if detail is not None:
                # (balance, stake part[, part charged to credit]): the stake part of a
                # charge is always collected; the credit part down to a zero balance.
                out = await wait_without_cancelling(detail(**kw), self._timeout_s)
                balance, stake = out[0], out[1]
                paid = out[2] if len(out) > 2 else None
            else:
                balance = await wait_without_cancelling(self._billing.settle(**kw), self._timeout_s)
            for v in (balance, stake, 0 if paid is None else paid):
                if isinstance(v, bool) or not isinstance(v, int):
                    raise BadBalance(type(v).__name__)
            if not 0 <= stake <= bill_micro:
                raise BadBalance("stake part outside the bill")
            if paid is not None and not 0 <= paid <= bill_micro - stake:
                raise BadBalance("credit part outside the bill")
        except SettleRejected as e:
            return await self._rejected(request_id, bill_micro, cost_micro, e)
        except Exception as e:
            if not_applied(e):
                try:
                    await asyncio.to_thread(self._journal.billing_not_applied, request_id)
                except Exception as mark_error:  # stays in doubt: conservative
                    log.error(
                        "ledger note failed request=%s error=%s",
                        request_id,
                        type(mark_error).__name__,
                    )
            return await self._pending(request_id, bill_micro, cost_micro, e, "billing")

        try:
            await asyncio.to_thread(
                self._journal.settled,
                request_id,
                balance,
                stake_micro=stake,
                paid_charged_micro=paid,
                exact=exact,
            )
        except Exception as e:
            # The effect exists in billing; only our mark is missing. The replay will get
            # the same answer from billing's idempotency record and mark it then.
            return await self._pending(request_id, bill_micro, cost_micro, e, "journal")
        self._send_detail(request_id, row)
        return SettleResult(
            request_id,
            SettleStatus.SETTLED,
            bill_micro=bill_micro,
            cost_micro=cost_micro,
            balance_micro=balance,
        )

    def _send_detail(self, request_id: str, row: Mapping[str, Any]) -> None:
        """After THIS call confirmed the settlement: the Usage page's detail, in its own
        background task with its own timeout, when the billing takes it
        (``FUGAL_GATEWAY_USAGE_DETAIL``). Sent once per confirmation (the request path or the
        reconciler's replay, whichever settled the row; the database writes it at most once).
        A failure of any kind is logged and dropped: it can never change the settlement, the
        answer or a retry."""
        send = getattr(self._billing, "record_settlement_detail", None)
        if send is None or getattr(self._billing, "takes_usage_detail", True) is False:
            return
        try:
            detail = settlement_detail(row)
            principal = principal_from_row(row)
        except Exception as e:
            log.warning("usage detail not built request=%s (%s)", request_id, type(e).__name__)
            return

        if self._detail_queue is None:
            self._detail_queue = asyncio.Queue(maxsize=DETAIL_QUEUE)
            self._detail_workers = []
        # A worker that ever ended (anything but the shutdown's cancel: an error that is
        # not an Exception, say) is replaced here, so the queue never stops being served
        # and details are never dropped for good (review of 92660d3).
        alive = [t for t in self._detail_workers if not t.done()]
        for t in self._detail_workers:
            if t.done():
                why = "cancelled" if t.cancelled() else type(t.exception()).__name__
                self.detail_workers_restarted += 1
                log.error("usage detail: a worker had ended (%s); restarted", why)
        alive += [
            asyncio.create_task(self._detail_worker(self._detail_queue, send))
            for _ in range(DETAIL_WORKERS - len(alive))
        ]
        self._detail_workers = alive
        try:
            self._detail_queue.put_nowait((request_id, principal, detail))
        except asyncio.QueueFull:
            self.details_dropped += 1
            log.warning("usage detail dropped request=%s (queue full)", request_id)

    async def _detail_worker(self, q: asyncio.Queue[tuple[Any, ...]], send: Any) -> None:
        while True:
            request_id, principal, detail = await q.get()
            try:
                # Never cancelled from outside: the call ends by its own HTTP timeouts.
                await send(ref=request_id, principal=principal, detail=detail)
            except Exception as e:
                log.warning("usage detail not sent request=%s (%s)", request_id, type(e).__name__)
            finally:
                q.task_done()

    async def _rejected(
        self, request_id: str, bill_micro: int, cost_micro: int, e: SettleRejected
    ) -> SettleResult:
        log.error("settle rejected request=%s (recorded; will not be retried)", request_id)
        try:
            # The reason is kept in the journal for audit; it is not logged.
            await asyncio.to_thread(self._journal.rejected, request_id, str(e))
        except Exception as mark_error:
            # Still USAGE_KNOWN: the replay will be refused again and marked then.
            return await self._pending(request_id, bill_micro, cost_micro, mark_error, "journal")
        return SettleResult(
            request_id,
            SettleStatus.REJECTED,
            bill_micro=bill_micro,
            cost_micro=cost_micro,
            error=type(e).__name__,
        )

    async def _pending(
        self, request_id: str, bill_micro: int, cost_micro: int, e: Exception, where: str
    ) -> SettleResult:
        name = type(e).__name__
        log.warning("settle pending request=%s failed_at=%s error=%s", request_id, where, name)
        try:
            await asyncio.to_thread(self._journal.note_settle_failure, request_id, name)
        except Exception as note_error:
            log.error(
                "ledger note failed request=%s error=%s", request_id, type(note_error).__name__
            )
        return SettleResult(
            request_id,
            SettleStatus.PENDING,
            bill_micro=bill_micro,
            cost_micro=cost_micro,
            error=name,
        )


class BadBalance(TypeError):
    """Billing answered with something that is not an integer balance."""


def not_applied(e: BaseException) -> bool:
    """Whether a failed ``Billing.settle`` certainly changed nothing: an argument refused
    before anything was sent (``ValueError``; ``NotImplementedError`` for a tier the
    billing does not serve), or an error that says so itself (``not_applied``, which
    ``billing.supabase.LedgerError`` sets for an HTTP refusal or a connection never made).
    A timeout, a lost answer or an unreadable balance may have been applied."""
    if isinstance(e, BadBalance):
        return False
    if isinstance(e, ValueError | NotImplementedError):
        return True
    return getattr(e, "not_applied", False) is True


def _retrieve(task: asyncio.Task[Any]) -> None:
    """Mark a finished task's exception as seen, so a caller that was cancelled while
    shielded does not leave a 'never retrieved' warning behind. The error is logged by
    class name only."""
    if task.cancelled():
        return
    e = task.exception()
    if e is not None:
        log.error("ledger task failed error=%s", type(e).__name__)
