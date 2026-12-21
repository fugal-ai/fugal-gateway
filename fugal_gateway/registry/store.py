"""The registry's durable state: miners, workers, offers. One SQLite file, owned by the
control process.

Handled with the same care as the request ledger: WAL, ``synchronous=FULL``, a private
file (mode 0600), and every write one short explicit ``BEGIN IMMEDIATE ... COMMIT``.
Nothing here calls the network; a transaction never waits on anything but the disk.

What is stored
--------------
- ``miners``: hotkey, whether it is on the invite allowlist, the terms version it last
  signed, the result of the last chain check (uid and the finalized block it was read at),
  and the operator's suspension of the hotkey.
- ``workers``: one row per (hotkey, endpoint). The TD public key, the TLS SPKI hash, a
  reference to the node secret, attestation state and time, health state and streaks, and
  the reliability counters.

Operator suspension is per HOTKEY
---------------------------------
A worker's identity is hotkey plus endpoint, so a suspension kept on the worker would be
dodged by registering again under another host name or port. The operator suspends the
hotkey instead (``set_hotkey_suspended``): every worker it has, and every worker it
registers later, reads as suspended (``WorkerRow.admin_suspended``, joined from the
miner) until the operator lifts it. Automatic health suspensions stay per worker
(``health_state``). Schema version 2 added the hotkey columns; opening a version 1 file
moves any worker-level operator suspension up to its hotkey (the old ``workers``
columns are kept, unused, so the table shape does not depend on the file's history).
- ``worker_providers``: per worker and provider, the slot ids and the capability state.
- ``offers``: per (hotkey, provider, model), the active discount, a pending price increase
  with its activation time, and a withdrawal mark.
- ``signed_writes``: digests of accepted signed bodies, for replay protection.
- ``node_secrets``: see below.

The node secret
---------------
The node secret is the per-worker shared secret the gateway sends in the
``x-fugal-node-key`` header. The miner generates it (the relay needs it first: slot ids
are HMACs under it) and sends it to the registry as the ``node_secret`` field of the
signed registration body, as lower-case hex of 16 to 64 bytes. From there:

- it is stored in ``node_secrets``, a table of its own; ``workers`` holds only a random
  reference to that row, so no query, row object or dump of the worker tables carries it;
- in memory it lives in a ``NodeSecret``, whose ``repr`` and ``str`` are a fixed
  placeholder, so a stray log call, f-string or traceback prints nothing useful;
- it leaves the store through exactly one method, ``node_secret(worker_id)``, used by the
  prober (to send the header) and by the snapshot writer (the serving process needs it);
- no log line in this package formats a request body, a header value or a ``NodeSecret``.

The database file and the snapshot file are both created with mode 0600. Whoever can read
either file can impersonate the gateway to that worker, which lets them spend the miner's
provider credit through the relay; treat both like key files.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2
MIN_SQLITE = (3, 37, 0)  # STRICT tables
DEFAULT_BUSY_TIMEOUT_S = 10.0

# Attestation states.
ATTEST_PENDING = "pending"
ATTEST_OK = "ok"
ATTEST_FAILED = "failed"

# Health and capability states. A worker (or one of its providers) starts in PROBATION,
# becomes HEALTHY after M consecutive successes, SUSPENDED after N consecutive failures,
# and HEALTHY again only after M consecutive successes.
PROBATION = "probation"
HEALTHY = "healthy"
SUSPENDED = "suspended"
# Relay cuts in a row (``record_stream_cut``) that suspend a worker.
STREAM_CUT_SUSPEND = 3
# Accounting anomalies (usage over its bound) per worker and model that suspend the worker:
# at least ACCOUNTING_SUSPEND within ACCOUNTING_WINDOW_S AND more than ACCOUNTING_SHARE_BP
# of that worker's served requests for that model in the window (a rate with a floor, so
# a busy honest worker is not suspended for a catalog allowance that is too small).
ACCOUNTING_SUSPEND = 5
ACCOUNTING_WINDOW_S = 3600
ACCOUNTING_SHARE_BP = 2000
# Provider 400s that another route then served (evidence against one worker's provider
# account for one model). The (provider, model) offer of that worker is held out for
# REJECTION_HOLD_S when, within REJECTION_WINDOW_S: at least REJECTION_MIN_BUYERS distinct
# paying buyer accounts saw it refuse (never free-tier accounts, and only accounts that have
# bought credit: not one funded only by the starter credit), AND those refusals are
# more than REJECTION_SHARE_BP of its refusals plus its own successes on that model, AND
# not every worker seen on that provider and model refused the same request shape (then
# it is the provider's rule, not the account's).
REJECTION_MIN_BUYERS = 3
REJECTION_SHARE_BP = 5000
REJECTION_WINDOW_S = 3600
REJECTION_HOLD_S = 3600

_NODE_SECRET = re.compile(r"^(?:[0-9a-f]{2}){16,64}$")
_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6


class StoreError(RuntimeError):
    """The registry database could not be read or written."""


class Replay(Exception):
    """This exact signed body was accepted before."""


class StaleWrite(Exception):
    """A signed body older than (or as old as) the last one accepted for the same thing."""


class TooManyWorkers(Exception):
    """The hotkey already has the maximum number of workers."""


class NodeSecret:
    """A worker's node secret. Printing one never shows it."""

    __slots__ = ("_hex",)

    def __init__(self, hex_text: str) -> None:
        if not isinstance(hex_text, str) or not _NODE_SECRET.fullmatch(hex_text):
            # The message must not echo the value.
            raise ValueError("node_secret must be lower-case hex of 16 to 64 bytes")
        self._hex = hex_text

    def reveal(self) -> str:
        """The header value: lower-case hex. Call only where it is sent or written."""
        return self._hex

    def as_bytes(self) -> bytes:
        """The HMAC key behind ``contracts.relay.slot_id``."""
        return bytes.fromhex(self._hex)

    def __repr__(self) -> str:
        return "NodeSecret(<redacted>)"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, NodeSecret) and hmac.compare_digest(self._hex, other._hex)

    __hash__ = None  # type: ignore[assignment]

    def __reduce__(self):  # no pickling into a cache or a queue by accident
        raise TypeError("a NodeSecret is not serialisable")


