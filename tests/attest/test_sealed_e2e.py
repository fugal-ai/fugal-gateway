"""End to end, in mock mode: the operator pushes a bundle through the provisioning port, the
gateway reads exactly what the port wrote, /attestation answers with the key the TLS front
serves bound into report_data, and a restart of the TD comes back without a second push.

The parts are the real ones, wired as the compose wires them (deploy/tdx/docker-compose.yaml):
the attest service built from its FUGAL_ATTEST_* settings, the operator's push tool, the
gateway's start-up (``cli.sealed_start``) and the public verifier. Only the quote is the
mock, the TLS front is a local server with a self-signed certificate, and the "tmpfs" is a
temporary directory. No network, no keys, nothing paid."""

from __future__ import annotations

import hashlib
import io
import json
import secrets
import shutil
import stat

import gateway_push as gp
import pytest
import verify_gateway as vg
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.testclient import TestClient

from fugal_gateway import cli, httpclient, sealed_bundle
from fugal_gateway.attest import provision, service
from fugal_gateway.head_reload import remember_served
from tests.attest.sealed_helpers import TlsFront, cert_der, self_signed

SUPABASE = "sb_secret_e2e_" + "s" * 30
OPERATOR = "op_e2e_" + "o" * 40
VENICE = "vn-e2e-" + "v" * 30
SAYGM = "gm-e2e-" + "g" * 30
OPENROUTER = "sk-or-e2e-" + "r" * 30
DNS = "cf-dns-e2e-" + "d" * 30
LINK = "link-e2e-" + "l" * 30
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
    "supplier_keys": {"venice": VENICE, "saygm": SAYGM, "openrouter": OPENROUTER},
    "ledger_signing_key": LEDGER,
    "wallet_link_secret": LINK,
    "acme_dns_token": DNS,
}
VALUES = (SUPABASE, OPERATOR, VENICE, SAYGM, OPENROUTER, DNS, LINK)
HEAD = "e" * 64
MENU = "f" * 64


@pytest.fixture(autouse=True)
def clean():
    sealed_bundle.uninstall()
    httpclient.restrict_supplier_egress(None)
    yield
    sealed_bundle.uninstall()
    httpclient.restrict_supplier_egress(None)


@pytest.fixture()
def td(tmp_path):
    """The TD's file layout, the TLS front, and the attest service's settings."""
    run_secrets = tmp_path / "run" / "fugal-secrets"  # the `secrets` tmpfs volume
    disk = tmp_path / "var" / "lib" / "fugal"  # the encrypted volume
    (disk / "secrets").mkdir(parents=True, mode=0o700)
    (disk / "heads").mkdir()
    pem = self_signed(tmp_path, ("api.test",))
    front = TlsFront(pem)
    env = {
        "FUGAL_ATTEST_MOCK": "1",
        "FUGAL_ATTEST_PUBLIC_HOST": "api.test",
        "FUGAL_ATTEST_TLS_CONNECT": f"127.0.0.1:{front.port}",
        "FUGAL_ATTEST_TLS_CAFILE": str(pem),
        "FUGAL_ATTEST_SECRETS_DIR": str(run_secrets),
        "FUGAL_ATTEST_SECRETS_PERSIST": str(disk / "secrets" / "bundle.json"),
        "FUGAL_ATTEST_ROUTER_FILE": str(disk / "heads" / "served.json"),
        "FUGAL_ATTEST_RELEASE": "gateway-tdx-e2e",
        "FUGAL_ATTEST_IMAGE": "ghcr.io/fugal-ai/fugal-gateway@sha256:" + "d" * 64,
    }
    yield {"env": env, "pem": pem, "run": run_secrets, "disk": disk}
    front.close()


def _post(client):
    def post(path, body):
        r = client.post(path, json=body)
        if r.status_code != 200:
            raise gp.PushError(f"{path} answered HTTP {r.status_code}: {r.json().get('error')}")
        return r.json()

    return post


