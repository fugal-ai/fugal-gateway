"""The additive ``demand_u_ppb`` column (2026-12-19, tokenomics v8 rule 2): the demand fee's
u a request was admitted with, recorded at open and never changed; NULL with the fee off
and on rows of older builds. And what a miner is paid when a bill that carries the fee is
not fully collected."""

from __future__ import annotations

import dataclasses
import sqlite3

import pytest

from fugal_gateway.billing.demand_fee import PPB, fee_pico
from fugal_gateway.contracts.money import MoneyError, pico_to_micro_charge
from fugal_gateway.contracts.types import Charge, Cost, CostSource, PayTier
from fugal_gateway.finalizer.artifact import effective_earn_pico
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.ledger.journal import payer_split_row

from .helpers import USAGE, make_open


def test_recorded_at_open_and_never_changed(tmp_path):
    path = tmp_path / "j.sqlite"
    with SqliteJournal(path) as j:
        on = make_open(kind="miner")
        j.open(on, demand_u_ppb=PPB // 4)
        assert j.get(on.request_id)["demand_u_ppb"] == PPB // 4
        j.open(on, demand_u_ppb=PPB)  # a repeated open changes nothing
        assert j.get(on.request_id)["demand_u_ppb"] == PPB // 4
        off = make_open(kind="paid")
        j.open(off)
        assert j.get(off.request_id)["demand_u_ppb"] is None  # the switch off: NULL
        with pytest.raises(sqlite3.DatabaseError, match="never changes"):
            j._conn.execute(
                "UPDATE requests SET demand_u_ppb = 0 WHERE request_id = ?", (on.request_id,)
            )
        for bad in (-1, PPB + 1, True):
            with pytest.raises((MoneyError, ValueError)):
                j.open(make_open(kind="paid"), demand_u_ppb=bad)
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3  # additive: no bump
    conn.close()


def old_file(path):
    """Make a file look like the previous build's: no demand_u_ppb column, no trigger."""
    conn = sqlite3.connect(path)
    conn.execute("DROP TRIGGER requests_demand_u_frozen")
    conn.execute("ALTER TABLE requests DROP COLUMN demand_u_ppb")
    conn.commit()
    conn.close()


def test_an_older_file_gains_the_column_and_its_rows_read_null(tmp_path):
    path = tmp_path / "old.sqlite"
    with SqliteJournal(path) as j:
        before = make_open(kind="miner")
        j.open(before)
    old_file(path)
    conn = sqlite3.connect(path)
    assert "demand_u_ppb" not in {r[1] for r in conn.execute("PRAGMA table_info(requests)")}
    conn.close()
    with SqliteJournal(path) as j:
        assert j.get(before.request_id)["demand_u_ppb"] is None
        new = make_open(kind="miner")
        j.open(new, demand_u_ppb=7)
        assert j.get(new.request_id)["demand_u_ppb"] == 7
    conn = sqlite3.connect(path)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert "requests_demand_u_frozen" in names
    conn.close()


# --------------------------------------------------------------------------- the miner's pay

OFFICIAL = 65_000_000
EARN = 20_800_000
BASE = 21_840_000  # earning + 5%


def _settle_miner(j, *, u: int, balance_micro: int):
    row = make_open(kind="miner")
    j.open(row, demand_u_ppb=u)
    bill = BASE + fee_pico(BASE, OFFICIAL, u, 5_000)
    charge = Charge(
        cost_pico=EARN,
        bill_pico=bill,
        miner_earn_pico=EARN,
        policy="market",
        official_pico=OFFICIAL,
    )
    j.usage_known(row.request_id, USAGE, Cost(EARN, CostSource.PRICED), charge)
    j.begin_billing(row.request_id)
    j.settled(row.request_id, balance_micro)
    return j.get(row.request_id)


def test_a_fully_collected_bill_pays_the_whole_earning_fee_or_not(tmp_path):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        for u in (0, PPB):
            got = _settle_miner(j, u=u, balance_micro=1_000_000)
            assert got["collected_micro"] == got["bill_micro"]
            assert effective_earn_pico(got) == EARN


def test_a_short_balance_pays_the_miner_its_share_of_what_was_collected(tmp_path):
    """The rule kept (docs/CONTRACTS.md sections 4 and 5): the miner is paid ``earn x
    collected / bill``, with the fee inside the bill. A buyer whose balance goes below zero
    on a bill with the fee pays the miner proportionally less than on the same bill without
    it; the fee and the earning share the shortfall pro rata. Chosen over paying the miner
    against its base bill first: the finalizer's rule and the signed epoch artifact (which
    validators verify) are unchanged, the reservation covers the bill fee included (a miner
    route is reserved at the official price), so a shortfall needs a balance that moved
    after admission, and the effect is bounded by the fee's share of the bill."""
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        u = PPB
        bill_micro = pico_to_micro_charge(BASE + fee_pico(BASE, OFFICIAL, u, 5_000), OFFICIAL)
        got = _settle_miner(j, u=u, balance_micro=-bill_micro // 2)  # half of it unpaid
        collected = got["collected_micro"]
        assert 0 < collected < got["bill_micro"] == bill_micro
        assert effective_earn_pico(got) == EARN * collected // bill_micro
        lockers, effective = payer_split_row(got)
        assert (lockers, effective) == (0, EARN * collected // bill_micro)
        # The same balance against the fee-free bill would have paid more: stated, not hidden.
        base_micro = pico_to_micro_charge(BASE, OFFICIAL)
        no_fee = _settle_miner(j, u=0, balance_micro=-bill_micro // 2)
        assert effective_earn_pico(no_fee) <= EARN
        assert no_fee["bill_micro"] == base_micro
        # The bill never falls below the earning, fee or not (the journal's trigger).
        assert got["bill_pico"] >= got["miner_earn_pico"]


def test_the_stake_part_of_a_bill_is_unaffected(tmp_path):
    """A stake-tier row carries no fee (one price per request); its stake part is always
    collected, so its miner is paid in full."""
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        row = dataclasses.replace(make_open(kind="miner"), pay_tier=PayTier.STAKE)
        j.open(row, demand_u_ppb=PPB)
        charge = Charge(
            cost_pico=EARN,
            bill_pico=BASE,
            miner_earn_pico=EARN,
            policy="market",
            official_pico=OFFICIAL,
        )
        j.usage_known(row.request_id, USAGE, Cost(EARN, CostSource.PRICED), charge)
        j.begin_billing(row.request_id)
        bill_micro = pico_to_micro_charge(BASE, OFFICIAL)
        j.settled(row.request_id, 0, stake_micro=bill_micro)
        got = j.get(row.request_id)
        assert got["collected_micro"] == bill_micro and effective_earn_pico(got) == EARN
