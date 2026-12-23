"""The demand measure ``u`` of rule 2 (tokenomics v8; ``billing.demand_fee``): how much of
the miner pool's room buyers used over the last week.

    u = (buyers' settled miner earnings over the window)
        / max(sum of each epoch's room over the window, window x the room now)

clamped to [0, 1], in parts per billion (``u_ppb``), rounded down. Over the last
``FUGAL_DEMAND_WINDOW_EPOCHS`` (140, seven days of 72-minute epochs) closed epochs, from the
per-epoch lock records control keeps (``credits.lockstore.EpochRecord``, written after
each published epoch, ``MinerControl.record_lock_epochs``):

- used, per epoch: ``buyers_earned_ndollars``, the part of the miners' settled effective
  earnings (what the epoch pays them, before any promo bonus: ``finalizer.promo``, which no
  buyer paid for) that buyers paid for (``SqliteJournal.payer_split``);
- room, per epoch: ``usable - reserve``, at least 0, with ``usable = pool x POOL_CLOSE_BP /
  10000`` (the 95% the pool switches stop at, rounded down) of the pool the finalizer used
  (``epoch_pool_ndollars``) and ``reserve`` the lockers' reserve stored for that epoch
  (``lockers_reserve_ndollars``; 0 when its day had no record);
- the room now: the same of the OPEN epoch (the pool control's pool gate last read and
  TODAY's reserve); when that is unknown, the newest record's room.

Every amount is nanodollars, the records' unit, end to end: no conversion. The floor
``window x room now`` keeps a short history (fewer than 140 records: a fresh start, or
epochs that were never published) from making ``u`` spike, and measures a pool that just
grew against its new size rather than old, smaller pools. No records in the window, or a
zero denominator: ``u`` is 0 (no fee). An epoch outside the window (control was down for a
while) does not count.

Control computes it after every finalizer tick and writes it, whole or not at all, to
``<FUGAL_GATEWAY_MINERS_DIR>/demand_u.json``; the serving process reads that file
(``DemandFile``) and freezes the value on each request at admission. Why a separate file and
not the registry snapshot: the fee applies to Fugal's own routes too, so it must reach serve
with no miner relay configured; the snapshot holds node secrets and is versioned for the
miner relay (a new snapshot version would leave an older serve with no miner route); and
``u`` changes once an epoch, not every 30 s. A serving build that does not know the file
ignores it (no fee); a serving build with the switch on and no usable file uses 0 and says
so in ``/health``. So either process may be upgraded first. When the open epoch cannot be
read (a chain outage) nothing is written: the file ages and serve falls back to 0 after
``STALE_AFTER_S`` (control's ``/health`` ``demand_fee.last_error`` is ``EpochUnknown``).

Known approximations: an epoch's record is written once, when it is published, so a row of
that epoch that settles later is not in ``u`` (it reads slightly low).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from fugal_gateway.billing.demand_fee import DEFAULT_WINDOW_EPOCHS, PPB, check_u_ppb

from .lockstore import EpochRecord

log = logging.getLogger("fugal_gateway.credits.demand")

SCHEMA = "fugal.gateway.demand/1"
FILENAME = "demand_u.json"
STALE_AFTER_S = 15 * 60  # serve uses 0 for a file control wrote longer ago than this
READ_TTL_S = 30.0  # serve reads the file at most this often
MAX_BYTES = 4096
POOL_CLOSE_BP = 9_500  # control.POOL_CLOSE_BP (kept equal by a test)

# The serving side's states for /health.
SOURCE_FILE = "file"
SOURCE_MISSING = "missing"
SOURCE_STALE = "stale"
SOURCE_INVALID = "invalid"


def demand_path(state_dir: str) -> str:
    return os.path.join(state_dir, FILENAME)


def usable_ndollars(pool_nd: int) -> int:
    """The part of a pool the switches let miners earn: ``POOL_CLOSE_BP`` of it, rounded
    down."""
    return max(0, int(pool_nd)) * POOL_CLOSE_BP // 10_000


def room_ndollars(pool_nd: int, reserve_nd: int) -> int:
    """What buyers may use of a pool: its usable part less the lockers' reserve, at least
    0."""
    return max(0, usable_ndollars(pool_nd) - max(0, int(reserve_nd)))


def record_room(rec: EpochRecord) -> int:
    return room_ndollars(rec.epoch_pool_ndollars, rec.lockers_reserve_ndollars)


@dataclass(frozen=True)
class Demand:
    """One computation of ``u`` and what it was computed from (all nanodollars)."""

    u_ppb: int
    used_ndollars: int
    room_ndollars: int  # the denominator: max(sum of rooms, window x room now)
    rooms_ndollars: int  # the sum of the window's rooms
    room_now_ndollars: int
    records: int  # epoch records in the window
    window_epochs: int
    current_epoch: int | None
    through_epoch: int | None  # the newest epoch counted


def compute(
    records: Sequence[EpochRecord],
    *,
    window_epochs: int = DEFAULT_WINDOW_EPOCHS,
    current_epoch: int | None = None,
    room_now_ndollars: int | None = None,
) -> Demand:
    """``u`` over ``records`` (module docstring). ``current_epoch``: the open epoch's index;
    the window is the ``window_epochs`` epochs before it (None: the newest record's index +
    1). ``room_now_ndollars``: the open epoch's room (None: the newest record's). Pure."""
    window = int(window_epochs)
    if window < 1:
        raise ValueError("window_epochs must be at least 1")
    ordered = sorted(records, key=lambda r: r.epoch_index)
    if current_epoch is None:
        current_epoch = ordered[-1].epoch_index + 1 if ordered else None
    if current_epoch is None:
        inside: list[EpochRecord] = []
    else:
        low = int(current_epoch) - window
        inside = [r for r in ordered if low <= r.epoch_index < int(current_epoch)]
    used = sum(max(0, r.buyers_earned_ndollars) for r in inside)
    rooms = sum(record_room(r) for r in inside)
    if room_now_ndollars is None:
        room_now_ndollars = record_room(inside[-1]) if inside else 0
    room_now = max(0, int(room_now_ndollars))
    denominator = max(rooms, window * room_now)
    if not inside or denominator <= 0:
        u = 0
    else:
        u = min(PPB, used * PPB // denominator)
    return Demand(
        u_ppb=u,
        used_ndollars=used,
        room_ndollars=denominator,
        rooms_ndollars=rooms,
        room_now_ndollars=room_now,
        records=len(inside),
        window_epochs=window,
        current_epoch=current_epoch,
        through_epoch=inside[-1].epoch_index if inside else None,
    )


# --------------------------------------------------------------------------- the file


def document(d: Demand, *, written_at: int) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "u_ppb": d.u_ppb,
        "used_ndollars": d.used_ndollars,
        "room_ndollars": d.room_ndollars,
        "rooms_ndollars": d.rooms_ndollars,
        "room_now_ndollars": d.room_now_ndollars,
        "records": d.records,
        "window_epochs": d.window_epochs,
        "current_epoch": d.current_epoch,
        "through_epoch": d.through_epoch,
        "written_at": int(written_at),
    }


_INTS = (
    "u_ppb",
    "used_ndollars",
    "room_ndollars",
    "rooms_ndollars",
    "room_now_ndollars",
    "records",
    "window_epochs",
    "written_at",
)


def check_document(doc: Any) -> dict[str, Any]:
    """The document if it is a demand file of this schema with sane integers, else
    ``ValueError``."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise ValueError("not a demand file")
    for k in _INTS:
        v = doc.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError(f"{k} is not a non-negative integer")
    for k in ("current_epoch", "through_epoch"):
        v = doc.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
            raise ValueError(f"{k} is not an epoch index")
    try:
        check_u_ppb(doc["u_ppb"])
    except ValueError as e:
        raise ValueError(str(e)) from None
    return doc


