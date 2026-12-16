"""Mechanism 1 in the sealed gateway (go-live item 10): the operator's miner endpoints behind
the operator token, the miner-supply kill switch, the signed approved relay list (owner
decision D7) and the miner terms from measured settings. Nothing leaves the process."""

from __future__ import annotations

import hashlib
import json
import pathlib
import time

import pytest

from fugal_gateway import control
from fugal_gateway.config import ConfigError, MinerConfig
from fugal_gateway.finalizer.sign import ArtifactSigner
from fugal_gateway.opsview import OpsView
from fugal_gateway.registry import RegistryStore, approved_doc, supply_switch
from fugal_gateway.sealed_serving import SealedServing
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier
from tests.app import world as W
from tests.suppliers.test_miner_relay_helpers import Clock, make_relay, worker_doc, write

TOKEN = "operator-token-" + "e" * 40
OPS = {"authorization": "Bearer " + TOKEN}
HOTKEY = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"  # the well-known test address
BASE = "a" * 64
APP = "b" * 64
APP2 = "c" * 64


def signer(seed: str = "11") -> ArtifactSigner:
    return ArtifactSigner.from_bytes((seed * 32).encode())


# --------------------------------------------------------------------------- kill switch


def test_the_switch_file_turns_supply_off_and_on(tmp_path):
    path = supply_switch.off_path(str(tmp_path))
    assert supply_switch.state(path) == {"supply": "on"}
    st = supply_switch.switch_off(path, "bad receipts", now=123)
    assert st == {"supply": "off", "since": 123, "reason": "bad receipts"}
    # A second "off" keeps the first time and reason.
    assert supply_switch.switch_off(path, "again", now=999)["since"] == 123
    pathlib.Path(path).write_text("not json")
    assert supply_switch.state(path)["supply"] == "off"  # unreadable still means OFF
    assert supply_switch.switch_on(path) == {"supply": "on"}
    assert supply_switch.switch_on(path) == {"supply": "on"}  # idempotent
    with pytest.raises(ValueError):
        supply_switch.switch_off(path, "x" * 201)


def test_with_the_switch_off_no_miner_route_is_served(tmp_path):
    relay = make_relay(1)
    snap = tmp_path / "registry_snapshot.json"
    write(snap, [worker_doc(relay, "wk_1")])
    off = supply_switch.off_path(str(tmp_path))
    supplier = MinerRelaySupplier(snap, clock=Clock(), off_path=off)
    assert len(supplier.routes()) == 1
    supply_switch.switch_off(off, "drill")
    assert supplier.routes() == ()
    assert supplier.status()["snapshot"] == "off"
    supply_switch.switch_on(off)
    assert len(supplier.routes()) == 1  # back at the next request, no restart


# --------------------------------------------------------------------------- operator view


@pytest.fixture
async def miners_world(tmp_path):
    w = W.build_world(tmp_path)
    mdir = tmp_path / "miners"
    mdir.mkdir()
    RegistryStore(str(mdir / "registry.sqlite")).close()  # what control creates at start
    pub = signer().public_key_hex
    ops = OpsView(
        hashlib.sha256(TOKEN.encode()).hexdigest(),
        miners_dir=str(mdir),
        approved=(str(mdir / "relay-approved.signed.json"), "", pub),
    )
    w.gw.sealed = SealedServing(ops=ops)
    yield w, mdir
    await w.aclose()


async def _post(w, path, body=None, headers=OPS, content=None):
    async with w.client() as c:
        if content is not None:
            return await c.post(path, content=content, headers=headers)
        return await c.post(path, json=body, headers=headers)


