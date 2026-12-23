"""The lockers' set-aside (tokenomics v8, rule 3; ``control.MinerControl.pool_state``): two
switches beside the pool gate, written into the registry snapshot every 30 s,

    lockers_open = lockers + buyers                < 95% of the pool   (the old gate)
    buyers_open  = buyers + max(reserve, lockers)  < 95% of the pool

so buyers can never take the part of the pool the lockers may still claim, and lockers can
always reach it. Also: the failure modes (lockers fail open, buyers fail closed), the
switches with no stake feature on (both equal the gate; the file stays version 4), and the
snapshot's two versions read and written in both directions."""

from __future__ import annotations

import json
import types
from datetime import UTC, datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from fugal_gateway import control
from fugal_gateway.finalizer import FinalizerConfig
from fugal_gateway.finalizer.promo import PromoBonus
from fugal_gateway.registry import snapshot as snap
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier
from tests.registry.test_pool_gate import POOL_ND, Chain
from tests.suppliers.test_miner_relay_helpers import T0, make_relay, route_doc, worker_doc

NOW = int(datetime(2026, 12, 20, 12, tzinfo=UTC).timestamp())


class Store:
    """``LockStore.usable_day`` for one day with L = l / h (None: no usable record)."""

    def __init__(self, l_num: int | None = 1, l_den: int = 5, fail: bool = False):
        self.l_num, self.l_den, self.fail, self.asked = l_num, l_den, fail, []

    def usable_day(self, day):
        self.asked.append(day)
        if self.fail:
            raise OSError("lock records unreadable")
        if self.l_num is None:
            return None
        n, d = self.l_num, self.l_den
        return types.SimpleNamespace(reserve=lambda pool: pool * n * (d - n) // (d * d))


def row(earn_nd: int, *, stake: bool, i: int = 0) -> dict:
    """A settled miner row earning ``earn_nd`` nanodollars, paid wholly from an allowance
    (``stake``) or wholly from credit."""
    return {
        "request_id": f"r{i}",
        "state": "settled",
        "pay_tier": "stake" if stake else "paid",
        "miner_earn_pico": earn_nd * 1000,
        "bill_micro": 10,
        "collected_micro": 10,
        "stake_micro": 10 if stake else 0,
    }


def make(rows: list[dict], store: Store | None, bonus: PromoBonus | None = None):
    """A stand-in control with the real ``pool_state`` and ``_todays_reserve``."""
    journal = types.SimpleNamespace(unassigned_miner_rows=lambda: list(rows))
    config = FinalizerConfig(netuid=70, bonus=bonus or PromoBonus())
    c = types.SimpleNamespace(
        chain=Chain(),
        miners=types.SimpleNamespace(netuid=70),
        finalizer=types.SimpleNamespace(_journal=journal, config=config),
        _pool_cache=None,
        lock_store=store,
    )
    c._todays_reserve = types.MethodType(control.MinerControl._todays_reserve, c)
    return c


def state(c, now=NOW, epoch=None) -> dict:
    return control.MinerControl.pool_state(c, now, epoch)


def test_a_promo_bonus_is_all_in_the_buyers_part_and_never_in_the_lockers():
    """finalizer/promo.py: the bonus is on requests paid with bought credit only. Buyers at
    70% of the pool and lockers at 10%, with a 10% bonus on the buyers' requests."""
    bought = {"purchased_ever": 1, "bill_micro": 1000, "collected_micro": 1000}
    rows = [
        {**row(700_000_000, stake=False, i=0), **bought},
        {**row(100_000_000, stake=True, i=1), "purchased_ever": 1},
    ]
    bonus = PromoBonus(bp=1000, first_epoch=10, last_epoch=12)
    plain = state(make(rows, Store(), bonus), epoch=20)  # the run is over
    assert (plain["lockers_nd"], plain["buyers_nd"]) == (100_000_000, 700_000_000)
    # 70% + max(16%, 10%) = 86%: open.
    assert plain["buyers_open"] and plain["lockers_open"] and plain["fill_bp"] == 8_000
    got = state(make(rows, Store(), bonus), epoch=11)
    # The lockers' part is untouched; the buyers' grows by the bonus: 77%.
    assert (got["lockers_nd"], got["buyers_nd"]) == (100_000_000, 770_000_000)
    assert got["fill_bp"] == 8_700 and got["open"] and got["lockers_open"]
    assert got["buyers_open"]  # 77% + 16% = 93%
    # A little more from buyers and only THEIR switch closes: 79.2% + 16% = 95.2%.
    rows[0] = {**row(720_000_000, stake=False, i=0), **bought}
    got = state(make(rows, Store(), bonus), epoch=11)
    assert (got["buyers_open"], got["lockers_open"], got["open"]) == (False, True, True)
    assert state(make(rows, Store(), bonus), epoch=20)["buyers_open"]  # 72% + 16% = 88%


# --------------------------------------------------------------------------- the rule

RESERVE = POOL_ND * 1 * 4 // 25  # L = 1/5: pool x 1/5 x 4/5 = 16% of the pool


def test_the_two_switches_and_the_reserve():
    # Buyers alone at 80%: 80% + max(16%, 0) = 96% >= 95%: the buyers' switch closes, the
    # lockers' (and the gate) stays open.
    got = state(make([row(800_000_000, stake=False)], Store()))
    assert (got["open"], got["lockers_open"], got["buyers_open"]) == (True, True, False)
    assert (got["lockers_nd"], got["buyers_nd"], got["reserve_nd"]) == (0, 800_000_000, RESERVE)
    # Buyers at 78%: 94% < 95%: open.
    got = state(make([row(780_000_000, stake=False)], Store()))
    assert got["buyers_open"] and got["lockers_open"]
    # Lockers past their reserve count as themselves: 20% lockers + 76% buyers = 96%.
    rows = [row(200_000_000, stake=True), row(760_000_000, stake=False, i=1)]
    got = state(make(rows, Store()))
    assert (got["lockers_open"], got["buyers_open"], got["open"]) == (False, False, False)
    # The day asked is the UTC day of ``now`` (the grant job's clock).
    s = Store()
    state(make([], s), now=NOW)
    assert s.asked == [datetime.fromtimestamp(NOW, UTC).date()]


def test_with_no_usable_day_record_the_reserve_is_zero():
    got = state(make([row(800_000_000, stake=False)], Store(l_num=None)))
    assert got["reserve_nd"] == 0 and got["buyers_open"]


def test_a_row_part_paid_from_the_allowance_splits_by_its_stake_part():
    r = row(1_000_000, stake=True)
    r["stake_micro"] = 3  # 3 of the 10 microdollar bill from the allowance
    got = state(make([r], Store()))
    assert (got["lockers_nd"], got["buyers_nd"]) == (300_000, 700_000)


# --------------------------------------------------------------------------- failures


def test_an_unreadable_chain_or_journal_fails_lockers_open_and_buyers_closed():
    c1 = make([row(1, stake=False)], Store())
    c1.chain.pool_inputs = lambda *a: (_ for _ in ()).throw(RuntimeError("down"))
    want = {"open": True, "fill_bp": None, "lockers_open": True, "buyers_open": False}
    assert state(c1) == want
    c2 = make([], Store())
    c2.finalizer._journal.unassigned_miner_rows = lambda: (_ for _ in ()).throw(OSError("x"))
    assert state(c2) == want


def test_unreadable_lock_records_close_the_buyers_switch_only():
    got = state(make([row(1, stake=False)], Store(fail=True)))
    assert (got["open"], got["lockers_open"], got["buyers_open"]) == (True, True, False)


def test_an_empty_pool_closes_everything():
    c1 = make([], Store())
    c1._pool_cache = (0, NOW)
    got = state(c1)
    assert (got["open"], got["lockers_open"], got["buyers_open"]) == (False, False, False)


# --------------------------------------------------------------------------- feature off


@given(st.lists(st.integers(0, 600_000_000), max_size=6), st.booleans())
@settings(max_examples=80, deadline=None)
def test_with_no_stake_feature_on_the_state_is_the_gate_alone(earnings, failing):
    """No lock records (production today): no switches written (both are then the gate
    when read), and ``open`` / ``fill_bp`` are exactly the one gate's reading."""
    rows = [row(e, stake=False, i=i) for i, e in enumerate(earnings)]
    c1 = make(rows, None)
    if failing:
        c1.chain.pool_inputs = lambda *a: (_ for _ in ()).throw(RuntimeError("down"))
    got = state(c1)
    assert set(got) == {"open", "fill_bp"}
    earned = sum(earnings)
    if failing:
        assert got == {"open": True, "fill_bp": None}
    else:
        assert got == {
            "open": earned * 10_000 // POOL_ND < 9_500,
            "fill_bp": earned * 10_000 // POOL_ND,
        }


@given(st.lists(st.integers(0, 400_000_000), max_size=6))
@settings(max_examples=80, deadline=None)
def test_with_lock_records_but_no_lock_both_switches_equal_the_gate(earnings):
    """Lockers 0 and reserve 0 (no day record): both switches are the gate."""
    rows = [row(e, stake=False, i=i) for i, e in enumerate(earnings)]
    got = state(make(rows, Store(l_num=None)))
    assert got["lockers_open"] == got["buyers_open"] == got["open"]


# --------------------------------------------------------------------------- property

EPS = 5_000_000  # the largest single earning: 0.5% of the pool


@given(
    st.lists(st.tuples(st.booleans(), st.integers(1, EPS)), max_size=400),
    st.integers(0, 5),
)
@settings(max_examples=150, deadline=None)
def test_buyers_never_enter_the_reserve_and_lockers_can_always_reach_it(steps, l_num):
    """Any interleaving of locker and buyer settlements, each admitted only while its own
    switch (read from ``pool_state`` over the rows so far) is open:

    - every buyer admitted saw ``buyers + max(reserve, lockers) < 95%``, so the buyers' total
      never passes ``95% - reserve`` by more than the one answer admitted last;
    - afterwards, lockers who keep coming are admitted until they hold their reserve (less
      that one answer), whatever the buyers did first."""
    store = Store(l_num=l_num, l_den=5)
    reserve = POOL_ND * l_num * (5 - l_num) // 25
    rows: list[dict] = []
    buyers = lockers = 0
    for i, (is_locker, earn) in enumerate(steps):
        got = state(make(rows, store))
        if not got["lockers_open" if is_locker else "buyers_open"]:
            continue
        if not is_locker:
            assert buyers + max(reserve, lockers) < POOL_ND * 95 // 100 + 1
        rows.append(row(earn, stake=is_locker, i=i))
        if is_locker:
            lockers += earn
        else:
            buyers += earn
    assert buyers <= POOL_ND * 95 // 100 - reserve + EPS or buyers == 0
    # Lockers now keep coming, one answer of EPS at a time.
    i = len(steps)
    while state(make(rows, store))["lockers_open"]:
        rows.append(row(EPS, stake=True, i=i))
        lockers += EPS
        i += 1
    assert lockers >= reserve - EPS


# --------------------------------------------------------------------------- snapshot


def _doc(pool):
    relay = make_relay(1)
    workers = [worker_doc(relay, "wk_1", [route_doc("wk_1")])]
    return snap.snapshot_document(workers, written_at=T0, pool=pool)


def test_with_the_switches_the_file_is_version_5_and_both_are_read(tmp_path):
    path = tmp_path / "s.json"
    doc = _doc({"open": True, "fill_bp": 10, "lockers_open": True, "buyers_open": False})
    assert doc["version"] == snap.VERSION == 5
    snap.write_snapshot(path, doc)
    loaded = snap.load_snapshot(path, now=T0)
    assert (loaded.version, loaded.pool_open, loaded.lockers_open, loaded.buyers_open) == (
        5,
        True,
        True,
        False,
    )


def test_without_them_the_file_stays_version_4_which_an_older_reader_accepts(tmp_path):
    """Control without a stake feature (production today), the new build: the file is
    exactly what the build before the switches wrote and read (its version 4 schema), so a
    restart of control first, then serve, keeps serve's miners."""
    for pool in ({"open": False, "fill_bp": 9_600}, None):
        doc = _doc(pool)
        assert doc["version"] == snap.VERSION_ONE_POOL_GATE == 4
        old = snap._VALIDATORS[snap.VERSION_ONE_POOL_GATE]
        assert not list(old.iter_errors(doc))  # the previous build's own check
        path = tmp_path / "s.json"
        snap.write_snapshot(path, doc)
        loaded = snap.load_snapshot(path, now=T0)
        # A version 4 file: both switches are the one gate it carries.
        gate = True if pool is None else pool["open"]
        assert (loaded.lockers_open, loaded.buyers_open, loaded.pool_open) == (gate,) * 3


def test_a_version_4_file_from_an_older_control_is_read_by_the_new_serve(tmp_path):
    """Serve upgraded first, control still the old build: its file loads, both switches
    are its gate, and the relay keeps (or drops) its miners exactly as before."""
    for gate in (True, False):
        doc = _doc({"open": gate, "fill_bp": 1})
        path = tmp_path / f"s{gate}.json"
        path.write_text(json.dumps(doc))
        supplier = MinerRelaySupplier(path, clock=lambda: T0)
        assert supplier.pool_switches() == (gate, gate)
        assert len(supplier.routes()) == (1 if gate else 0)


def test_a_version_5_pool_must_carry_both_switches(tmp_path):
    doc = _doc({"open": True, "fill_bp": 1, "lockers_open": True, "buyers_open": True})
    del doc["pool"]["buyers_open"]
    path = tmp_path / "s.json"
    path.write_text(json.dumps(doc))
    try:
        snap.load_snapshot(path, now=T0)
    except snap.SnapshotMalformed:
        pass
    else:  # pragma: no cover
        raise AssertionError("a version 5 pool without buyers_open loaded")


def test_the_relay_offers_miners_while_either_switch_is_open(tmp_path):
    path = tmp_path / "s.json"
    for lockers, buyers, offered in (
        (True, True, 1),
        (True, False, 1),
        (False, True, 1),
        (False, False, 0),
    ):
        pool = {"open": lockers, "fill_bp": 1, "lockers_open": lockers, "buyers_open": buyers}
        snap.write_snapshot(path, _doc(pool))
        supplier = MinerRelaySupplier(path, clock=lambda: T0)
        assert len(supplier.routes()) == offered
        assert supplier.pool_switches() == (lockers, buyers)


def test_the_snapshot_write_carries_what_pool_state_gave(tmp_path):
    """``pool_state``'s extra amounts are for /health only; the file holds the four
    fields."""
    pool = {
        "open": True,
        "fill_bp": 5,
        "lockers_open": True,
        "buyers_open": False,
        "lockers_nd": 1,
        "buyers_nd": 2,
        "reserve_nd": 3,
    }
    doc = _doc(pool)
    assert doc["pool"] == {"open": True, "fill_bp": 5, "lockers_open": True, "buyers_open": False}