def worker_id_for(hotkey: str, endpoint: str) -> str:
    """Stable id of the worker a hotkey runs at an endpoint."""
    return "wk_" + hashlib.sha256(f"{hotkey}\n{endpoint}".encode()).hexdigest()[:24]


@dataclass(frozen=True)
class WorkerRegistration:
    """A registration body after validation. ``providers`` is ((provider, (slot, ...)), ...)."""

    hotkey: str
    endpoint: str
    td_pubkey: str
    tls_spki_sha256: str
    providers: tuple[tuple[str, tuple[str, ...]], ...]
    accepted_terms_version: str
    timestamp: int
    node_secret: NodeSecret
    # provider -> the bound target row the miner registered (templated providers: Vertex
    # AI's host, region, project and models); absent for fixed-host providers.
    targets: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class MinerRow:
    hotkey: str
    invited: bool
    accepted_terms_version: str | None
    uid: int | None
    chain_block: int | None
    chain_checked_at: int | None
    admin_suspended: bool = False  # the operator suspended this hotkey (all its workers)
    admin_note: str = ""
    admin_suspended_at: int | None = None


@dataclass(frozen=True)
class ProviderRow:
    worker_id: str
    provider: str
    slots: tuple[str, ...]
    cap_state: str
    cap_reason: str
    ok_streak: int
    fail_streak: int
    checked_at: int | None
    next_slot: int
    # The provider's bound target (from the registration, equal to the attested one), and
    # its provider-side logging state as the relay last reported it (``logging``:
    # {"state", "checked_at"[, "models"]}); None when not given.
    target: Mapping[str, Any] | None = None
    logging: Mapping[str, Any] | None = None
    # The upstream model the provider's last capability check asked for ('' before the
    # first check, or one recorded by a build before 2026-12-21).
    check_model: str = ""


@dataclass(frozen=True)
class WorkerRow:
    worker_id: str
    hotkey: str
    endpoint: str
    td_pubkey: str
    tls_spki_sha256: str
    registered_ts: int
    registered_at: int
    attest_state: str
    attest_reason: str
    attested_at: int | None
    attest_checked_at: int | None
    measurement: str
    compose_hash: str
    relay_version: str
    health_state: str
    health_reason: str
    ok_streak: int
    fail_streak: int
    health_checked_at: int | None
    admin_suspended: bool  # the operator suspended this worker's HOTKEY (see above)
    admin_note: str
    rel_ok: int
    rel_fail: int
    rel_since: int


@dataclass(frozen=True)
class OfferRow:
    hotkey: str
    provider: str
    model: str
    discount_bp: int
    active_from: int
    pending_discount_bp: int | None
    pending_active_at: int | None
    withdrawn_at: int | None
    signed_ts: int
    updated_at: int


@dataclass(frozen=True)
class ActivatedIncrease:
    """A pending price increase that just took effect."""

    hotkey: str
    provider: str
    model: str
    discount_bp: int
    workers_reset: tuple[str, ...]


_SCHEMA = """
CREATE TABLE miners (
  hotkey TEXT PRIMARY KEY,
  invited INTEGER NOT NULL DEFAULT 0,
  invited_at INTEGER,
  accepted_terms_version TEXT,
  accepted_terms_at INTEGER,
  uid INTEGER,
  chain_block INTEGER,
  chain_checked_at INTEGER,
  admin_suspended INTEGER NOT NULL DEFAULT 0,
  admin_note TEXT NOT NULL DEFAULT '',
  admin_suspended_at INTEGER
) STRICT;
CREATE TABLE node_secrets (
  ref TEXT PRIMARY KEY,
  secret TEXT NOT NULL,
  created_at INTEGER NOT NULL
) STRICT;
CREATE TABLE workers (
  worker_id TEXT PRIMARY KEY,
  hotkey TEXT NOT NULL REFERENCES miners(hotkey),
  endpoint TEXT NOT NULL,
  td_pubkey TEXT NOT NULL,
  tls_spki_sha256 TEXT NOT NULL,
  node_secret_ref TEXT NOT NULL REFERENCES node_secrets(ref),
  registered_ts INTEGER NOT NULL,
  registered_at INTEGER NOT NULL,
  attest_state TEXT NOT NULL DEFAULT 'pending',
  attest_reason TEXT NOT NULL DEFAULT '',
  attested_at INTEGER,
  attest_checked_at INTEGER,
  measurement TEXT NOT NULL DEFAULT '',
  compose_hash TEXT NOT NULL DEFAULT '',
  relay_version TEXT NOT NULL DEFAULT '',
  health_state TEXT NOT NULL DEFAULT 'probation',
  health_reason TEXT NOT NULL DEFAULT '',
  ok_streak INTEGER NOT NULL DEFAULT 0,
  fail_streak INTEGER NOT NULL DEFAULT 0,
  health_checked_at INTEGER,
  admin_suspended INTEGER NOT NULL DEFAULT 0,
  admin_note TEXT NOT NULL DEFAULT '',
  rel_ok INTEGER NOT NULL DEFAULT 0,
  rel_fail INTEGER NOT NULL DEFAULT 0,
  rel_since INTEGER NOT NULL,
  UNIQUE (hotkey, endpoint)
) STRICT;
CREATE TABLE worker_providers (
  worker_id TEXT NOT NULL REFERENCES workers(worker_id),
  provider TEXT NOT NULL,
  slots TEXT NOT NULL,
  cap_state TEXT NOT NULL DEFAULT 'probation',
  cap_reason TEXT NOT NULL DEFAULT '',
  ok_streak INTEGER NOT NULL DEFAULT 0,
  fail_streak INTEGER NOT NULL DEFAULT 0,
  checked_at INTEGER,
  next_slot INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (worker_id, provider)
) STRICT;
CREATE TABLE offers (
  hotkey TEXT NOT NULL REFERENCES miners(hotkey),
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  discount_bp INTEGER NOT NULL,
  active_from INTEGER NOT NULL,
  pending_discount_bp INTEGER,
  pending_active_at INTEGER,
  withdrawn_at INTEGER,
  signed_ts INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (hotkey, provider, model)
) STRICT;
CREATE TABLE signed_writes (
  digest TEXT PRIMARY KEY,
  hotkey TEXT NOT NULL,
  kind TEXT NOT NULL,
  signed_ts INTEGER NOT NULL,
  seen_at INTEGER NOT NULL
) STRICT;
CREATE INDEX signed_writes_seen ON signed_writes(seen_at);
CREATE INDEX workers_hotkey ON workers(hotkey);
"""