async def test_invite_list_suspend_and_unsuspend_without_a_shell(miners_world):
    w, mdir = miners_world
    r = await _post(w, "/ops/v1/miners/invite", {"hotkey": HOTKEY})
    assert r.status_code == 200 and r.json()["invited"] is True
    r = await w.get("/ops/v1/miners", OPS)
    doc = r.json()
    assert r.status_code == 200 and doc["known"] == 1 and doc["invited"] == 1
    assert doc["miners"][0]["hotkey"] == HOTKEY and doc["supply"] == {"supply": "on"}
    assert r.headers["cache-control"] == "no-store"
    r = await _post(w, "/ops/v1/miners/suspend", {"target": HOTKEY, "note": "drill"})
    assert r.status_code == 200 and r.json()["suspended"] is True
    store = RegistryStore(str(mdir / "registry.sqlite"))
    try:
        m = store.miner(HOTKEY)
        assert m.admin_suspended and m.admin_note == "drill"
    finally:
        store.close()
    r = await _post(w, "/ops/v1/miners/unsuspend", {"target": HOTKEY})
    assert r.status_code == 200 and r.json()["suspended"] is False
    r = await _post(w, "/ops/v1/miners/uninvite", {"hotkey": HOTKEY})
    assert r.status_code == 200 and r.json()["changed"] is True


async def test_bad_requests_are_400_and_name_no_value(miners_world):
    w, _ = miners_world
    r = await _post(w, "/ops/v1/miners/invite", {"hotkey": "not-a-hotkey"})
    assert r.status_code == 400 and "SS58" in r.json()["error"]["message"]
    r = await _post(w, "/ops/v1/miners/suspend", {"target": HOTKEY})
    assert r.status_code == 400 and "no such miner" in r.json()["error"]["message"]
    r = await _post(w, "/ops/v1/miners/supply", {"on": "no"})
    assert r.status_code == 400
    r = await _post(w, "/ops/v1/miners/delete-all", {})
    assert r.status_code == 404


async def test_every_miner_endpoint_needs_the_operator_token(miners_world):
    w, mdir = miners_world
    anon = {"x-forwarded-for": "203.0.113.9"}
    r = await _post(w, "/ops/v1/miners/supply", {"on": False}, headers=anon)
    assert r.status_code == 401
    assert not (mdir / supply_switch.OFF_FILE).exists()
    r = await _post(w, "/ops/v1/miners/invite", {"hotkey": HOTKEY}, headers=anon)
    assert r.status_code == 401
    r = await w.get("/ops/v1/miners", anon)
    assert r.status_code == 401


async def test_the_kill_switch_over_the_operator_view(miners_world):
    w, mdir = miners_world
    r = await _post(w, "/ops/v1/miners/supply", {"on": False, "reason": "receipt mismatch"})
    assert r.status_code == 200 and r.json()["supply"] == "off"
    assert (mdir / supply_switch.OFF_FILE).exists()
    r = await w.get("/ops/v1/miners/supply", OPS)
    assert r.json()["supply"] == "off" and r.json()["reason"] == "receipt mismatch"
    r = await _post(w, "/ops/v1/miners/supply", {"on": True})
    assert r.status_code == 200 and r.json() == {"action": "supply", "supply": "on"}
    assert not (mdir / supply_switch.OFF_FILE).exists()


async def test_without_miner_supply_the_miner_endpoints_are_404(tmp_path):
    w = W.build_world(tmp_path)
    try:
        w.gw.sealed = SealedServing(ops=OpsView(hashlib.sha256(TOKEN.encode()).hexdigest()))
        r = await w.get("/ops/v1/miners", OPS)
        assert r.status_code == 404
        r = await _post(w, "/ops/v1/miners/supply", {"on": False})
        assert r.status_code == 404
    finally:
        await w.aclose()


# --------------------------------------------------------------------------- D7: signed list