def write_document(path: str, doc: dict[str, Any]) -> None:
    """Checked, then written atomically (temporary file, fsync, rename)."""
    from pathlib import Path

    from fugal_gateway.finalizer.epoch import atomic_write

    check_document(doc)
    atomic_write(Path(path), json.dumps(doc, sort_keys=True, separators=(",", ":")).encode())


class EpochUnknown(RuntimeError):
    """The open epoch could not be read (the chain is down): nothing is written, so the
    last file ages and serve falls back to 0 once it is ``STALE_AFTER_S`` old, rather than
    a window anchored to old records being republished as fresh."""


class DemandWriter:
    """Control's side: compute ``u`` from the lock records and write the file. Called after
    every finalizer tick (``MinerControl._tick``); never raises into it.

    ``records``: the lock store's epoch records (``LockStore.epochs``). ``current``: the
    open epoch's index and room (``MinerControl.demand_now``), either None when unknown."""

    def __init__(
        self,
        *,
        records: Callable[[int], Sequence[EpochRecord]],
        current: Callable[[], tuple[int | None, int | None]],
        path: str,
        window_epochs: int = DEFAULT_WINDOW_EPOCHS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.records = records
        self.current = current
        self.path = path
        self.window_epochs = int(window_epochs)
        self.clock = clock
        self.last: Demand | None = None
        self.last_error: str | None = None

    def run_once(self) -> Demand:
        epoch, room_now = self.current()
        if epoch is None:
            raise EpochUnknown("the open epoch is unknown")
        # A margin over the window, so that records past a gap still fall inside it.
        recs = self.records(self.window_epochs * 2)
        d = compute(
            recs,
            window_epochs=self.window_epochs,
            current_epoch=epoch,
            room_now_ndollars=room_now,
        )
        write_document(self.path, document(d, written_at=int(self.clock())))
        self.last = d
        return d

    def tick(self) -> Demand | None:
        """``run_once``, logging and keeping a failure (the last file stays; serve uses it
        until it is ``STALE_AFTER_S`` old, then 0)."""
        try:
            d = self.run_once()
        except Exception as e:  # noqa: BLE001 - never touches the finalizer's outcome
            self.last_error = type(e).__name__
            log.error("demand fee: u not written (%s); next tick tries again", self.last_error)
            if isinstance(e, EpochUnknown):
                # Not republished: serve keeps the last value until the file is stale.
                self.last = None
            return None
        self.last_error = None
        return d

    def u_ppb(self) -> int | None:
        """The last value written, or None before the first."""
        return None if self.last is None else self.last.u_ppb

    def view(self) -> dict[str, Any]:
        d = self.last
        return {
            "u_ppb": None if d is None else d.u_ppb,
            "records": None if d is None else d.records,
            "window_epochs": self.window_epochs,
            "through_epoch": None if d is None else d.through_epoch,
            "last_error": self.last_error,
        }

    async def run(self) -> None:
        await asyncio.to_thread(self.tick)


class DemandFile:
    """Serve's side: the file, read at most once per ``ttl_s``. ``u_ppb()`` is the value to
    freeze on a request being admitted: the file's, or 0 when there is no usable file (none,
    unreadable, not a demand file, or written more than ``stale_after_s`` ago by the
    ``wall`` clock). ``status()`` says which, for ``/health``. Never raises."""

    def __init__(
        self,
        path: str,
        *,
        ttl_s: float = READ_TTL_S,
        stale_after_s: float = STALE_AFTER_S,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.ttl_s = float(ttl_s)
        self.stale_after_s = float(stale_after_s)
        self._clock = clock
        self._wall = wall
        self._at: float | None = None
        self._doc: dict[str, Any] | None = None
        self._source = SOURCE_MISSING
        self.reads = 0

    def _read(self) -> None:
        self.reads += 1
        try:
            with open(self.path, "rb") as f:
                raw = f.read(MAX_BYTES + 1)
        except FileNotFoundError:
            self._doc, self._source = None, SOURCE_MISSING
            return
        except OSError as e:
            self._invalid(f"unreadable ({type(e).__name__})")
            return
        try:
            if len(raw) > MAX_BYTES:
                raise ValueError("too large")
            self._doc = check_document(json.loads(raw))
            self._source = SOURCE_FILE
        except (ValueError, TypeError, RecursionError) as e:
            self._invalid(f"not a demand file ({type(e).__name__})")

    def _invalid(self, problem: str) -> None:
        if self._source != SOURCE_INVALID:
            log.warning("demand fee: %s is %s; u = 0 (no fee)", self.path, problem)
        self._doc, self._source = None, SOURCE_INVALID

    def _current(self) -> tuple[dict[str, Any] | None, str]:
        now = self._clock()
        if self._at is None or now - self._at >= self.ttl_s:
            try:
                self._read()
            except Exception as e:  # noqa: BLE001 - never raises
                self._invalid(f"failed ({type(e).__name__})")
            self._at = now
        doc = self._doc
        if doc is None:
            return None, self._source
        if self._wall() - doc["written_at"] > self.stale_after_s:
            return None, SOURCE_STALE
        return doc, SOURCE_FILE

    def u_ppb(self) -> int:
        doc, _ = self._current()
        return 0 if doc is None else int(doc["u_ppb"])

    def status(self) -> dict[str, Any]:
        """For ``/health``: the ``u_ppb`` in use and where it comes from (``file``, or
        ``missing`` / ``stale`` / ``invalid``: then 0, no fee)."""
        doc, source = self._current()
        out: dict[str, Any] = {"u_ppb": 0 if doc is None else int(doc["u_ppb"]), "source": source}
        if self._doc is not None:
            out["written_at"] = self._doc["written_at"]
            out["through_epoch"] = self._doc.get("through_epoch")
        return out


def demand_file_from_env(env: Any) -> DemandFile | None:
    """The serving process's ``DemandFile`` when ``FUGAL_GATEWAY_DEMAND_FEE`` is on and the
    miner state directory is set; None otherwise (no fee, today's prices)."""
    from fugal_gateway.config import DemandFeeConfig

    cfg = DemandFeeConfig.from_env(env)
    if not cfg.enabled or not cfg.state_dir:
        return None
    return DemandFile(demand_path(os.path.abspath(cfg.state_dir)))


__all__ = [
    "FILENAME",
    "SCHEMA",
    "STALE_AFTER_S",
    "Demand",
    "DemandFile",
    "DemandWriter",
    "EpochUnknown",
    "check_document",
    "compute",
    "demand_file_from_env",
    "demand_path",
    "document",
    "record_room",
    "room_ndollars",
    "usable_ndollars",
]
