"""The journal's state machine, what it stores, and what it refuses."""

from __future__ import annotations

import dataclasses
import inspect
import sqlite3
import stat
import threading

import pytest

from fugal_gateway.contracts.money import MoneyError, Usage
from fugal_gateway.contracts.types import Charge, Cost, CostSource, Journal, JournalState
from fugal_gateway.ledger import JournalBusy, JournalError, SqliteJournal, UnknownRequest
from fugal_gateway.ledger import journal as journal_module

from .helpers import (
    BILL_MICRO,
    BILL_PICO,
    COST_MICRO,
    COST_PICO,
    KINDS,
    MINER_HOTKEY,
    RETAIL,
    USAGE,
    USER,
    amounts,
    make_open,
    new_id,
)


def opened(journal, kind="paid") -> str:
    row = make_open(kind=kind)
    journal.open(row)
    return row.request_id


def to_state(journal, state: str, kind="paid") -> str:
    """A fresh row driven to `state` by legal transitions."""
    rid = opened(journal, kind)
    if state == "abandoned":
        journal.abandon(rid, "upstream failed before any byte")
    if state in ("usage_known", "settled", "rejected"):
        journal.usage_known(rid, *amounts(kind))
    if state == "settled":
        journal.settled(rid, 5_000_000)
    if state == "rejected":
        journal.rejected(rid, "account deleted")
    assert journal.get(rid)["state"] == state
    return rid


# ------------------------------------------------------------------------- the file


def test_wal_and_synchronous_full(journal, db_path):
    assert journal._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert journal._conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


def test_every_connection_sets_synchronous_full(db_path, journal):
    # synchronous is per connection, not stored in the file: a second opener must set it too.
    with SqliteJournal(db_path) as other:
        assert other._conn.execute("PRAGMA synchronous").fetchone()[0] == 2


def test_implements_the_frozen_protocol():
    for name, member in inspect.getmembers(Journal, inspect.isfunction):
        if name.startswith("_"):
            continue
        want = inspect.signature(member).parameters
        got = inspect.signature(getattr(SqliteJournal, name)).parameters
        assert list(want) == list(got)[: len(want)], name
        extra = [p for n, p in got.items() if n not in want]
        assert all(p.default is not inspect.Parameter.empty for p in extra), name


def test_no_column_could_hold_a_body(journal):
    for table in ("requests", "anomalies"):
        cols = [r[1] for r in journal._conn.execute(f"PRAGMA table_info({table})")]
        assert cols
        for word in ("body", "message", "content", "prompt", "text", "answer", "payload"):
            assert not [c for c in cols if word in c], (table, word)


def test_refuses_a_file_from_another_schema_version(tmp_path):
    path = tmp_path / "old.sqlite"
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version=99")
    db.close()
    with pytest.raises(JournalError, match="version 99"):
        SqliteJournal(path)