def test_a_signed_list_verifies_and_a_changed_one_does_not():
    s = signer()
    raw = approved_doc.sign(s, [f"{BASE}:{APP}"], 1000, "image 3")
    doc = approved_doc.verify(raw, s.public_key_hex)
    assert doc.entries == (f"{BASE}:{APP}",) and doc.issued_at == 1000
    assert doc.key_id == s.key_id
    tampered = json.loads(raw)
    tampered["payload"] = tampered["payload"].replace(APP, APP2)
    with pytest.raises(approved_doc.ApprovedDocError, match="does not verify"):
        approved_doc.verify(json.dumps(tampered).encode(), s.public_key_hex)
    with pytest.raises(approved_doc.ApprovedDocError, match="does not verify"):
        approved_doc.verify(raw, signer("22").public_key_hex)  # another key
    with pytest.raises(approved_doc.ApprovedDocError, match="hex64"):
        approved_doc.sign(s, [BASE], 1000)  # a bare base is never a live entry


def test_an_older_list_never_replaces_a_newer_one(tmp_path):
    s = signer()
    runtime = str(tmp_path / "approved.json")
    pub = s.public_key_hex
    approved_doc.install(runtime, "", pub, approved_doc.sign(s, [f"{BASE}:{APP}"], 2000))
    approved_doc.install(runtime, "", pub, approved_doc.sign(s, [f"{BASE}:{APP2}"], 3000))
    with pytest.raises(approved_doc.ApprovedDocError, match="not newer"):
        approved_doc.install(runtime, "", pub, approved_doc.sign(s, [f"{BASE}:{APP}"], 2000))
    assert approved_doc.load(runtime, "", pub).entries == (f"{BASE}:{APP2}",)


def test_seed_and_runtime_the_newer_wins_and_a_bad_runtime_never_falls_back(tmp_path):
    s = signer()
    pub = s.public_key_hex
    seed, runtime = tmp_path / "seed.json", tmp_path / "runtime.json"
    seed.write_bytes(approved_doc.sign(s, [f"{BASE}:{APP}"], 5000))
    assert approved_doc.load(str(runtime), str(seed), pub).source == "seed"
    runtime.write_bytes(approved_doc.sign(s, [f"{BASE}:{APP2}"], 4000))
    assert approved_doc.load(str(runtime), str(seed), pub).source == "seed"  # older runtime
    runtime.write_bytes(approved_doc.sign(s, [f"{BASE}:{APP2}"], 6000))
    assert approved_doc.load(str(runtime), str(seed), pub).source == "runtime"
    runtime.write_bytes(b'{"schema": "fugal-relay-approved/1"}')
    with pytest.raises(approved_doc.ApprovedDocError):
        approved_doc.load(str(runtime), str(seed), pub)


async def test_the_operator_pushes_a_signed_list(miners_world):
    w, mdir = miners_world
    r = await w.get("/ops/v1/miners/approved", OPS)
    assert r.status_code == 200 and r.json()["approved"] is None
    raw = approved_doc.sign(signer(), [f"{BASE}:{APP}"], int(time.time()), "image 3")
    r = await _post(w, "/ops/v1/miners/approved", content=raw)
    assert r.status_code == 200, r.text
    assert r.json()["approved"]["entries"] == [f"{BASE}:{APP}"]
    assert (mdir / "relay-approved.signed.json").read_bytes() == raw
    r = await _post(w, "/ops/v1/miners/approved", content=raw)  # the same again: not newer
    assert r.status_code == 400 and "not newer" in r.json()["error"]["message"]
    forged = approved_doc.sign(signer("33"), [f"{BASE}:{APP2}"], int(time.time()) + 10)
    r = await _post(w, "/ops/v1/miners/approved", content=forged)
    assert r.status_code == 400 and "does not verify" in r.json()["error"]["message"]
    r = await w.get("/ops/v1/miners/approved", OPS)
    assert r.json()["approved"]["entries"] == [f"{BASE}:{APP}"]


