"""The additive ``stake_micro`` column (2026-12-19, tokenomics v8): the part of a settled
bill the lock allowance paid, and the payer split of miner earnings built on it
(``SqliteJournal.payer_split``). No schema version bump; NULL is unknown."""

from __future__ import annotations

import dataclasses
import sqlite3

import pytest

from fugal_gateway.contracts.money import MoneyError
from fugal_gateway.contracts.types import PayTier
from fugal_gateway.finalizer.artifact import effective_earn_pico
from fugal_gateway.ledger import SqliteJournal

from .helpers import COST_PICO, amounts, make_open

BILL_MICRO = 1729  # BILL_PICO rounded up


def miner_row(tier: PayTier = PayTier.PAID):
    return dataclasses.replace(make_open(kind="miner"), pay_tier=tier)


def settle(j, row, *, balance=10_000_000, stake=0, exact=True):
    j.open(row)
    j.usage_known(row.request_id, *amounts("miner"))
    j.begin_billing(row.request_id)
    j.settled(row.request_id, balance, stake_micro=stake, exact=exact)
    return j.get(row.request_id)


def test_settled_records_it_and_it_never_changes(tmp_path):
    path = tmp_path / "j.sqlite"
    with SqliteJournal(path) as j:
        got = settle(j, miner_row(PayTier.STAKE), stake=1000)
        assert got["stake_micro"] == 1000 and got["collected_micro"] == BILL_MICRO
        paid = settle(j, miner_row())
        assert paid["stake_micro"] == 0
        with pytest.raises(sqlite3.DatabaseError, match="written once"):
            j._conn.execute(
                "UPDATE requests SET stake_micro = 1 WHERE request_id = ?", (got["request_id"],)
            )
        open_row = make_open(kind="miner")
        j.open(open_row)
        assert j.get(open_row.request_id)["stake_micro"] is None
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    conn.close()


def test_a_stake_part_above_the_bill_is_refused_even_when_not_exact(tmp_path):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        row = miner_row(PayTier.STAKE)
        with pytest.raises(MoneyError):
            settle(j, row, stake=BILL_MICRO + 1, exact=False)
        assert j.get(row.request_id)["state"] == "usage_known"


def test_the_file_refuses_a_negative_value(tmp_path):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        row = miner_row()
        j.open(row)
        with pytest.raises(sqlite3.IntegrityError):
            j._conn.execute(
                "UPDATE requests SET stake_micro = -1 WHERE request_id = ?", (row.request_id,)
            )


def old_file(path):
    """Make a file look like the previous build's: no stake_micro column, no trigger."""
    conn = sqlite3.connect(path)
    conn.execute("DROP TRIGGER requests_stake_micro_frozen")
    conn.execute("ALTER TABLE requests DROP COLUMN stake_micro")
    conn.commit()
    conn.close()


def test_a_file_without_the_column_gains_it_and_old_rows_read_null(tmp_path):
    path = tmp_path / "old.sqlite"
    with SqliteJournal(path) as j:
        j.open(make_open(kind="miner"))
    old_file(path)
    # The previous build settles rows on that file: they carry no stake_micro.
    with SqliteJournal(path) as j:
        pass  # the column comes back on open; drop it again to settle as old code would
    old_file(path)
    conn = sqlite3.connect(path)
    assert "stake_micro" not in {r[1] for r in conn.execute("PRAGMA table_info(requests)")}
    conn.close()
    with SqliteJournal(path) as j:
        cols = {r[1] for r in j._conn.execute("PRAGMA table_info(requests)")}
        assert "stake_micro" in cols
        new = settle(j, miner_row(PayTier.STAKE), stake=7)
        assert new["stake_micro"] == 7
    conn = sqlite3.connect(path)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert "requests_stake_micro_frozen" in names
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    conn.close()


def _null_stake(j, request_id):
    """A row settled by older code: its stake_micro is NULL (the trigger only stops a
    change after settlement, so clear it the way an old file would hold it)."""
    j._conn.execute("DROP TRIGGER IF EXISTS requests_stake_micro_frozen")
    j._conn.execute("UPDATE requests SET stake_micro = NULL WHERE request_id = ?", (request_id,))


def test_payer_split_by_stake_micro(tmp_path):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        mixed = settle(j, miner_row(PayTier.STAKE), stake=1000)  # 1000 of 1729 from allowance
        paid = settle(j, miner_row())  # wholly paid
        whole = settle(j, miner_row(PayTier.STAKE), stake=BILL_MICRO)  # wholly allowance
        short = settle(j, miner_row(), balance=-BILL_MICRO + 500)  # 500 collected
        rejected = miner_row()
        j.open(rejected)
        j.usage_known(rejected.request_id, *amounts("miner"))
        j.begin_billing(rejected.request_id)
        j.rejected(rejected.request_id, "account_deleted")
        eff = {r["request_id"]: effective_earn_pico(r) for r in (mixed, paid, whole, short)}
        assert eff[paid["request_id"]] == COST_PICO
        lockers = eff[mixed["request_id"]] * 1000 // BILL_MICRO + eff[whole["request_id"]]
        total = sum(eff.values())
        split = j.payer_split(None)  # the open epoch: rows not yet in one
        assert split == {"lockers_pico": lockers, "buyers_pico": total - lockers, "rows": 4}
        assert split["lockers_pico"] + split["buyers_pico"] == total


def test_null_stake_micro_counts_by_pay_tier(tmp_path):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        stake = settle(j, miner_row(PayTier.STAKE), stake=10)
        paid = settle(j, miner_row())
        _null_stake(j, stake["request_id"])
        _null_stake(j, paid["request_id"])
        split = j.payer_split(None)
        assert split["lockers_pico"] == COST_PICO and split["buyers_pico"] == COST_PICO


def test_payer_split_of_a_closed_epoch(tmp_path):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        a = settle(j, miner_row(PayTier.STAKE), stake=BILL_MICRO)
        settle(j, miner_row())
        assert j.assign_epoch(7, [a["request_id"]]) == 1
        assert j.payer_split(7) == {"lockers_pico": COST_PICO, "buyers_pico": 0, "rows": 1}
        assert j.payer_split(None) == {"lockers_pico": 0, "buyers_pico": COST_PICO, "rows": 1}
        assert j.payer_split(8) == {"lockers_pico": 0, "buyers_pico": 0, "rows": 0}


def test_what_was_not_collected_comes_out_of_the_buyers_part(tmp_path):
    """The stake part is always collected; the uncollected remainder is paid credit, so
    the lockers keep earn x stake / bill and the buyers get what is left of the effective
    earning (bill 1729, stake 865: nothing of the paid part collected -> buyers 0)."""
    stake = 865
    paid = BILL_MICRO - stake
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        none = settle(j, miner_row(PayTier.STAKE), stake=stake, balance=-paid)
        assert none["collected_micro"] == stake
        split = j.payer_split(None)
        assert split["lockers_pico"] == effective_earn_pico(none) == COST_PICO * stake // BILL_MICRO
        assert split["buyers_pico"] == 0
    with SqliteJournal(tmp_path / "k.sqlite") as j:
        some = settle(j, miner_row(PayTier.STAKE), stake=stake, balance=-400)
        assert some["collected_micro"] == stake + paid - 400
        eff = effective_earn_pico(some)
        split = j.payer_split(None)
        assert split["lockers_pico"] == COST_PICO * stake // BILL_MICRO
        assert split["buyers_pico"] == eff - split["lockers_pico"] > 0
