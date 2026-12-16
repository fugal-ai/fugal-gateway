"""The additive ``purchased_ever`` column (2026-12-04, starter credit): whether the account
had ever bought credit when the request was admitted. 1, 0, or NULL (unknown: an older
build's row). Recorded at open, never changed, no schema version bump; the previous builds
keep operating the file (tests/ledger/test_compat_with_main.py)."""

from __future__ import annotations

import dataclasses
import sqlite3

import pytest

from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.ledger import journal as journal_mod

from .helpers import amounts, make_open


@pytest.mark.parametrize(("value", "stored"), [(True, 1), (False, 0), (None, None)])
def test_open_records_it_and_it_never_changes(tmp_path, value, stored):
    path = tmp_path / "j.sqlite"
    with SqliteJournal(path) as j:
        row = dataclasses.replace(make_open(kind="paid"), purchased_ever=value)
        j.open(row)
        assert j.get(row.request_id)["purchased_ever"] == stored
        # It rides through every later transition untouched, and is the same amounts.
        j.usage_known(row.request_id, *amounts("paid"))
        j.begin_billing(row.request_id)
        j.settled(row.request_id, 4_000_000)
        got = j.get(row.request_id)
        assert got["state"] == "settled" and got["purchased_ever"] == stored
        with pytest.raises(sqlite3.DatabaseError, match="never changes"):
            j._conn.execute(
                "UPDATE requests SET purchased_ever = 1 WHERE request_id = ?",
                (row.request_id,),
            )
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    conn.close()


@pytest.mark.parametrize("bad", [1, "yes", 0.0])
def test_only_a_bool_is_taken(tmp_path, bad):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        with pytest.raises(ValueError, match="purchased_ever"):
            j.open(dataclasses.replace(make_open(kind="paid"), purchased_ever=bad))


def test_the_file_refuses_a_value_other_than_0_1_or_null(tmp_path):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        vals = journal_mod._open_values(make_open(kind="paid"))
        vals.update(state="open", opened_at_ms=1, deadline_at_ms=10**15, purchased_ever=2)
        with pytest.raises(sqlite3.IntegrityError):
            j._conn.execute(
                f"INSERT INTO requests ({', '.join(vals)}) "
                f"VALUES ({', '.join(':' + k for k in vals)})",
                vals,
            )


def test_a_file_without_the_column_gains_it_in_place(tmp_path):
    """A file the previous build wrote (no purchased_ever) gets the column and its trigger on
    open; its rows read NULL (unknown, which counts as no purchaser)."""
    path = tmp_path / "old.sqlite"
    with SqliteJournal(path) as j:
        old = make_open(kind="paid")
        j.open(old)
    conn = sqlite3.connect(path)
    conn.execute("DROP TRIGGER requests_purchased_ever_frozen")
    conn.execute("ALTER TABLE requests DROP COLUMN purchased_ever")
    conn.commit()
    assert "purchased_ever" not in {r[1] for r in conn.execute("PRAGMA table_info(requests)")}
    conn.close()
    with SqliteJournal(path) as j:
        assert j.get(old.request_id)["purchased_ever"] is None
        new = dataclasses.replace(make_open(kind="paid"), purchased_ever=True)
        j.open(new)
        assert j.get(new.request_id)["purchased_ever"] == 1
    conn = sqlite3.connect(path)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert "requests_purchased_ever_frozen" in names
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    conn.close()


def test_nothing_about_the_money_reads_it(tmp_path):
    """The same request with and without a purchase records the same amounts, the same
    collection and the same miner earning: the flag only labels the row."""
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        got = []
        for value in (True, False, None):
            row = dataclasses.replace(make_open(kind="miner"), purchased_ever=value)
            j.open(row)
            j.usage_known(row.request_id, *amounts("miner"))
            j.begin_billing(row.request_id)
            j.settled(row.request_id, 4_000_000)
            r = j.get(row.request_id)
            got.append(
                tuple(
                    r[k]
                    for k in (
                        "pay_tier",
                        "cost_pico",
                        "bill_pico",
                        "miner_earn_pico",
                        "bill_micro",
                        "cost_micro",
                        "collected_micro",
                    )
                )
            )
        assert got[0] == got[1] == got[2]
