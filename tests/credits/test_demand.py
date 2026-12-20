"""The demand measure u of rule 2 (credits/demand.py): computed from control's per-epoch
lock records, written for serve, read by serve with a safe fallback to 0."""

from __future__ import annotations

import json
import os

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fugal_gateway import control as control_module
from fugal_gateway.billing.demand_fee import PPB
from fugal_gateway.credits import demand as D
from fugal_gateway.credits.lockstore import EpochRecord, LockStore

POOL = 1_000_000_000  # one dollar of pool per epoch, in nanodollars
USABLE = POOL * 95 // 100


def rec(index: int, *, pool: int = POOL, reserve: int = 0, buyers: int = 0, lockers: int = 0):
    return EpochRecord(
        epoch_index=index,
        end_block=index * 360 + 359,
        epoch_pool_ndollars=pool,
        day=None,
        l_numerator=None,
        l_denominator=None,
        lockers_reserve_ndollars=reserve,
        lockers_earned_ndollars=lockers,
        buyers_earned_ndollars=buyers,
        rows=1,
    )


def test_the_usable_share_is_the_pool_switches_own():
    assert D.POOL_CLOSE_BP == control_module.POOL_CLOSE_BP
    assert D.usable_ndollars(POOL) == USABLE
    assert D.room_ndollars(POOL, 100) == USABLE - 100
    assert D.room_ndollars(POOL, 2 * POOL) == 0  # never negative