def _gateway_start(td, monkeypatch) -> dict:
    """The gateway container's start-up, as the compose sets it (sealed mode)."""
    monkeypatch.setattr(sealed_bundle, "memory_problem", lambda path, fstype=None: None)
    env = {
        "FUGAL_GATEWAY_SEALED": "1",
        "FUGAL_GATEWAY_SEALED_BUNDLE": str(td["run"] / sealed_bundle.BUNDLE_FILE),
    }
    out = io.StringIO()
    cli.sealed_start(env, "gateway", out)
    for v in VALUES:
        assert v not in out.getvalue()
    return env


def test_push_read_attest_restart(td, monkeypatch, caplog):
    cfg = service.AttestConfig.from_env(td["env"])
    # The supplier ids a push may carry are the baked list's, not a setting.
    assert set(cfg.supplier_ids) == {"venice", "saygm", "openrouter"}
    public, prov_app, store = service.build(cfg)
    assert not store.ready

    # 1. The operator's tool pushes through the provisioning port (a mock TD: rehearsal).
    with TestClient(prov_app) as port:
        assert port.get(provision.STATUS_PATH).json() == {"provisioned": False, "mock": True}
        lines = []
        names = gp.push(
            _post(port),
            BUNDLE,
            approved=set(),
            instance_id="",
            opts=vg.Options(),
            allow_mock=True,
            say=lines.append,
        )
        assert names == sorted(BUNDLE)
        assert port.get(provision.STATUS_PATH).json()["provisioned"] is True

    # 2. What the port wrote: one bundle file and the DNS token for lego on the tmpfs, the
    #    same bundle on the encrypted disk. All mode 600.
    run, disk_copy = td["run"], td["disk"] / "secrets" / "bundle.json"
    assert sorted(p.name for p in run.iterdir()) == ["acme_dns_token", "bundle.json"]
    assert (run / "acme_dns_token").read_text() == DNS
    assert disk_copy.read_bytes() == (run / "bundle.json").read_bytes()
    for p in (*run.iterdir(), disk_copy):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600

    # 3. The gateway reads exactly that file: env secrets into its environment, the rest in
    #    memory only.
    env = _gateway_start(td, monkeypatch)
    assert env["FUGAL_SUPABASE_SERVICE_KEY"] == SUPABASE
    assert env["FUGAL_WALLET_LINK_SECRET"] == LINK
    assert sealed_bundle.supplier_key("venice") == VENICE
    assert sealed_bundle.supplier_key("openrouter") == OPENROUTER
    assert sealed_bundle.ledger_signing_key() == LEDGER
    assert sealed_bundle.operator_token_sha256() == hashlib.sha256(OPERATOR.encode()).hexdigest()
    for v in (VENICE, SAYGM, OPENROUTER, OPERATOR, DNS, LEDGER):
        assert v not in env.values()

    # 4. The gateway records what it serves; /attestation answers with the TLS key the
    #    front serves bound into report_data, and the public verifier accepts it (mock).
    pointer = td["disk"] / "heads" / "current.json"
    remember_served(
        str(pointer),
        {"head_sha256": HEAD, "menu_hash": MENU, "protocol": 5, "backbone_revision": "c1899de"},
    )
    nonce = secrets.token_hex(16)
    with TestClient(public) as client:
        r = client.get(f"/attestation?nonce={nonce}")
        health = client.get("/healthz").json()
    assert r.status_code == 200, r.text
    assert health == {"ok": True, "mock": True, "provisioned": True}
    doc = r.json()
    der = cert_der(td["pem"])
    presented = vg.Presented(
        "api.test", vg.spki_sha256_of(der).hex(), hashlib.sha256(der).hexdigest()
    )
    assert doc["tls"]["spki_sha256"] == presented.spki_sha256
    assert (
        doc["report_data"]
        == vg.report_data(bytes.fromhex(presented.spki_sha256), bytes.fromhex(nonce)).hex()
    )
    assert doc["router"] == {"head_sha256": HEAD, "protocol": 5, "backbone": "c1899de"}
    assert {s["id"] for s in doc["suppliers"]} == {"venice", "saygm", "openrouter"}
    checks, _ = vg.verify_document(doc, nonce, presented, vg.Options(allow_mock=True))
    assert {c.name: c.status for c in checks} == {
        "nonce": "PASS",
        "tls-key": "PASS",
        "report-data": "PASS",
        "quote-binding": "PASS",
        "mock": "WARN",
    }
    for v in VALUES:
        assert v not in r.text and v not in caplog.text and v not in "\n".join(lines)

    # 5. A maintenance restart: memory is gone, the encrypted disk is not. The attest
    #    service restores the tmpfs copy at start, the gateway reads it again, and the port
    #    takes no second push.
    shutil.rmtree(run)
    sealed_bundle.uninstall()
    public2, prov_app2, store2 = service.build(cfg)
    assert store2.ready
    assert (run / "bundle.json").read_bytes() == disk_copy.read_bytes()
    assert (run / "acme_dns_token").read_text() == DNS
    env2 = _gateway_start(td, monkeypatch)
    assert env2["FUGAL_SUPABASE_SERVICE_KEY"] == SUPABASE
    with TestClient(prov_app2) as port:
        r = port.post(provision.ATTEST_PATH, json={"nonce": secrets.token_hex(32)})
        assert r.status_code == 409


