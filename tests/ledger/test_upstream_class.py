"""The additive ``upstream_class`` column (2026-11-28): no schema version bump, so the
previous build keeps opening the file (tests/ledger/test_compat_with_main.py)."""

from __future__ import annotations

import dataclasses
import sqlite3

import pytest

from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.ledger import journal as journal_mod
from fugal_gateway.ledger.journal import JournalError

from .helpers import make_open, miner_route


def _miner_open(upstream):
    row = make_open(kind="miner")
    return dataclasses.replace(
        row, route=dataclasses.replace(miner_route(), upstream_class=upstream)
    )


def test_a_miner_row_records_its_upstream_class_and_the_version_stays_3(tmp_path):
    path = tmp_path / "j.sqlite"
    with SqliteJournal(path) as j:
        miner = _miner_open(SupplierClass.HOST)
        j.open(miner)
        plain = make_open(kind="paid")
        j.open(plain)
        assert j.get(miner.request_id)["upstream_class"] == "host"
        assert j.get(plain.request_id)["upstream_class"] is None
        with pytest.raises(sqlite3.DatabaseError, match="never changes"):
            j._conn.execute(
                "UPDATE requests SET upstream_class = 'maker' WHERE request_id = ?",
                (miner.request_id,),
            )
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert conn.execute(
        "SELECT value FROM journal_compat WHERE key = 'min_reader_version'"
    ).fetchone() == (3,)
    conn.close()


def _old_file(path):
    """A schema 3 file as the previous build wrote it: no upstream_class, no compat table."""
    conn = sqlite3.connect(path)
    for statement in journal_mod._statements(journal_mod._SCHEMA):
        conn.execute(statement)
    conn.execute("PRAGMA user_version=3")
    conn.commit()
    conn.close()


def test_a_previous_build_file_gains_the_column_in_place(tmp_path):
    path = tmp_path / "old.sqlite"
    _old_file(path)
    conn = sqlite3.connect(path)
    assert "upstream_class" not in {r[1] for r in conn.execute("PRAGMA table_info(requests)")}
    old = make_open(kind="miner")
    vals = journal_mod._open_values(old)
    vals.pop("upstream_class")
    vals.pop("purchased_ever")  # additive too, later (test_purchased_ever.py)
    for later in ("preset", "route_ms", "retail_cache_write_pico", "retail_cache_write_1h_pico"):
        vals.pop(later)  # additive too, later (test_cache_columns.py)
    vals.update(state="open", opened_at_ms=1, deadline_at_ms=10**15)
    conn.execute(
        f"INSERT INTO requests ({', '.join(vals)}) VALUES ({', '.join(':' + k for k in vals)})",
        vals,
    )
    conn.commit()
    conn.close()
    with SqliteJournal(path) as j:
        assert j.get(old.request_id)["upstream_class"] is None
        new = _miner_open(SupplierClass.RESELLER)
        j.open(new)
        assert j.get(new.request_id)["upstream_class"] == "reseller"
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    conn.close()


def test_a_newer_file_opens_only_when_it_says_this_reader_may(tmp_path):
    path = tmp_path / "newer.sqlite"
    SqliteJournal(path).close()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version=5")  # a future additive-compatible version
    conn.commit()
    conn.close()
    with SqliteJournal(path) as j:  # min_reader_version is still 3: allowed
        j.open(make_open())
    conn = sqlite3.connect(path)
    conn.execute("UPDATE journal_compat SET value = 5 WHERE key = 'min_reader_version'")
    conn.commit()
    conn.close()
    with pytest.raises(JournalError, match="needs a reader of version 5"):
        SqliteJournal(path)
