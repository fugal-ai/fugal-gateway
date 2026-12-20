"""Control's local lock records (credits/lockstore.py): first write stands, survives a
reopen, and the accessors the next pull requests use."""

import dataclasses
from datetime import date

from fugal_gateway.credits.grants import midnight
from fugal_gateway.credits.lockstore import EpochRecord, LockStore, epoch_record
from tests.credits.test_grants import build

D1, D2 = date(2026, 12, 20), date(2026, 12, 21)


def test_day_records_first_write_stands_and_survive_a_reopen(tmp_path):
    path = str(tmp_path / "lock_records.sqlite")
    store = LockStore(path)
    r1 = build()
    assert store.put_day(r1) == r1
    other = dataclasses.replace(r1, l_pub_rao=0, block=1001)
    assert store.put_day(other) == r1  # the first record of a day stands
    store.close()
    store = LockStore(path)
    try:
        assert store.day(D1) == r1 and store.day(D2) is None
        r2 = dataclasses.replace(r1, day=D2, block=8200)
        store.put_day(r2)
        assert store.latest_day() == r2 and store.latest_day(D1) == r1
        assert store.usable_day(D2) == r2
    finally:
        store.close()


def test_epoch_records(tmp_path):
    store = LockStore(str(tmp_path / "lock_records.sqlite"))
    try:
        day = build()
        split = {"lockers_pico": 12_345_678, "buyers_pico": 9_999, "rows": 3}
        rec = epoch_record(
            epoch_index=5, end_block=2159, pool_ndollars=10**12, day=day, split=split
        )
        assert rec.lockers_reserve_ndollars == day.reserve(10**12)
        assert (rec.lockers_earned_ndollars, rec.buyers_earned_ndollars) == (12_345, 9)
        assert (rec.l_numerator, rec.l_denominator) == (day.l_pub_rao, day.h_pub_rao)
        assert store.put_epoch(rec) == rec
        assert store.put_epoch(dataclasses.replace(rec, rows=99)) == rec
        none = epoch_record(epoch_index=6, end_block=2519, pool_ndollars=7, day=None, split=split)
        # No record for the epoch's day: L unknown, and the reserve is 0.
        assert none.l_numerator is None and none.lockers_reserve_ndollars == 0
        store.put_epoch(none)
        assert [e.epoch_index for e in store.epochs()] == [5, 6]
        assert [e.epoch_index for e in store.epochs(last=1)] == [6]
        assert EpochRecord.from_json(rec.to_json()) == rec
    finally:
        store.close()


def test_an_epoch_gets_only_its_own_days_l(tmp_path):
    """The record of the epoch's UTC day, never an older day's: estimated from the
    snapshot's block and time at 12 s a block."""
    store = LockStore(str(tmp_path / "lock_records.sqlite"))
    try:
        t0 = midnight(D1) + 120  # D1's snapshot: two minutes after 00:00, at block 1000
        r1 = dataclasses.replace(build(), block=1000, taken_at=t0, late_s=120)
        store.put_day(r1)
        assert store.day_for_epoch_end(999) is None  # before the day's snapshot
        assert store.day_for_epoch_end(1000) == r1
        last_of_d1 = 1000 + (midnight(D2) - 1 - t0) // 12
        assert store.day_for_epoch_end(last_of_d1) == r1
        # D2 has no record: its epochs get no L, not D1's.
        assert store.day_for_epoch_end(last_of_d1 + 1) is None
        assert store.day_for_epoch_end(last_of_d1 + 5000) is None
        r2 = dataclasses.replace(
            r1, day=D2, block=last_of_d1 + 30, taken_at=midnight(D2) + 300, late_s=300
        )
        store.put_day(r2)
        assert store.day_for_epoch_end(last_of_d1 + 10) is None  # D2 before its snapshot
        assert store.day_for_epoch_end(last_of_d1 + 30) == r2
        store.mark_refused(D2, "rows disagree")
        assert store.day_for_epoch_end(last_of_d1 + 30) is None  # never a refused day's L
        assert store.latest_day() == r1 and store.usable_day(D2) is None
        assert store.day(D2) == r2  # kept for audit
    finally:
        store.close()