def test_a_full_window_of_full_use_is_one_and_half_use_is_half():
    full = [rec(i, buyers=USABLE) for i in range(140)]
    assert D.compute(full, current_epoch=140).u_ppb == PPB
    half = [rec(i, buyers=USABLE // 2) for i in range(140)]
    assert D.compute(half, current_epoch=140).u_ppb == PPB // 2


def test_a_short_history_cannot_spike_u():
    """Three epochs of history, each fully used: without the floor u would be 1; with it
    the denominator is 140 x the room now, so u is 3/140."""
    recs = [rec(i, buyers=USABLE) for i in range(3)]
    d = D.compute(recs, current_epoch=3)
    assert d.records == 3 and d.room_ndollars == 140 * USABLE
    assert d.u_ppb == 3 * USABLE * PPB // (140 * USABLE)


def test_a_pool_that_just_grew_is_measured_against_its_new_size():
    """140 epochs of a small pool fully used; the pool is now four times bigger: u is a
    quarter, not one."""
    recs = [rec(i, pool=POOL, buyers=USABLE) for i in range(140)]
    room_now = D.room_ndollars(4 * POOL, 0)
    d = D.compute(recs, current_epoch=140, room_now_ndollars=room_now)
    assert d.room_ndollars == 140 * room_now
    assert d.u_ppb == PPB // 4


def test_the_lockers_reserve_is_taken_out_of_the_room():
    reserve = POOL // 5
    recs = [rec(i, reserve=reserve, buyers=(USABLE - reserve) // 2) for i in range(140)]
    d = D.compute(recs, current_epoch=140)
    assert d.rooms_ndollars == 140 * (USABLE - reserve)
    assert d.u_ppb == PPB // 2
    # The lockers' own earnings never count as demand.
    with_lockers = [rec(i, reserve=reserve, buyers=0, lockers=reserve) for i in range(140)]
    assert D.compute(with_lockers, current_epoch=140).u_ppb == 0


def test_no_records_and_zero_room_give_no_fee():
    assert D.compute([]).u_ppb == 0
    assert D.compute([], current_epoch=50, room_now_ndollars=USABLE).u_ppb == 0
    zero = [rec(i, pool=0, buyers=5) for i in range(10)]  # pool 0: room 0 everywhere
    d = D.compute(zero, current_epoch=10, room_now_ndollars=0)
    assert d.room_ndollars == 0 and d.u_ppb == 0
    # A reserve that takes all the room: buyers had none, u is 0 (not a division by 0).
    eaten = [rec(i, reserve=POOL) for i in range(10)]
    assert D.compute(eaten, current_epoch=10).u_ppb == 0


def test_use_above_the_room_is_clamped_to_one():
    over = [rec(i, buyers=10 * POOL) for i in range(140)]
    assert D.compute(over, current_epoch=140).u_ppb == PPB


def test_only_the_window_before_the_open_epoch_counts():
    old = [rec(i, buyers=USABLE) for i in range(100)]  # long before the window
    new = [rec(i, buyers=0) for i in range(300, 310)]
    d = D.compute(old + new, current_epoch=310)
    assert d.records == 10 and d.u_ppb == 0 and d.through_epoch == 309
    # Control down for a while: the window is relative to the open epoch, not the records.
    assert D.compute(old, current_epoch=1000).records == 0
    # Without a current epoch, the newest record's next one.
    assert D.compute(new).current_epoch == 310


def test_the_room_now_defaults_to_the_newest_records():
    recs = [rec(0, pool=POOL, buyers=USABLE), rec(1, pool=2 * POOL)]
    d = D.compute(recs, current_epoch=2)
    assert d.room_now_ndollars == D.room_ndollars(2 * POOL, 0)


@given(
    st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=10**13),
            st.integers(min_value=0, max_value=10**13),
            st.integers(min_value=0, max_value=10**13),
        ),
        max_size=200,
    ),
    st.integers(min_value=1, max_value=300),
    st.none() | st.integers(min_value=0, max_value=10**13),
)
def test_u_is_always_a_fraction_in_parts_per_billion(rows, window, room_now):
    recs = [rec(i, pool=p, reserve=r, buyers=b) for i, (p, r, b) in enumerate(rows)]
    d = D.compute(recs, window_epochs=window, room_now_ndollars=room_now)
    assert type(d.u_ppb) is int and 0 <= d.u_ppb <= PPB
    assert d.records <= window


# --------------------------------------------------------------------------- the file


def test_the_writer_writes_what_serve_reads(tmp_path):
    store = LockStore(str(tmp_path / "lock_records.sqlite"))
    try:
        for i in range(140):
            store.put_epoch(rec(i, buyers=USABLE // 4))
        path = D.demand_path(str(tmp_path))
        w = D.DemandWriter(
            records=lambda n: store.epochs(last=n),
            current=lambda: (140, None),
            path=path,
            clock=lambda: 1_000_000,
        )
        d = w.tick()
        assert d is not None and d.u_ppb == PPB // 4 and w.u_ppb() == PPB // 4
        doc = json.loads(open(path).read())
        assert doc["u_ppb"] == PPB // 4 and doc["records"] == 140
        assert doc["written_at"] == 1_000_000
        f = D.DemandFile(path, wall=lambda: 1_000_000 + 60)
        assert f.u_ppb() == PPB // 4
        assert f.status()["source"] == D.SOURCE_FILE
        assert w.view()["last_error"] is None
    finally:
        store.close()


def test_a_failing_writer_never_raises_and_keeps_the_last_file(tmp_path):
    path = D.demand_path(str(tmp_path))

    def broken(n):
        raise OSError("disk")

    good = D.DemandWriter(
        records=lambda n: [rec(0, buyers=1)], current=lambda: (1, None), path=path
    )
    good.tick()
    before = open(path).read()
    bad = D.DemandWriter(records=broken, current=lambda: (1, None), path=path)
    assert bad.tick() is None
    assert bad.view()["last_error"] == "OSError"
    assert open(path).read() == before


@pytest.mark.parametrize(
    "content, source",
    [
        (None, D.SOURCE_MISSING),
        (b"not json", D.SOURCE_INVALID),
        (json.dumps({"schema": "other", "u_ppb": 5}).encode(), D.SOURCE_INVALID),
        (b"x" * (D.MAX_BYTES + 10), D.SOURCE_INVALID),
    ],
)
def test_serve_uses_zero_without_a_usable_file(tmp_path, content, source):
    path = D.demand_path(str(tmp_path))
    if content is not None:
        with open(path, "wb") as fh:
            fh.write(content)
    f = D.DemandFile(path)
    assert f.u_ppb() == 0
    assert f.status() == {"u_ppb": 0, "source": source}


def test_a_u_above_one_is_refused(tmp_path):
    path = D.demand_path(str(tmp_path))
    doc = D.document(D.compute([]), written_at=100)
    with open(path, "w") as fh:
        json.dump({**doc, "u_ppb": PPB + 1}, fh)
    assert D.DemandFile(path, wall=lambda: 101).u_ppb() == 0
    with pytest.raises(ValueError):
        D.write_document(path, {**doc, "u_ppb": PPB + 1})


def test_a_stale_file_is_not_used_and_says_so(tmp_path):
    path = D.demand_path(str(tmp_path))
    d = D.compute([rec(i, buyers=USABLE) for i in range(140)], current_epoch=140)
    D.write_document(path, D.document(d, written_at=1_000))
    fresh = D.DemandFile(path, wall=lambda: 1_000 + D.STALE_AFTER_S)
    assert fresh.u_ppb() == PPB
    stale = D.DemandFile(path, wall=lambda: 1_000 + D.STALE_AFTER_S + 1)
    assert stale.u_ppb() == 0
    assert stale.status()["source"] == D.SOURCE_STALE


def test_serve_reads_the_file_at_most_once_per_ttl(tmp_path):
    path = D.demand_path(str(tmp_path))
    D.write_document(path, D.document(D.compute([]), written_at=10))
    t = [0.0]
    f = D.DemandFile(path, clock=lambda: t[0], wall=lambda: 11)
    for _ in range(50):
        f.u_ppb()
    assert f.reads == 1
    t[0] += D.READ_TTL_S
    f.u_ppb()
    assert f.reads == 2


def test_the_serving_side_needs_the_switch_and_the_directory(tmp_path):
    assert D.demand_file_from_env({}) is None
    assert D.demand_file_from_env({"FUGAL_GATEWAY_DEMAND_FEE": "1"}) is None
    f = D.demand_file_from_env(
        {"FUGAL_GATEWAY_DEMAND_FEE": "1", "FUGAL_GATEWAY_MINERS_DIR": str(tmp_path)}
    )
    assert isinstance(f, D.DemandFile)
    assert f.path == os.path.join(str(tmp_path), D.FILENAME)


def test_an_unknown_epoch_writes_nothing_and_the_file_ages(tmp_path):
    """A chain outage: the open epoch is unknown. 140 full records would otherwise give
    u = 1 anchored to the newest record and a fresh ``written_at``; nothing is written, the
    last file ages, serve falls back to 0 after 15 minutes, and /health says why."""
    path = D.demand_path(str(tmp_path))
    full = [rec(i, buyers=USABLE) for i in range(140)]
    now = [10_000]
    ok = D.DemandWriter(
        records=lambda n: full, current=lambda: (140, None), path=path, clock=lambda: now[0]
    )
    assert ok.tick().u_ppb == PPB
    down = D.DemandWriter(
        records=lambda n: full, current=lambda: (None, None), path=path, clock=lambda: now[0]
    )
    now[0] += 600
    assert down.tick() is None
    assert down.view()["last_error"] == "EpochUnknown" and down.u_ppb() is None
    assert json.loads(open(path).read())["written_at"] == 10_000  # not refreshed
    later = D.DemandFile(path, wall=lambda: 10_000 + D.STALE_AFTER_S + 1)
    assert later.u_ppb() == 0 and later.status()["source"] == D.SOURCE_STALE
