"""The provisioning port and the operator's push tool: what may cross, sealed to what, once.
No network: the port is called through the ASGI app; quotes are the mock or a recording."""

from __future__ import annotations

import ast
import json
import logging
import os
import secrets
import stat
from pathlib import Path

import gateway_push as gp
import pytest
import verify_gateway as vg
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.testclient import TestClient

from fugal_gateway import sealed_bundle
from fugal_gateway.attest import provision, sealed
from tests.attest.sealed_helpers import FETCHED_AT, fixture, recorded_collateral

ROOT = Path(__file__).resolve().parents[2]

SUPABASE = "sb_secret_" + "s" * 30
OPERATOR = "op_" + "o" * 30
VENICE = "vn-" + "v" * 30
LEDGER = (
    Ed25519PrivateKey.generate()
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    .decode()
)
BUNDLE = {
    "supabase_service_key": SUPABASE,
    "operator_token": OPERATOR,
    "supplier_keys": {"venice": VENICE},
    "ledger_signing_key": LEDGER,
}
VALUES = (SUPABASE, OPERATOR, VENICE)


def _literal_set(path: Path, name: str) -> set[str]:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            call = node.value
            assert isinstance(call, ast.Call) and call.func.id == "frozenset"
            return {e.value for e in call.args[0].elts}
    raise AssertionError(f"{name} not found in {path}")


def test_what_may_cross_is_the_reviewed_list():
    """Adding a field is a review: the one list (sealed_bundle.py), its module's text and the
    push tool's copy change together. The port keeps no list of its own."""
    expected = {
        "supabase_service_key",
        "operator_token",
        "supplier_keys",
        "ledger_signing_key",
        "wallet_link_secret",
        "acme_dns_token",
    }
    server = ROOT / "fugal_gateway/sealed_bundle.py"
    tool = ROOT / "verify/gateway_push.py"
    assert (
        _literal_set(server, "ALLOWED_FIELDS") == expected == _literal_set(tool, "ALLOWED_FIELDS")
    )
    assert sealed_bundle.ALLOWED_FIELDS == gp.ALLOWED_FIELDS == expected
    assert (
        sealed_bundle.REQUIRED_FIELDS
        == gp.REQUIRED_FIELDS
        == {"supabase_service_key", "operator_token"}
    )
    # No second list in the port's code.
    with pytest.raises(AssertionError, match="not found"):
        _literal_set(ROOT / "fugal_gateway/attest/provision.py", "ALLOWED_FIELDS")
    doc = sealed_bundle.__doc__ or ""
    assert all(name in doc for name in expected)


@pytest.fixture()
def store(tmp_path):
    return provision.SecretStore(
        ("venice", "saygm"), secrets_dir=str(tmp_path / "secrets"), require_memory_fs=False
    )


@pytest.fixture()
def port(store):
    prov = provision.Provisioner(store, sealed.MockQuoteSource())
    with TestClient(provision.build_provision_app(prov)) as c:
        yield prov, c


def _post(client):
    def post(path, body):
        r = client.post(path, json=body)
        if r.status_code != 200:
            raise gp.PushError(f"{path} answered HTTP {r.status_code}: {r.json().get('error')}")
        return r.json()

    return post


def test_a_mock_rehearsal_pushes_once_and_writes_the_one_bundle_file(port, store, caplog):
    prov, client = port
    caplog.set_level(logging.DEBUG)
    lines = []
    names = gp.push(
        _post(client),
        BUNDLE,
        approved=set(),
        instance_id="",
        opts=vg.Options(),
        allow_mock=True,
        say=lines.append,
    )
    assert names == sorted(BUNDLE)
    assert store.ready and store.get("supplier_keys") == {"venice": VENICE}
    files = {p.name: p for p in Path(store.secrets_dir).iterdir()}
    assert set(files) == {"bundle.json"}  # no DNS token pushed: no token file
    assert json.loads(files["bundle.json"].read_text()) == BUNDLE
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files.values())
    # The gateway's reader takes exactly what the port wrote.
    got = sealed_bundle.read_bundle(str(files["bundle.json"]), baked_suppliers={"venice"})
    assert got.supplier_keys == {"venice": VENICE} and got.ledger_signing_key == LEDGER
    # Once only: both endpoints are closed after the push.
    assert (
        client.post(provision.ATTEST_PATH, json={"nonce": secrets.token_hex(32)}).status_code == 409
    )
    assert client.post(provision.PUSH_PATH, json={}).status_code == 409
    assert client.get(provision.STATUS_PATH).json() == {"provisioned": True, "mock": True}
    # No value anywhere in the log or the tool's own output.
    text = caplog.text + "\n".join(lines)
    assert not any(v in text for v in VALUES)
    assert "venice" in caplog.text  # names are fine