# Version 1 -> 2: operator suspension moves from the worker to the hotkey.
_MIGRATE_1_TO_2 = """
ALTER TABLE miners ADD COLUMN admin_suspended INTEGER NOT NULL DEFAULT 0;
ALTER TABLE miners ADD COLUMN admin_note TEXT NOT NULL DEFAULT '';
ALTER TABLE miners ADD COLUMN admin_suspended_at INTEGER;
UPDATE miners SET admin_suspended = 1,
  admin_note = COALESCE((SELECT w.admin_note FROM workers w WHERE w.hotkey = miners.hotkey
                         AND w.admin_suspended = 1 AND w.admin_note != ''
                         ORDER BY w.worker_id LIMIT 1), '')
  WHERE hotkey IN (SELECT hotkey FROM workers WHERE admin_suspended = 1);
UPDATE workers SET admin_suspended = 0, admin_note = '';
"""

# A worker row with its hotkey's operator suspension joined in.
_WORKER_SELECT = (
    "SELECT w.*, m.admin_suspended AS op_suspended, m.admin_note AS op_note "
    "FROM workers w JOIN miners m ON m.hotkey = w.hotkey"
)


def _is_busy(e: sqlite3.OperationalError) -> bool:
    code = getattr(e, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (_SQLITE_BUSY, _SQLITE_LOCKED)
    return "locked" in str(e) or "busy" in str(e)


class RegistryStore:
    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        busy_timeout_s: float = DEFAULT_BUSY_TIMEOUT_S,
        replay_retention_s: int = 7 * 86400,
    ) -> None:
        if sqlite3.sqlite_version_info < MIN_SQLITE:
            raise StoreError(f"SQLite {sqlite3.sqlite_version} is too old; need 3.37 or later")
        self.path = Path(path)
        self._busy_s = float(busy_timeout_s)
        self._retention = int(replay_retention_s)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = self._connect()

    # ------------------------------------------------------------------ connection

    def _connect(self) -> sqlite3.Connection:
        # Create the file ourselves so it is private from the first byte; SQLite gives the
        # -wal and -shm files the same mode as the database.
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        conn = sqlite3.connect(
            self.path,
            timeout=self._busy_s,
            isolation_level=None,  # every transaction below is explicit
            check_same_thread=False,  # guarded by self._lock
        )
        try:
            conn.row_factory = sqlite3.Row
            mode = self._retry(lambda: conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
            if str(mode).lower() != "wal":
                raise StoreError(f"WAL is not available on this filesystem (got {mode!r})")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            version = self._retry(lambda: conn.execute("PRAGMA user_version").fetchone()[0])
            if version == SCHEMA_VERSION and not self._additive_present(conn):
                self._retry(lambda: conn.execute("BEGIN IMMEDIATE"))
                try:
                    self._add_additive(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            if version != SCHEMA_VERSION:
                self._retry(lambda: conn.execute("BEGIN IMMEDIATE"))
                try:
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    if version == 0:
                        for statement in _SCHEMA.split(";"):
                            if statement.strip():
                                conn.execute(statement)
                        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    elif version == 1:
                        for statement in _MIGRATE_1_TO_2.split(";"):
                            if statement.strip():
                                conn.execute(statement)
                        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    elif version != SCHEMA_VERSION:
                        raise StoreError(
                            f"registry schema is version {version}; this code reads "
                            f"{SCHEMA_VERSION}"
                        )
                    self._add_additive(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        except BaseException:
            conn.close()
            raise
        return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _retry(self, fn: Callable[[], Any]) -> Any:
        deadline = time.monotonic() + self._busy_s
        delay = 0.001
        while True:
            try:
                return fn()
            except sqlite3.OperationalError as e:
                if not _is_busy(e) or time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.05)

    def _live(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StoreError("registry store is closed")
        return self._conn

    @contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        """One write transaction. Anything raised inside rolls all of it back."""
        with self._lock:
            conn = self._live()
            self._retry(lambda: conn.execute("BEGIN IMMEDIATE"))
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise

    def _read(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._retry(lambda: self._live().execute(sql, params).fetchall())

    # ------------------------------------------------------------------ replay guard

    def _accept_signed(
        self, conn: sqlite3.Connection, digest: str, hotkey: str, kind: str, ts: int, now: int
    ) -> None:
        """Inside a write transaction: refuse a body seen before, remember this one."""
        conn.execute("DELETE FROM signed_writes WHERE seen_at < ?", (now - self._retention,))
        try:
            conn.execute(
                "INSERT INTO signed_writes(digest, hotkey, kind, signed_ts, seen_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (digest, hotkey, kind, ts, now),
            )
        except sqlite3.IntegrityError as e:
            raise Replay(kind) from e

    def accept_signed_read(self, digest: str, hotkey: str, kind: str, ts: int, now: int) -> None:
        """Remember a signed read request (the detailed status view) so it cannot be
        replayed. Raises ``Replay`` for one seen before."""
        with self._txn() as c:
            self._accept_signed(c, digest, hotkey, kind, ts, now)

    def seen(self, digest: str) -> bool:
        return bool(self._read("SELECT 1 FROM signed_writes WHERE digest = ?", (digest,)))

    # ------------------------------------------------------------------ miners

    def invite(self, hotkey: str, now: int) -> None:
        with self._txn() as c:
            c.execute(
                "INSERT INTO miners(hotkey, invited, invited_at) VALUES (?, 1, ?) "
                "ON CONFLICT(hotkey) DO UPDATE SET invited = 1, invited_at = excluded.invited_at",
                (hotkey, now),
            )

    def revoke_invite(self, hotkey: str) -> None:
        with self._txn() as c:
            c.execute("UPDATE miners SET invited = 0 WHERE hotkey = ?", (hotkey,))

    def miner(self, hotkey: str) -> MinerRow | None:
        rows = self._read("SELECT * FROM miners WHERE hotkey = ?", (hotkey,))
        return _miner(rows[0]) if rows else None

    def miners(self) -> list[MinerRow]:
        return [_miner(r) for r in self._read("SELECT * FROM miners ORDER BY hotkey")]

    def record_chain(self, hotkey: str, uid: int | None, block: int, now: int) -> None:
        with self._txn() as c:
            c.execute(
                "UPDATE miners SET uid = ?, chain_block = ?, chain_checked_at = ? WHERE hotkey = ?",
                (uid, block, now, hotkey),
            )

    # ------------------------------------------------------------------ workers

    def register_worker(
        self, reg: WorkerRegistration, digest: str, now: int, *, max_workers: int
    ) -> tuple[WorkerRow, bool]:
        """Store an accepted registration. Returns the row and whether the worker's
        identity changed (new worker, or a new TD key, TLS key, secret or slot list), in
        which case its attestation, health and capability states start over.

        Raises ``Replay`` for a body seen before, ``StaleWrite`` for a timestamp not
        newer than the last registration of this worker, ``TooManyWorkers`` at the cap.
        """
        wid = worker_id_for(reg.hotkey, reg.endpoint)
        slots_json = {p: json.dumps(list(s)) for p, s in reg.providers}
        targets_json = {
            p: json.dumps(dict(t), sort_keys=True) for p, t in (reg.targets or {}).items()
        }
        with self._txn() as c:
            row = c.execute("SELECT * FROM workers WHERE worker_id = ?", (wid,)).fetchone()
            if row is not None and reg.timestamp <= row["registered_ts"]:
                # Checked before the digest so an exact replay still reads as a replay.
                if c.execute("SELECT 1 FROM signed_writes WHERE digest = ?", (digest,)).fetchone():
                    raise Replay("worker")
                raise StaleWrite("worker")
            self._accept_signed(c, digest, reg.hotkey, "worker", reg.timestamp, now)
            c.execute(
                "UPDATE miners SET accepted_terms_version = ?, accepted_terms_at = ? "
                "WHERE hotkey = ?",
                (reg.accepted_terms_version, now, reg.hotkey),
            )
            if row is None:
                n = c.execute(
                    "SELECT COUNT(*) FROM workers WHERE hotkey = ?", (reg.hotkey,)
                ).fetchone()[0]
                if n >= max_workers:
                    raise TooManyWorkers(reg.hotkey)
                changed = True
            else:
                old_secret = c.execute(
                    "SELECT secret FROM node_secrets WHERE ref = ?", (row["node_secret_ref"],)
                ).fetchone()
                old_rows = list(
                    c.execute(
                        "SELECT provider, slots, target FROM worker_providers WHERE worker_id = ?",
                        (wid,),
                    )
                )
                old_slots = {r["provider"]: r["slots"] for r in old_rows}
                old_targets = {r["provider"]: r["target"] for r in old_rows if r["target"]}
                changed = (
                    row["td_pubkey"] != reg.td_pubkey
                    or row["tls_spki_sha256"] != reg.tls_spki_sha256
                    or old_slots != slots_json
                    or old_targets != targets_json
                    or old_secret is None
                    or not hmac.compare_digest(old_secret["secret"], reg.node_secret.reveal())
                )
            if changed:
                ref = secrets.token_hex(16)
                c.execute(
                    "INSERT INTO node_secrets(ref, secret, created_at) VALUES (?, ?, ?)",
                    (ref, reg.node_secret.reveal(), now),
                )
                if row is None:
                    c.execute(
                        "INSERT INTO workers(worker_id, hotkey, endpoint, td_pubkey, "
                        "tls_spki_sha256, node_secret_ref, registered_ts, registered_at, "
                        "rel_since) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            wid,
                            reg.hotkey,
                            reg.endpoint,
                            reg.td_pubkey,
                            reg.tls_spki_sha256,
                            ref,
                            reg.timestamp,
                            now,
                            now,
                        ),
                    )
                else:
                    c.execute(
                        "UPDATE workers SET td_pubkey = ?, tls_spki_sha256 = ?, "
                        "node_secret_ref = ?, registered_ts = ?, registered_at = ?, "
                        "attest_state = 'pending', attest_reason = '', attested_at = NULL, "
                        "attest_checked_at = NULL, measurement = '', compose_hash = '', "
                        "health_state = 'probation', health_reason = '', ok_streak = 0, "
                        "fail_streak = 0, health_checked_at = NULL WHERE worker_id = ?",
                        (reg.td_pubkey, reg.tls_spki_sha256, ref, reg.timestamp, now, wid),
                    )
                    c.execute("DELETE FROM node_secrets WHERE ref = ?", (row["node_secret_ref"],))
                    c.execute("DELETE FROM worker_providers WHERE worker_id = ?", (wid,))
                for provider, slots in slots_json.items():
                    c.execute(
                        "INSERT INTO worker_providers(worker_id, provider, slots, target) "
                        "VALUES (?, ?, ?, ?)",
                        (wid, provider, slots, targets_json.get(provider)),
                    )
            else:
                c.execute(
                    "UPDATE workers SET registered_ts = ?, registered_at = ? WHERE worker_id = ?",
                    (reg.timestamp, now, wid),
                )
            out = c.execute(f"{_WORKER_SELECT} WHERE w.worker_id = ?", (wid,)).fetchone()
        return _worker(out), changed

    # ADDITIVE columns (2026-11-28, no version bump; the previous build names its columns
    # and ignores these): a provider's bound target and its logging state, and a worker's
    # count of stream cuts in a row.
    _ADDITIVE = (
        ("worker_providers", "target", "TEXT"),
        ("worker_providers", "logging", "TEXT"),
        # 2026-12-21: the upstream model the provider check last asked for (miner status).
        ("worker_providers", "check_model", "TEXT NOT NULL DEFAULT ''"),
        ("workers", "cut_streak", "INTEGER NOT NULL DEFAULT 0"),
        ("workers", "acct_count", "INTEGER NOT NULL DEFAULT 0"),
        ("workers", "acct_window_start", "INTEGER NOT NULL DEFAULT 0"),
    )

    # ADDITIVE table (2026-11-29): one (provider, model) offer of a worker held out of the
    # snapshot for a while (``hold_offer``), with the plain reason the miner is shown.
    _HOLDS_TABLE = """
CREATE TABLE IF NOT EXISTS offer_holds (
  worker_id  TEXT NOT NULL,
  provider   TEXT NOT NULL,
  product_id TEXT NOT NULL,
  reason     TEXT NOT NULL,
  held_at    INTEGER NOT NULL,
  until      INTEGER NOT NULL,
  PRIMARY KEY (worker_id, provider, product_id)
)"""

    # ADDITIVE table (2026-11-29): the per-model check of one offered (provider, model) on a
    # worker: an offer is eligible only once its own model passed (``record_model_check``).
    _MODEL_CHECKS_TABLE = """
CREATE TABLE IF NOT EXISTS model_checks (
  worker_id  TEXT NOT NULL,
  provider   TEXT NOT NULL,
  product_id TEXT NOT NULL,
  state      TEXT NOT NULL,
  reason     TEXT NOT NULL DEFAULT '',
  ok_streak  INTEGER NOT NULL DEFAULT 0,
  fail_streak INTEGER NOT NULL DEFAULT 0,
  checked_at INTEGER NOT NULL,
  PRIMARY KEY (worker_id, provider, product_id)
)"""

    # ADDITIVE table (2026-12-15, receipts version 2): the attestation document a relay key
    # last passed with, unmodified, and the TPM intermediates used, per (hotkey, TD key). The
    # epoch ledger's receipt bundle publishes it (relays.jsonl) so validators can check the
    # key that signed each receipt. Public data: a quote, never a secret.
    _RELAY_ATTESTATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS relay_attestations (
  hotkey             TEXT NOT NULL,
  td_pubkey          TEXT NOT NULL,
  info_json          TEXT NOT NULL,
  tpm_intermediates  TEXT NOT NULL,
  recorded_at        INTEGER NOT NULL,
  PRIMARY KEY (hotkey, td_pubkey)
)"""

    @classmethod
    def _additive_present(cls, conn: sqlite3.Connection) -> bool:
        for table, column, _ in cls._ADDITIVE:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                return False
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return (
            "offer_holds" in tables and "model_checks" in tables and "relay_attestations" in tables
        )

    @classmethod
    def _add_additive(cls, conn: sqlite3.Connection) -> None:
        for table, column, kind in cls._ADDITIVE:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        conn.execute(cls._HOLDS_TABLE)
        conn.execute(cls._MODEL_CHECKS_TABLE)
        conn.execute(cls._RELAY_ATTESTATIONS_TABLE)

    def record_relay_attestation(
        self,
        hotkey: str,
        td_pubkey: str,
        info: Mapping[str, Any],
        tpm_intermediates: Sequence[str],
        now: int,
    ) -> None:
        """Keep the document a relay key passed attestation with (the newest replaces it)."""
        with self._txn() as c:
            c.execute(
                "INSERT INTO relay_attestations (hotkey, td_pubkey, info_json, tpm_intermediates, "
                "recorded_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(hotkey, td_pubkey) DO UPDATE SET "
                "info_json = excluded.info_json, tpm_intermediates = excluded.tpm_intermediates, "
                "recorded_at = excluded.recorded_at",
                (
                    hotkey,
                    td_pubkey,
                    json.dumps(dict(info), sort_keys=True),
                    json.dumps(list(tpm_intermediates)),
                    now,
                ),
            )

    def relay_attestations(
        self, pairs: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """(hotkey, TD key) -> {"attestation_info", "tpm_intermediates"} for those stored."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        with self._txn() as c:
            for hotkey, td in set(pairs):
                r = c.execute(
                    "SELECT info_json, tpm_intermediates FROM relay_attestations "
                    "WHERE hotkey = ? AND td_pubkey = ?",
                    (hotkey, td),
                ).fetchone()
                if r is not None:
                    out[(hotkey, td)] = {
                        "attestation_info": json.loads(r["info_json"]),
                        "tpm_intermediates": json.loads(r["tpm_intermediates"]),
                    }
        return out

    def model_checks(self, worker_id: str) -> dict[tuple[str, str], dict[str, Any]]:
        """``(provider, product id) -> its model check row`` for a worker."""
        with self._txn() as c:
            rows = c.execute(
                "SELECT * FROM model_checks WHERE worker_id = ?", (worker_id,)
            ).fetchall()
        return {(r["provider"], r["product_id"]): dict(r) for r in rows}

    def record_model_check(
        self,
        worker_id: str,
        provider: str,
        product_id: str,
        *,
        state: str,
        reason: str,
        ok_streak: int,
        fail_streak: int,
        now: int,
    ) -> None:
        with self._txn() as c:
            c.execute(
                "INSERT INTO model_checks (worker_id, provider, product_id, state, reason, "
                "ok_streak, fail_streak, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (worker_id, provider, product_id) DO UPDATE SET "
                "state = excluded.state, reason = excluded.reason, "
                "ok_streak = excluded.ok_streak, fail_streak = excluded.fail_streak, "
                "checked_at = excluded.checked_at",
                (worker_id, provider, product_id, state, reason[:200], ok_streak, fail_streak, now),
            )

    def hold_offer(
        self, worker_id: str, provider: str, product_id: str, reason: str, now: int, hold_s: int
    ) -> None:
        """Hold one (provider, model) offer of a worker out of the snapshot until
        ``now + hold_s``: only that offer, never the worker's other models or providers."""
        with self._txn() as c:
            c.execute(
                "INSERT INTO offer_holds (worker_id, provider, product_id, reason, held_at, until) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (worker_id, provider, product_id) DO "
                "UPDATE SET reason = excluded.reason, held_at = excluded.held_at, "
                "until = excluded.until",
                (worker_id, provider, product_id, reason[:400], now, now + hold_s),
            )

    def offer_holds(self, now: int, worker_id: str | None = None) -> list[dict[str, Any]]:
        """Holds still in force (``until`` after ``now``)."""
        sql = "SELECT * FROM offer_holds WHERE until > ?"
        args: list[Any] = [now]
        if worker_id is not None:
            sql += " AND worker_id = ?"
            args.append(worker_id)
        with self._txn() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def set_logging(self, worker_id: str, logging_rows: Mapping[str, Mapping[str, Any]]) -> None:
        """Record each provider's logging state as the relay's attestation document gave it
        (``attestation_info`` ``providers[].logging``)."""
        with self._txn() as c:
            for provider, row in logging_rows.items():
                c.execute(
                    "UPDATE worker_providers SET logging = ? WHERE worker_id = ? AND provider = ?",
                    (json.dumps(dict(row), sort_keys=True, default=str), worker_id, provider),
                )

    def worker(self, worker_id: str) -> WorkerRow | None:
        rows = self._read(f"{_WORKER_SELECT} WHERE w.worker_id = ?", (worker_id,))
        return _worker(rows[0]) if rows else None

    def workers(self, hotkey: str | None = None) -> list[WorkerRow]:
        if hotkey is None:
            rows = self._read(f"{_WORKER_SELECT} ORDER BY w.worker_id")
        else:
            rows = self._read(
                f"{_WORKER_SELECT} WHERE w.hotkey = ? ORDER BY w.worker_id", (hotkey,)
            )
        return [_worker(r) for r in rows]

    def providers(self, worker_id: str) -> list[ProviderRow]:
        rows = self._read(
            "SELECT * FROM worker_providers WHERE worker_id = ? ORDER BY provider", (worker_id,)
        )
        return [_provider(r) for r in rows]

    def attested_twin(self, worker_id: str, td_pubkey: str) -> str | None:
        """Another worker that holds a verified attestation for the same TD key, if any."""
        rows = self._read(
            "SELECT worker_id FROM workers WHERE td_pubkey = ? AND worker_id != ? "
            "AND attest_state = 'ok' ORDER BY worker_id LIMIT 1",
            (td_pubkey, worker_id),
        )
        return rows[0]["worker_id"] if rows else None

    def node_secret(self, worker_id: str) -> NodeSecret:
        """The one way a node secret leaves the store. Never log the result."""
        rows = self._read(
            "SELECT s.secret FROM node_secrets s JOIN workers w ON w.node_secret_ref = s.ref "
            "WHERE w.worker_id = ?",
            (worker_id,),
        )
        if not rows:
            raise StoreError(f"no node secret for worker {worker_id}")
        return NodeSecret(rows[0]["secret"])

    @staticmethod
    def _keys_match(c: sqlite3.Connection, worker_id: str, td_pubkey: str, tls_spki: str) -> bool:
        """Inside a write transaction: the worker still holds the keys a check was made
        against. A verdict is about those keys only."""
        row = c.execute(
            "SELECT td_pubkey, tls_spki_sha256 FROM workers WHERE worker_id = ?", (worker_id,)
        ).fetchone()
        return (
            row is not None
            and hmac.compare_digest(row["td_pubkey"], td_pubkey)
            and hmac.compare_digest(row["tls_spki_sha256"], tls_spki)
        )

    def record_attestation(
        self,
        worker_id: str,
        *,
        td_pubkey: str,
        tls_spki_sha256: str,
        ok: bool,
        reason: str,
        now: int,
        measurement: str = "",
        compose_hash: str = "",
        relay_version: str = "",
    ) -> bool:
        """A verdict. Success refreshes ``attested_at``. Failure marks the worker failed
        and puts its health back on probation, so that after it attests again it still
        has to pass M checks before it serves.

        ``td_pubkey`` and ``tls_spki_sha256`` are the keys the check was made against.
        The verdict is applied only if the worker still holds exactly those keys: a
        re-registration with a new key may have committed while the check ran, and a
        verdict on the old key must not mark the new one attested. A discarded verdict
        leaves the worker as the re-registration left it (unattested). Returns whether
        the verdict was applied."""
        with self._txn() as c:
            if not self._keys_match(c, worker_id, td_pubkey, tls_spki_sha256):
                return False
            if ok:
                c.execute(
                    "UPDATE workers SET attest_state = 'ok', attest_reason = '', "
                    "attested_at = ?, attest_checked_at = ?, measurement = ?, compose_hash = ?, "
                    "relay_version = ? WHERE worker_id = ?",
                    (now, now, measurement, compose_hash, relay_version[:64], worker_id),
                )
            else:
                c.execute(
                    "UPDATE workers SET attest_state = 'failed', attest_reason = ?, "
                    "attest_checked_at = ?, health_state = 'probation', ok_streak = 0, "
                    "fail_streak = 0 WHERE worker_id = ?",
                    (reason[:200], now, worker_id),
                )
                c.execute(
                    "UPDATE worker_providers SET cap_state = 'probation', ok_streak = 0, "
                    "fail_streak = 0 WHERE worker_id = ?",
                    (worker_id,),
                )
        return True

    def note_attestation_unjudged(
        self, worker_id: str, now: int, *, td_pubkey: str, tls_spki_sha256: str
    ) -> bool:
        """The verifier could not judge (its own infrastructure was down). Nothing about
        the worker changes; ``attested_at`` keeps ageing, so a long outage still ends in
        the worker dropping out. Applied only for the keys that were checked."""
        with self._txn() as c:
            if not self._keys_match(c, worker_id, td_pubkey, tls_spki_sha256):
                return False
            c.execute(
                "UPDATE workers SET attest_checked_at = ? WHERE worker_id = ?", (now, worker_id)
            )
        return True

    def record_health(
        self,
        worker_id: str,
        *,
        td_pubkey: str,
        tls_spki_sha256: str,
        state: str,
        reason: str,
        ok_streak: int,
        fail_streak: int,
        ok: bool,
        now: int,
    ) -> bool:
        """A health check's verdict, applied only if the worker still holds the keys the
        check was made against (see ``record_attestation``). Returns whether it was."""
        col = "rel_ok" if ok else "rel_fail"
        with self._txn() as c:
            if not self._keys_match(c, worker_id, td_pubkey, tls_spki_sha256):
                return False
            c.execute(
                f"UPDATE workers SET health_state = ?, health_reason = ?, ok_streak = ?, "
                f"fail_streak = ?, health_checked_at = ?, {col} = {col} + 1 WHERE worker_id = ?",
                (state, reason[:200], ok_streak, fail_streak, now, worker_id),
            )
        return True

    def record_capability(
        self,
        worker_id: str,
        provider: str,
        *,
        td_pubkey: str,
        tls_spki_sha256: str,
        state: str,
        reason: str,
        ok_streak: int,
        fail_streak: int,
        ok: bool,
        now: int,
        model: str = "",
    ) -> bool:
        """A capability check's verdict, applied only if the worker still holds the keys
        the check was made against (see ``record_attestation``). Returns whether it was.
        ``model``: the upstream model the check asked for, shown in the miner's status."""
        col = "rel_ok" if ok else "rel_fail"
        with self._txn() as c:
            if not self._keys_match(c, worker_id, td_pubkey, tls_spki_sha256):
                return False
            c.execute(
                "UPDATE worker_providers SET cap_state = ?, cap_reason = ?, ok_streak = ?, "
                "fail_streak = ?, checked_at = ?, next_slot = next_slot + 1, check_model = ? "
                "WHERE worker_id = ? AND provider = ?",
                (
                    state,
                    reason[:200],
                    ok_streak,
                    fail_streak,
                    now,
                    model[:200],
                    worker_id,
                    provider,
                ),
            )
            c.execute(f"UPDATE workers SET {col} = {col} + 1 WHERE worker_id = ?", (worker_id,))
        return True

    def record_served(self, worker_id: str, ok: bool) -> None:
        """A served request's outcome, reported by the serving side. A served one ends a
        run of stream cuts."""
        col = "rel_ok" if ok else "rel_fail"
        reset = ", cut_streak = 0" if ok else ""
        with self._txn() as c:
            c.execute(
                f"UPDATE workers SET {col} = {col} + 1{reset} WHERE worker_id = ?", (worker_id,)
            )

    def suspend_health(self, worker_id: str, reason: str, now: int) -> bool:
        """Suspend a worker as failed health checks would (it serves again after passing
        ``restore_threshold`` checks), with ``reason`` for the miner. Returns whether it
        was not suspended already."""
        with self._txn() as c:
            row = c.execute(
                "SELECT health_state FROM workers WHERE worker_id = ?", (worker_id,)
            ).fetchone()
            if row is None:
                return False
            c.execute(
                "UPDATE workers SET health_state = ?, health_reason = ?, ok_streak = 0, "
                "health_checked_at = ? WHERE worker_id = ?",
                (SUSPENDED, reason[:200], now, worker_id),
            )
            return row["health_state"] != SUSPENDED

    def record_stream_cut(self, worker_id: str, now: int, reason: str = "relay_cut") -> bool:
        """A request whose relay cut the stream on a verdict route and said so (journal
        policy ``relay_cut``; never a break or a timeout), or that delivered content with an
        explicit zero usage report (``supplier_zero_with_content``; ``reason`` names which,
        and is the suspension's reason). ``STREAM_CUT_SUSPEND`` of them in a
        row (no served request between) suspend the worker as a failed health check would:
        it is not served until it passes ``restore_threshold`` checks again, and the run
        starts over. Returns whether this cut suspended it."""
        with self._txn() as c:
            row = c.execute(
                "SELECT cut_streak, health_state FROM workers WHERE worker_id = ?", (worker_id,)
            ).fetchone()
            if row is None:
                return False
            streak = int(row["cut_streak"] or 0) + 1
            if streak < STREAM_CUT_SUSPEND:
                c.execute(
                    "UPDATE workers SET cut_streak = ? WHERE worker_id = ?", (streak, worker_id)
                )
                return False
            c.execute(
                "UPDATE workers SET cut_streak = 0, health_state = ?, health_reason = ?, "
                "ok_streak = 0, health_checked_at = ? WHERE worker_id = ?",
                (SUSPENDED, reason[:200], now, worker_id),
            )
            return row["health_state"] != SUSPENDED

    def set_hotkey_suspended(
        self, hotkey: str, suspended: bool, note: str = "", *, now: int | None = None
    ) -> int:
        """The operator's switch, on the HOTKEY: it covers every worker the hotkey has and
        every worker it registers later, until lifted. Lifting it puts each of the
        hotkey's workers back on probation. Returns the number of workers it covers now.
        Raises ``StoreError`` for a hotkey the registry does not know."""
        with self._txn() as c:
            if c.execute("SELECT 1 FROM miners WHERE hotkey = ?", (hotkey,)).fetchone() is None:
                raise StoreError("unknown hotkey")
            if suspended:
                c.execute(
                    "UPDATE miners SET admin_suspended = 1, admin_note = ?, "
                    "admin_suspended_at = ? WHERE hotkey = ?",
                    (note[:200], int(time.time()) if now is None else now, hotkey),
                )
            else:
                c.execute(
                    "UPDATE miners SET admin_suspended = 0, admin_note = '', "
                    "admin_suspended_at = NULL WHERE hotkey = ?",
                    (hotkey,),
                )
                c.execute(
                    "UPDATE workers SET health_state = 'probation', ok_streak = 0, "
                    "fail_streak = 0 WHERE hotkey = ?",
                    (hotkey,),
                )
            return c.execute("SELECT COUNT(*) FROM workers WHERE hotkey = ?", (hotkey,)).fetchone()[
                0
            ]

    # ------------------------------------------------------------------ offers

    def offer(self, hotkey: str, provider: str, model: str) -> OfferRow | None:
        rows = self._read(
            "SELECT * FROM offers WHERE hotkey = ? AND provider = ? AND model = ?",
            (hotkey, provider, model),
        )
        return _offer(rows[0]) if rows else None

    def offers(self, hotkey: str | None = None) -> list[OfferRow]:
        if hotkey is None:
            rows = self._read("SELECT * FROM offers ORDER BY hotkey, provider, model")
        else:
            rows = self._read(
                "SELECT * FROM offers WHERE hotkey = ? ORDER BY provider, model", (hotkey,)
            )
        return [_offer(r) for r in rows]

    def apply_offer(
        self,
        hotkey: str,
        provider: str,
        model: str,
        *,
        digest: str,
        signed_ts: int,
        now: int,
        decide: Callable[[OfferRow | None], OfferRow],
    ) -> OfferRow:
        """Read the current offer, let ``decide`` (a pure rule from ``offers.py``) produce
        the next one, and write it, all in one transaction with the replay guard."""
        with self._txn() as c:
            row = c.execute(
                "SELECT * FROM offers WHERE hotkey = ? AND provider = ? AND model = ?",
                (hotkey, provider, model),
            ).fetchone()
            current = _offer(row) if row is not None else None
            if current is not None and signed_ts <= current.signed_ts:
                if c.execute("SELECT 1 FROM signed_writes WHERE digest = ?", (digest,)).fetchone():
                    raise Replay("offer")
                raise StaleWrite("offer")
            self._accept_signed(c, digest, hotkey, "offer", signed_ts, now)
            new = decide(current)
            c.execute(
                "INSERT INTO offers(hotkey, provider, model, discount_bp, active_from, "
                "pending_discount_bp, pending_active_at, withdrawn_at, signed_ts, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(hotkey, provider, model) DO UPDATE SET "
                "discount_bp = excluded.discount_bp, active_from = excluded.active_from, "
                "pending_discount_bp = excluded.pending_discount_bp, "
                "pending_active_at = excluded.pending_active_at, "
                "withdrawn_at = excluded.withdrawn_at, signed_ts = excluded.signed_ts, "
                "updated_at = excluded.updated_at",
                (
                    hotkey,
                    provider,
                    model,
                    new.discount_bp,
                    new.active_from,
                    new.pending_discount_bp,
                    new.pending_active_at,
                    new.withdrawn_at,
                    signed_ts,
                    now,
                ),
            )
        return new

    def activate_due_offers(self, now: int) -> list[ActivatedIncrease]:
        """Promote every pending price increase whose time has come, and zero the
        reliability counters of the hotkey's workers that serve that provider."""
        out: list[ActivatedIncrease] = []
        with self._txn() as c:
            due = c.execute(
                "SELECT * FROM offers WHERE pending_active_at IS NOT NULL AND "
                "pending_active_at <= ? ORDER BY hotkey, provider, model",
                (now,),
            ).fetchall()
            for row in due:
                o = _offer(row)
                c.execute(
                    "UPDATE offers SET discount_bp = ?, active_from = ?, "
                    "pending_discount_bp = NULL, pending_active_at = NULL, withdrawn_at = NULL, "
                    "updated_at = ? "
                    "WHERE hotkey = ? AND provider = ? AND model = ?",
                    (
                        o.pending_discount_bp,
                        o.pending_active_at,
                        now,
                        o.hotkey,
                        o.provider,
                        o.model,
                    ),
                )
                wids = [
                    r["worker_id"]
                    for r in c.execute(
                        "SELECT w.worker_id FROM workers w JOIN worker_providers p "
                        "ON p.worker_id = w.worker_id WHERE w.hotkey = ? AND p.provider = ? "
                        "ORDER BY w.worker_id",
                        (o.hotkey, o.provider),
                    )
                ]
                for wid in wids:
                    c.execute(
                        "UPDATE workers SET rel_ok = 0, rel_fail = 0, rel_since = ? "
                        "WHERE worker_id = ?",
                        (now, wid),
                    )
                out.append(
                    ActivatedIncrease(
                        o.hotkey, o.provider, o.model, int(o.pending_discount_bp or 0), tuple(wids)
                    )
                )
        return out


def _miner(r: sqlite3.Row) -> MinerRow:
    return MinerRow(
        hotkey=r["hotkey"],
        invited=bool(r["invited"]),
        accepted_terms_version=r["accepted_terms_version"],
        uid=r["uid"],
        chain_block=r["chain_block"],
        chain_checked_at=r["chain_checked_at"],
        admin_suspended=bool(r["admin_suspended"]),
        admin_note=r["admin_note"],
        admin_suspended_at=r["admin_suspended_at"],
    )


def _provider(r: sqlite3.Row) -> ProviderRow:
    return ProviderRow(
        worker_id=r["worker_id"],
        provider=r["provider"],
        slots=tuple(json.loads(r["slots"])),
        cap_state=r["cap_state"],
        cap_reason=r["cap_reason"],
        ok_streak=r["ok_streak"],
        fail_streak=r["fail_streak"],
        checked_at=r["checked_at"],
        next_slot=r["next_slot"],
        target=_json_or_none(r["target"]) if "target" in r.keys() else None,
        logging=_json_or_none(r["logging"]) if "logging" in r.keys() else None,
        check_model=(r["check_model"] or "") if "check_model" in r.keys() else "",
    )


def _json_or_none(text: Any) -> Mapping[str, Any] | None:
    if not text:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _worker(r: sqlite3.Row) -> WorkerRow:
    return WorkerRow(
        worker_id=r["worker_id"],
        hotkey=r["hotkey"],
        endpoint=r["endpoint"],
        td_pubkey=r["td_pubkey"],
        tls_spki_sha256=r["tls_spki_sha256"],
        registered_ts=r["registered_ts"],
        registered_at=r["registered_at"],
        attest_state=r["attest_state"],
        attest_reason=r["attest_reason"],
        attested_at=r["attested_at"],
        attest_checked_at=r["attest_checked_at"],
        measurement=r["measurement"],
        compose_hash=r["compose_hash"],
        relay_version=r["relay_version"],
        health_state=r["health_state"],
        health_reason=r["health_reason"],
        ok_streak=r["ok_streak"],
        fail_streak=r["fail_streak"],
        health_checked_at=r["health_checked_at"],
        # The operator suspends hotkeys, not workers: these come from the worker's miner.
        admin_suspended=bool(r["op_suspended"]),
        admin_note=r["op_note"],
        rel_ok=r["rel_ok"],
        rel_fail=r["rel_fail"],
        rel_since=r["rel_since"],
    )


def _offer(r: sqlite3.Row) -> OfferRow:
    return OfferRow(
        hotkey=r["hotkey"],
        provider=r["provider"],
        model=r["model"],
        discount_bp=r["discount_bp"],
        active_from=r["active_from"],
        pending_discount_bp=r["pending_discount_bp"],
        pending_active_at=r["pending_active_at"],
        withdrawn_at=r["withdrawn_at"],
        signed_ts=r["signed_ts"],
        updated_at=r["updated_at"],
    )
