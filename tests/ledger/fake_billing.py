"""A tiny file-backed `Billing` for the ledger tests.

It is idempotent on ``ref`` and keeps its state in its own SQLite file, so a test can kill
the process that was calling it, start another, and count what really happened:

- ``effects()``: one row per ref that was ever charged. This is "the money moved".
- ``calls()``: every call that arrived, including replays and scripted failures.
- ``conflicts()``: replays whose user or amounts differed from the recorded effect. Like
  the real ledger, such a replay is refused with ``SettleRejected``.

``script`` is a queue of outcomes for the next calls made through THIS object: "ok",
"fail_before" (transient error, no effect), "fail_after" (the effect happens, then the
response is lost), "reject" (``SettleRejected``, no effect; if the ref was already charged
the call is answered normally, as a matching replay would be). Empty means "ok".

This is not the Supabase client and does not try to be. Another lane owns that.
"""

from __future__ import annotations

import sqlite3
from collections import deque
from pathlib import Path
from typing import Any

from fugal_gateway.billing.allowance import (
    AccountState,
    FreeTierLimits,
    LedgerAllowance,
    LedgerReadings,
)
from fugal_gateway.contracts.types import Allowance, PayTier, Principal, SettleRejected

# What the fake reports as every account's balance: plenty, so the exposure check (which
# needs a balance reading to reserve against) admits every paid request.
FAKE_CREDIT_MICRO = 1_000_000_000

START_BALANCE_MICRO = 10**12

_SCHEMA = """
CREATE TABLE IF NOT EXISTS effects (
  ref TEXT PRIMARY KEY, user_id TEXT NOT NULL, cost_micro INTEGER NOT NULL,
  bill_micro INTEGER NOT NULL, pay_tier TEXT NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS calls (
  n INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL, user_id TEXT NOT NULL,
  cost_micro INTEGER NOT NULL, bill_micro INTEGER NOT NULL, pay_tier TEXT NOT NULL,
  mode TEXT NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS conflicts (ref TEXT NOT NULL) STRICT;
"""


class BillingDown(Exception):
    """A transient failure: the kind the reconciler retries."""


class FileBilling:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.script: deque[str] = deque()
        db = self._db()
        try:
            db.executescript(_SCHEMA)
        finally:
            db.close()

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        db.row_factory = sqlite3.Row
        # A process crash cannot lose a committed transaction even with this off (the OS
        # still has the pages); only a power cut could, and no test cuts the power.
        db.execute("PRAGMA synchronous=OFF")
        return db

    async def allowance(self, principal: Principal) -> Allowance:
        return LedgerAllowance(
            ok=True,
            pay_tier=PayTier.PAID,
            readings=LedgerReadings(
                account=AccountState(FAKE_CREDIT_MICRO, 0, 0),
                platform=None,
                limits=FreeTierLimits(daily_reqs=0, daily_pico=0, monthly_pico=0),
            ),
        )

    async def settle(
        self, *, ref: str, principal: Principal, cost_micro: int, bill_micro: int, pay_tier: PayTier
    ) -> int:
        for name, v in (("cost_micro", cost_micro), ("bill_micro", bill_micro)):
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise TypeError(f"{name} must be a non-negative integer")
        mode = self.script.popleft() if self.script else "ok"
        args = (ref, principal.user_id, cost_micro, bill_micro, PayTier(pay_tier).value)
        db = self._db()
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO calls (ref, user_id, cost_micro, bill_micro, pay_tier, mode) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (*args, mode),
            )
            if mode == "fail_before":
                db.execute("COMMIT")
                raise BillingDown("scripted outage")
            seen = db.execute("SELECT * FROM effects WHERE ref = ?", (ref,)).fetchone()
            if seen is None:
                if mode == "reject":
                    db.execute("COMMIT")
                    raise SettleRejected("scripted refusal: account deleted")
                db.execute("INSERT INTO effects VALUES (?, ?, ?, ?, ?)", args)
            elif tuple(seen) != args:
                db.execute("INSERT INTO conflicts VALUES (?)", (ref,))
                db.execute("COMMIT")
                raise SettleRejected("replay does not match the settled request")
            spent = db.execute(
                "SELECT COALESCE(SUM(bill_micro), 0) FROM effects WHERE user_id = ?",
                (principal.user_id,),
            ).fetchone()[0]
            db.execute("COMMIT")
        finally:
            db.close()
        if mode == "fail_after":
            raise BillingDown("scripted lost response")
        return START_BALANCE_MICRO - spent

    # --------------------------------------------------------- what a test reads

    def _all(self, sql: str) -> list[dict[str, Any]]:
        db = self._db()
        try:
            return [dict(r) for r in db.execute(sql).fetchall()]
        finally:
            db.close()

    def effects(self) -> dict[str, dict[str, Any]]:
        return {r["ref"]: r for r in self._all("SELECT * FROM effects")}

    def calls(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM calls ORDER BY n")

    def conflicts(self) -> list[str]:
        return [r["ref"] for r in self._all("SELECT ref FROM conflicts")]