def test_control_reads_the_signed_list_and_starts_without_one(tmp_path):
    s = signer()
    runtime = tmp_path / "approved.json"
    miners = MinerConfig(
        enabled=True,
        state_dir=str(tmp_path),
        approved_path=str(runtime),
        approved_pubkey=s.public_key_hex,
    )
    assert control.approved_entries(miners) == ([], "")  # nothing pushed yet: no relay
    runtime.write_bytes(approved_doc.sign(s, [f"{BASE}:{APP}"], 1000))
    entries, digest = control.approved_entries(miners)
    assert entries == [f"{BASE}:{APP}"] and len(digest) == 64
    runtime.write_bytes(b"garbage")
    with pytest.raises(ConfigError, match="approved relay list"):
        control.approved_entries(miners)


def test_the_new_settings_parse_and_are_checked():
    env = {
        "FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY": "AB" * 32,
        "FUGAL_GATEWAY_RELAY_APPROVED": "/x/approved.json",
        "FUGAL_GATEWAY_MINERS_TERMS_VERSION": "3",
        "FUGAL_GATEWAY_MINERS_TERMS_FILE": "/app/src/deploy/miner-terms.production.md",
    }
    cfg = MinerConfig.from_env(env)
    assert cfg.approved_pubkey == "ab" * 32 and cfg.terms_version == "3"
    with pytest.raises(ConfigError, match="64 hex"):
        MinerConfig.from_env({"FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY": "abc"})
    with pytest.raises(ConfigError, match="PUBKEY"):
        MinerConfig.from_env({"FUGAL_GATEWAY_RELAY_APPROVED_SEED": "/x/seed.json"})
    with pytest.raises(ConfigError, match="go together"):
        MinerConfig.from_env({"FUGAL_GATEWAY_MINERS_TERMS_VERSION": "3"})


def test_the_cli_signs_a_list_the_gateway_accepts(tmp_path, capsys, monkeypatch):
    from fugal_gateway import cli

    monkeypatch.setattr(approved_doc, "subnet_approved", lambda net: {BASE: frozenset({APP})})

    key = tmp_path / "approval.key"
    key.write_text("44" * 32)
    key.chmod(0o600)
    entries = tmp_path / "entries.txt"
    entries.write_text(f"# image 3, base measured 2026-12-15\n{BASE}:{APP}\n")
    rc = cli.main(
        ["miners", "sign-approved", "--key", str(key), "--entries", str(entries)],
        env={},
    )
    assert rc == 0
    out = capsys.readouterr()
    pub = ArtifactSigner.from_file(str(key)).public_key_hex
    assert pub in out.err and "44" * 32 not in out.out + out.err  # never the private key
    doc = approved_doc.verify(out.out.encode(), pub)
    assert doc.entries == (f"{BASE}:{APP}",)


# --------------------------------------------------------------------------- terms


def test_terms_from_measured_settings_are_set_and_a_changed_text_is_refused(tmp_path):
    text = tmp_path / "terms.md"
    text.write_text("Version 3 terms.\n")
    miners = MinerConfig(
        enabled=True,
        state_dir=str(tmp_path),
        terms_version="3",
        terms_file=str(text),
        terms_url="https://example.invalid/terms",
    )
    control.set_terms(miners, miners.terms_version, miners.terms_file, url=miners.terms_url)
    control.set_terms(miners, miners.terms_version, miners.terms_file, url=miners.terms_url)
    assert control.load_terms(miners).version == "3"
    text.write_text("Version 3 terms, edited.\n")
    with pytest.raises(ConfigError, match="another text"):
        control.set_terms(miners, "3", str(text))


# --------------------------------------------------------------------------- S6 (review)


