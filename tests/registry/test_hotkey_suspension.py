"""An operator suspension is on the hotkey and sticks.

A worker's identity is hotkey plus endpoint, so a miner suspended per worker could come
back under a new host name or port. The operator suspends the hotkey: every worker it
has and every worker it registers later stays out of the snapshot until the operator
lifts it. Automatic health suspensions stay per worker.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fugal_gateway.registry.store import PROBATION, SUSPENDED, RegistryStore
from tests.fakes.relay import FakeRelay
from tests.registry.conftest import M_OK

FIXTURES = Path(__file__).parent / "fixtures"
ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
BOB = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"


async def test_a_suspended_miner_cannot_come_back_under_a_new_endpoint(world):
    wid = await world.make_active()
    assert world.registry.suspend_hotkey(world.miner.address, "under review") == 1
    assert world.worker()["reason"] == "suspended_by_operator"
    assert world.registry.build_snapshot()["workers"] == []

    # The same hotkey registers a fresh relay under another name: a new worker id.
    fresh = world.net.add(FakeRelay(hotkey=world.miner.address, endpoint="https://relay-9.test"))
    resp = await world.register(fresh)
    assert resp.status_code == 200, resp.text
    new_id = resp.json()["worker"]["worker_id"]
    assert new_id != wid
    assert resp.json()["worker"]["reason"] == "suspended_by_operator"
    seen = len(fresh.requests)
    await world.probes(M_OK + 1)
    assert len(fresh.requests) == seen  # nothing is sent to it, no secret, no spend
    assert world.registry.build_snapshot()["workers"] == []
    assert {w["reason"] for w in world.status()["workers"]} == {"suspended_by_operator"}

    # Lifted: every worker of the hotkey is back on probation and earns its way back.
    assert world.registry.unsuspend_hotkey(world.miner.address) == 2
    assert {w["reason"] for w in world.status()["workers"]} == {"health_probation"}
    await world.probes(M_OK)
    assert {w["state"] for w in world.status()["workers"]} == {"active"}
    assert len(world.registry.build_snapshot()["workers"]) == 2


async def test_suspending_by_worker_id_suspends_its_hotkey(world):
    wid = await world.make_active()
    world.registry.suspend_worker(wid, "investigating")
    assert world.store.miner(world.miner.address).admin_suspended
    assert world.store.miner(world.miner.address).admin_note == "investigating"
    world.registry.unsuspend_worker(wid)
    assert not world.store.miner(world.miner.address).admin_suspended


async def test_a_health_suspension_stays_per_worker(world):
    wid = await world.make_active()
    other = world.net.add(FakeRelay(hotkey=world.miner.address, endpoint="https://relay-9.test"))
    await world.register(other)
    await world.probes(M_OK)
    world.relay.unhealthy = True
    await world.probes(5)
    states = {w["worker_id"]: (w["state"], w["reason"]) for w in world.status()["workers"]}
    assert states[wid][0] == SUSPENDED and states[wid][1].startswith("health")
    assert [s for k, s in states.items() if k != wid] == [("active", "")]
    assert not world.store.miner(world.miner.address).admin_suspended


def test_a_version_1_registry_moves_worker_suspensions_up_to_the_hotkey(tmp_path):
    path = tmp_path / "registry.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript((FIXTURES / "registry_v1.sql").read_text())
    conn.close()
    store = RegistryStore(path)
    try:
        alice, bob = store.miner(ALICE), store.miner(BOB)
        assert alice.admin_suspended and alice.admin_note == "under review"
        assert not bob.admin_suspended
        # Both of Alice's workers are covered now, not only the one that was suspended.
        assert [w.admin_suspended for w in store.workers(ALICE)] == [True, True]
        assert [w.admin_suspended for w in store.workers(BOB)] == [False]
        store.set_hotkey_suspended(ALICE, False)
        assert {(w.admin_suspended, w.health_state) for w in store.workers(ALICE)} == {
            (False, PROBATION)
        }
    finally:
        store.close()
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()