def test_the_tool_refuses_a_mock_td_unless_rehearsing(port):
    _prov, client = port
    with pytest.raises(gp.PushError, match="MOCK"):
        gp.push(
            _post(client),
            BUNDLE,
            approved={("a" * 64, "b" * 64)},
            instance_id="ab",
            opts=vg.Options(),
        )


def test_a_nonce_must_be_attested_here_and_is_spent_once(port, store):
    prov, client = port
    nonce = secrets.token_hex(32)
    pub = bytes.fromhex(client.post(provision.ATTEST_PATH, json={"nonce": nonce}).json()["pubkey"])
    stranger = gp.seal(BUNDLE, pub, secrets.token_hex(32))
    r = client.post(provision.PUSH_PATH, json=stranger)
    assert r.status_code == 400 and "not attested" in r.json()["error"]
    bad = {**BUNDLE, "surprise": "x" * 10}
    r = client.post(provision.PUSH_PATH, json=gp.seal(bad, pub, nonce))
    assert r.status_code == 400 and "unknown field" in r.json()["error"]
    # The nonce was spent by the refused push: a replay of a good envelope on it fails too.
    r = client.post(provision.PUSH_PATH, json=gp.seal(BUNDLE, pub, nonce))
    assert r.status_code == 400 and "already used" in r.json()["error"]
    assert not store.ready


def test_plaintext_and_tampered_envelopes_are_refused(port, store):
    _prov, client = port
    nonce = secrets.token_hex(32)
    pub = bytes.fromhex(client.post(provision.ATTEST_PATH, json={"nonce": nonce}).json()["pubkey"])
    r = client.post(provision.PUSH_PATH, json={"nonce": nonce, **BUNDLE})
    assert r.status_code == 400 and "sealed envelope" in r.json()["error"]
    nonce = secrets.token_hex(32)
    client.post(provision.ATTEST_PATH, json={"nonce": nonce})
    env = gp.seal(BUNDLE, pub, nonce)
    ct = bytearray(bytes.fromhex(env["ct"]))
    ct[0] ^= 1
    r = client.post(provision.PUSH_PATH, json={**env, "ct": ct.hex()})
    assert r.status_code == 400 and "does not decrypt" in r.json()["error"]
    assert not store.ready


def test_an_envelope_sealed_to_another_key_does_not_open(port):
    from cryptography.hazmat.primitives.asymmetric import x25519

    _prov, client = port
    nonce = secrets.token_hex(32)
    client.post(provision.ATTEST_PATH, json={"nonce": nonce})
    other = x25519.X25519PrivateKey.generate().public_key().public_bytes_raw()
    r = client.post(provision.PUSH_PATH, json=gp.seal(BUNDLE, other, nonce))
    assert r.status_code == 400 and "does not decrypt" in r.json()["error"]


def test_the_attest_answer_binds_the_nonce_and_the_key(port):
    _prov, client = port
    nonce = secrets.token_hex(32)
    ans = client.post(provision.ATTEST_PATH, json={"nonce": nonce}).json()
    q = vg.parse_quote(bytes.fromhex(ans["attestation"]))
    want = vg.provision_report_data(bytes.fromhex(ans["pubkey"]), bytes.fromhex(nonce))
    assert q.report_data == want.hex()
    for bad in ("", "ab", "AB" * 32, secrets.token_hex(16)):
        assert client.post(provision.ATTEST_PATH, json={"nonce": bad}).status_code == 400