def test_a_list_for_another_network_or_before_the_floor_is_refused(tmp_path):
    s = signer()
    pub = s.public_key_hex
    test_list = approved_doc.sign(s, [f"{BASE}:{APP}"], 5000, network="test")
    with pytest.raises(approved_doc.ApprovedDocError, match="another network"):
        approved_doc.verify(test_list, pub, network="finney")
    assert approved_doc.verify(test_list, pub, network="test").issued_at == 5000
    old = approved_doc.sign(s, [f"{BASE}:{APP}"], 4000)
    runtime = str(tmp_path / "approved.json")
    # A fresh disk has nothing to compare with: the measured floor refuses the old list.
    with pytest.raises(approved_doc.ApprovedDocError, match="floor"):
        approved_doc.install(runtime, "", pub, old, min_issued_at=4500)
    newer = approved_doc.sign(s, [f"{BASE}:{APP2}"], 4600)
    assert approved_doc.install(runtime, "", pub, newer, min_issued_at=4500).issued_at == 4600


def test_sign_approved_refuses_what_validators_would_refuse(tmp_path, capsys, monkeypatch):
    from fugal_gateway import cli

    monkeypatch.setattr(approved_doc, "subnet_approved", lambda net: {BASE: frozenset({APP})})
    key = tmp_path / "approval.key"
    key.write_text("55" * 32)
    key.chmod(0o600)
    entries = tmp_path / "entries.txt"
    entries.write_text(f"{BASE}:{APP}\n{BASE}:{APP2}\n")
    rc = cli.main(["miners", "sign-approved", "--key", str(key), "--entries", str(entries)], env={})
    assert rc == 2
    err = capsys.readouterr().err
    assert APP2 in err and "validators' relay list" in err


def test_without_the_subnet_package_sign_approved_refuses(monkeypatch):
    import builtins

    real = builtins.__import__

    def no_subnet(name, *a, **k):
        if name.startswith("fugal_subnet"):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_subnet)
    with pytest.raises(approved_doc.ApprovedDocError, match="fugal-subnet package"):
        approved_doc.not_accepted_by_validators([f"{BASE}:{APP}"], "finney")


def test_the_approved_network_follows_the_chain_and_the_floor_parses():
    assert MinerConfig.from_env({}).approved_network == "finney"
    assert MinerConfig.from_env({"FUGAL_GATEWAY_CHAIN_NETWORK": "test"}).approved_network == "test"
    cfg = MinerConfig.from_env({"FUGAL_GATEWAY_RELAY_APPROVED_MIN_ISSUED_AT": "1765800000"})
    assert cfg.approved_min_issued_at == 1765800000


def test_the_first_signed_list_approves_images_2_and_3_on_both_gcp_bases(tmp_path, monkeypatch):
    """the owner's image-2 relay measured on base 19420d69 (the 2026-12-13 firmware roll); arm
    approves only f4be9383. The first signed list covers both bases, for relay image 2 and
    relay image 3 (relay 2.0.0, compose a4264d90; miners launch on it, 2026.12.15d), and
    sign-approved accepts them against the subnet's list (both bases pinned for finney)."""
    import pathlib

    image2 = "95f8572b85cfb01adb006b5244e3e79c603a36295576fc3b4327cb721eaf8aa1"
    image3 = "a4264d9051e413ffa6aca8d2c31f527cfc4fae0985465223b575812b551dd018"
    bases = (
        "f4be9383e31c6cc87707b2b01ace9114ed958435b524425677e63d65065aa427",
        "19420d69ab3736d24d2c1009d12b6855bc591e24fc48f1be985389fcac05f10e",
    )
    path = pathlib.Path(__file__).resolve().parents[2] / "deploy" / "relay-approved.first.entries"
    entries = approved_doc.entries_file(str(path))
    assert sorted(entries) == sorted(f"{b}:{i}" for b in bases for i in (image2, image3))
    monkeypatch.setattr(
        approved_doc,
        "subnet_approved",
        lambda net: {b: frozenset({image2, image3}) for b in bases},
    )
    assert approved_doc.not_accepted_by_validators(entries, "finney") == []
    raw = approved_doc.sign(signer(), entries, 1765800000, network="finney")
    assert set(approved_doc.verify(raw, signer().public_key_hex).entries) == set(entries)
