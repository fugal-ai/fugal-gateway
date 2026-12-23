"""The request journal: the durable record that makes a charge exactly-once.

What it is for
--------------
The old server charged after the stream ended, skipped the charge when the client went
away, and logged-and-ignored a failed ledger write. Here every request is written to a
local SQLite file *before* anything that costs or bills, and moves through

    OPEN -> USAGE_KNOWN -> SETTLED     or     OPEN -> ABANDONED     or     USAGE_KNOWN -> REJECTED

`USAGE_KNOWN` is the promise "this request produced usage and these are its amounts". It
is committed and fsynced before `Billing.settle` is called, and billing is idempotent on
the request ULID, so whatever dies in between (process, network, Supabase) the reconciler
can replay the call and the buyer is charged once. No amount is ever recomputed after
`USAGE_KNOWN`: the first durable amounts are the amounts.

Failure modes considered, and what the design does about each
--------------------------------------------------------------
1. Crash before `open` commits: no row, the supplier was never called, nothing to bill.
   (If `open` raises, the caller must NOT call the supplier: no journal, no service.)
2. Crash after `open`, before usage: the row stays OPEN and is closed as ABANDONED once
   its deadline passes. No billing call is ever made for a row without USAGE_KNOWN.
3. Crash after `usage_known`, before billing: the reconciler replays it.
4. Crash after billing returned, before `settled`: the reconciler replays it; billing
   answers from its own idempotency record; the row becomes SETTLED. One effect.
5. Billing down, slow, or the response lost after the effect: same as 3 and 4.
   Billing refusing for good (`SettleRejected`: the account is gone, or the replay does
   not match what was settled): the row becomes REJECTED, a terminal state that keeps its
   usage and amounts for audit and is never replayed. Nothing was collected for it, so
   a miner earns nothing on it (the epoch reads still return it, as a served request
   with no earning).
6. A transition repeated (retry, replay, two reconcilers): a no-op. The first write wins,
   including the first amounts and the first balance.
7. A transition that would move a row backwards or sideways (`settled` or `rejected` on
   an OPEN row, `abandon` after USAGE_KNOWN, anything after a terminal state): refused
   as a no-op. The same rules are enforced a second time by triggers in the database, so
   code that reaches the file some other way cannot rewind a row, change an amount once
   known, re-assign an epoch, or delete a row.
8. Usage arriving for a row that is already ABANDONED (a request that outlived its
   deadline). The contract has no edge for this, so the row stays ABANDONED and is not
   billed, but the amounts are kept in the `anomalies` table and counted in health so the
   money is visible rather than silently dropped. Keep the deadline longer than any
   request can live. A repeat of `usage_known` with *different* amounts is recorded the
   same way (the first amounts stay).
9. A float, bool, negative or over-wide amount: `MoneyError` before anything is written.
   The tables are STRICT as well, so a REAL cannot be stored in an amount column.
10. Two processes (the gateway and the control process) and many threads writing at
    once: see below. `database is locked` never escapes; if the file really cannot be
    locked within `busy_timeout_s` the caller gets `JournalBusy`.

Concurrency design, and why
---------------------------
One connection per `SqliteJournal`, guarded by one `threading.Lock`, with every write an
explicit `BEGIN IMMEDIATE ... COMMIT` and SQLite's busy timeout set.

- Inside a process the mutex is the queue. Threads wait on a real lock instead of
  polling SQLite's busy handler, which is unfair under load and can starve a writer
  until its timeout. Reads share the connection: they are single short statements.
- Between processes SQLite's own file locks arbitrate. `BEGIN IMMEDIATE` takes the write
  lock up front, so a transaction never starts as a reader and then fails to upgrade
  (the one case where SQLite returns BUSY at once, without waiting). Whatever BUSY still
  comes back is retried until `busy_timeout_s`.
- WAL means the control process reading rows never blocks the gateway writing them.
  `synchronous=FULL` makes each commit an fsync of the WAL, which is the durability the
  contract asks for; it also bounds throughput to roughly one commit per fsync. That is
  thousands of requests a minute on a plain disk and far above current traffic.
- A dedicated writer thread with a queue would add group commit (several transitions per
  fsync). It was not chosen: it needs the same cross-process handling anyway, every
  caller must still wait for its own commit, and the extra moving part buys throughput
  that is not needed yet. It can replace the mutex later without changing this interface.
- The methods block for one fsync. An asyncio server calls them with
  `await asyncio.to_thread(journal.method, ...)`; `Settler` and `Reconciler` already do.
  If the awaiting task is cancelled the thread still finishes its commit, which is the
  safe outcome for every method here.
- An instance is bound to the process that made it. A forked child must open its own.
- Both processes must be on the same host and the file on a local filesystem (WAL uses
  shared memory); network and 9p mounts are not supported.

What is stored
--------------
Ids, timestamps, token counts and money only; never a request or response body. One row
per request: the ULID, a timestamp per transition, the principal (id, kind, key id, tier:
enough to rebuild it for a replay), product, router entry, route, supplier and class,
upstream model, miner hotkey and worker, pay tier, the retail price snapshot (row id,
hash, rates), usage, cost with its source, bill, miner earning, pricing policy, the
estimated flag, the microdollar amounts sent to billing, the balance it returned (or why
it refused), replay bookkeeping, and a nullable `epoch_index` that the epoch finalizer
fills in, and ``collected_micro``: how much of ``bill_micro`` billing actually collected
(see "What a miner earns" below).

What a miner earns
------------------
A miner earns only on dollars actually collected. Billing's settle returns the balance
after the charge, which can be negative (the charge is applied even when the credit does
not cover it). At SETTLED the journal records

    collected_micro = stake_micro + clamp(balance_micro + paid_micro, 0, paid_micro)

where ``paid_micro = bill_micro - stake_micro`` is the part charged to paid credit and
``stake_micro`` the part paid from a stake allowance (always collected; 0 until the stake
tier lands). The finalizer pays ``floor(miner_earn_pico * collected_micro / bill_micro)``
(``effective_earn_pico``). REJECTED and ABANDONED rows earn nothing.

Schema version 2 added the column. Opening a version 1 file migrates it in one
transaction: the column is added, rows that were already SETTLED are recorded as fully
collected (``collected_micro = bill_micro``: they were settled under the old rule and
their balances are not re-judged), and everything settled from then on gets the measured
value. Rows still USAGE_KNOWN at migration time are measured when they settle.

Compatibility (the rule; docs/CONTRACTS.md section 5)
------------------------------------------------------
- An ADDITIVE change does not bump ``user_version``: a nullable column, a new table, a
  new trigger, or an index that older code never needs. The code that adds it creates it
  on open when missing; older code with the same version opens and operates the file, and
  newer code on an older file adds it. ``upstream_class`` and ``journal_compat`` (2026-11-28),
  ``purchased_ever`` (2026-12-04), ``stake_micro`` and ``demand_u_ppb`` (2026-12-19) are
  additive.
- A change older code cannot operate safely (a NOT NULL column without a default, a new
  state, a changed meaning or trigger that would refuse what old code writes) bumps
  ``user_version`` AND raises ``journal_compat.min_reader_version`` to the new version.
- A change older code can still operate may bump ``user_version`` and leave
  ``min_reader_version`` as it was.
- This code opens a NEWER file only when its ``min_reader_version`` is at most this code's
  ``SCHEMA_VERSION``; otherwise it refuses with the reason. A file without the table
  (written before the rule) and a newer version is refused.

Beyond the frozen `Journal` protocol
------------------------------------
The protocol has six methods. A settler, a reconciler and a finalizer need more, and
those extras live here: `get`, `claim_unsettled`, `note_settle_failure`, `expire_open`,
`counts`, `unassigned_miner_rows`, `assign_epoch`, `epoch_rows`, `payer_split`, and the `deadline_s`
argument of `open`. `LedgerJournal` names the subset the settler and reconciler use.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from ulid import ULID

from ..contracts import money
from ..contracts.money import MoneyError, Usage
from ..contracts.types import (
    Charge,
    Cost,
    CostSource,
    Journal,
    JournalOpen,
    JournalState,
    PayTier,
    PrincipalKind,
    SupplierClass,
    TrustTier,
)

log = logging.getLogger("fugal_gateway.ledger")

SCHEMA_VERSION = 3
# The oldest code that can still operate a file this code writes. Kept in the file's
# ``journal_compat`` table so that a NEWER file can tell an older reader whether it may be
# opened (see "Compatibility" in the module docstring).
MIN_READER_VERSION = 3
MIN_SQLITE = (3, 37, 0)  # STRICT tables
DEFAULT_OPEN_DEADLINE_S = 3600.0
DEFAULT_BUSY_TIMEOUT_S = 30.0
ABANDON_REASON_MAX = 200
REASON_DEADLINE = "deadline"

ANOMALY_USAGE_AFTER_ABANDON = "usage_after_abandon"
ANOMALY_USAGE_DIFFERS = "usage_differs_on_repeat"
# A settlement whose balance may be a later one (an earlier billing call for the row may
# have been applied and its answer lost): recorded as nothing collected.
ANOMALY_COLLECTION_UNKNOWN = "collection_unknown"
# A miner's reported usage over its bound (billed at the bound; counted by the control
# process toward the worker's suspension, never a circuit mark).
ANOMALY_MINER_ACCOUNTING = "miner_usage_over_bound"

_I64_MAX = 2**63 - 1
_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6


class JournalError(RuntimeError):
    """The journal could not do what was asked. Nothing was written."""


class JournalBusy(JournalError):
    """The file stayed locked by another process for longer than the busy timeout."""


class UnknownRequest(JournalError):
    """A transition for a request id that was never opened: a caller bug, not a repeat."""


class LedgerJournal(Journal, Protocol):
    """The frozen `Journal` plus what the settler and the reconciler need from it."""

    def get(self, request_id: str) -> Mapping[str, Any] | None: ...

    def note_settle_failure(self, request_id: str, error: str) -> None: ...

    def begin_billing(self, request_id: str) -> bool: ...

    def billing_not_applied(self, request_id: str) -> None: ...

    def claim_unsettled(
        self,
        older_than_s: float,
        *,
        limit: int = 100,
        backoff_base_s: float = 30.0,
        backoff_max_s: float = 900.0,
    ) -> Sequence[Mapping[str, Any]]: ...

    def expire_open(self) -> Sequence[str]: ...

    def counts(
        self, *, overdue_after_s: float = 30.0, stuck_after_attempts: int = 10
    ) -> Mapping[str, int]: ...


# ----------------------------------------------------------------------------- schema

_USAGE_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "cost_pico",
    "cost_source",
    "bill_pico",
    "miner_earn_pico",
    "pricing_policy",
    "estimated",
)

_IDENTITY_COLUMNS = (
    "request_id",
    "opened_at_ms",
    "deadline_at_ms",
    "principal_id",
    "principal_kind",
    "principal_key_id",
    "principal_tier",
    "product_id",
    "entry_id",
    "route_id",
    "supplier_id",
    "supplier_class",
    "upstream_model",
    "route_pinned",
    "miner_hotkey",
    "worker_id",
    "pay_tier",
    "retail_row_id",
    "retail_sha256",
    "retail_in_pico",
    "retail_out_pico",
    "retail_cached_in_pico",
)

# Added in schema version 2 (with ``collected_micro``); a version 1 file gets them by
# migration (``_MIGRATE_1_TO_2``).
_SETTLEMENT_TRIGGERS = """
CREATE TRIGGER requests_settlement_frozen
BEFORE UPDATE OF settled_at_ms, bill_micro, cost_micro, balance_micro, collected_micro,
                 rejected_at_ms, rejected_reason ON requests
