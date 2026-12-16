"""The pool gate (2026-12-13, owner plan M6): when the miners' collected earnings this epoch
reach 95% of the epoch's pool, the control process writes the snapshot with the pool closed
and the serving side offers no miner route until the next epoch, so no miner is paid below
its price by an over-full pool."""

from __future__ import annotations

import types

from fugal_gateway import control
from fugal_gateway.chain.reader import PoolInputs
from fugal_gateway.registry import snapshot as snap
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier
from tests.suppliers.test_miner_relay_helpers import (
    T0,
    make_relay,
    route_doc,
    worker_doc,
)

POOL_ND = 1_000_000_000  # $1 a epoch, as the chain reading below gives it


class Chain:
    def __init__(self):
        self.reads = 0

    def finalized_head(self):
        return types.SimpleNamespace(block=1000)

    def pool_inputs(self, netuid, mechid, block):
        self.reads += 1
        # Chosen so pool_ndollars comes to exactly POOL_ND.
        return PoolInputs(
            emission_alpha_rao=10**9,
            miner_share_ppb=10**9,
            mech_split_u16=65535,
            alpha_price_tao_ppb=10**9,
            tao_usd_micro=10**6,
        )


def fake_control(earned_nd: list[int]):
    rows = [
        {
            "request_id": f"r{i}",
            "state": "settled",
            "miner_earn_pico": n * 1000,
            "bill_micro": 1,
            "collected_micro": 1,
        }
        for i, n in enumerate(earned_nd)
    ]
    journal = types.SimpleNamespace(unassigned_miner_rows=lambda: rows)
    return types.SimpleNamespace(
        chain=Chain(),
        miners=types.SimpleNamespace(netuid=70),
        finalizer=types.SimpleNamespace(_journal=journal),
        _pool_cache=None,
    )


def state(ctl, now=0):
    return control.MinerControl.pool_state(ctl, now)


def test_the_pool_inputs_used_here_come_to_one_dollar():
    from fugal_gateway.finalizer.artifact import pool_alpha_rao, pool_ndollars

    p = Chain().pool_inputs(70, 1, 0)
    alpha = pool_alpha_rao(p.emission_alpha_rao, p.miner_share_ppb, p.mech_split_u16)
    assert pool_ndollars(alpha, p.alpha_price_tao_ppb, p.tao_usd_micro) == POOL_ND


def test_open_below_95_percent_closed_at_it():
    assert state(fake_control([500_000_000])) == {"open": True, "fill_bp": 5_000}
    assert state(fake_control([949_000_000])) == {"open": True, "fill_bp": 9_490}
    assert state(fake_control([900_000_000, 50_000_000])) == {"open": False, "fill_bp": 9_500}


def test_the_pool_is_read_from_the_chain_once_per_refresh():
    ctl = fake_control([1])
    state(ctl, now=0)
    state(ctl, now=control.POOL_REFRESH_S - 1)
    assert ctl.chain.reads == 1
    state(ctl, now=control.POOL_REFRESH_S)
    assert ctl.chain.reads == 2


def test_an_unreadable_chain_leaves_the_pool_open_and_says_so(caplog):
    ctl = fake_control([1])
    ctl.chain.pool_inputs = lambda *a: (_ for _ in ()).throw(RuntimeError("down"))
    assert state(ctl) == {"open": True, "fill_bp": None}
    assert "pool gate" in caplog.text


def test_a_closed_pool_in_the_snapshot_takes_every_miner_route_out(tmp_path):
    relay = make_relay(1)
    path = tmp_path / "snap.json"
    workers = [worker_doc(relay, "wk_1", [route_doc("wk_1")])]

    def supplier_with(pool):
        snap.write_snapshot(path, snap.snapshot_document(workers, written_at=T0, pool=pool))
        return MinerRelaySupplier(path, clock=lambda: T0)

    assert len(supplier_with({"open": True, "fill_bp": 100}).routes()) == 1
    assert supplier_with({"open": False, "fill_bp": 9_600}).routes() == ()
    assert len(supplier_with(None).routes()) == 1  # no reading: open
    loaded = snap.load_snapshot(path, now=T0)
    assert loaded.pool_open and loaded.pool_fill_bp is None
