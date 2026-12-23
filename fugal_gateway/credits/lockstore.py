"""Control's local record of the lock allowance: one row per UTC day and one per closed
epoch, in a small SQLite file beside the miner registry (``<FUGAL_GATEWAY_MINERS_DIR>/
lock_records.sqlite``). It survives a restart; it is not shared with the serving process.

- ``lock_days``: the ``DayRecord`` of each day (``credits.grants``): the values the day's
  grants were computed from, read at one block before anything was written. Written once
  per day (the first write stands), so a rerun computes the same grants without the chain.
- ``lock_day_public`` (2026-12-21, additive): each day's public locks
  (``DayRecord.public_locks``, for the public feed's ``top_locks``), written with the day's
  record and read back onto it; kept apart from the record's text so a build before it
  reads every record unchanged (it ignores the table).
- ``lock_epochs``: for each epoch the finalizer published, the pool it used, the day's L
  in force at the epoch's end, the lockers' reserve of that pool, and the miners'
  earnings split by payer (lockers' allowance part, buyers' paid part). Written once per
  epoch. It feeds the two pool switches, the demand measure and the public feed (later
  pull requests).

Rows are canonical JSON of integers and text; the money columns are integers end to end.
The accessors other code should use are ``LockStore.usable_day`` (a day's record, None
when it has none or the day was found not grantable), ``LockStore.latest_day`` (the newest
usable one) and ``LockStore.day_for_epoch_end`` (the record of the SAME UTC day as a block,
or None: an older day's L is never used), and ``LockStore.epoch`` / ``LockStore.epochs``.
``LockStore.day`` is the raw record, for the grant job.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any

from .grants import DayRecord

FILENAME = "lock_records.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lock_days (
  day           TEXT PRIMARY KEY,
  block         INTEGER NOT NULL CHECK (block >= 0),
  record        TEXT NOT NULL,
  written_at_ms INTEGER NOT NULL,
  refused       TEXT
);
CREATE INDEX IF NOT EXISTS lock_days_block ON lock_days (block);
-- ADDITIVE (2026-12-21): each day's public locks (``DayRecord.public_locks``), apart from
-- the record's text so a build before it reads every record unchanged.
CREATE TABLE IF NOT EXISTS lock_day_public (
  day           TEXT PRIMARY KEY,
  locks         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lock_epochs (
  epoch_index   INTEGER PRIMARY KEY CHECK (epoch_index >= 0),
  record        TEXT NOT NULL,
  written_at_ms INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class EpochRecord:
    """One published epoch, for the lockers' reserve and the payer split.

    ``epoch_pool_ndollars`` is the pool the finalizer used (its summary's
    ``pool_ndollars``). ``l_numerator`` / ``l_denominator`` are the L of the day record of
    the UTC day ``end_block`` falls in (None when that day has no usable record: L is
    unknown), and ``lockers_reserve_ndollars`` = floor(pool x l_num x (l_den - l_num) /
    l_den**2), 0 when L is unknown (the lockers have no allowance that day). Earnings are
    the journal's settled miner earnings of the epoch's rows, each row's effective earning
    (what the finalizer pays, before any promo bonus) split by its ``stake_micro``
    (``SqliteJournal.payer_split``),
    summed in picodollars, then rounded down to nanodollars."""

    epoch_index: int
    end_block: int
    epoch_pool_ndollars: int
    day: str | None
    l_numerator: int | None
    l_denominator: int | None
    lockers_reserve_ndollars: int
    lockers_earned_ndollars: int
    buyers_earned_ndollars: int
    rows: int

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> EpochRecord:
        return cls(**json.loads(text))


class LockStore:
    """The two tables, on one SQLite file. Thread-safe (one connection, one lock)."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        with self._lock:
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------- days

    def put_day(self, record: DayRecord) -> DayRecord:
        """Store the day's record unless one is stored; return the stored one (the first
        write stands)."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO lock_days (day, block, record, written_at_ms) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        record.day.isoformat(),
                        record.block,
                        record.to_json(),
                        int(time.time() * 1000),
                    ),
                )
                # The public locks go with the record that is stored, never with a later
                # read of the same day (the first write stands for both).
                if cur.rowcount == 1 and record.public_locks is not None:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO lock_day_public (day, locks) VALUES (?, ?)",
                        (
                            record.day.isoformat(),
                            json.dumps(
                                dict(sorted(record.public_locks.items())),
                                separators=(",", ":"),
                            ),
                        ),
                    )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        stored = self.day(record.day)
        assert stored is not None
        return stored

    def day(self, day: date) -> DayRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT record FROM lock_days WHERE day = ?", (day.isoformat(),)
            ).fetchone()
        return None if row is None else self._load(row[0])

    def _load(self, text: str) -> DayRecord:
        """A stored record with its public locks, when its day has them."""
        rec = DayRecord.from_json(text)
        with self._lock:
            row = self._conn.execute(
                "SELECT locks FROM lock_day_public WHERE day = ?", (rec.day.isoformat(),)
            ).fetchone()
        if row is None:
            return rec
        locks = {str(k): int(v) for k, v in json.loads(row[0]).items()}
        if any(v < 0 for v in locks.values()):
            raise ValueError("a negative lock in the stored public locks")
        return dataclasses.replace(rec, public_locks=locks)

    def mark_refused(self, day: date, reason: str) -> None:
        """The day was found not grantable: its record is kept for audit but never served
        as the day's L."""
        with self._lock:
            self._conn.execute(
                "UPDATE lock_days SET refused = ? WHERE day = ?", (reason, day.isoformat())
            )

    def refused(self, day: date) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT refused FROM lock_days WHERE day = ?", (day.isoformat(),)
            ).fetchone()
        return None if row is None else row[0]

    def usable_day(self, day: date) -> DayRecord | None:
        """The day's record, or None when there is none or it was found not grantable."""
        with self._lock:
            row = self._conn.execute(
                "SELECT record FROM lock_days WHERE day = ? AND refused IS NULL",
                (day.isoformat(),),
            ).fetchone()
        return None if row is None else self._load(row[0])

    def latest_day(self, on_or_before: date | None = None) -> DayRecord | None:
        """The newest usable record (not refused)."""
        sql, args = "SELECT record FROM lock_days WHERE refused IS NULL", ()
        if on_or_before is not None:
            sql, args = sql + " AND day <= ?", (on_or_before.isoformat(),)
        with self._lock:
            row = self._conn.execute(sql + " ORDER BY day DESC LIMIT 1", args).fetchone()
        return None if row is None else self._load(row[0])

    def day_for_epoch_end(self, block: int) -> DayRecord | None:
        """The usable record of the UTC day ``block`` falls in, or None. The candidate is
        the newest record whose snapshot block is at or below ``block``; it is used only
        when ``block`` is in that record's own day (``DayRecord.covers``: estimated at 12 s
        a block from the snapshot's block and time). A block before the day's snapshot, or
        on a day with no usable record, gets None: never an older day's L."""
        with self._lock:
            row = self._conn.execute(
                "SELECT record FROM lock_days WHERE block <= ? AND refused IS NULL "
                "ORDER BY block DESC LIMIT 1",
                (int(block),),
            ).fetchone()
        if row is None:
            return None
        rec = self._load(row[0])
        return rec if rec.covers(int(block)) else None

    # ----------------------------------------------------------------- epochs

    def put_epoch(self, record: EpochRecord) -> EpochRecord:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO lock_epochs (epoch_index, record, written_at_ms) "
                "VALUES (?, ?, ?)",
                (record.epoch_index, record.to_json(), int(time.time() * 1000)),
            )
        stored = self.epoch(record.epoch_index)
        assert stored is not None
        return stored

    def epoch(self, epoch_index: int) -> EpochRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT record FROM lock_epochs WHERE epoch_index = ?", (int(epoch_index),)
            ).fetchone()
        return None if row is None else EpochRecord.from_json(row[0])

    def epochs(self, last: int | None = None) -> list[EpochRecord]:
        """Epoch records, oldest first; ``last`` keeps the newest that many."""
        with self._lock:
            if last is None:
                rows = self._conn.execute(
                    "SELECT record FROM lock_epochs ORDER BY epoch_index"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT record FROM (SELECT epoch_index, record FROM lock_epochs "
                    "ORDER BY epoch_index DESC LIMIT ?) ORDER BY epoch_index",
                    (int(last),),
                ).fetchall()
        return [EpochRecord.from_json(r[0]) for r in rows]


def epoch_record(
    *,
    epoch_index: int,
    end_block: int,
    pool_ndollars: int,
    day: DayRecord | None,
    split: Mapping[str, Any],
) -> EpochRecord:
    """The epoch's record from the finalizer's pool, the day record in force and the
    journal's payer split (``SqliteJournal.payer_split``: picodollars)."""
    reserve = 0 if day is None else day.reserve(pool_ndollars)
    return EpochRecord(
        epoch_index=epoch_index,
        end_block=end_block,
        epoch_pool_ndollars=pool_ndollars,
        day=None if day is None else day.day.isoformat(),
        l_numerator=None if day is None else day.l_numerator,
        l_denominator=None if day is None else day.l_denominator,
        lockers_reserve_ndollars=reserve,
        lockers_earned_ndollars=int(split["lockers_pico"]) // 1000,
        buyers_earned_ndollars=int(split["buyers_pico"]) // 1000,
        rows=int(split["rows"]),
    )
