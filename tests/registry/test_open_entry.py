"""Open miner entry (FUGAL_GATEWAY_MINERS_OPEN, owner decision 2026-12-16) and the deny list.

With open entry every hotkey registered on the subnet at a finalized block counts as
invited: its first signed write puts it on the invite list after the chain check. Off (the
default) nothing changes. The deny list bans a hotkey in either mode, invited or not.
"""

from __future__ import annotations

import pytest

from fugal_gateway.config import ConfigError, MinerConfig
from fugal_gateway.control import load_deny_list
from tests.fakes.relay import FakeRelay, TestMiner
from tests.registry.conftest import NETUID, build_world


def code(resp):
    return resp.json()["error"]["code"]


@pytest.fixture
def open_world(tmp_path):
    w = build_world(tmp_path, config={"open_entry": True})
    yield w
    w.store.close()


def stranger_on(world, seed: int, *, uid: int | None = 30, endpoint: str = "https://relay-s.test"):
    m = TestMiner(seed=seed)
    if uid is not None:
        world.chain.register(NETUID, m.address, uid=uid)
    relay = world.net.add(FakeRelay(hotkey=m.address, endpoint=endpoint))
    return m, relay


async def test_off_by_default_an_unknown_hotkey_is_refused(world):
    assert world.registry.config.open_entry is False
    m, relay = stranger_on(world, 41)
    resp = await world.register(relay, m)
    assert (resp.status_code, code(resp)) == (403, "unknown_hotkey")
    assert world.store.miner(m.address) is None


async def test_open_entry_admits_a_registered_hotkey_and_invites_it(open_world):
    w = open_world
    m, relay = stranger_on(w, 42)
    resp = await w.register(relay, m)
    assert resp.status_code == 200, resp.text
    row = w.store.miner(m.address)
    assert row is not None and row.invited and row.uid == 30
    # From here every rule is the invited miner's: offers, checks, activity.
    assert (await w.offer(1000, miner=m)).status_code == 200
    await w.probes(2)
    assert w.status(m)["workers"][0]["state"] == "active"


async def test_open_entry_refuses_a_hotkey_not_registered_on_the_subnet(open_world):
    w = open_world
    m, relay = stranger_on(w, 43, uid=None)
    resp = await w.register(relay, m)
    assert (resp.status_code, code(resp)) == (403, "not_registered_on_subnet")
    assert w.store.miner(m.address) is None  # nothing stored for a stranger
    assert relay.requests == []


async def test_open_entry_admits_on_an_offer_too(open_world):
    w = open_world
    m, _ = stranger_on(w, 44)
    resp = await w.offer(1000, miner=m)
    assert resp.status_code == 200, resp.text
    assert w.store.miner(m.address).invited


async def test_open_entry_fails_closed_when_the_chain_is_down(open_world):
    w = open_world
    m, relay = stranger_on(w, 45)
    w.chain.fail("uid_of")
    resp = await w.register(relay, m)
    assert (resp.status_code, code(resp)) == (503, "chain_unavailable")
    assert w.store.miner(m.address) is None


async def test_open_entry_undoes_an_uninvite_but_not_a_suspension(open_world):
    w = open_world
    wid = await w.make_active()
    w.registry.revoke_invite(w.miner.address)
    assert w.status()["workers"][0]["reason"] == "not_invited"
    # The miner's next write invites it again: uninvite is not how a miner is removed.
    assert (await w.register()).status_code == 200
    assert w.store.miner(w.miner.address).invited
    w.registry.suspend_hotkey(w.miner.address, "test")
    assert (await w.register()).status_code == 200  # a write is still accepted ...
    state = w.registry.worker_state(w.store.worker(wid), w.store.miner(w.miner.address), w.clock.t)
    assert state[0] == "suspended"  # ... and serves nothing


async def test_a_denied_hotkey_is_refused_and_never_served(tmp_path):
    probe = TestMiner(seed=1)  # build_world's own miner
    w = build_world(
        tmp_path, config={"open_entry": True, "denied_hotkeys": frozenset({probe.address})}
    )
    try:
        resp = await w.register()
        assert (resp.status_code, code(resp)) == (403, "denied")
        assert w.store.workers() == []
    finally:
        w.store.close()


async def test_denying_an_invited_active_miner_suspends_its_workers(tmp_path):
    w = build_world(tmp_path)
    try:
        await w.make_active()
        assert w.status()["workers"][0]["state"] == "active"
        w.registry.config = type(w.registry.config)(
            **{**w.registry.config.__dict__, "denied_hotkeys": frozenset({w.miner.address})}
        )
        worker = w.status()["workers"][0]
        assert (worker["state"], worker["reason"]) == ("suspended", "denied")
        snap = w.registry.build_snapshot(w.clock.t)
        assert snap["workers"] == []
        assert w.status()["invited"] is False
    finally:
        w.store.close()


def test_deny_file_parsing(tmp_path):
    a, b = TestMiner(seed=51).address, TestMiner(seed=52).address
    f = tmp_path / "deny.txt"
    f.write_text(f"# comment\n\n{a}  # why\n{b}\n", encoding="utf-8")
    assert load_deny_list(str(f)) == frozenset({a, b})
    assert load_deny_list("") == frozenset()
    f.write_text(f"{a}\nnot-a-hotkey\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="line 2"):
        load_deny_list(str(f))
    with pytest.raises(ConfigError, match="not readable"):
        load_deny_list(str(tmp_path / "missing.txt"))


def test_settings_default_off():
    cfg = MinerConfig.from_env({})
    assert (cfg.open_entry, cfg.deny_path) == (False, "")
    cfg = MinerConfig.from_env(
        {"FUGAL_GATEWAY_MINERS_OPEN": "1", "FUGAL_GATEWAY_MINERS_DENY_FILE": "/x/deny.txt"}
    )
    assert (cfg.open_entry, cfg.deny_path) == (True, "/x/deny.txt")