WHEN OLD.state != 'usage_known'
BEGIN SELECT RAISE(ABORT, 'a settlement or a refusal is written once'); END;

CREATE TRIGGER requests_settled_collected BEFORE UPDATE OF state ON requests
WHEN NEW.state = 'settled' AND (NEW.collected_micro IS NULL
                                OR NEW.collected_micro > NEW.bill_micro)
BEGIN SELECT RAISE(ABORT, 'a settled row records what was collected, at most its bill'); END;
"""

# Added in schema version 3: the earning rule on the file too (the Python in
# ``usage_known`` refuses it first), on every pay tier.
_EARNING_TRIGGER = """
CREATE TRIGGER requests_earn_within_bill BEFORE UPDATE OF state ON requests
WHEN NEW.state = 'usage_known' AND NEW.miner_earn_pico > NEW.bill_pico
BEGIN SELECT RAISE(ABORT, 'a miner earning larger than the bill'); END;
"""

_MIGRATE_2_TO_3 = (
    """
ALTER TABLE requests ADD COLUMN billing_in_doubt INTEGER NOT NULL DEFAULT 0
  CHECK (billing_in_doubt >= 0);

-- Rows still waiting for billing may have had a call whose answer was lost: in doubt.
UPDATE requests SET billing_in_doubt = 1 WHERE state = 'usage_known';
"""
    + _EARNING_TRIGGER
)

# ADDITIVE (2026-11-28, no version bump): for a miner route, the class of the upstream its
# relay called (``SupplierRoute.upstream_class``; NULL on every other class and on rows
# written before, or by older code). Recorded at open and never changed. Older code (schema
# 3, without this column) opens and operates a file that has it: it names its columns on
# insert, and the column is nullable. Proven by tests/ledger/test_compat_with_main.py.
_UPSTREAM_CLASS_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS requests_upstream_class_frozen
BEFORE UPDATE OF upstream_class ON requests
BEGIN SELECT RAISE(ABORT, 'what was recorded at open never changes'); END;
"""

# ADDITIVE (2026-12-04, starter credit; no version bump): whether the account had ever
# bought credit when the request was admitted (``JournalOpen.purchased_ever``): 1, 0, or
# NULL for unknown (rows written before, or by older code). NULL and 0 both mean "not a
# paying customer" wherever one is counted (``fugal_gateway.measured``, the rejection holds
# in ``control``); nothing about a charge or a miner's earning reads it. Recorded at open and
# never changed. Older code names its columns on insert, so it writes NULL here, and it
# never updates the column; proven by tests/ledger/test_compat_with_main.py.
_PURCHASED_EVER_COLUMN = (
    "ALTER TABLE requests ADD COLUMN purchased_ever INTEGER CHECK (purchased_ever IN (0, 1))"
)
_PURCHASED_EVER_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS requests_purchased_ever_frozen
BEFORE UPDATE OF purchased_ever ON requests
BEGIN SELECT RAISE(ABORT, 'what was recorded at open never changes'); END;
"""

# ADDITIVE (2026-12-19, tokenomics v8; no version bump): ``stake_micro``, the part of
# ``bill_micro`` the stake (lock) allowance paid, written with the settlement by
# ``settled`` (0 on a row paid wholly from credit). NULL is unknown: rows settled before,
# by older code, and rows that never settled. Fixed with the settlement (a trigger, like
# the settlement's other amounts). Read only to split miner earnings by payer
# (``payer_split``); the bill and the earning are unchanged. Older code names its columns,
# so it writes NULL here and never updates it.
_STAKE_MICRO_COLUMN = "ALTER TABLE requests ADD COLUMN stake_micro INTEGER CHECK (stake_micro >= 0)"
_STAKE_MICRO_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS requests_stake_micro_frozen
BEFORE UPDATE OF stake_micro ON requests
WHEN OLD.state != 'usage_known'
BEGIN SELECT RAISE(ABORT, 'a settlement or a refusal is written once'); END;
"""

# ADDITIVE (2026-12-19, tokenomics v8 rule 2; no version bump): ``demand_u_ppb``, the
# demand fee's ``u`` (parts per billion, 0 to 1e9) the request was ADMITTED with: the value
# its reservation and every bill used (``billing.demand_fee``). Recorded at open and never
# changed (a trigger), so a bill can be re-derived from its row and a change of ``u`` while
# the request runs never changes it. NULL: the fee switch was off (no fee), or the row was
# written before, or by older code. Older code names its columns on insert, so it writes
# NULL here and never updates it.
_DEMAND_U_COLUMN = (
    "ALTER TABLE requests ADD COLUMN demand_u_ppb INTEGER "
    "CHECK (demand_u_ppb >= 0 AND demand_u_ppb <= 1000000000)"
)
_DEMAND_U_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS requests_demand_u_frozen
BEFORE UPDATE OF demand_u_ppb ON requests
BEGIN SELECT RAISE(ABORT, 'what was recorded at open never changes'); END;
"""

# ADDITIVE (2026-12-05, prompt caching and the Usage page's detail; no version bump):
# - at open, never changed: ``preset`` (the preset served under), ``route_ms`` (a router
#   answer's pick time), ``retail_cache_write_pico`` / ``retail_cache_write_1h_pico`` (the
#   list row's write rates beside its other rates);
# - with the usage, fixed once it is known: ``cache_write_tokens`` / ``cache_write_1h_tokens``
#   (parts of input_tokens, like cached_tokens), ``official_pico`` (the official price of
#   what was used: the market policy's cap), ``capped`` (1 when the bill was held to it) and
#   ``markup_bp`` (the markup applied).
# All nullable: rows written before, and rows older code writes on a file that has them,
# hold NULL (older code names its columns, and the triggers below fire only on these
# columns). Never read for money: the bill is ``bill_pico`` as before.
_CACHE_COLUMNS_OPEN = (
    ("preset", "TEXT"),
    ("route_ms", "INTEGER CHECK (route_ms >= 0)"),
    ("retail_cache_write_pico", "INTEGER CHECK (retail_cache_write_pico >= 0)"),
    ("retail_cache_write_1h_pico", "INTEGER CHECK (retail_cache_write_1h_pico >= 0)"),
)
_CACHE_COLUMNS_USAGE = (
    ("cache_write_tokens", "INTEGER CHECK (cache_write_tokens >= 0)"),
    ("cache_write_1h_tokens", "INTEGER CHECK (cache_write_1h_tokens >= 0)"),
    ("official_pico", "INTEGER CHECK (official_pico >= 0)"),
    ("capped", "INTEGER CHECK (capped IN (0, 1))"),
    ("markup_bp", "INTEGER CHECK (markup_bp >= 0)"),
)
_CACHE_TRIGGERS = f"""
CREATE TRIGGER IF NOT EXISTS requests_detail_open_frozen
BEFORE UPDATE OF {", ".join(c for c, _ in _CACHE_COLUMNS_OPEN)} ON requests
BEGIN SELECT RAISE(ABORT, 'what was recorded at open never changes'); END;