def test_two_openers_of_a_new_file_do_not_race(tmp_path):
    path, made, errors = tmp_path / "new.sqlite", [], []
    start = threading.Barrier(6)

    def opener():
        try:
            start.wait()
            made.append(SqliteJournal(path))
        except Exception as e:  # pragma: no cover - the assertion below reports it
            errors.append(e)

    threads = [threading.Thread(target=opener) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and len(made) == 6
    rid = opened(made[0])
    assert made[5].get(rid)["state"] == "open"
    [j.close() for j in made]


def test_closed_or_forked_journal_refuses(journal):
    rid = opened(journal)
    journal._pid += 1  # what a forked child would see
    with pytest.raises(JournalError, match="another process"):
        journal.get(rid)
    journal._pid -= 1
    journal.close()
    with pytest.raises(JournalError, match="closed"):
        journal.get(rid)


# ------------------------------------------------------------------- what is stored


@pytest.mark.parametrize("kind", KINDS)
def test_a_settled_row_holds_everything_an_audit_needs(journal, clock, kind):
    row = make_open(kind=kind)
    rid = row.request_id
    journal.open(row)
    t_open = clock.ms
    clock.advance(2)
    usage, cost, charge = amounts(kind)
    journal.usage_known(rid, usage, cost, charge)
    clock.advance(1)
    journal.settled(rid, 4_999_000)
    got = journal.get(rid)

    assert got["request_id"] == rid and got["state"] == "settled"
    assert got["opened_at_ms"] == t_open
    assert got["usage_known_at_ms"] == t_open + 2000
    assert got["settled_at_ms"] == t_open + 3000
    assert got["deadline_at_ms"] == t_open + 3_600_000
    assert got["abandoned_at_ms"] is None and got["rejected_at_ms"] is None
    assert (got["principal_id"], got["principal_kind"]) == (USER, "api_key")
    assert (got["principal_key_id"], got["principal_tier"]) == ("key-1", "all")
    assert got["product_id"] == "vendor/model-a"
    assert got["route_id"] == row.route.route_id
    assert got["supplier_id"] == row.route.supplier_id
    assert got["supplier_class"] == ("miner" if kind == "miner" else "aggregator")
    assert got["upstream_model"] == "vendor/model-a"
    assert got["entry_id"] == row.entry_id
    assert got["miner_hotkey"] == (MINER_HOTKEY if kind == "miner" else None)
    assert got["worker_id"] == ("worker-1" if kind == "miner" else None)
    assert got["pay_tier"] == ("free" if kind == "free" else "paid")
    assert (got["retail_row_id"], got["retail_sha256"]) == (RETAIL.row_id, RETAIL.sha256)
    assert got["retail_in_pico"] == RETAIL.in_pico and got["retail_out_pico"] == RETAIL.out_pico
    assert got["retail_cached_in_pico"] == RETAIL.cached_in_pico
    assert (got["input_tokens"], got["output_tokens"], got["cached_tokens"]) == (1200, 340, 200)
    assert got["cost_pico"] == COST_PICO and got["cost_source"] == cost.source.value
    assert got["bill_pico"] == charge.bill_pico
    assert got["miner_earn_pico"] == (COST_PICO if kind == "miner" else 0)
    assert got["pricing_policy"] == charge.policy and got["estimated"] is False
    assert got["cost_micro"] == COST_MICRO
    assert got["bill_micro"] == (0 if kind == "free" else BILL_MICRO)
    assert got["balance_micro"] == 4_999_000
    assert got["epoch_index"] is None


def test_estimated_flag_and_source_are_kept(journal):
    rid = opened(journal)
    journal.usage_known(
        rid,
        USAGE,
        Cost(COST_PICO, CostSource.ESTIMATED),
        Charge(COST_PICO, BILL_PICO, policy="legacy_margin", estimated=True),
    )
    got = journal.get(rid)
    assert got["estimated"] is True and got["cost_source"] == "estimated"


def test_request_id_must_be_a_canonical_ulid(journal):
    good = new_id()
    for bad in ("", "not-a-ulid", good.lower(), good[:-1], 7):
        with pytest.raises(ValueError):
            journal.open(dataclasses.replace(make_open(), request_id=bad))
    assert journal.counts()["open"] == 0


def test_a_negative_balance_is_recorded_as_reported(journal):
    rid = to_state(journal, "usage_known")
    journal.settled(rid, -12)
    assert journal.get(rid)["balance_micro"] == -12


# ------------------------------------------------------------ repeats are no-ops


def test_open_twice_keeps_the_first(journal, clock):
    first = make_open(kind="paid")
    journal.open(first)
    before = journal.get(first.request_id)
    clock.advance(50)
    journal.open(first)
    journal.open(make_open(request_id=first.request_id, kind="miner", user="someone-else"))
    assert journal.get(first.request_id) == before


def test_usage_known_twice_keeps_the_first_amounts(journal, clock):
    rid = opened(journal)
    journal.usage_known(rid, *amounts())
    before = journal.get(rid)
    clock.advance(5)
    journal.usage_known(rid, *amounts())  # an exact repeat: nothing at all
    assert journal.get(rid) == before and journal.anomalies() == []

    journal.usage_known(rid, *amounts(cost_pico=1, bill_pico=2))  # a different story
    assert journal.get(rid) == before
    (anomaly,) = journal.anomalies()
    assert anomaly["kind"] == "usage_differs_on_repeat"
    assert (anomaly["cost_pico"], anomaly["bill_pico"]) == (1, 2)
    journal.usage_known(rid, *amounts(cost_pico=1, bill_pico=2))
    assert len(journal.anomalies()) == 1


def test_settled_twice_keeps_the_first_balance(journal, clock):
    rid = to_state(journal, "settled")
    before = journal.get(rid)
    clock.advance(9)
    journal.settled(rid, 1)
    assert journal.get(rid) == before


def test_abandon_twice_keeps_the_first_reason(journal, clock):
    rid = to_state(journal, "abandoned")
    before = journal.get(rid)
    clock.advance(9)
    journal.abandon(rid, "another reason")
    assert journal.get(rid) == before
    assert before["abandon_reason"] == "upstream failed before any byte"


def test_rejected_twice_keeps_the_first_reason(journal, clock):
    rid = to_state(journal, "rejected")
    before = journal.get(rid)
    clock.advance(9)
    journal.rejected(rid, "another reason")
    assert journal.get(rid) == before
    assert before["rejected_reason"] == "account deleted"


def test_long_reasons_are_cut(journal):
    rid = opened(journal)
    journal.abandon(rid, "x" * 5000)
    assert len(journal.get(rid)["abandon_reason"]) == 200


# --------------------------------------------------- nothing moves backwards


TRANSITIONS = {
    "usage_known": lambda j, rid: j.usage_known(rid, *amounts(cost_pico=7, bill_pico=9)),
    "settled": lambda j, rid: j.settled(rid, 123),
    "abandon": lambda j, rid: j.abandon(rid, "late"),
    "rejected": lambda j, rid: j.rejected(rid, "late"),
}
# (state the row is in, transition called) -> the state it must be in afterwards.
ALLOWED = {
    ("open", "usage_known"): "usage_known",
    ("open", "abandon"): "abandoned",
    ("usage_known", "settled"): "settled",
    ("usage_known", "rejected"): "rejected",
}


@pytest.mark.parametrize("state", [s.value for s in JournalState])
@pytest.mark.parametrize("transition", list(TRANSITIONS))
def test_every_transition_from_every_state(journal, clock, state, transition):
    rid = to_state(journal, state)
    before = journal.get(rid)
    clock.advance(3)
    TRANSITIONS[transition](journal, rid)  # never raises
    after = journal.get(rid)
    want = ALLOWED.get((state, transition))
    if want is None:
        assert after == before, "a refused or repeated transition must change nothing"
    else:
        assert after["state"] == want


def test_rejected_only_from_usage_known_and_keeps_the_amounts(journal, clock):
    for state in ("open", "abandoned", "settled"):
        rid = to_state(journal, state)
        before = journal.get(rid)
        journal.rejected(rid, "no")
        assert journal.get(rid) == before

    rid = to_state(journal, "usage_known", kind="miner")
    clock.advance(4)
    journal.rejected(rid, "account deleted")
    got = journal.get(rid)
    assert got["state"] == "rejected" and got["rejected_reason"] == "account deleted"
    assert got["rejected_at_ms"] == clock.ms
    assert (got["cost_pico"], got["bill_pico"], got["miner_earn_pico"]) == (
        COST_PICO,
        BILL_PICO,
        COST_PICO,
    )
    assert (got["bill_micro"], got["cost_micro"]) == (BILL_MICRO, COST_MICRO)
    assert got["settled_at_ms"] is None and got["balance_micro"] is None


def test_usage_after_abandon_is_refused_but_not_forgotten(journal):
    rid = to_state(journal, "abandoned")
    journal.usage_known(rid, *amounts())
    got = journal.get(rid)
    assert got["state"] == "abandoned" and got["cost_pico"] is None
    (anomaly,) = journal.anomalies()
    assert anomaly["kind"] == "usage_after_abandon" and anomaly["request_id"] == rid
    assert (anomaly["cost_pico"], anomaly["bill_pico"]) == (COST_PICO, BILL_PICO)
    assert journal.counts()["anomalies"] == 1
    assert journal.unsettled(0) == []


@pytest.mark.parametrize("transition", list(TRANSITIONS))
def test_a_request_never_opened_is_an_error_not_a_repeat(journal, transition):
    rid = new_id()
    with pytest.raises(UnknownRequest):
        TRANSITIONS[transition](journal, rid)
    assert journal.get(rid) is None


# ----------------------------------------------------------------- money rules


NOT_AMOUNTS = [1.0, 1.5, float("nan"), True, "12", None, -1, 2**63]


@pytest.mark.parametrize(
    "field,bad",
    [
        (field, bad)
        for field in ("cost", "bill", "earn", "balance")
        for bad in NOT_AMOUNTS
        # A negative balance is legal (reported, not computed); it has its own test above.
        if not (field == "balance" and bad == -1)
    ],
)
def test_no_float_or_other_non_amount_is_accepted(journal, field, bad):
    if field == "balance":
        rid = to_state(journal, "usage_known")
        with pytest.raises(MoneyError):
            journal.settled(rid, bad)
        assert journal.get(rid)["state"] == "usage_known"
        return
    rid = opened(journal, "miner")
    cost = Cost(bad if field == "cost" else COST_PICO, CostSource.PRICED)
    charge = Charge(
        cost_pico=cost.pico,
        bill_pico=bad if field == "bill" else BILL_PICO,
        miner_earn_pico=bad if field == "earn" else COST_PICO,
        policy="market",
    )
    with pytest.raises(MoneyError):
        journal.usage_known(rid, USAGE, cost, charge)
    got = journal.get(rid)
    assert got["state"] == "open" and got["cost_pico"] is None


def test_float_token_counts_never_reach_the_journal(journal):
    rid = opened(journal)
    with pytest.raises(MoneyError):
        Usage(input_tokens=1.5)  # the frozen type refuses it first
    forged = object.__new__(Usage)
    object.__setattr__(forged, "input_tokens", 10.0)
    object.__setattr__(forged, "output_tokens", 1)
    object.__setattr__(forged, "cached_tokens", 0)
    _, cost, charge = amounts()
    with pytest.raises(MoneyError):
        journal.usage_known(rid, forged, cost, charge)
    assert journal.get(rid)["state"] == "open"


def test_the_file_itself_refuses_a_real_in_an_amount_column(journal, db_path):
    rid = opened(journal)
    raw = sqlite3.connect(db_path)
    with pytest.raises(sqlite3.Error):
        raw.execute("UPDATE requests SET cost_pico = 1.5 WHERE request_id = ?", (rid,))
    raw.close()


def test_cost_and_charge_must_agree(journal):
    rid = opened(journal)
    with pytest.raises(JournalError, match="disagree"):
        journal.usage_known(
            rid, USAGE, Cost(100, CostSource.REPORTED), Charge(cost_pico=101, bill_pico=200)
        )
    assert journal.get(rid)["state"] == "open"


def test_free_tier_rows_carry_no_bill(journal):
    rid = opened(journal, "free")
    with pytest.raises(JournalError, match="free-tier"):
        journal.usage_known(rid, *amounts("paid"))
    assert journal.get(rid)["state"] == "open"
    journal.usage_known(rid, *amounts("free"))
    assert journal.get(rid)["bill_pico"] == 0


def test_a_miner_earning_needs_a_miner_route(journal):
    rid = opened(journal, "paid")
    with pytest.raises(JournalError, match="miner"):
        journal.usage_known(rid, *amounts("miner"))
    assert journal.get(rid)["state"] == "open"


# ----------------------------------------- the same rules, enforced by the file


@pytest.mark.parametrize(
    "state,sql",
    [
        ("settled", "UPDATE requests SET state = 'usage_known' WHERE request_id = ?"),
        ("settled", "UPDATE requests SET state = 'open' WHERE request_id = ?"),
        ("settled", "UPDATE requests SET state = 'rejected' WHERE request_id = ?"),
        ("rejected", "UPDATE requests SET state = 'usage_known' WHERE request_id = ?"),
        ("rejected", "UPDATE requests SET rejected_reason = 'x' WHERE request_id = ?"),
        ("abandoned", "UPDATE requests SET state = 'open' WHERE request_id = ?"),
        ("usage_known", "UPDATE requests SET state = 'abandoned' WHERE request_id = ?"),
        ("usage_known", "UPDATE requests SET state = 'open' WHERE request_id = ?"),
        ("open", "UPDATE requests SET state = 'settled' WHERE request_id = ?"),
        ("open", "UPDATE requests SET state = 'rejected' WHERE request_id = ?"),
        ("usage_known", "UPDATE requests SET bill_pico = 0 WHERE request_id = ?"),
        ("settled", "UPDATE requests SET cost_pico = 1 WHERE request_id = ?"),
        ("settled", "UPDATE requests SET miner_earn_pico = 10 WHERE request_id = ?"),
        ("settled", "UPDATE requests SET balance_micro = 10 WHERE request_id = ?"),
        ("settled", "UPDATE requests SET bill_micro = 0 WHERE request_id = ?"),
        ("open", "UPDATE requests SET principal_id = 'x' WHERE request_id = ?"),
        ("open", "UPDATE requests SET pay_tier = 'free' WHERE request_id = ?"),
        ("open", "UPDATE requests SET deadline_at_ms = 0 WHERE request_id = ?"),
        ("open", "UPDATE requests SET epoch_index = 3 WHERE request_id = ?"),
        ("settled", "DELETE FROM requests WHERE request_id = ?"),
        ("open", "DELETE FROM requests WHERE request_id = ?"),
    ],
)
def test_raw_sql_cannot_break_the_rules(journal, db_path, state, sql):
    rid = to_state(journal, state, kind="miner")
    before = journal.get(rid)
    raw = sqlite3.connect(db_path)
    with pytest.raises(sqlite3.IntegrityError):
        raw.execute(sql, (rid,))
    raw.close()
    assert journal.get(rid) == before


# ------------------------------------------------- reads for the reconciler


def test_unsettled_returns_usage_known_rows_old_enough_oldest_first(journal, clock):
    old = to_state(journal, "usage_known")
    clock.advance(20)
    mid = to_state(journal, "usage_known")
    clock.advance(20)
    young = to_state(journal, "usage_known")
    to_state(journal, "open"), to_state(journal, "settled")
    to_state(journal, "abandoned"), to_state(journal, "rejected")

    assert [r["request_id"] for r in journal.unsettled(30)] == [old]
    assert [r["request_id"] for r in journal.unsettled(0)] == [old, mid, young]
    assert journal.unsettled(30)[0]["bill_pico"] == BILL_PICO


def test_expire_open_closes_only_rows_past_their_deadline(journal, clock):
    short = make_open()
    journal.open(short, deadline_s=60)
    normal = opened(journal)
    known = to_state(journal, "usage_known")
    clock.advance(59)
    assert journal.expire_open() == []
    clock.advance(1)
    assert journal.expire_open() == [short.request_id]
    assert journal.expire_open() == []
    got = journal.get(short.request_id)
    assert got["state"] == "abandoned" and got["abandon_reason"] == "deadline"
    assert got["abandoned_at_ms"] == clock.ms
    assert journal.get(normal)["state"] == "open"
    assert journal.get(known)["state"] == "usage_known"
    clock.advance(3600)
    assert journal.expire_open() == [normal]
    assert journal.get(known)["state"] == "usage_known"


def test_counts(journal, clock):
    first = to_state(journal, "usage_known")
    clock.advance(45)
    to_state(journal, "usage_known")
    to_state(journal, "open"), to_state(journal, "abandoned")
    to_state(journal, "settled"), to_state(journal, "settled", kind="miner")
    to_state(journal, "rejected", kind="miner"), to_state(journal, "usage_known", kind="miner")
    got = journal.counts(overdue_after_s=30, totals=True)
    assert got == {
        "open": 1,
        "open_past_deadline": 0,
        "unsettled": 3,
        "unsettled_overdue": 1,
        "unsettled_stuck": 0,
        "oldest_unsettled_age_s": 45,
        "oldest_unsettled_request_id": first,
        "miner_rows_unassigned": 2,
        "rejected": 1,
        "anomalies": 0,
        "settled": 2,
        "abandoned": 1,
    }
    assert "settled" not in journal.counts()


def test_the_standing_queries_use_their_indexes(journal):
    plans = {
        "requests_open": "SELECT request_id FROM requests WHERE state = 'open' "
        "AND deadline_at_ms <= 5",
        "requests_unsettled": "SELECT * FROM requests WHERE state = 'usage_known' "
        "AND usage_known_at_ms <= 5",
        # the oldest unsettled row's id, for /health (review 7)
        " requests_unsettled": "SELECT request_id FROM requests WHERE state = 'usage_known' "
        "ORDER BY usage_known_at_ms LIMIT 1",
        "requests_rejected": "SELECT COUNT(*) FROM requests WHERE state = 'rejected'",
        "requests_epoch_unassigned": "SELECT * FROM requests WHERE epoch_index IS NULL "
        "AND miner_hotkey IS NOT NULL AND state IN ('settled', 'rejected')",
        "requests_epoch": "SELECT * FROM requests WHERE epoch_index = 4",
    }
    for index, sql in plans.items():
        plan = " ".join(r[3] for r in journal._conn.execute("EXPLAIN QUERY PLAN " + sql))
        assert index.strip() in plan and "TEMP B-TREE" not in plan, (index, plan)


# --------------------------------------------------------------------- locking


def test_a_lock_held_too_long_is_journal_busy_not_database_is_locked(db_path, journal):
    rid = opened(journal)
    blocker = sqlite3.connect(db_path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with SqliteJournal(db_path, busy_timeout_s=0.3) as impatient:
            with pytest.raises(JournalBusy):
                impatient.abandon(rid, "x")
            assert impatient.get(rid)["state"] == "open"  # readers are never blocked in WAL
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_a_writer_waits_for_another_process_lock(db_path, journal):
    rid = opened(journal)
    blocker = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
    blocker.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.4, lambda: blocker.execute("ROLLBACK"))
    release.start()
    try:
        journal.abandon(rid, "waited")  # blocks about 0.4 s, then succeeds
    finally:
        release.join()
        blocker.close()
    assert journal.get(rid)["state"] == "abandoned"


def test_a_failed_write_rolls_back_and_the_journal_keeps_working(db_path, clock):
    def fault(point):
        if point == "usage_known:before_commit":
            raise RuntimeError("disk on fire")

    with SqliteJournal(db_path, clock=clock, _fault=fault) as j:
        rid = opened(j)
        with pytest.raises(RuntimeError):
            j.usage_known(rid, *amounts())
        assert j.get(rid)["state"] == "open"
        j.abandon(rid, "gave up")
        assert j.get(rid)["state"] == "abandoned"


def test_module_documents_its_design():
    doc = journal_module.__doc__
    for word in ("BEGIN IMMEDIATE", "synchronous=FULL", "Failure modes", "Concurrency design"):
        assert word in doc