def test_a_large_body_is_refused_before_it_is_read(port):
    _prov, client = port
    r = client.post(
        provision.PUSH_PATH,
        content=b"x" * (300 * 1024),
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 400 and "larger" in r.json()["error"]


@pytest.mark.parametrize(
    "bundle, match",
    [
        ({"operator_token": OPERATOR}, "missing"),
        ({**BUNDLE, "openrouter_base_url": "https://evil.example"}, "unknown"),
        ({**BUNDLE, "supplier_keys": {"openai": VENICE}}, "does not have"),
        ({**BUNDLE, "supplier_keys": {"Venice!": VENICE}}, "not one"),
        ({**BUNDLE, "supplier_keys": {}}, "1 to"),
        ({**BUNDLE, "supplier_keys": {"venice": "has space in it"}}, "printable"),
        ({**BUNDLE, "supabase_service_key": "short"}, "supabase_service_key"),
        ({**BUNDLE, "operator_token": 12345678}, "operator_token"),
        ([], "object"),
    ],
)
def test_the_bundle_is_checked_and_a_refusal_never_echoes_a_value(bundle, match):
    with pytest.raises(provision.ProvisionError, match=match) as e:
        provision.validate_bundle(bundle, ("venice", "saygm"))
    assert not any(v in str(e.value) for v in (*VALUES, "evil.example", "has space"))


def test_a_field_sent_twice_is_refused(store):
    from cryptography.hazmat.primitives.asymmetric import x25519
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    priv = x25519.X25519PrivateKey.generate()
    nonce = secrets.token_bytes(32)
    eph = x25519.X25519PrivateKey.generate()
    key = provision.derive_key(eph.exchange(priv.public_key()), nonce)
    other = "other_" + "x" * 20
    body = (
        f'{{"supabase_service_key": "{SUPABASE}", "operator_token": "{OPERATOR}", '
        f'"operator_token": "{other}"}}'
    ).encode()
    iv = secrets.token_bytes(12)
    env = {
        "nonce": nonce.hex(),
        "epk": eph.public_key().public_bytes_raw().hex(),
        "iv": iv.hex(),
        "ct": ChaCha20Poly1305(key).encrypt(iv, body, nonce).hex(),
    }
    with pytest.raises(provision.ProvisionError, match="twice"):
        provision.unseal(priv, env, ("venice",))


def test_secrets_go_only_to_a_memory_filesystem_outside_mock(tmp_path, monkeypatch):
    monkeypatch.setattr(sealed, "is_memory_filesystem", lambda path: False)
    s = provision.SecretStore(("venice",), secrets_dir=str(tmp_path / "s"))
    with pytest.raises(provision.ProvisionError, match="not a tmpfs"):
        s.accept(BUNDLE)
    assert not s.ready and not list((tmp_path / "s").iterdir())


def test_the_memory_filesystem_check_reads_the_mounts():
    if Path("/dev/shm").is_dir() and "tmpfs" in Path("/proc/self/mounts").read_text():
        assert sealed.is_memory_filesystem("/dev/shm")
    assert not sealed.is_memory_filesystem(str(ROOT))


def test_the_kept_bundle_brings_a_restart_back_without_a_push(tmp_path):
    keep = tmp_path / "data" / "bundle.json"
    keep.parent.mkdir()
    first = provision.SecretStore(
        ("venice",),
        secrets_dir=str(tmp_path / "s1"),
        persist_path=str(keep),
        require_memory_fs=False,
    )
    first.accept(BUNDLE)
    assert stat.S_IMODE(keep.stat().st_mode) == 0o600
    second = provision.SecretStore(
        ("venice",),
        secrets_dir=str(tmp_path / "s2"),
        persist_path=str(keep),
        require_memory_fs=False,
    )
    assert second.load_persisted() and second.ready
    assert (tmp_path / "s2" / "bundle.json").read_bytes() == keep.read_bytes()
    # Without the setting nothing is kept.
    third = provision.SecretStore(
        ("venice",), secrets_dir=str(tmp_path / "s3"), require_memory_fs=False
    )
    third.accept(BUNDLE)
    assert not third.load_persisted()


def test_a_corrupt_kept_bundle_stops_the_start(tmp_path):
    keep = tmp_path / "bundle.json"
    keep.write_text("{not json")
    s = provision.SecretStore((), secrets_dir="", persist_path=str(keep), require_memory_fs=False)
    with pytest.raises(provision.ProvisionError, match="unreadable"):
        s.load_persisted()


# --------------------------------------------------------------------------- the operator tool


def test_the_secrets_file_must_be_private(tmp_path):
    path = tmp_path / "secrets.json"
    path.write_text(json.dumps(BUNDLE))
    os.chmod(path, 0o644)
    with pytest.raises(gp.PushError, match="chmod 600"):
        gp.read_secrets(str(path))
    os.chmod(path, 0o600)
    assert gp.read_secrets(str(path)) == BUNDLE
    path.write_text(json.dumps({**BUNDLE, "extra": 1}))
    with pytest.raises(gp.PushError, match="unknown"):
        gp.read_secrets(str(path))


def test_approved_entries_need_both_halves():
    assert gp.parse_approved(["A" * 64 + ":" + "b" * 64]) == {("a" * 64, "b" * 64)}
    for bad in (["a" * 64], ["a" * 64 + ":"], ["xyz:abc"], []):
        with pytest.raises(gp.PushError):
            gp.parse_approved(bad)


def test_a_real_quote_not_made_for_this_push_is_refused_and_nothing_is_sent():
    """The recorded REAL attestation passes Google's and Intel's checks, but its
    report_data is not over our nonce and the key offered: the tool must stop there."""
    sent = []

    def post(path, body):
        sent.append(path)
        return {"attestation": fixture("attestation_A.bin").hex(), "pubkey": "11" * 32}

    opts = vg.Options(at=FETCHED_AT, collateral_fn=recorded_collateral)
    lines = []
    with pytest.raises(gp.PushError, match="quote-binding"):
        gp.push(
            post,
            BUNDLE,
            approved={("a" * 64, "b" * 64)},
            instance_id="ab",
            opts=opts,
            say=lines.append,
        )
    assert sent == [gp.ATTEST_PATH]
    assert any(ln.startswith("PASS  intel-dcap") for ln in lines)
    assert any(ln.startswith("PASS  google-tpm") for ln in lines)


def _all_pass(base="a" * 64, compose="b" * 64, instance="cd"):
    facts = vg.Facts(base=base, compose_hash=compose, instance_id=instance)
    checks = [
        vg.Check(n, vg.PASS, "ok")
        for n in (
            "google-tpm",
            "quote-binding",
            "debug-off",
            "intel-dcap",
            "tcb-status",
            "event-log",
        )
    ]
    return checks, facts


@pytest.mark.parametrize(
    "facts, match",
    [
        (dict(base="e" * 64), "not on --approved"),
        (dict(compose="e" * 64), "not on --approved"),
        (dict(instance="ff"), "not the one we booted"),
        (dict(instance=""), "not the one we booted"),
    ],
)
def test_the_image_and_the_instance_must_be_ours(monkeypatch, facts, match):
    monkeypatch.setattr(vg, "quote_checks", lambda *a, **k: _all_pass(**facts))
    answer = {"attestation": "00", "pubkey": "11" * 32}
    with pytest.raises(gp.PushError, match=match):
        gp.check_td(
            answer,
            secrets.token_hex(32),
            approved={("a" * 64, "b" * 64)},
            instance_id="cd",
            opts=vg.Options(),
            say=lambda s: None,
        )


def test_one_failed_hardware_check_refuses(monkeypatch):
    checks, facts = _all_pass()
    checks[3] = vg.Check("intel-dcap", vg.FAIL, "refused")
    monkeypatch.setattr(vg, "quote_checks", lambda *a, **k: (checks, facts))
    with pytest.raises(gp.PushError, match="intel-dcap"):
        gp.check_td(
            {"attestation": "00", "pubkey": "11" * 32},
            secrets.token_hex(32),
            approved={("a" * 64, "b" * 64)},
            instance_id="cd",
            opts=vg.Options(),
            say=lambda s: None,
        )


def test_when_everything_holds_the_bundle_is_sealed_to_the_attested_key(monkeypatch, store):
    prov = provision.Provisioner(store, sealed.MockQuoteSource())

    class Real(sealed.MockQuoteSource):
        mock = False

    prov.source = Real()  # the port answers without "mock"; the hardware checks are stubbed
    monkeypatch.setattr(vg, "quote_checks", lambda *a, **k: _all_pass())
    with TestClient(provision.build_provision_app(prov)) as client:
        lines = []
        gp.push(
            _post(client),
            BUNDLE,
            approved={("a" * 64, "b" * 64)},
            instance_id="CD",
            opts=vg.Options(),
            say=lines.append,
        )
    assert store.ready
    assert "PASS  approved" in "\n".join(lines) and "PASS  instance" in "\n".join(lines)


def test_dry_run_checks_and_sends_nothing(port, store):
    _prov, client = port
    gp.push(
        _post(client),
        BUNDLE,
        approved=set(),
        instance_id="",
        opts=vg.Options(),
        allow_mock=True,
        dry_run=True,
        say=lambda s: None,
    )
    assert not store.ready


def test_the_tool_has_no_way_to_print_a_value():
    """Every print/say in the tool formats names, checks or errors, never the payload."""
    tree = ast.parse((ROOT / "verify/gateway_push.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("print", "say"):
            text = ast.unparse(node)
            assert "payload[" not in text and "values" not in text, text