CREATE TRIGGER IF NOT EXISTS requests_detail_usage_frozen
BEFORE UPDATE OF {", ".join(c for c, _ in _CACHE_COLUMNS_USAGE)} ON requests
WHEN OLD.state != 'open'
BEGIN SELECT RAISE(ABORT, 'amounts are fixed once usage is known'); END;
"""

# ADDITIVE (2026-11-29): per miner request, the input its relay reported and the gateway's
# own estimate, for the aggregate input control (``billing.input_ratio``). Durable, so a
# restart of either process keeps the rolling counts; older code ignores the table.
_INPUT_SAMPLES_TABLE = """
CREATE TABLE IF NOT EXISTS input_samples (
  request_id TEXT PRIMARY KEY,
  worker_id  TEXT NOT NULL,
  product_id TEXT NOT NULL,
  at_ms      INTEGER NOT NULL,
  reported   INTEGER NOT NULL CHECK (reported >= 0),
  estimate   INTEGER NOT NULL CHECK (estimate > 0),
  allowance  INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS input_samples_at ON input_samples (at_ms);
"""

# ADDITIVE (2026-12-02): per answered request, the timings the public latency figures are
# built from (``fugal_gateway.live``): time to the first text forwarded to the buyer, the
# whole upstream call, and the output tokens, keyed by the model served (the route's
# product id). Written once after the call; ids, milliseconds and counts only. Kept 8 days.
# Older code ignores the table.
_TIMINGS_TABLE = """
CREATE TABLE IF NOT EXISTS request_timings (
  request_id    TEXT PRIMARY KEY,
  at_ms         INTEGER NOT NULL,
  model         TEXT NOT NULL,
  ttft_ms       INTEGER NOT NULL CHECK (ttft_ms >= 0),
  total_ms      INTEGER NOT NULL CHECK (total_ms >= 0),
  output_tokens INTEGER NOT NULL CHECK (output_tokens >= 0)
) STRICT;
CREATE INDEX IF NOT EXISTS request_timings_at ON request_timings (at_ms);
"""

# ADDITIVE (2026-12-06, owner-approved public uptime per model, ``fugal_gateway.uptime``):
# per buyer request that reached a supplier, whether it was answered (1) or the buyer saw a
# failure after every fallback (0), keyed by the request's first journal id and the model.
# Written once when the request ends (``Run._note_outcome``); refusals and buyer
# disconnects are not written. Ids, a model and a flag only. Kept 8 days. Older code ignores
# the table.
_OUTCOMES_TABLE = """
CREATE TABLE IF NOT EXISTS request_outcomes (
  request_id TEXT PRIMARY KEY,
  at_ms      INTEGER NOT NULL,
  model      TEXT NOT NULL,
  answered   INTEGER NOT NULL CHECK (answered IN (0, 1))
) STRICT;
CREATE INDEX IF NOT EXISTS request_outcomes_at ON request_outcomes (at_ms);
"""

# ADDITIVE (2026-12-05, review of ba2fb42): what the house absorbed above the reservation of
# an account that has never bought credit (``Run._held_to_reservation``), per request, so a
# per-account brake survives restarts. Older code never reads it.
_ABSORBED_TABLE = """
CREATE TABLE IF NOT EXISTS absorbed (
  request_id    TEXT PRIMARY KEY,
  principal_id  TEXT NOT NULL,
  at_ms         INTEGER NOT NULL,
  pico          INTEGER NOT NULL CHECK (pico > 0)
) STRICT;
CREATE INDEX IF NOT EXISTS absorbed_principal ON absorbed (principal_id);
"""

# ADDITIVE (2026-12-15, owner approval: subsidized routes, ``billing.subsidy``): what the
# house paid above the buyer's charge on a subsidized route, per decided attempt (cost minus
# charge), so the day's subsidy allowance survives restarts. Ids, a time and an amount only.
# Older code never reads it.
_SUBSIDIES_TABLE = """
CREATE TABLE IF NOT EXISTS subsidies (
  request_id TEXT PRIMARY KEY,
  route_id   TEXT NOT NULL,
  at_ms      INTEGER NOT NULL,
  pico       INTEGER NOT NULL CHECK (pico > 0)
) STRICT;
CREATE INDEX IF NOT EXISTS subsidies_at ON subsidies (at_ms);
"""

# ADDITIVE (2026-12-15, go-live item 8): relay receipts version 2. One row per miner request
# whose relay receipt verified: the billing epoch the gateway stamped on the call
# (``x-fugal-epoch``, the receipt's ``epoch_index``), the TD key, and the receipt's exact
# payload and signature (base64), which become that request's leaf in the epoch ledger's
# receipt bundle (finalizer/receipts.py). Written before the request row settles. Never
# changed or deleted. Older code never reads it.
_RECEIPTS_TABLE = """
CREATE TABLE IF NOT EXISTS miner_receipts (
  request_id      TEXT PRIMARY KEY,
  epoch_stamp     INTEGER NOT NULL CHECK (epoch_stamp >= 0),
  miner_hotkey    TEXT NOT NULL,
  td_pubkey       TEXT NOT NULL,
  payload_b64     TEXT NOT NULL,
  signature_b64   TEXT NOT NULL,
  recorded_at_ms  INTEGER NOT NULL
) STRICT;
CREATE TRIGGER IF NOT EXISTS miner_receipts_no_delete BEFORE DELETE ON miner_receipts
BEGIN SELECT RAISE(ABORT, 'journal rows are never deleted'); END;
CREATE TRIGGER IF NOT EXISTS miner_receipts_frozen BEFORE UPDATE ON miner_receipts
BEGIN SELECT RAISE(ABORT, 'a receipt never changes'); END;
"""

# ADDITIVE (2026-12-04): the settled rows by settle time, so the measured prices
# (``fugal_gateway.measured``) read one recent window, not the whole history. Partial: it
# grows with the settled rows only. Older code never needs it.
_SETTLED_INDEX = """
CREATE INDEX IF NOT EXISTS requests_settled_at ON requests (settled_at_ms)
  WHERE state = 'settled';
"""

_COMPAT_TABLE = f"""
CREATE TABLE IF NOT EXISTS journal_compat (
  key   TEXT PRIMARY KEY,
  value INTEGER NOT NULL
) STRICT;

INSERT OR IGNORE INTO journal_compat (key, value)
VALUES ('min_reader_version', {MIN_READER_VERSION});
"""

_MIGRATE_1_TO_2 = (
    """
ALTER TABLE requests ADD COLUMN collected_micro INTEGER CHECK (collected_micro >= 0);

-- Settled under the old rule: recorded as fully collected, once, here.
UPDATE requests SET collected_micro = bill_micro WHERE state = 'settled';

DROP TRIGGER requests_settlement_frozen;
"""
    + _SETTLEMENT_TRIGGERS
)

_SCHEMA = f"""
CREATE TABLE requests (
  request_id            TEXT PRIMARY KEY,
  state                 TEXT NOT NULL
                        CHECK (state IN ('open', 'usage_known', 'settled', 'abandoned',
                                         'rejected')),
  opened_at_ms          INTEGER NOT NULL,
  deadline_at_ms        INTEGER NOT NULL,
  usage_known_at_ms     INTEGER,
  settled_at_ms         INTEGER,
  abandoned_at_ms       INTEGER,
  abandon_reason        TEXT,
  rejected_at_ms        INTEGER,
  rejected_reason       TEXT,
  principal_id          TEXT NOT NULL,
  principal_kind        TEXT NOT NULL,
  principal_key_id      TEXT,
  principal_tier        TEXT NOT NULL,
  product_id            TEXT NOT NULL,
  entry_id              TEXT,
  route_id              TEXT NOT NULL,
  supplier_id           TEXT NOT NULL,
  supplier_class        TEXT NOT NULL,
  upstream_model        TEXT NOT NULL,
  route_pinned          INTEGER NOT NULL CHECK (route_pinned IN (0, 1)),
  miner_hotkey          TEXT,
  worker_id             TEXT,
  pay_tier              TEXT NOT NULL,
  retail_row_id         TEXT,
  retail_sha256         TEXT,
  retail_in_pico        INTEGER CHECK (retail_in_pico >= 0),
  retail_out_pico       INTEGER CHECK (retail_out_pico >= 0),
  retail_cached_in_pico INTEGER CHECK (retail_cached_in_pico >= 0),
  input_tokens          INTEGER CHECK (input_tokens >= 0),
  output_tokens         INTEGER CHECK (output_tokens >= 0),
  cached_tokens         INTEGER CHECK (cached_tokens >= 0),
  cost_pico             INTEGER CHECK (cost_pico >= 0),
  cost_source           TEXT,
  bill_pico             INTEGER CHECK (bill_pico >= 0),
  miner_earn_pico       INTEGER CHECK (miner_earn_pico >= 0),
  pricing_policy        TEXT,
  estimated             INTEGER CHECK (estimated IN (0, 1)),
  bill_micro            INTEGER CHECK (bill_micro >= 0),
  cost_micro            INTEGER CHECK (cost_micro >= 0),
  balance_micro         INTEGER,
  collected_micro       INTEGER CHECK (collected_micro >= 0),
  replay_attempts       INTEGER NOT NULL DEFAULT 0,
  billing_in_doubt      INTEGER NOT NULL DEFAULT 0 CHECK (billing_in_doubt >= 0),
  next_replay_at_ms     INTEGER,
  last_error            TEXT,
  epoch_index           INTEGER CHECK (epoch_index >= 0),
  epoch_assigned_at_ms  INTEGER,
  CHECK (state NOT IN ('usage_known', 'settled', 'rejected') OR (
         usage_known_at_ms IS NOT NULL AND input_tokens IS NOT NULL
         AND output_tokens IS NOT NULL AND cached_tokens IS NOT NULL
         AND cost_pico IS NOT NULL AND cost_source IS NOT NULL
         AND bill_pico IS NOT NULL AND miner_earn_pico IS NOT NULL
         AND pricing_policy IS NOT NULL AND estimated IS NOT NULL)),
  CHECK (state NOT IN ('open', 'abandoned') OR usage_known_at_ms IS NULL),
  CHECK ((state = 'settled') = (settled_at_ms IS NOT NULL)),
  CHECK (state != 'settled' OR (
         balance_micro IS NOT NULL AND bill_micro IS NOT NULL AND cost_micro IS NOT NULL)),
  CHECK ((state = 'abandoned') = (abandoned_at_ms IS NOT NULL)),
  CHECK ((state = 'rejected') = (rejected_at_ms IS NOT NULL)),
  CHECK (state != 'rejected' OR (bill_micro IS NOT NULL AND cost_micro IS NOT NULL)),
  CHECK (epoch_index IS NULL OR (
         miner_hotkey IS NOT NULL AND state IN ('settled', 'rejected', 'abandoned')))
) STRICT;

-- The reconciler's two scans, the health count of refusals and the finalizer's two reads.
-- Partial, so they stay the size of the work outstanding, not the size of the history.
CREATE INDEX requests_open ON requests (deadline_at_ms) WHERE state = 'open';
CREATE INDEX requests_unsettled ON requests (usage_known_at_ms) WHERE state = 'usage_known';
CREATE INDEX requests_rejected ON requests (rejected_at_ms) WHERE state = 'rejected';
CREATE INDEX requests_epoch ON requests (epoch_index) WHERE epoch_index IS NOT NULL;
CREATE INDEX requests_epoch_unassigned ON requests (state, request_id)
  WHERE epoch_index IS NULL AND miner_hotkey IS NOT NULL;

CREATE TABLE anomalies (
  request_id      TEXT NOT NULL,
  kind            TEXT NOT NULL,
  at_ms           INTEGER NOT NULL,
  row_state       TEXT NOT NULL,
  input_tokens    INTEGER NOT NULL,
  output_tokens   INTEGER NOT NULL,
  cached_tokens   INTEGER NOT NULL,
  cost_pico       INTEGER NOT NULL,
  cost_source     TEXT NOT NULL,
  bill_pico       INTEGER NOT NULL,
  miner_earn_pico INTEGER NOT NULL,
  pricing_policy  TEXT NOT NULL,
  estimated       INTEGER NOT NULL,
  PRIMARY KEY (request_id, kind)
) STRICT;

-- Second line of defence: the rules the Python below follows, enforced on the file.
CREATE TRIGGER requests_no_delete BEFORE DELETE ON requests
BEGIN SELECT RAISE(ABORT, 'journal rows are never deleted'); END;

CREATE TRIGGER anomalies_no_delete BEFORE DELETE ON anomalies
BEGIN SELECT RAISE(ABORT, 'journal rows are never deleted'); END;

CREATE TRIGGER requests_forward_only BEFORE UPDATE OF state ON requests
WHEN NOT (OLD.state = 'open' AND NEW.state IN ('usage_known', 'abandoned'))
 AND NOT (OLD.state = 'usage_known' AND NEW.state IN ('settled', 'rejected'))
BEGIN SELECT RAISE(ABORT, 'journal state only moves forward'); END;

CREATE TRIGGER requests_usage_frozen
BEFORE UPDATE OF {", ".join(_USAGE_COLUMNS)} ON requests
WHEN OLD.state != 'open'
BEGIN SELECT RAISE(ABORT, 'amounts are fixed once usage is known'); END;


CREATE TRIGGER requests_identity_frozen
BEFORE UPDATE OF {", ".join(_IDENTITY_COLUMNS)} ON requests
BEGIN SELECT RAISE(ABORT, 'what was recorded at open never changes'); END;

{_SETTLEMENT_TRIGGERS}
{_EARNING_TRIGGER}
CREATE TRIGGER requests_epoch_once
BEFORE UPDATE OF epoch_index, epoch_assigned_at_ms ON requests
WHEN OLD.epoch_index IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'a row is assigned to one epoch, once'); END;
"""

_FINISHED_AT = "COALESCE(settled_at_ms, rejected_at_ms, abandoned_at_ms)"


# ------------------------------------------------------------------------- validation


def _amount(n: Any, what: str) -> int:
    """A non-negative integer that fits a SQLite INTEGER. bool is refused: it is an int
    subclass, and a JSON `true` must never become one picodollar."""
    if isinstance(n, bool) or not isinstance(n, int):
        raise MoneyError(f"{what} must be an integer, got {type(n).__name__}")
    if n < 0:
        raise MoneyError(f"{what} must not be negative, got {n}")
    if n > _I64_MAX:
        raise MoneyError(f"{what} does not fit in 64 bits")
    return n


def _balance(n: Any) -> int:
    """A balance is reported to us, not computed by us, so it may be negative."""
    if isinstance(n, bool) or not isinstance(n, int):
        raise MoneyError(f"balance_micro must be an integer, got {type(n).__name__}")
    if abs(n) > _I64_MAX:
        raise MoneyError("balance_micro does not fit in 64 bits")
    return n


def _text(v: Any, what: str) -> str:
    if not isinstance(v, str) or not v:
        raise ValueError(f"{what} must be a non-empty string")
    return v


def _opt_text(v: Any, what: str) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError(f"{what} must be a string or None")
    return v


def _request_id(v: Any) -> str:
    """The canonical 26-character ULID. One spelling per request, because the id is the
    idempotency key for billing."""
    if not isinstance(v, str):
        raise ValueError("request_id must be a ULID string")
    try:
        canonical = str(ULID.from_str(v))
    except ValueError as e:
        raise ValueError("request_id is not a ULID") from e
    if canonical != v:
        raise ValueError("request_id is not a canonical (upper case) ULID")
    return v


def _open_values(row: JournalOpen) -> dict[str, Any]:
    if not isinstance(row, JournalOpen):
        raise TypeError("open() takes a JournalOpen")
    p, route, retail = row.principal, row.route, row.retail
    cls = SupplierClass(route.cls)
    if (cls is SupplierClass.MINER) != (route.miner_hotkey is not None):
        raise ValueError("miner_hotkey iff the route's class is miner")
    return {
        "request_id": _request_id(row.request_id),
        "principal_id": _text(p.user_id, "principal.user_id"),
        "principal_kind": PrincipalKind(p.kind).value,
        "principal_key_id": _opt_text(p.key_id, "principal.key_id"),
        "principal_tier": TrustTier(p.tier).value,
        "product_id": _text(row.product_id, "product_id"),
        "entry_id": _opt_text(row.entry_id, "entry_id"),
        "route_id": _text(route.route_id, "route.route_id"),
        "supplier_id": _text(route.supplier_id, "route.supplier_id"),
        "supplier_class": cls.value,
        "upstream_class": None
        if route.upstream_class is None
        else SupplierClass(route.upstream_class).value,
        "upstream_model": _text(route.upstream_model, "route.upstream_model"),
        "route_pinned": 1 if route.pinned else 0,
        "miner_hotkey": _opt_text(route.miner_hotkey, "route.miner_hotkey"),
        "worker_id": _opt_text(route.worker_id, "route.worker_id"),
        "pay_tier": PayTier(row.pay_tier).value,
        "retail_row_id": None if retail is None else _opt_text(retail.row_id, "retail.row_id"),
        "retail_sha256": None if retail is None else _opt_text(retail.sha256, "retail.sha256"),
        "retail_in_pico": None if retail is None else _amount(retail.in_pico, "retail.in_pico"),
        "retail_out_pico": None if retail is None else _amount(retail.out_pico, "retail.out_pico"),
        "retail_cached_in_pico": None
        if retail is None or retail.cached_in_pico is None
        else _amount(retail.cached_in_pico, "retail.cached_in_pico"),
        "purchased_ever": _opt_flag(getattr(row, "purchased_ever", None), "purchased_ever"),
        "preset": _opt_text(getattr(row, "preset", None), "preset"),
        "route_ms": _opt_amount(getattr(row, "route_ms", None), "route_ms"),
        "retail_cache_write_pico": None
        if retail is None
        else _opt_amount(getattr(retail, "cache_write_pico", None), "retail.cache_write_pico"),
        "retail_cache_write_1h_pico": None
        if retail is None
        else _opt_amount(
            getattr(retail, "cache_write_1h_pico", None), "retail.cache_write_1h_pico"
        ),
    }


def _opt_amount(v: Any, what: str) -> int | None:
    return None if v is None else _amount(v, what)


def _cache_values(usage: Usage, charge: Charge) -> dict[str, Any]:
    """The additive usage-time columns (``_CACHE_COLUMNS_USAGE``)."""
    writes = _amount(usage.cache_write_tokens, "usage.cache_write_tokens")
    hour = _amount(usage.cache_write_1h_tokens, "usage.cache_write_1h_tokens")
    if usage.cached_tokens + writes > usage.input_tokens or hour > writes:
        raise MoneyError("cache reads and writes exceed input_tokens")
    return {
        "cache_write_tokens": writes,
        "cache_write_1h_tokens": hour,
        "official_pico": _opt_amount(getattr(charge, "official_pico", None), "official_pico"),
        "capped": 1 if getattr(charge, "capped", False) else 0,
        "markup_bp": _opt_amount(getattr(charge, "markup_bp", None), "markup_bp"),
    }


def _opt_flag(v: Any, what: str) -> int | None:
    """A recorded yes/no: 1, 0, or None for unknown. Only a real bool is taken."""
    if v is None:
        return None
    if not isinstance(v, bool):
        raise ValueError(f"{what} must be a bool or None")
    return 1 if v else 0


def _usage_values(usage: Usage, cost: Cost, charge: Charge) -> dict[str, Any]:
    if not isinstance(usage, Usage):
        raise TypeError("usage must be a Usage")
    if not isinstance(cost, Cost):
        raise TypeError("cost must be a Cost")
    if not isinstance(charge, Charge):
        raise TypeError("charge must be a Charge")
    if not isinstance(charge.estimated, bool):
        raise ValueError("charge.estimated must be a bool")
    if not isinstance(charge.policy, str):
        raise ValueError("charge.policy must be a string")
    vals = {
        "input_tokens": _amount(usage.input_tokens, "usage.input_tokens"),
        "output_tokens": _amount(usage.output_tokens, "usage.output_tokens"),
        "cached_tokens": _amount(usage.cached_tokens, "usage.cached_tokens"),
        "cost_pico": _amount(cost.pico, "cost.pico"),
        "cost_source": CostSource(cost.source).value,
        "bill_pico": _amount(charge.bill_pico, "charge.bill_pico"),
        "miner_earn_pico": _amount(charge.miner_earn_pico, "charge.miner_earn_pico"),
        "pricing_policy": charge.policy,
        "estimated": 1 if charge.estimated else 0,
    }
    if vals["cached_tokens"] > vals["input_tokens"]:
        raise MoneyError("cached_tokens exceeds input_tokens")
    if _amount(charge.cost_pico, "charge.cost_pico") != vals["cost_pico"]:
        raise JournalError("cost.pico and charge.cost_pico disagree; refusing to guess")
    return vals


CAPPED_POLICIES = ("market", "market_capped")


def billed_micro(row: Any) -> int:
    """A row's bill in Supabase's microdollars. Rounded up, as every charge, EXCEPT that a
    bill under a policy capped at the official price never rounds above that price
    (2026-12-05: the cap is a promise; the platform gives up less than a millionth of a
    dollar). Rows without an official price (older rows, other policies) as before."""
    keys = row.keys() if hasattr(row, "keys") else ()
    official = row["official_pico"] if "official_pico" in keys else None
    cap = official if row["pricing_policy"] in CAPPED_POLICIES else None
    return money.pico_to_micro_charge(row["bill_pico"], cap)


def payer_split_row(row: Mapping[str, Any]) -> tuple[int, int]:
    """One miner row's (lockers' part, effective earning), in picodollars: the rule of
    ``SqliteJournal.payer_split`` for one row, also read by the pool switches
    (``control.MinerControl.pool_state``) over the open epoch's rows. The effective earning
    is what the finalizer pays before any promo bonus (``finalizer.promo``: paid for by
    nobody, so in neither part) (``miner_earn_pico * min(collected, bill) // bill``; 0 for a
    row that is not SETTLED, when the row says its state); the lockers' part is
    ``min(effective, miner_earn_pico * stake_micro // bill_micro)`` (NULL ``stake_micro``:
    all of it on the stake tier, none on any other)."""
    state = row.get("state")
    if state is not None and state != JournalState.SETTLED.value:
        return 0, 0
    earn, bill, collected = (
        row.get("miner_earn_pico"),
        row.get("bill_micro"),
        row.get("collected_micro"),
    )
    if not earn or not bill or collected is None:
        return 0, 0
    effective = earn * min(collected, bill) // bill
    stake = row.get("stake_micro")
    if stake is None:
        part = effective if row.get("pay_tier") == PayTier.STAKE.value else 0
    else:
        # The stake part is always collected; what was not collected is always paid
        # credit, so it comes out of the buyers' part, never the lockers'.
        part = min(effective, earn * min(stake, bill) // bill)
    return part, effective


def collected_micro(
    bill_micro: int,
    balance_micro: int,
    *,
    stake_micro: int = 0,
    paid_charged_micro: int | None = None,
) -> int:
    """How much of a bill billing actually collected, from the balance it reported after
    the charge. The stake part is always collected; the part charged to paid credit only
    down to a balance of zero (a negative balance is a debt nobody has paid).

        collected = stake + clamp(balance + paid_charged, 0, paid_charged)

    ``paid_charged`` is the amount ACTUALLY charged to credit, as the billing reports it
    (``SettleOutcome.paid_charged_micro``): ``bill - stake`` for every settlement (None
    means that) except an allowance-only stake settlement (tokenomics v8), where it is 0:
    a short allowance then collects only ``stake``, and the miner is paid on that part
    alone. ``stake + paid_charged`` never exceeds the bill."""
    bill = _amount(bill_micro, "bill_micro")
    stake = _amount(stake_micro, "stake_micro")
    if stake > bill:
        raise MoneyError("stake_micro exceeds bill_micro")
    paid = bill - stake if paid_charged_micro is None else _amount(paid_charged_micro, "paid")
    if stake + paid > bill:
        raise MoneyError("stake_micro plus paid_charged_micro exceeds bill_micro")
    return stake + min(max(_balance(balance_micro) + paid, 0), paid)


def _is_busy(e: sqlite3.Error) -> bool:
    code = getattr(e, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (_SQLITE_BUSY, _SQLITE_LOCKED)
    text = str(e).lower()
    return "locked" in text or "busy" in text


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _ms(seconds: float) -> int:
    """A duration in whole milliseconds. Durations are the only floats in this module."""
    return int(seconds * 1000)


def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    d = dict(r)
    d["route_pinned"] = bool(d["route_pinned"])
    if d["estimated"] is not None:
        d["estimated"] = bool(d["estimated"])
    return d


# ---------------------------------------------------------------------------- journal


class SqliteJournal:
    """`Journal` on a SQLite file. Thread-safe; one instance per process per file.

    ``open_deadline_s`` is how long a row may stay OPEN before the reconciler closes it as
    ABANDONED. It must be longer than a request can live (upstream timeout, fallbacks and
    the 10 s drain after a client disconnect), because usage that arrives after the row
    was abandoned is not billed (see the module docstring, point 8).

    ``clock`` returns Unix milliseconds; tests pass their own.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        open_deadline_s: float = DEFAULT_OPEN_DEADLINE_S,
        busy_timeout_s: float = DEFAULT_BUSY_TIMEOUT_S,
        clock: Callable[[], int] = _now_ms,
        _fault: Callable[[str], None] | None = None,
    ) -> None:
        if sqlite3.sqlite_version_info < MIN_SQLITE:
            raise JournalError(f"SQLite {sqlite3.sqlite_version} is too old; need 3.37 or later")
        if open_deadline_s <= 0 or busy_timeout_s <= 0:
            raise ValueError("open_deadline_s and busy_timeout_s must be positive")
        self.path = Path(path)
        self._deadline_ms = _ms(open_deadline_s)
        self._busy_s = float(busy_timeout_s)
        self._clock = clock
        self._fault = _fault  # test seam: called with "<method>:before_commit"
        self._lock = threading.Lock()
        self._pid = os.getpid()
        self._conn: sqlite3.Connection | None = self._connect()

    # ------------------------------------------------------------------ connection

    def _connect(self) -> sqlite3.Connection:
        # Create the file ourselves so it is private from the first byte; SQLite gives
        # the -wal and -shm files the same mode as the database.
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        conn = sqlite3.connect(
            self.path,
            timeout=self._busy_s,
            isolation_level=None,  # no implicit BEGIN: every transaction below is explicit
            check_same_thread=False,  # guarded by self._lock
        )
        try:
            conn.row_factory = sqlite3.Row
            mode = self._retry(lambda: conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
            if str(mode).lower() != "wal":
                raise JournalError(f"WAL is not available on this filesystem (got {mode!r})")
            # Per connection, not stored in the file: every commit fsyncs the WAL.
            conn.execute("PRAGMA synchronous=FULL")
            if self._create_schema(conn):
                self._sync_directory()
        except BaseException:
            conn.close()
            raise
        return conn

    def _create_schema(self, conn: sqlite3.Connection) -> bool:
        """Create the tables if the file is new, migrate an older schema, and add the
        additive pieces (columns, tables, triggers older code ignores) that are missing.
        One transaction, so two processes starting together cannot both create them.
        Returns True if this call created the file's tables."""
        version = self._retry(lambda: conn.execute("PRAGMA user_version").fetchone()[0])
        if version == SCHEMA_VERSION and self._additive_present(conn):
            return False  # the usual case: no write lock needed just to start up
        if version > SCHEMA_VERSION:
            self._check_newer(conn, version)
            if self._additive_present(conn):
                return False
        self._begin(conn)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            created = version == 0
            if created:
                for statement in _statements(_SCHEMA):
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version in (1, 2):
                if version == 1:
                    for statement in _statements(_MIGRATE_1_TO_2):
                        conn.execute(statement)
                    log.warning(
                        "journal migrated from schema 1 to 2: rows settled before now are "
                        "recorded as fully collected"
                    )
                for statement in _statements(_MIGRATE_2_TO_3):
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                log.warning(
                    "journal migrated to schema 3: rows waiting for billing are marked in "
                    "doubt (their collection is recorded conservatively)"
                )
            elif version > SCHEMA_VERSION:
                self._check_newer(conn, version)
            elif version != SCHEMA_VERSION:
                raise JournalError(
                    f"journal schema is version {version}; this code reads {SCHEMA_VERSION}"
                )
            self._add_additive(conn)
            conn.execute("COMMIT")
            return created
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _additive_present(conn: sqlite3.Connection) -> bool:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(requests)")}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        triggers = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        return (
            "requests_settled_at" in indexes
            and "upstream_class" in cols
            and "journal_compat" in tables
            and "input_samples" in tables
            and "request_timings" in tables
            and "request_outcomes" in tables
            and "absorbed" in tables
            and "miner_receipts" in tables
            and "requests_upstream_class_frozen" in triggers
            and "purchased_ever" in cols
            and "requests_purchased_ever_frozen" in triggers
            and "stake_micro" in cols
            and "requests_stake_micro_frozen" in triggers
            and "demand_u_ppb" in cols
            and "requests_demand_u_frozen" in triggers
            and all(c in cols for c, _ in (*_CACHE_COLUMNS_OPEN, *_CACHE_COLUMNS_USAGE))
            and "requests_detail_open_frozen" in triggers
            and "requests_detail_usage_frozen" in triggers
        )

    @staticmethod
    def _add_additive(conn: sqlite3.Connection) -> None:
        """The additive pieces, each only if missing. Older code (same schema version)
        opens and operates the file with them in place."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(requests)")}
        if "upstream_class" not in cols:
            conn.execute("ALTER TABLE requests ADD COLUMN upstream_class TEXT")
            log.info("journal: added the additive column upstream_class")
        if "purchased_ever" not in cols:
            conn.execute(_PURCHASED_EVER_COLUMN)
            log.info("journal: added the additive column purchased_ever")
        if "stake_micro" not in cols:
            conn.execute(_STAKE_MICRO_COLUMN)
            log.info("journal: added the additive column stake_micro")
        if "demand_u_ppb" not in cols:
            conn.execute(_DEMAND_U_COLUMN)
            log.info("journal: added the additive column demand_u_ppb")
        for name, kind in (*_CACHE_COLUMNS_OPEN, *_CACHE_COLUMNS_USAGE):
            if name not in cols:
                conn.execute(f"ALTER TABLE requests ADD COLUMN {name} {kind}")
                log.info("journal: added the additive column %s", name)
        for statement in _statements(
            _UPSTREAM_CLASS_TRIGGER
            + _PURCHASED_EVER_TRIGGER
            + _STAKE_MICRO_TRIGGER
            + _DEMAND_U_TRIGGER
            + _CACHE_TRIGGERS
            + _COMPAT_TABLE
            + _INPUT_SAMPLES_TABLE
            + _TIMINGS_TABLE
            + _OUTCOMES_TABLE
            + _ABSORBED_TABLE
            + _SUBSIDIES_TABLE
            + _RECEIPTS_TABLE
            + _SETTLED_INDEX
        ):
            conn.execute(statement)

    @staticmethod
    def _check_newer(conn: sqlite3.Connection, version: int) -> None:
        """A file written by NEWER code. It may be opened when it says so: its
        ``journal_compat.min_reader_version`` is at most this code's version. Otherwise
        refused, with the reason."""
        try:
            row = conn.execute(
                "SELECT value FROM journal_compat WHERE key = 'min_reader_version'"
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        if row is None or not isinstance(row[0], int) or row[0] > SCHEMA_VERSION:
            need = "unknown" if row is None else row[0]
            raise JournalError(
                f"journal schema is version {version} and needs a reader of version {need}; "
                f"this code reads {SCHEMA_VERSION}"
            )
        log.warning(
            "journal schema is version %d (newer code wrote it); it says readers of version "
            "%d may operate it, so this code (version %d) does",
            version,
            row[0],
            SCHEMA_VERSION,
        )

    def _sync_directory(self) -> None:
        """Make the new file's directory entry durable. Best effort."""
        try:
            fd = os.open(self.path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _retry(self, fn: Callable[[], Any]) -> Any:
        """Run ``fn``, retrying while SQLite reports the file busy, up to the timeout.

        SQLite's own busy handler has usually waited already; this loop covers the cases
        where it returns BUSY at once (recovery, a checkpoint, deadlock avoidance)."""
        deadline = time.monotonic() + self._busy_s
        delay = 0.001
        while True:
            try:
                return fn()
            except sqlite3.OperationalError as e:
                if not _is_busy(e):
                    raise
                if time.monotonic() >= deadline:
                    raise JournalBusy(f"journal still locked after {self._busy_s:g} s") from e
                time.sleep(delay)
                delay = min(delay * 2, 0.05)

    def _begin(self, conn: sqlite3.Connection) -> None:
        self._retry(lambda: conn.execute("BEGIN IMMEDIATE"))

    def _live(self) -> sqlite3.Connection:
        if self._conn is None:
            raise JournalError("journal is closed")
        if os.getpid() != self._pid:
            raise JournalError("journal was opened in another process; open one per process")
        return self._conn

    @contextmanager
    def _txn(self, name: str) -> Iterator[sqlite3.Connection]:
        """One write transaction: lock, BEGIN IMMEDIATE, the body, COMMIT (an fsync).
        Anything raised inside rolls the whole transaction back."""
        with self._lock:
            conn = self._live()
            try:
                self._begin(conn)
            except sqlite3.Error as e:
                raise JournalError(f"journal write failed in {name}: {e}") from e
            try:
                yield conn
                if self._fault is not None:
                    self._fault(f"{name}:before_commit")
                conn.execute("COMMIT")
            except BaseException as e:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if isinstance(e, sqlite3.Error):
                    raise JournalError(f"journal write failed in {name}: {e}") from e
                raise

    def _read(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            conn = self._live()
            try:
                return self._retry(lambda: conn.execute(sql, params).fetchall())
            except sqlite3.Error as e:
                raise JournalError(f"journal read failed: {e}") from e

    def _now(self) -> int:
        now = self._clock()
        if isinstance(now, bool) or not isinstance(now, int):
            raise JournalError("clock must return integer milliseconds")
        return now

    def close(self) -> None:
        with self._lock:
            if self._conn is not None and os.getpid() == self._pid:
                self._conn.close()
            self._conn = None

    def __enter__(self) -> SqliteJournal:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ----------------------------------------------------------- Journal protocol

    def open(
        self,
        row: JournalOpen,
        *,
        deadline_s: float | None = None,
        demand_u_ppb: int | None = None,
    ) -> None:
        """Record an accepted request. Call this BEFORE the supplier; if it raises, do
        not call the supplier. A second open for the same id changes nothing.

        ``demand_u_ppb``: the demand fee's ``u`` the request was admitted with (tokenomics
        v8, rule 2), recorded in the row's ``demand_u_ppb``; None (the fee switch off)
        leaves it NULL."""
        vals = _open_values(row)
        if demand_u_ppb is not None:
            vals["demand_u_ppb"] = _amount(demand_u_ppb, "demand_u_ppb")
            if vals["demand_u_ppb"] > 1_000_000_000:
                raise MoneyError("demand_u_ppb must not exceed 1_000_000_000")
        deadline_ms = self._deadline_ms if deadline_s is None else _ms(deadline_s)
        if deadline_ms <= 0:
            raise ValueError("deadline_s must be positive")
        with self._txn("open") as conn:
            now = self._now()
            vals.update(
                state=JournalState.OPEN.value, opened_at_ms=now, deadline_at_ms=now + deadline_ms
            )
            cols = ", ".join(vals)
            marks = ", ".join(f":{c}" for c in vals)
            conn.execute(
                f"INSERT INTO requests ({cols}) VALUES ({marks}) "
                "ON CONFLICT (request_id) DO NOTHING",
                vals,
            )

    def usage_known(self, request_id: str, usage: Usage, cost: Cost, charge: Charge) -> None:
        """Make the usage and the money durable. Must return before `Billing.settle` is
        called. The first call for a request fixes its amounts for good."""
        vals = _usage_values(usage, cost, charge)
        more = _cache_values(usage, charge)
        with self._txn("usage_known") as conn:
            cur = conn.execute("SELECT * FROM requests WHERE request_id = ?", (request_id,))
            row = cur.fetchone()
            if row is None:
                raise UnknownRequest(
                    f"usage_known for a request that was never opened: {request_id}"
                )
            state = row["state"]
            if state == JournalState.OPEN.value:
                if row["miner_hotkey"] is None and vals["miner_earn_pico"]:
                    raise JournalError("a miner earning on a route that is not a miner's")
                if vals["miner_earn_pico"] > vals["bill_pico"]:
                    # The pricing rule keeps the bill at or above the earning; anything
                    # else would let a miner earn more than a buyer can ever be charged.
                    raise JournalError("a miner earning larger than the bill")
                if row["pay_tier"] == PayTier.FREE.value and (
                    vals["bill_pico"] or vals["miner_earn_pico"]
                ):
                    raise JournalError("a free-tier request carries no bill and no miner earning")
                now = max(self._now(), row["opened_at_ms"])
                sets = ", ".join(f"{c} = :{c}" for c in (*vals, *more))
                conn.execute(
                    f"UPDATE requests SET state = 'usage_known', usage_known_at_ms = :now, {sets} "
                    "WHERE request_id = :request_id AND state = 'open'",
                    {**vals, **more, "now": now, "request_id": request_id},
                )
                return
            if state == JournalState.ABANDONED.value:
                kind = ANOMALY_USAGE_AFTER_ABANDON
            elif any(row[c] != vals[c] for c in vals):
                kind = ANOMALY_USAGE_DIFFERS
            else:
                return  # an exact repeat
            cols = ", ".join(vals)
            marks = ", ".join(f":{c}" for c in vals)
            added = conn.execute(
                "INSERT INTO anomalies (request_id, kind, at_ms, row_state, "
                f"{cols}) VALUES (:request_id, :kind, :now, :row_state, {marks}) "
                "ON CONFLICT (request_id, kind) DO NOTHING",
                {
                    **vals,
                    "request_id": request_id,
                    "kind": kind,
                    "now": self._now(),
                    "row_state": state,
                },
            ).rowcount
        if added:
            log.warning(
                "ledger anomaly %s request=%s state=%s (not billed)", kind, request_id, state
            )

    def settled(
        self,
        request_id: str,
        balance_micro: int,
        *,
        stake_micro: int = 0,
        paid_charged_micro: int | None = None,
        exact: bool = True,
    ) -> None:
        """Billing confirmed. Only a USAGE_KNOWN row can become SETTLED.

        ``balance_micro`` is the balance billing reported after the charge; it fixes how
        much of the bill was collected (``collected_micro``, see the module docstring).
        ``stake_micro`` is the part of the bill paid from a stake allowance; it is
        recorded in the row's ``stake_micro`` column (the payer split, ``payer_split``).
        ``paid_charged_micro`` is the part actually charged to credit (None: ``bill -
        stake``; 0 for an allowance-only stake settlement), passed by the settler from the
        billing's report, never inferred here.

        ``exact`` is False when the balance may not be the one right after THIS charge: an
        earlier billing call for the row may have been applied and its answer lost, and
        billing answers a replay with the account's CURRENT balance (and, on the stake
        tier, accepts it whatever the split). Then the collection cannot be known and is
        recorded as 0 (never more than was collected; the miner earns nothing on the row),
        with a ``collection_unknown`` anomaly so an operator can see it."""
        balance = _balance(balance_micro)
        stake = _amount(stake_micro, "stake_micro")
        refused = None
        with self._txn("settled") as conn:
            row = conn.execute(
                "SELECT * FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                raise UnknownRequest(f"settled for a request that was never opened: {request_id}")
            if row["state"] == JournalState.USAGE_KNOWN.value:
                bill_micro = billed_micro(row)
                collected = (
                    collected_micro(
                        bill_micro,
                        balance,
                        stake_micro=stake,
                        paid_charged_micro=paid_charged_micro,
                    )
                    if exact
                    else 0
                )
                if not exact:
                    self._anomaly(conn, row, ANOMALY_COLLECTION_UNKNOWN)
                if stake > bill_micro:
                    raise MoneyError("stake_micro exceeds bill_micro")
                conn.execute(
                    "UPDATE requests SET state = 'settled', settled_at_ms = ?, "
                    "balance_micro = ?, bill_micro = ?, cost_micro = ?, collected_micro = ?, "
                    "stake_micro = ? WHERE request_id = ? AND state = 'usage_known'",
                    (
                        max(self._now(), row["usage_known_at_ms"]),
                        balance,
                        bill_micro,
                        money.pico_to_micro_cost(row["cost_pico"]),
                        collected,
                        stake,
                        request_id,
                    ),
                )
            elif row["state"] != JournalState.SETTLED.value:
                refused = row["state"]
        if refused is not None:
            log.warning("ledger refused settled request=%s state=%s", request_id, refused)

    def _anomaly(self, conn: sqlite3.Connection, row: Any, kind: str) -> None:
        """Record an anomaly for a row whose usage is known (its amounts are copied)."""
        vals = {c: row[c] for c in _USAGE_COLUMNS}
        cols = ", ".join(vals)
        marks = ", ".join(f":{c}" for c in vals)
        conn.execute(
            "INSERT INTO anomalies (request_id, kind, at_ms, row_state, "
            f"{cols}) VALUES (:request_id, :kind, :now, :row_state, {marks}) "
            "ON CONFLICT (request_id, kind) DO NOTHING",
            {
                **vals,
                "request_id": row["request_id"],
                "kind": kind,
                "now": self._now(),
                "row_state": row["state"],
            },
        )
        log.warning("ledger anomaly %s request=%s", kind, row["request_id"])

    def note_anomaly(self, request_id: str, kind: str) -> bool:
        """Record an anomaly of ``kind`` for a row whose usage is known (a miner's usage
        over its bound: ``ANOMALY_MINER_ACCOUNTING``). Once per (row, kind). Returns
        whether the row was found with its usage known."""
        with self._txn("note_anomaly") as conn:
            row = conn.execute(
                "SELECT * FROM requests WHERE request_id = ? AND input_tokens IS NOT NULL",
                (request_id,),
            ).fetchone()
            if row is None:
                return False
            self._anomaly(conn, row, str(kind)[:64])
        return True

    INPUT_SAMPLES_KEEP_MS = 7 * 24 * 3600 * 1000

    def note_input_sample(
        self,
        request_id: str,
        worker_id: str,
        product_id: str,
        *,
        reported: int,
        estimate: int,
        allowance: int,
    ) -> None:
        """Record one miner request's reported input and the gateway's estimate (once per
        request). Samples older than a week are dropped as new ones come."""
        now = self._now()
        with self._txn("note_input_sample") as conn:
            conn.execute(
                "INSERT OR IGNORE INTO input_samples (request_id, worker_id, product_id, at_ms, "
                "reported, estimate, allowance) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    request_id,
                    worker_id,
                    product_id,
                    now,
                    int(reported),
                    int(estimate),
                    int(allowance),
                ),
            )
            conn.execute(
                "DELETE FROM input_samples WHERE at_ms < ?", (now - self.INPUT_SAMPLES_KEEP_MS,)
            )

    TIMINGS_KEEP_MS = 8 * 24 * 3600 * 1000

    def note_absorbed(self, request_id: str, principal_id: str, pico: int) -> None:
        """Record what the house absorbed above a never-bought account's reservation for
        one request (added to, if the request already has some)."""
        if pico <= 0:
            return
        with self._txn("note_absorbed") as conn:
            conn.execute(
                "INSERT INTO absorbed (request_id, principal_id, at_ms, pico) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(request_id) DO UPDATE SET pico = pico + "
                "excluded.pico",
                (request_id, str(principal_id), self._now(), int(pico)),
            )

    def note_subsidy(self, request_id: str, route_id: str, pico: int) -> None:
        """Record what the house paid above the charge on a subsidized route for one
        attempt (``request_id`` is the attempt's journal id; added to if already there)."""
        if pico <= 0:
            return
        with self._txn("note_subsidy") as conn:
            conn.execute(
                "INSERT INTO subsidies (request_id, route_id, at_ms, pico) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(request_id) DO UPDATE SET pico = pico + "
                "excluded.pico",
                (request_id, str(route_id), self._now(), int(pico)),
            )

    def subsidy_since(self, at_ms: int) -> int:
        """Every subsidy recorded at or after ``at_ms`` (Unix milliseconds), in picodollars."""
        with self._txn("subsidy_since") as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(pico), 0) FROM subsidies WHERE at_ms >= ?", (int(at_ms),)
            ).fetchone()
        return int(row[0])

    def absorbed_total(self, principal_id: str) -> int:
        """Everything the house absorbed for this account, in picodollars."""
        with self._txn("absorbed_total") as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(pico), 0) FROM absorbed WHERE principal_id = ?",
                (str(principal_id),),
            ).fetchone()
        return int(row[0])

    def note_timing(
        self,
        request_id: str,
        model: str,
        *,
        ttft_ms: int,
        total_ms: int,
        output_tokens: int,
    ) -> None:
        """Record one answered request's timings (once per request). Rows older than
        ``TIMINGS_KEEP_MS`` are dropped as new ones come."""
        now = self._now()
        with self._txn("note_timing") as conn:
            conn.execute(
                "INSERT OR IGNORE INTO request_timings (request_id, at_ms, model, ttft_ms, "
                "total_ms, output_tokens) VALUES (?, ?, ?, ?, ?, ?)",
                (request_id, now, model, int(ttft_ms), int(total_ms), int(output_tokens)),
            )
            conn.execute(
                "DELETE FROM request_timings WHERE at_ms < ?", (now - self.TIMINGS_KEEP_MS,)
            )

    def note_outcome(self, request_id: str, model: str, *, answered: bool) -> None:
        """Record one buyer request's end for the public uptime (once per request): answered,
        or a failure the buyer saw. Rows older than ``TIMINGS_KEEP_MS`` are dropped as new
        ones come."""
        now = self._now()
        with self._txn("note_outcome") as conn:
            conn.execute(
                "INSERT OR IGNORE INTO request_outcomes (request_id, at_ms, model, answered) "
                "VALUES (?, ?, ?, ?)",
                (request_id, now, model, 1 if answered else 0),
            )
            conn.execute(
                "DELETE FROM request_outcomes WHERE at_ms < ?", (now - self.TIMINGS_KEEP_MS,)
            )

    def input_sample_totals(self, since_ms: int, *, by_worker: bool = True) -> list[dict[str, Any]]:
        """Samples since ``since_ms`` summed per (worker, product), or per product across
        workers: ``samples``, ``reported``, ``estimate``, ``allowance`` (the largest)."""
        keys = "worker_id, product_id" if by_worker else "product_id"
        return [
            dict(r)
            for r in self._read(
                f"SELECT {keys}, COUNT(*) AS samples, SUM(reported) AS reported, "
                "SUM(estimate) AS estimate, MAX(allowance) AS allowance FROM input_samples "
                f"WHERE at_ms >= ? GROUP BY {keys} ORDER BY {keys}",
                (int(since_ms),),
            )
        ]

    def rejections_since(self, since_ms: int) -> list[dict[str, Any]]:
        """Provider refusals another route served (anomaly kinds ``p400:...``) recorded
        since ``since_ms``, with the served row's buyer, pay tier, whether that buyer had
        ever bought credit (``purchased_ever``: 1, 0 or None) and product."""
        return [
            dict(r)
            for r in self._read(
                "SELECT a.request_id, a.kind, a.at_ms, r.principal_id, r.pay_tier, "
                "r.purchased_ever, r.product_id "
                "FROM anomalies a JOIN requests r ON r.request_id = a.request_id "
                "WHERE a.kind LIKE 'p400:%' AND a.at_ms > ? ORDER BY a.at_ms",
                (int(since_ms),),
            )
        ]

    def miner_answers_by_hotkey(self, not_served: Sequence[str]) -> dict[str, int]:
        """The new-miner ramp's credited answers per hotkey (registry/ramp.py), over the
        journal's whole history: settled miner rows that served the buyer (policy not in
        ``not_served``) and that a paying customer paid for (``ramp.CREDITED_ANSWER_SQL``),
        with each buying account and each ledger epoch credited at most a fixed number of
        answers (``ramp.credited_answers``). One aggregate read."""
        from fugal_gateway.registry.ramp import (
            CREDITED_ANSWER_SQL,
            RAMP_MIN_COLLECTED_MICRO,
            credited_answers,
        )

        marks = ", ".join("?" for _ in not_served) or "''"
        cells = [
            dict(r)
            for r in self._read(
                "SELECT miner_hotkey, principal_id, epoch_index, COUNT(*) AS n FROM requests "
                "WHERE miner_hotkey IS NOT NULL AND state = 'settled' "
                f"AND COALESCE(pricing_policy, '') NOT IN ({marks}) "
                f"AND {CREDITED_ANSWER_SQL} "
                "GROUP BY miner_hotkey, principal_id, epoch_index",
                (*tuple(not_served), RAMP_MIN_COLLECTED_MICRO),
            )
        ]
        return credited_answers(cells)

    def miner_successes_since(
        self, since_ms: int, not_served: Sequence[str]
    ) -> list[dict[str, Any]]:
        """Settled miner rows served (policy not in ``not_served``) since ``since_ms``,
        counted per route and product."""
        marks = ", ".join("?" for _ in not_served) or "''"
        return [
            dict(r)
            for r in self._read(
                "SELECT worker_id, route_id, product_id, COUNT(*) AS n FROM requests "
                "WHERE miner_hotkey IS NOT NULL AND state = 'settled' AND settled_at_ms > ? "
                f"AND COALESCE(pricing_policy, '') NOT IN ({marks}) "
                "GROUP BY worker_id, route_id, product_id",
                (int(since_ms), *not_served),
            )
        ]

    def anomaly_kinds(self, request_ids: Sequence[str]) -> dict[str, set[str]]:
        """``request_id -> kinds`` recorded in ``anomalies`` for these rows."""
        ids = list(dict.fromkeys(request_ids))
        out: dict[str, set[str]] = {}
        for start in range(0, len(ids), 500):
            part = ids[start : start + 500]
            marks = ", ".join("?" for _ in part)
            for r in self._read(
                f"SELECT request_id, kind FROM anomalies WHERE request_id IN ({marks})", part
            ):
                out.setdefault(r["request_id"], set()).add(r["kind"])
        return out

    def begin_billing(self, request_id: str) -> bool:
        """Call just before ``Billing.settle`` for a USAGE_KNOWN row. Counts the call as
        in doubt and returns True when no earlier call for the row is: then the balance
        this call returns is the one right after this row's charge. False (another call
        may already have been applied, or the row is not USAGE_KNOWN) means a balance it
        returns may be a later one. One transaction, so two processes cannot both get
        True for one row."""
        with self._txn("begin_billing") as conn:
            hit = conn.execute(
                "UPDATE requests SET billing_in_doubt = billing_in_doubt + 1 "
                "WHERE request_id = ? AND state = 'usage_known' RETURNING billing_in_doubt",
                (request_id,),
            ).fetchone()
        return hit is not None and hit[0] == 1

    def billing_not_applied(self, request_id: str) -> None:
        """The billing call counted by ``begin_billing`` certainly changed nothing (it was
        refused before the ledger was written, or never left): no longer in doubt."""
        with self._txn("billing_not_applied") as conn:
            conn.execute(
                "UPDATE requests SET billing_in_doubt = billing_in_doubt - 1 "
                "WHERE request_id = ? AND state = 'usage_known' AND billing_in_doubt > 0",
                (request_id,),
            )

    def abandon(self, request_id: str, reason: str) -> None:
        """Close a request that produced no usage. Refused once usage is known."""
        reason = str(reason)[:ABANDON_REASON_MAX]
        refused = None
        with self._txn("abandon") as conn:
            row = conn.execute(
                "SELECT state, opened_at_ms FROM requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                raise UnknownRequest(f"abandon for a request that was never opened: {request_id}")
            if row["state"] == JournalState.OPEN.value:
                conn.execute(
                    "UPDATE requests SET state = 'abandoned', abandoned_at_ms = ?, "
                    "abandon_reason = ? WHERE request_id = ? AND state = 'open'",
                    (max(self._now(), row["opened_at_ms"]), reason, request_id),
                )
            elif row["state"] != JournalState.ABANDONED.value:
                refused = row["state"]
        if refused is not None:
            log.warning("ledger refused abandon request=%s state=%s", request_id, refused)

    def rejected(self, request_id: str, reason: str) -> None:
        """Billing refused this request for good (`SettleRejected`). Only a USAGE_KNOWN
        row can become REJECTED; it keeps its usage and amounts and is never replayed."""
        reason = str(reason)[:ABANDON_REASON_MAX]
        refused = None
        with self._txn("rejected") as conn:
            row = conn.execute(
                "SELECT state, usage_known_at_ms, bill_pico, cost_pico, pricing_policy, "
                "official_pico FROM requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise UnknownRequest(f"rejected for a request that was never opened: {request_id}")
            if row["state"] == JournalState.USAGE_KNOWN.value:
                conn.execute(
                    "UPDATE requests SET state = 'rejected', rejected_at_ms = ?, "
                    "rejected_reason = ?, bill_micro = ?, cost_micro = ?, collected_micro = 0 "
                    "WHERE request_id = ? AND state = 'usage_known'",
                    (
                        max(self._now(), row["usage_known_at_ms"]),
                        reason,
                        billed_micro(row),
                        money.pico_to_micro_cost(row["cost_pico"]),
                        request_id,
                    ),
                )
            elif row["state"] != JournalState.REJECTED.value:
                refused = row["state"]
        if refused is not None:
            log.warning("ledger refused rejected request=%s state=%s", request_id, refused)

    def unsettled(self, older_than_s: float) -> list[dict[str, Any]]:
        """USAGE_KNOWN rows whose usage has been known for at least ``older_than_s``,
        oldest first. A plain read: it does not claim them (see `claim_unsettled`)."""
        rows = self._read(
            "SELECT * FROM requests WHERE state = 'usage_known' AND usage_known_at_ms <= ? "
            "ORDER BY usage_known_at_ms, request_id",
            (self._now() - _ms(older_than_s),),
        )
        return [_row(r) for r in rows]

    # ------------------------------------------------------ settler and reconciler

    def get(self, request_id: str) -> dict[str, Any] | None:
        """The whole row for one request, or None."""
        rows = self._read("SELECT * FROM requests WHERE request_id = ?", (request_id,))
        return _row(rows[0]) if rows else None

    def note_settle_failure(self, request_id: str, error: str) -> None:
        """Remember why the last billing attempt failed (an exception class name, never
        a message: messages can carry a URL or a body)."""
        with self._txn("note_settle_failure") as conn:
            conn.execute(
                "UPDATE requests SET last_error = ? WHERE request_id = ? AND state = 'usage_known'",
                (str(error)[:ABANDON_REASON_MAX], request_id),
            )

    def claim_unsettled(
        self,
        older_than_s: float,
        *,
        limit: int = 100,
        backoff_base_s: float = 30.0,
        backoff_max_s: float = 900.0,
    ) -> list[dict[str, Any]]:
        """Take up to ``limit`` USAGE_KNOWN rows that are due for a replay, and in the same
        transaction push each one's next replay out by its backoff (base, doubling, capped).

        That is both the backoff and the lease: a second reconciler, in this process or
        the other one, will not pick the same row until the delay has passed. If the
        claimer dies the row simply comes due again. Billing is idempotent, so a row that
        does get replayed twice is still charged once."""
        base_ms, max_ms = _ms(backoff_base_s), _ms(backoff_max_s)
        out: list[dict[str, Any]] = []
        with self._txn("claim_unsettled") as conn:
            now = self._now()
            rows = conn.execute(
                "SELECT * FROM requests WHERE state = 'usage_known' AND usage_known_at_ms <= ? "
                "AND (next_replay_at_ms IS NULL OR next_replay_at_ms <= ?) "
                "ORDER BY usage_known_at_ms, request_id LIMIT ?",
                (now - _ms(older_than_s), now, int(limit)),
            ).fetchall()
            for r in rows:
                attempts = r["replay_attempts"] + 1
                delay = min(max_ms, base_ms * 2 ** min(attempts - 1, 32))
                conn.execute(
                    "UPDATE requests SET replay_attempts = ?, next_replay_at_ms = ? "
                    "WHERE request_id = ? AND state = 'usage_known'",
                    (attempts, now + delay, r["request_id"]),
                )
                d = _row(r)
                d["replay_attempts"], d["next_replay_at_ms"] = attempts, now + delay
                out.append(d)
        return out

    def expire_open(self) -> list[str]:
        """Close every OPEN row whose deadline has passed as ABANDONED. Returns the ids."""
        with self._txn("expire_open") as conn:
            now = self._now()
            rows = conn.execute(
                "UPDATE requests SET state = 'abandoned', abandoned_at_ms = ?, abandon_reason = ? "
                "WHERE state = 'open' AND deadline_at_ms <= ? RETURNING request_id",
                (now, REASON_DEADLINE, now),
            ).fetchall()
        return [r[0] for r in rows]

    def counts(
        self,
        *,
        overdue_after_s: float = 30.0,
        stuck_after_attempts: int = 10,
        totals: bool = False,
    ) -> dict[str, int]:
        """Numbers for a health endpoint. Everything here reads a partial index, so it
        stays cheap as history grows; ``totals=True`` also counts the terminal states,
        which scans the table."""
        now = self._now()
        pending = "SELECT COUNT(*) FROM requests WHERE state = "
        queries: dict[str, tuple[str, tuple[Any, ...]]] = {
            "open": (pending + "'open'", ()),
            "open_past_deadline": (pending + "'open' AND deadline_at_ms <= ?", (now,)),
            "unsettled": (pending + "'usage_known'", ()),
            "unsettled_overdue": (
                pending + "'usage_known' AND usage_known_at_ms <= ?",
                (now - _ms(overdue_after_s),),
            ),
            "unsettled_stuck": (
                pending + "'usage_known' AND replay_attempts >= ?",
                (int(stuck_after_attempts),),
            ),
            "oldest_unsettled_at_ms": (
                "SELECT MIN(usage_known_at_ms) FROM requests WHERE state = 'usage_known'",
                (),
            ),
            "miner_rows_unassigned": (
                "SELECT COUNT(*) FROM requests WHERE epoch_index IS NULL "
                "AND miner_hotkey IS NOT NULL AND state IN ('settled', 'rejected')",
                (),
            ),
            "rejected": (pending + "'rejected'", ()),
            "anomalies": ("SELECT COUNT(*) FROM anomalies", ()),
        }
        if totals:
            queries["settled"] = (pending + "'settled'", ())
            queries["abandoned"] = (pending + "'abandoned'", ())
        out = {name: self._read(sql, params)[0][0] for name, (sql, params) in queries.items()}
        oldest = out.pop("oldest_unsettled_at_ms")
        out["oldest_unsettled_age_s"] = 0 if oldest is None else max(0, now - oldest) // 1000
        # Which row that is, so an operator can look it up (review 7, finding 5).
        first = self._read(
            "SELECT request_id FROM requests WHERE state = 'usage_known' "
            "ORDER BY usage_known_at_ms LIMIT 1"
        )
        out["oldest_unsettled_request_id"] = first[0][0] if first else None
        return out

    def anomalies(self) -> list[dict[str, Any]]:
        """Usage that could not be applied (see the module docstring, point 8)."""
        return [dict(r) for r in self._read("SELECT * FROM anomalies ORDER BY at_ms, request_id")]

    # ---------------------------------------------------------------------- epochs

    def unassigned_miner_rows(
        self,
        *,
        include_abandoned: bool = False,
        before_ms: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Miner rows that are finished and not yet in an epoch, oldest first.

        By default the rows a miner served: SETTLED, and REJECTED (billing refused the
        buyer's charge; the miner did the work, but nothing was collected, so it earns
        nothing on it: see ``finalizer.artifact.effective_earn_pico``). With
        ``include_abandoned`` the miner's failed attempts come too (the artifact counts
        them). ``before_ms`` keeps rows that finished before that instant."""
        states = (
            "'settled', 'rejected', 'abandoned'" if include_abandoned else "'settled', 'rejected'"
        )
        sql = (
            "SELECT * FROM requests WHERE epoch_index IS NULL AND miner_hotkey IS NOT NULL "
            f"AND state IN ({states})"
        )
        params: list[Any] = []
        if before_ms is not None:
            sql += f" AND {_FINISHED_AT} < ?"
            params.append(_amount(before_ms, "before_ms"))
        sql += f" ORDER BY {_FINISHED_AT}, request_id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [_row(r) for r in self._read(sql, params)]

    def assign_epoch(self, epoch_index: int, request_ids: Iterable[str]) -> int:
        """Put these rows in epoch ``epoch_index``, all in one transaction, and return how
        many were newly assigned.

        Only a finished miner row with no epoch yet is touched. A row that already has
        an epoch (this one or another) keeps it, so assigning twice changes nothing and
        a row lands in exactly one epoch."""
        epoch = _amount(epoch_index, "epoch_index")
        ids = list(dict.fromkeys(request_ids))
        if any(not isinstance(i, str) for i in ids):
            raise ValueError("request ids must be strings")
        assigned = 0
        with self._txn("assign_epoch") as conn:
            now = self._now()
            for rid in ids:
                assigned += conn.execute(
                    "UPDATE requests SET epoch_index = ?, epoch_assigned_at_ms = ? "
                    "WHERE request_id = ? AND epoch_index IS NULL AND miner_hotkey IS NOT NULL "
                    "AND state IN ('settled', 'rejected', 'abandoned')",
                    (epoch, now, rid),
                ).rowcount
        return assigned

    def record_receipt(
        self,
        request_id: str,
        *,
        epoch_stamp: int,
        miner_hotkey: str,
        td_pubkey: str,
        payload_b64: str,
        signature_b64: str,
    ) -> None:
        """Keep a verified relay receipt (version 2) for the epoch ledger's leaves. Once per
        request: a second call with the same receipt changes nothing; another is refused."""
        stamp = _amount(epoch_stamp, "epoch_stamp")
        with self._txn("record_receipt") as conn:
            row = conn.execute(
                "SELECT payload_b64, signature_b64 FROM miner_receipts WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is not None:
                if (row[0], row[1]) != (payload_b64, signature_b64):
                    raise JournalError(f"request {request_id} already has another receipt")
                return
            conn.execute(
                "INSERT INTO miner_receipts (request_id, epoch_stamp, miner_hotkey, td_pubkey, "
                "payload_b64, signature_b64, recorded_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    request_id,
                    stamp,
                    miner_hotkey,
                    td_pubkey,
                    payload_b64,
                    signature_b64,
                    self._now(),
                ),
            )

    def receipts_for(self, request_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """request id -> its receipt row, for the ids that have one."""
        ids = [i for i in dict.fromkeys(request_ids) if isinstance(i, str)]
        out: dict[str, dict[str, Any]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            for r in self._read(
                f"SELECT * FROM miner_receipts WHERE request_id IN ({marks})", chunk
            ):
                out[r["request_id"]] = dict(r)
        return out

    def open_miner_rows_opened_before(self, at_ms: int) -> int:
        """How many miner rows are still open (no usage yet) that were opened before
        ``at_ms``: calls that may carry an older billing epoch (the finalizer's stamp gate)."""
        row = self._read(
            "SELECT COUNT(*) AS n FROM requests WHERE miner_hotkey IS NOT NULL "
            "AND state IN ('open', 'usage_known') AND opened_at_ms < ?",
            (_amount(at_ms, "at_ms"),),
        )
        return int(row[0]["n"]) if row else 0

    def epoch_rows(self, epoch_index: int) -> list[dict[str, Any]]:
        """Every row assigned to one epoch, in a fixed order."""
        rows = self._read(
            "SELECT * FROM requests WHERE epoch_index = ? ORDER BY request_id",
            (_amount(epoch_index, "epoch_index"),),
        )
        return [_row(r) for r in rows]

    def payer_split(self, epoch_index: int | None = None) -> dict[str, int]:
        """Settled miner earnings of one epoch (or, with None, of the open epoch: the
        finished miner rows not yet in one), split by who paid, in picodollars.

        Each SETTLED miner row's effective earning (what the finalizer pays, before any
        promo bonus, which is in neither part:
        ``miner_earn_pico * min(collected, bill) // bill``, ``finalizer.artifact``) is split
        by its ``stake_micro``: the lockers' part is ``min(effective, miner_earn_pico *
        stake_micro // bill_micro)`` (rounded down; the stake part is always collected, so
        an uncollected remainder is the buyers' alone), the buyers' part the rest. A row with NULL
        ``stake_micro`` (settled before the column, or by older code) counts wholly as the
        lockers' on the stake tier and wholly as the buyers' on any other. REJECTED and
        ABANDONED rows earn nothing. Returns ``lockers_pico``, ``buyers_pico`` and
        ``rows`` (the settled miner rows counted)."""
        sql = (
            "SELECT pay_tier, miner_earn_pico, bill_micro, collected_micro, stake_micro "
            "FROM requests WHERE miner_hotkey IS NOT NULL AND state = 'settled' AND "
        )
        if epoch_index is None:
            rows = self._read(sql + "epoch_index IS NULL")
        else:
            rows = self._read(sql + "epoch_index = ?", (_amount(epoch_index, "epoch_index"),))
        lockers = buyers = 0
        for r in rows:
            part, effective = payer_split_row(dict(r))
            lockers += part
            buyers += effective - part
        return {"lockers_pico": lockers, "buyers_pico": buyers, "rows": len(rows)}


def _statements(script: str) -> Iterator[str]:
    """Split a schema script into statements (a trigger body contains semicolons)."""
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            yield buf.strip()
            buf = ""
    if buf.strip():
        raise JournalError("schema script ends with an incomplete statement")