def test_a_push_naming_a_supplier_off_the_baked_list_writes_nothing(td):
    cfg = service.AttestConfig.from_env(td["env"])
    _public, prov_app, store = service.build(cfg)
    with TestClient(prov_app) as port, pytest.raises(gp.PushError, match="HTTP 400"):
        gp.push(
            _post(port),
            {**BUNDLE, "supplier_keys": {"openai": VENICE}},
            approved=set(),
            instance_id="",
            opts=vg.Options(),
            allow_mock=True,
            say=lambda s: None,
        )
    assert not store.ready
    assert not td["run"].exists() or not list(td["run"].iterdir())
    assert not (td["disk"] / "secrets" / "bundle.json").exists()


def test_the_bundle_on_disk_is_the_bundle_the_gateway_checks(td):
    # One format, one list: the disk copy parses with the same check the gateway runs.
    cfg = service.AttestConfig.from_env(td["env"])
    _public, _prov, store = service.build(cfg)
    store.accept(BUNDLE)
    raw = (td["disk"] / "secrets" / "bundle.json").read_bytes()
    assert json.loads(raw) == BUNDLE
    s = sealed_bundle.parse(raw, baked_suppliers=cfg.supplier_ids)
    assert sorted(s.supplier_keys) == ["openrouter", "saygm", "venice"]


def test_the_verifier_can_check_a_new_td_on_its_own_address(tmp_path):
    # --connect: dial the new TD's IP, keep the name's SNI and certificate check (the
    # release's check step, before the static IP moves).
    pem = self_signed(tmp_path, ("api.test",))
    front = TlsFront(pem)
    try:
        with pytest.raises(vg.Unavailable):  # the stand-in front closes after the handshake
            vg.fetch_live(
                "https://api.test",
                secrets.token_hex(16),
                cafile=str(pem),
                connect=("127.0.0.1", front.port),
                timeout=5,
            )
        assert front.handshakes == 1  # it reached the front, by name, without DNS
        with pytest.raises(vg.Unavailable):  # a name the certificate lacks is refused
            vg.fetch_live(
                "https://other.test",
                secrets.token_hex(16),
                cafile=str(pem),
                connect=("127.0.0.1", front.port),
                timeout=5,
            )
    finally:
        front.close()


def test_inspect_refuses_a_mock_td(td):
    cfg = service.AttestConfig.from_env(td["env"])
    _public, prov_app, _store = service.build(cfg)
    with TestClient(prov_app) as port, pytest.raises(gp.PushError, match="MOCK"):
        gp.inspect(_post(port), opts=vg.Options(), say=lambda s: None)
