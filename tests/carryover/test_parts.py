"""The carry-over's parts: the sealed envelope, the gate, the peers list, the fresh start
with the ledger seed (the bridge from 15d), the attest service's endpoints and the
serve/control start-up hook."""

from __future__ import annotations

import io
import secrets
import tarfile
import threading

import pytest

from fugal_gateway.carryover import channel, gate, handoff, peers
from fugal_gateway.finalizer import FinalizerState
from fugal_gateway.finalizer.epoch import PUBLISHED

from .helpers import (
    ENTRY,
    OTHER_SEED,
    PEERS_SEED,
    T0,
    chain,
    make_td,
    peers_doc,
    signer,
)

# --------------------------------------------------------------------------- channel


def _pair():
    key = channel.new_private_key()
    return key, channel.public_bytes(key)


def _quote(rd: bytes) -> bytes:
    return b"Q" + rd


def _seal(data: bytes, pub: bytes, nonce: bytes) -> bytes:
    out = io.BytesIO()
    channel.seal_stream(io.BytesIO(data), out, target_pub=pub, nonce=nonce, source_quote=_quote)
    return out.getvalue()


def _open(env: bytes, key, *, check=lambda h: None) -> bytes:
    out = io.BytesIO()
    channel.open_stream(
        io.BytesIO(env), out, private_key=key, check_header=check, max_bytes=1 << 30
    )
    return out.getvalue()


@pytest.mark.parametrize("size", [0, 5, channel.CHUNK, 2 * channel.CHUNK + 7])
def test_the_envelope_round_trips(size):
    key, pub = _pair()
    nonce = secrets.token_bytes(32)
    data = secrets.token_bytes(size)
    seen = {}

    def check(h):
        seen["rd"] = bytes.fromhex(h["source_attestation"])[1:]

    assert _open(_seal(data, pub, nonce), key, check=check) == data
    epk = bytes.fromhex(channel.read_header(io.BytesIO(_seal(b"", pub, nonce)))[0]["epk"])
    assert len(epk) == 32
    assert len(seen["rd"]) == 64


def test_the_header_check_runs_before_any_decryption():
    key, pub = _pair()
    env = _seal(b"secret state", pub, secrets.token_bytes(32))

    def refuse(_h):
        raise handoff.CarryoverError("no")

    out = io.BytesIO()
    with pytest.raises(handoff.CarryoverError):
        channel.open_stream(
            io.BytesIO(env), out, private_key=key, check_header=refuse, max_bytes=1 << 20
        )
    assert out.getvalue() == b""


def test_truncation_trailing_bytes_and_another_key_are_refused():
    key, pub = _pair()
    env = _seal(secrets.token_bytes(channel.CHUNK + 10), pub, secrets.token_bytes(32))
    with pytest.raises(channel.ChannelError, match="truncated"):
        _open(env[: len(env) - (10 + channel.TAG + 4)], key)
    with pytest.raises(channel.ChannelError, match="after the final"):
        _open(env + b"x", key)
    other, _ = _pair()
    with pytest.raises(channel.ChannelError, match="another TD"):
        _open(env, other)


def test_the_two_bindings_are_domain_separated():
    pub, nonce = secrets.token_bytes(32), secrets.token_bytes(32)
    assert channel.target_report_data(pub, nonce) != channel.source_report_data(pub, pub, nonce)


# --------------------------------------------------------------------------- gate


def test_a_new_volume_awaits_and_an_old_one_is_live(tmp_path):
    assert gate.init_state(tmp_path / "a")["state"] == gate.AWAITING
    (tmp_path / "b" / "journal").mkdir(parents=True)
    (tmp_path / "b" / "journal" / "journal.sqlite").write_bytes(b"")
    assert gate.init_state(tmp_path / "b")["state"] == gate.LIVE


def test_writers_park_until_live_then_watch_for_a_fence(tmp_path):
    gate.init_state(tmp_path)
    done = {}

    def run():
        done["doc"] = gate.wait_until_live(tmp_path, "control", poll_s=0.01)

    t = threading.Thread(target=run)
    t.start()
    for _ in range(500):
        if gate.parked_since(tmp_path, "control") is not None:
            break
        threading.Event().wait(0.01)
    assert gate.parked_since(tmp_path, "control") is not None
    gate.write_state(tmp_path, gate.LIVE, first_epoch=12)
    t.join(5)
    assert done["doc"]["first_epoch"] == 12
    assert gate.parked_since(tmp_path, "control") is None  # cleared once it runs

    fired = []
    w = gate.FenceWatch(tmp_path, on_fence=fired.append)
    assert not w.check()
    gate.write_state(tmp_path, gate.FENCED, fenced_at=T0)
    assert w.check() and fired == [gate.FENCED]
    assert w.check() and fired == [gate.FENCED]  # once


def test_state_fields_carry_over_and_none_clears(tmp_path):
    gate.write_state(tmp_path, gate.FENCED, fenced_at=5)
    assert gate.write_state(tmp_path, gate.HANDED_OFF)["fenced_at"] == 5
    assert gate.write_state(tmp_path, gate.LIVE, fenced_at=None)["fenced_at"] is None


# --------------------------------------------------------------------------- peers


def test_peers_list_rules():
    pk = signer().public_key_hex
    good = peers_doc()
    assert peers.verify(good, pk, network="test", now=T0).entries == (ENTRY,)
    with pytest.raises(peers.PeersError, match="network"):
        peers.verify(good, pk, network="finney", now=T0)
    with pytest.raises(peers.PeersError, match="expired"):
        peers.verify(good, pk, network="test", now=T0 + 2 * 86400)
    with pytest.raises(peers.PeersError, match="signature"):
        peers.verify(peers_doc(seed=OTHER_SEED), pk, network="test", now=T0)
    with pytest.raises(peers.PeersError, match="hand-off is off"):
        peers.verify(good, "", network="test", now=T0)
    with pytest.raises(peers.PeersError, match="30 days"):
        peers.sign(signer(PEERS_SEED), [ENTRY], T0, T0 + 31 * 86400, network="test")


# --------------------------------------------------------------------------- fresh + seed


def _ledger_tar(root, tmp_path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(root / "ledger" / "inference", arcname="inference")
    return buf.getvalue()


def test_the_15d_bridge_seed_then_fresh_publishes_no_epoch_twice(tmp_path):
    """A TD that cannot export publishes epoch 9; the new TD takes 9's public files, starts
    fresh at 10 and publishes 10, never 9."""
    from tests.finalizer.helpers import serve

    old = make_td(tmp_path, "old")
    old.carry.fresh(None)
    j = old.journal()
    serve(j, earn_pico=2_000_000)
    assert (9, "published") in old.finalizer(j, chain(head=1010)).tick().actions()
    j.close()

    new = make_td(tmp_path, "new")
    seed = tmp_path / "seed.tar.gz"
    seed.write_bytes(_ledger_tar(old.root, tmp_path))
    assert new.carry.seed_ledger(seed) == {"seeded_epochs": 1, "first": 9, "last": 9}
    assert FinalizerState(new.root / "miners" / "finalizer").get(9).status == PUBLISHED
    assert new.carry.fresh(10)["first_epoch"] == 10
    with pytest.raises(handoff.CarryoverError, match="only while awaiting"):
        new.carry.seed_ledger(seed)

    j = new.journal()
    serve(j, earn_pico=4_000_000)
    res = new.finalizer(j, chain(head=1110), first_epoch=10).tick()
    assert res.actions() == [(10, "closed"), (10, "published")]
    j.close()
    a = old.root / "ledger" / "inference" / "v1"
    b = new.root / "ledger" / "inference" / "v1"
    epoch9 = [p.name for p in a.iterdir() if p.is_dir()]
    assert len(epoch9) == 1
    for f in (a / epoch9[0]).iterdir():
        assert (b / epoch9[0] / f.name).read_bytes() == f.read_bytes()


def test_a_seed_the_ledger_key_did_not_sign_is_refused(tmp_path):
    from tests.finalizer.helpers import serve

    old = make_td(tmp_path, "old")
    old.carry.fresh(None)
    j = old.journal()
    serve(j)
    old.finalizer(j, chain(head=1010)).tick()
    j.close()
    new = make_td(tmp_path, "new")
    new.carry.ledger_public_key = lambda: signer(OTHER_SEED).public_key
    seed = tmp_path / "seed.tar.gz"
    seed.write_bytes(_ledger_tar(old.root, tmp_path))
    with pytest.raises(handoff.CarryoverError, match="does not check"):
        new.carry.seed_ledger(seed)
    assert FinalizerState(new.root / "miners" / "finalizer").get(9) is None


def test_fresh_is_refused_on_a_td_that_holds_state(tmp_path):
    td = make_td(tmp_path, "td")
    td.journal().close()
    with pytest.raises(handoff.CarryoverError, match="already holds state"):
        td.carry.fresh(None)


def test_fresh_ignores_the_live_loops_status_days(tmp_path):
    # The live loop does not wait for the state gate and writes its status days every minute,
    # so a TD up for a minute has the file; fresh must still be allowed (rehearsal 2026-12-15).
    td = make_td(tmp_path, "td")
    days = td.carry.root / "state" / "live-status-days.json"
    days.parent.mkdir(parents=True, exist_ok=True)
    days.write_text("{}")
    td.carry.fresh(None)
    assert td.carry.status()["state"] == "live"


# --------------------------------------------------------------------------- the service


def _client(tmp_path, token="op-token-for-tests-" + "x" * 32):
    from starlette.testclient import TestClient

    from fugal_gateway.attest import service

    cfg = service.AttestConfig.from_env(
        {
            "FUGAL_ATTEST_MOCK": "1",
            "FUGAL_ATTEST_PUBLIC_HOST": "api-test.example.com",
            "FUGAL_ATTEST_SECRETS_DIR": str(tmp_path / "secrets"),
            "FUGAL_ATTEST_STATE_ROOT": str(tmp_path / "vol"),
            "FUGAL_ATTEST_PEERS_PUBKEY": signer().public_key_hex,
            "FUGAL_ATTEST_NETWORK": "test",
        }
    )
    _public, prov, store = service.build(cfg)
    return TestClient(prov), store, token


def test_the_endpoints_need_the_pushed_operator_token(tmp_path):
    client, store, token = _client(tmp_path)
    assert client.get("/carryover/status").status_code == 401  # nothing pushed yet
    store.accept({"supabase_service_key": "test-service-key", "operator_token": token})
    assert client.get("/carryover/status").status_code == 401
    bad = {"authorization": "Bearer wrong"}
    assert client.post("/carryover/fresh", json={}, headers=bad).status_code == 401
    auth = {"authorization": f"Bearer {token}"}
    st = client.get("/carryover/status", headers=auth).json()
    assert st["state"] == gate.AWAITING and st["mock"] is True
    assert "op-token" not in str(st)
    r = client.post("/carryover/fresh", json={"first_epoch": 7}, headers=auth)
    assert r.status_code == 200 and r.json()["first_epoch"] == 7
    assert client.post("/carryover/fresh", json={}, headers=auth).status_code == 409
    assert client.post("/carryover/fence", headers=auth).json()["state"] == gate.FENCED
    r = client.post("/carryover/export", json={"answer": {}}, headers=auth)
    assert r.status_code == 400


def test_the_attest_settings_are_checked(tmp_path):
    from fugal_gateway.attest import service

    base = {"FUGAL_ATTEST_PUBLIC_HOST": "api-test.example.com"}
    for extra, words in (
        ({"FUGAL_ATTEST_STATE_ROOT": "rel"}, "absolute"),
        ({"FUGAL_ATTEST_PEERS_PUBKEY": "zz"}, "64 hex"),
        ({"FUGAL_ATTEST_NETWORK": "main"}, "finney or test"),
        (
            {"FUGAL_ATTEST_STATE_ROOT": str(tmp_path), "FUGAL_ATTEST_PROVISION_LISTEN": "off"},
            "provisioning port",
        ),
    ):
        with pytest.raises(service.AttestConfigError, match=words):
            service.AttestConfig.from_env({**base, **extra})


def test_control_takes_a_fresh_start_first_epoch(tmp_path, monkeypatch):
    from fugal_gateway import cli

    gate.write_state(tmp_path, gate.LIVE, first_epoch=42)
    started = []
    monkeypatch.setattr(gate.FenceWatch, "start", lambda self: started.append(self) or self)
    env: dict[str, str] = {}
    cli.state_gate_start(str(tmp_path), "control", env, io.StringIO())
    assert env["FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH"] == "42" and started
    env = {"FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH": "50"}
    cli.state_gate_start(str(tmp_path), "control", env, io.StringIO())
    assert env["FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH"] == "50"  # the compose wins
    env = {}
    cli.state_gate_start(str(tmp_path), "gateway", env, io.StringIO())
    assert env == {}


# --------------------------------------------------------------------------- the real check


def test_the_tdx_peer_check_is_the_relay_quote_check_with_the_peers_list():
    from tests.registry.test_attest import BASE, COMPOSE, ORDER, Blocks

    rd = bytes(range(64))
    blob = b"\x04\x00" + b"q" * 30 + rd
    entries = [f"{BASE}:{COMPOSE}"]
    blocks = Blocks()
    v = handoff.TdxPeerVerifier(pccs_url="https://pccs.test", blocks=blocks)
    assert v.check(blob, rd, entries) == f"{BASE}:{COMPOSE}"
    assert blocks.calls == ORDER
    with pytest.raises(handoff.CarryoverError, match="compose_hash_not_approved"):
        v.check(blob, rd, [f"{BASE}:{'ab' * 32}"])
    with pytest.raises(handoff.CarryoverError, match="report_data"):
        v.check(blob, bytes(64), entries)
    with pytest.raises(handoff.CarryoverError, match="debug_td"):
        handoff.TdxPeerVerifier(pccs_url="x", blocks=Blocks(debug=True)).check(blob, rd, entries)


def test_the_offline_tools_sign_a_list_the_td_accepts(tmp_path):
    from fugal_gateway import cli
    from tests.finalizer.helpers import TEST_SEED

    key = tmp_path / "peers.key"
    key.write_bytes(PEERS_SEED)
    key.chmod(0o600)
    entries = tmp_path / "entries"
    entries.write_text(f"# old and new gateway\n{ENTRY}\n")
    out = io.StringIO()
    assert cli.main(["carryover", "pubkey", "--key", str(key)], {}, out) == 0
    assert out.getvalue().strip() == signer().public_key_hex
    out = io.StringIO()
    argv = ["carryover", "sign-peers", "--key", str(key), "--entries", str(entries)]
    assert cli.main([*argv, "--network", "test", "--issued-at", str(T0)], {}, out) == 0
    got = peers.verify(out.getvalue().encode(), signer().public_key_hex, network="test", now=T0)
    assert got.entries == (ENTRY,) and got.expires_at == T0 + 7 * 86400
    assert TEST_SEED.hex() not in out.getvalue() and PEERS_SEED.hex() not in out.getvalue()
