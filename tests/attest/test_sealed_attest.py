"""The sealed gateway's public attestation: the endpoint, its contract with the public
verifier, and the verifier's checks on real recorded hardware evidence. No network: the TLS
front is a local server, the quote is the mock or a recorded one, DCAP collateral and the
Google endorsement are recordings, judged at a pinned time."""

from __future__ import annotations

import ast
import hashlib
import json
import secrets
import threading
import time
from pathlib import Path

import jsonschema
import pytest
import verify_gateway as vg
from starlette.testclient import TestClient

from fugal_gateway.attest import provision, sealed, service
from tests.attest.sealed_helpers import (
    FETCHED_AT,
    FIXTURES,
    TlsFront,
    cert_der,
    fixture,
    real_document,
    recorded_collateral,
    self_signed,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "fugal_gateway/attest/gateway_attestation.schema.json").read_text())


@pytest.fixture()
def front(tmp_path):
    pem = self_signed(tmp_path)
    srv = TlsFront(pem)
    yield pem, srv
    srv.close()


def _cfg(port: int, **kw) -> service.AttestConfig:
    base = dict(
        mock=True,
        public_host="api.test",
        tls_connect=("127.0.0.1", port),
        release="gateway-tdx-test",
        commit="c" * 40,
        image="ghcr.io/fugal-ai/fugal-gateway@sha256:" + "d" * 64,
        app_compose_url="https://github.com/fugal-ai/fugal-gateway/blob/t/deploy/tdx/a.json",
        supplier_ids=("venice", "saygm"),
    )
    base.update(kw)
    return service.AttestConfig(**base)


def _attestor(pem, port, **kw) -> service.Attestor:
    cfg = _cfg(port, **kw)
    probe = service.TlsProbe(cfg.public_host, cfg.tls_connect, cafile=str(pem))
    return service.Attestor(
        cfg, sealed.MockQuoteSource(), probe, service.Suppliers(cfg.supplier_ids)
    )


def _presented(pem) -> vg.Presented:
    der = cert_der(pem)
    return vg.Presented("api.test", vg.spki_sha256_of(der).hex(), hashlib.sha256(der).hexdigest())


# --------------------------------------------------------------------------- the contract


def test_both_sides_hold_the_same_contract():
    for name in (
        "SCHEMA",
        "DOMAIN",
        "PROVISION_DOMAIN",
        "NONCE_MIN_BYTES",
        "NONCE_MAX_BYTES",
        "ATTESTATION_PATH",
    ):
        assert getattr(sealed, name) == getattr(vg, name), name
    spki, nonce = secrets.token_bytes(32), secrets.token_bytes(16)
    assert sealed.report_data(spki, nonce) == vg.report_data(spki, nonce)
    pub, pnonce = secrets.token_bytes(32), secrets.token_bytes(32)
    assert sealed.provision_report_data(pub, pnonce) == vg.provision_report_data(pub, pnonce)
    assert sealed.report_data(spki, nonce) != sealed.provision_report_data(spki, nonce * 2)


def test_report_data_is_the_shell_commands_bytes():
    """The /verify shell step: printf the domain, then the hex of spki||nonce as bytes."""
    spki = "11" * 32
    nonce = "22" * 16
    want = hashlib.sha512(b"fugal-gateway-attest/1" + bytes.fromhex(spki + nonce)).hexdigest()
    assert vg.report_data(bytes.fromhex(spki), bytes.fromhex(nonce)).hex() == want


@pytest.mark.parametrize("bad", ["", "ab", "AB" * 16, "g" * 32, "0" * 31, "00" * 65, None, 7])
def test_a_bad_nonce_is_refused_by_both(bad):
    with pytest.raises(ValueError):
        sealed.parse_nonce(bad)
    with pytest.raises(ValueError):
        vg.parse_nonce(bad)


def test_the_server_reads_the_recorded_blob_as_the_verifier_does():
    blob = fixture("attestation_A.bin")
    quote, events = sealed.split_attestation(blob)
    parts = vg.decode_dstack(blob)
    assert quote == parts["quote"] and events == parts["events"]
    fields = sealed.quote_fields(quote)
    assert {k: fields[k] for k in ("mrtd", "rtmr0", "rtmr1", "rtmr2", "rtmr3")} == (
        vg.parse_quote(quote).measurements()
    )
    assert (
        sealed.compose_hash_of(events) == hashlib.sha256(fixture("app-compose_A.json")).hexdigest()
    )


def test_the_mock_quote_carries_its_report_data_and_says_so():
    rd = secrets.token_bytes(64)
    q = sealed.MockQuoteSource().quote(rd)
    assert sealed.quote_fields(q)["report_data"] == rd.hex()
    assert sealed.split_attestation(q) == (q, [])
    assert sealed.MockQuoteSource.mock and not sealed.DstackQuoteSource.mock


def test_the_dstack_source_fails_loudly_without_the_socket(tmp_path):
    src = sealed.DstackQuoteSource(str(tmp_path / "missing.sock"))
    with pytest.raises(sealed.AttestError, match="guest agent"):
        src.quote(b"\0" * 64)


def test_the_dstack_source_speaks_the_agents_protocol(tmp_path):
    """A stand-in agent on a unix socket: the request is exactly the 64 bytes, as hex."""
    import socket

    path = str(tmp_path / "dstack.sock")
    seen = {}
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)

    def agent():
        conn, _ = srv.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(65536)
        head, body = data.split(b"\r\n\r\n", 1)
        length = int(
            [ln for ln in head.split(b"\r\n") if ln.lower().startswith(b"content-length")][0].split(
                b":"
            )[1]
        )
        while len(body) < length:
            body += conn.recv(65536)
        seen["line"] = head.split(b"\r\n")[0]
        seen["body"] = json.loads(body)
        reply = json.dumps({"attestation": "0400" + "ab" * 10}).encode()
        conn.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(reply)).encode()
            + b"\r\n\r\n"
            + reply
        )
        conn.close()

    t = threading.Thread(target=agent, daemon=True)
    t.start()
    rd = bytes(range(64))
    assert sealed.DstackQuoteSource(path).quote(rd) == bytes.fromhex("0400" + "ab" * 10)
    t.join(2)
    srv.close()
    assert seen["line"] == b"POST /v1/Attest HTTP/1.1"
    assert seen["body"] == {"report_data": rd.hex()}


# --------------------------------------------------------------------------- the endpoint


def test_a_mock_document_is_bound_to_the_served_key_and_passes_the_verifier(front):
    pem, srv = front
    att = _attestor(pem, srv.port)
    nonce = secrets.token_hex(16)
    with TestClient(service.build_public_app(att)) as c:
        r = c.get("/attestation", params={"nonce": nonce})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    doc = r.json()
    jsonschema.validate(doc, SCHEMA)
    assert doc["mock"] is True and doc["nonce"] == nonce
    presented = _presented(pem)
    assert doc["tls"] == {
        "host": "api.test",
        "spki_sha256": presented.spki_sha256,
        "cert_sha256": presented.cert_sha256,
    }
    assert doc["build"]["image"].endswith("d" * 64) and doc["build"]["compose_hash"] is None
    assert doc["suppliers"] == [
        {"id": "venice", "sealed": False, "checked_at": None},
        {"id": "saygm", "sealed": False, "checked_at": None},
    ]
    checks, _ = vg.verify_document(doc, nonce, presented, vg.Options(allow_mock=True))
    by = {c.name: c.status for c in checks}
    assert by == {
        "nonce": "PASS",
        "tls-key": "PASS",
        "report-data": "PASS",
        "quote-binding": "PASS",
        "mock": "WARN",
    }
    # Without --allow-mock, a mock document is a failure, whatever else holds.
    checks, _ = vg.verify_document(doc, nonce, presented, vg.Options())
    assert ("mock", "FAIL") in {(c.name, c.status) for c in checks}


def test_the_verifier_catches_a_wrong_key_a_wrong_nonce_and_a_wrong_host(front, tmp_path):
    pem, srv = front
    att = _attestor(pem, srv.port)
    nonce = secrets.token_hex(16)
    with TestClient(service.build_public_app(att)) as c:
        doc = c.get("/attestation", params={"nonce": nonce}).json()
    (tmp_path / "other").mkdir()
    other = _presented(self_signed(tmp_path / "other"))
    opts = vg.Options(allow_mock=True)
    status = lambda checks, n: {c.name: c.status for c in checks}[n]  # noqa: E731
    assert status(vg.verify_document(doc, nonce, other, opts)[0], "tls-key") == "FAIL"
    assert (
        status(vg.verify_document(doc, secrets.token_hex(16), _presented(pem), opts)[0], "nonce")
        == "FAIL"
    )
    elsewhere = vg.Presented("evil.test", _presented(pem).spki_sha256, "")
    assert status(vg.verify_document(doc, nonce, elsewhere, opts)[0], "tls-key") == "FAIL"
    forged = {**doc, "report_data": "00" * 64}
    assert (
        status(vg.verify_document(forged, nonce, _presented(pem), opts)[0], "report-data") == "FAIL"
    )


@pytest.mark.parametrize("nonce", ["", "zz", "AB" * 16, "00" * 15, "00" * 65])
def test_a_bad_nonce_is_400_and_no_quote_is_made(front, nonce):
    pem, srv = front
    att = _attestor(pem, srv.port)
    with TestClient(service.build_public_app(att)) as c:
        r = c.get("/attestation", params={"nonce": nonce})
    assert r.status_code == 400
    assert srv.handshakes == 0


def test_the_rate_limit_is_per_caller(front):
    pem, srv = front
    att = _attestor(pem, srv.port, rate_per_min=2)
    with TestClient(service.build_public_app(att)) as c:
        codes = [
            c.get("/attestation", params={"nonce": secrets.token_hex(16)}).status_code
            for _ in range(3)
        ]
    assert codes == [200, 200, 429]


def test_any_page_may_read_the_attestation_and_why_it_was_refused(front):
    pem, srv = front
    att = _attestor(pem, srv.port, rate_per_min=1)
    with TestClient(service.build_public_app(att)) as c:
        h = {"Origin": "https://fugalai.com"}
        ok = c.get("/attestation", params={"nonce": secrets.token_hex(16)}, headers=h)
        busy = c.get("/attestation", params={"nonce": secrets.token_hex(16)}, headers=h)
        bad = c.get("/attestation", params={"nonce": "zz"}, headers=h)
    assert (ok.status_code, busy.status_code, bad.status_code) == (200, 429, 400)
    for r in (ok, busy, bad):
        assert r.headers["access-control-allow-origin"] == "*"
        assert r.headers["access-control-expose-headers"] == "Retry-After"
        assert "access-control-allow-credentials" not in r.headers
    assert busy.headers["retry-after"] == "60"


def test_forwarded_for_is_believed_only_from_the_trusted_front():
    import ipaddress

    from starlette.requests import Request

    def req(peer, xff=None):
        headers = [(b"x-forwarded-for", xff.encode())] if xff else []
        return Request({"type": "http", "client": (peer, 1), "headers": headers})

    trusted = (ipaddress.ip_network("172.18.0.0/16"),)
    assert service.caller_address(req("203.0.113.9", "1.2.3.4"), trusted) == "203.0.113.9"
    assert service.caller_address(req("172.18.0.5", "1.2.3.4"), trusted) == "1.2.3.4"
    assert service.caller_address(req("172.18.0.5", "9.9.9.9, 1.2.3.4"), trusted) == "1.2.3.4"
    assert service.caller_address(req("172.18.0.5", "1.2.3.4, 172.18.0.7"), trusted) == "1.2.3.4"
    assert service.caller_address(req("172.18.0.5", "junk"), trusted) == "172.18.0.5"


def test_the_limiter_forgets_after_a_minute_and_is_bounded():
    now = [0.0]
    lim = service.RateLimiter(1, clock=lambda: now[0], max_keys=2)
    assert lim.allow("a") and not lim.allow("a")
    now[0] = 61.0
    assert lim.allow("a")
    lim.allow("b"), lim.allow("c")
    assert len(lim._seen) == 2


def test_a_dead_tls_front_is_503_and_no_quote_is_made(front):
    pem, srv = front
    port = srv.port
    srv.close()
    calls = []

    class Counting(sealed.MockQuoteSource):
        def quote(self, rd):
            calls.append(rd)
            return super().quote(rd)

    cfg = _cfg(port)
    att = service.Attestor(
        cfg,
        Counting(),
        service.TlsProbe("api.test", ("127.0.0.1", port), cafile=str(pem), timeout=1),
        service.Suppliers(()),
    )
    with TestClient(service.build_public_app(att)) as c:
        r = c.get("/attestation", params={"nonce": secrets.token_hex(16)})
    assert r.status_code == 503 and calls == []


def test_a_certificate_not_valid_for_the_host_is_refused(front, tmp_path):
    pem, srv = front
    att = _attestor(pem, srv.port, public_host="api.other.test")
    att.probe.host = "api.other.test"
    with TestClient(service.build_public_app(att)) as c:
        r = c.get("/attestation", params={"nonce": secrets.token_hex(16)})
    assert r.status_code == 503


def test_a_quote_without_our_report_data_is_never_served(front):
    pem, srv = front

    class Wrong(sealed.MockQuoteSource):
        def quote(self, rd):
            return super().quote(b"\x01" * 64)

    att = _attestor(pem, srv.port)
    att.source = Wrong()
    with TestClient(service.build_public_app(att)) as c:
        r = c.get("/attestation", params={"nonce": secrets.token_hex(16)})
    assert r.status_code == 503


def test_at_most_two_quotes_run_at_once(front):
    pem, srv = front
    running, peak = [0], [0]
    lock = threading.Lock()

    class Slow(sealed.MockQuoteSource):
        def quote(self, rd):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.2)
            with lock:
                running[0] -= 1
            return super().quote(rd)

    att = _attestor(pem, srv.port)
    att.source = Slow()
    app = service.build_public_app(att)
    with TestClient(app) as c:
        threads = [
            threading.Thread(
                target=c.get,
                args=("/attestation",),
                kwargs={"params": {"nonce": secrets.token_hex(16)}},
            )
            for _ in range(5)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
    assert peak[0] == 2


def test_router_and_supplier_statements_are_read_not_invented(front, tmp_path):
    pem, srv = front
    router = tmp_path / "router.json"
    router.write_text(
        json.dumps(
            {
                "head_sha256": "e" * 64,
                "protocol": 5,
                "epoch": "e00026933",
                "backbone": "Qwen/Qwen3-0.6B@c1899de2",
                "secret": "x",
            }
        )
    )
    status = tmp_path / "saygm.json"
    from fugal_gateway.attest import saygm

    now = int(time.time())
    saygm.write_status(
        str(status),
        {
            "version": saygm.STATUS_VERSION,
            "supplier_id": "saygm",
            "host": saygm.DEFAULT_HOST,
            "ok": True,
            "checked_at": now,
            "verified_at": now,
            "pin_spki_sha256": "f" * 64,
        },
    )
    cfg = _cfg(srv.port, router_file=str(router))
    att = service.Attestor(
        cfg,
        sealed.MockQuoteSource(),
        service.TlsProbe("api.test", cfg.tls_connect, cafile=str(pem)),
        service.Suppliers(("venice", "saygm"), str(status)),
    )
    with TestClient(service.build_public_app(att)) as c:
        doc = c.get("/attestation", params={"nonce": secrets.token_hex(16)}).json()
    assert doc["router"] == {
        "head_sha256": "e" * 64,
        "protocol": 5,
        "epoch": "e00026933",
        "backbone": "Qwen/Qwen3-0.6B@c1899de2",
    }
    venice, sg = doc["suppliers"]
    assert venice == {"id": "venice", "sealed": False, "checked_at": None}
    assert sg["sealed"] is True and sg["checked_at"].endswith("Z")
    router.write_text("not json")
    with TestClient(service.build_public_app(att)) as c:
        assert (
            c.get("/attestation", params={"nonce": secrets.token_hex(16)}).json()["router"] is None
        )


def test_healthz_holds_nothing_secret(front):
    pem, srv = front
    att = _attestor(pem, srv.port)
    with TestClient(service.build_public_app(att)) as c:
        assert c.get("/healthz").json() == {"ok": True, "mock": True, "provisioned": False}


# --------------------------------------------------------------------------- configuration


class Spy(dict):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.asked: set[str] = set()

    def get(self, key, default=None):
        self.asked.add(key)
        return super().get(key, default)


def test_config_reads_only_declared_variables_and_all_of_them():
    spy = Spy({"FUGAL_ATTEST_PUBLIC_HOST": "api.test"})
    service.AttestConfig.from_env(spy)
    assert spy.asked == set(service.ATTEST_ENV)


def test_mock_is_refused_for_the_production_name():
    with pytest.raises(service.AttestConfigError, match="production"):
        service.AttestConfig.from_env({"FUGAL_ATTEST_MOCK": "1"})
    cfg = service.AttestConfig.from_env({})
    assert not cfg.mock and cfg.public_host == "api.fugalai.com"
    assert cfg.tls_connect == ("tls", 443) and cfg.provision_listen == ("0.0.0.0", 8444)


@pytest.mark.parametrize(
    "env, match",
    [
        ({"FUGAL_ATTEST_IMAGE": "ghcr.io/fugal-ai/fugal-gateway:latest"}, "digest"),
        ({"FUGAL_ATTEST_TLS_CONNECT": "tls"}, "host:port"),
        ({"FUGAL_ATTEST_TRUSTED_PROXIES": "nope"}, "CIDR"),
        ({"FUGAL_ATTEST_RATE_PER_MIN": "0"}, "positive"),
        ({"FUGAL_ATTEST_MOCK": "yes"}, "0 or 1"),
        ({"FUGAL_ATTEST_PUBLIC_HOST": "API.example.com"}, "lower-case"),
    ],
)
def test_bad_settings_stop_the_process(env, match):
    with pytest.raises(service.AttestConfigError, match=match):
        service.AttestConfig.from_env(env)


def test_check_builds_everything_in_mock(tmp_path, capsys):
    env = {
        "FUGAL_ATTEST_MOCK": "1",
        "FUGAL_ATTEST_PUBLIC_HOST": "api.test",
        "FUGAL_ATTEST_SECRETS_DIR": str(tmp_path / "s"),
    }
    assert service.main(["--check"], env) == 0
    assert "MOCK" in capsys.readouterr().out
    assert service.main(["--check"], {"FUGAL_ATTEST_MOCK": "1"}) == 2


def test_env_lists_every_variable(capsys):
    assert service.main(["env"], {}) == 0
    out = capsys.readouterr().out
    assert all(f"  {name}: " in out for name in service.ATTEST_ENV)


def test_the_service_never_logs_a_body_or_nonce_value():
    """Only fixed strings and exception names reach the log from the endpoint."""
    tree = ast.parse((ROOT / "fugal_gateway/attest/service.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("info", "warning"):
            text = ast.unparse(node)
            assert "nonce" not in text and "doc" not in text, text


# --------------------------------------------------------------- real hardware evidence


def _real_opts(**kw) -> vg.Options:
    base = dict(
        at=FETCHED_AT,
        collateral_fn=recorded_collateral,
        endorsement_fn=lambda mrtd: fixture("endorsement_c1ee9c16.binarypb"),
        compose=fixture("app-compose_A.json"),
    )
    base.update(kw)
    return vg.Options(**base)


def test_a_real_quote_passes_every_hardware_check_and_fails_only_the_binding():
    nonce, spki = secrets.token_hex(16), "aa" * 32
    doc = real_document(nonce, spki)
    checks, facts = vg.verify_document(doc, nonce, vg.Presented("api.test", spki, ""), _real_opts())
    by = {c.name: c for c in checks}
    for name in (
        "nonce",
        "tls-key",
        "report-data",
        "google-tpm",
        "quote",
        "debug-off",
        "intel-dcap",
        "event-log",
        "mrtd-endorsed",
    ):
        assert by[name].status == "PASS", (name, by[name].detail)
    assert by["tcb-status"].status == "PASS" and by["tcb-status"].detail == "UpToDate"
    # The recorded TD signed its own report_data, not our binding: this is the check that
    # stops a genuine quote made for something else.
    assert by["quote-binding"].status == "FAIL"
    # Its compose hashes right, but names nginx:alpine, not an image by digest.
    assert by["compose"].status == "FAIL" and "digest" in by["compose"].detail
    assert by["rtmr1"].status == "SKIP" and by["rtmr2"].status == "SKIP"
    assert facts.base == "12a1f2f56907f80576be553f3d71031ec86f2848877ac05c82db5d8627fc9141"
    assert facts.compose_hash == hashlib.sha256(fixture("app-compose_A.json")).hexdigest()


def test_published_rtmr_values_are_compared():
    nonce, spki = secrets.token_hex(16), "aa" * 32
    doc = real_document(nonce, spki)
    q = vg.parse_quote(bytes.fromhex(doc["tdx_quote"]))
    checks, _ = vg.verify_document(
        doc, nonce, None, _real_opts(expect_rtmr1=q.rtmr1, expect_rtmr2="00" * 48)
    )
    by = {c.name: c.status for c in checks}
    assert by["rtmr1"] == "PASS" and by["rtmr2"] == "FAIL" and by["tls-key"] == "SKIP"


@pytest.mark.parametrize("where", ["quote", "event", "tpm-cert"])
def test_tampering_with_real_evidence_fails(where):
    nonce, spki = secrets.token_hex(16), "aa" * 32
    doc = real_document(nonce, spki)
    blob = bytearray(bytes.fromhex(doc["dstack"]))
    parts = vg.decode_dstack(bytes(blob))
    if where == "quote":
        i = bytes(blob).find(parts["quote"]) + 200  # inside MRTD
        blob[i] ^= 1
        doc["tdx_quote"] = vg.decode_dstack(bytes(blob))["quote"].hex()
        doc["measurements"] = vg.parse_quote(bytes.fromhex(doc["tdx_quote"])).measurements()
        expect = {"intel-dcap", "google-tpm"}
    elif where == "event":
        payload = bytes.fromhex(
            next(e for e in parts["events"] if e["event"] == "compose-hash")["event_payload"]
        )
        i = bytes(blob).find(payload)
        blob[i] ^= 1
        expect = {"event-log"}
    else:
        i = bytes(blob).find(parts["tpm"]["ak_cert"]) + 300
        blob[i] ^= 1
        expect = {"google-tpm"}
    doc["dstack"] = bytes(blob).hex()
    checks, _ = vg.verify_document(doc, nonce, None, _real_opts())
    failed = {c.name for c in checks if c.status == "FAIL"}
    assert expect <= failed, failed


def test_a_debug_td_fails():
    nonce = secrets.token_hex(16)
    doc = real_document(nonce, "aa" * 32)
    blob = bytearray(bytes.fromhex(doc["dstack"]))
    q = vg.decode_dstack(bytes(blob))["quote"]
    i = bytes(blob).find(q) + 168
    blob[i] |= 1
    doc["dstack"] = bytes(blob).hex()
    checks, _ = vg.verify_document(doc, nonce, None, _real_opts())
    assert ("debug-off", "FAIL") in {(c.name, c.status) for c in checks}


def test_a_document_whose_claims_differ_from_its_quote_fails():
    nonce = secrets.token_hex(16)
    doc = real_document(nonce, "aa" * 32)
    doc["measurements"] = {**doc["measurements"], "mrtd": "00" * 48}
    doc["event_log"] = doc["event_log"][:-1]
    doc["build"]["compose_hash"] = "0" * 64
    checks, _ = vg.verify_document(doc, nonce, None, _real_opts())
    got = {(c.name, c.status) for c in checks}
    assert ("quote", "FAIL") in got and ("event-log", "FAIL") in got and ("compose", "FAIL") in got


def test_the_endorsement_check_refuses_forgeries():
    import datetime

    raw = fixture("endorsement_c1ee9c16.binarypb")
    mrtd = vg.parse_quote(vg.decode_dstack(fixture("attestation_A.bin"))["quote"]).mrtd
    at = datetime.datetime.fromtimestamp(FETCHED_AT, datetime.UTC)
    assert vg.verify_endorsement(raw, mrtd, at)[0]
    assert not vg.verify_endorsement(raw, "00" * 48, at)[0]
    tampered = bytearray(raw)
    tampered[len(raw) // 2] ^= 1
    assert not vg.verify_endorsement(bytes(tampered), mrtd, at)[0]
    assert not vg.verify_endorsement(b"\x0a\x05junk", mrtd, at)[0]


def test_collateral_that_cannot_be_fetched_is_a_failure_never_a_pass():
    nonce = secrets.token_hex(16)
    doc = real_document(nonce, "aa" * 32)

    def down(_q):
        raise vg.Unavailable("PCS unreachable")

    checks, _ = vg.verify_document(doc, nonce, None, _real_opts(collateral_fn=down))
    by = {c.name: c.status for c in checks}
    assert by["intel-dcap"] == "FAIL" and by["tcb-status"] == "FAIL"


def test_a_tcb_status_other_than_uptodate_fails_unless_allowed():
    nonce = secrets.token_hex(16)
    doc = real_document(nonce, "aa" * 32)
    checks, _ = vg.verify_document(doc, nonce, None, _real_opts(tcb_ok=frozenset({"OutOfDate"})))
    assert ("tcb-status", "FAIL") in {(c.name, c.status) for c in checks}


def test_the_pinned_certificates_are_the_recorded_files():
    import base64

    assert base64.b64decode(vg.GOOGLE_EK_AK_ROOT) == fixture("google_ek_ak_root.der")
    assert hashlib.sha256(fixture("google_ek_ak_root.der")).hexdigest() == (
        "594759594b9b61524f6c8ef668f7177f7b9066bc0674f2f49fe9e052be78beb2"  # the subnet's pin
    )
    assert [base64.b64decode(c) for c in vg.GOOGLE_EK_AK_INTERMEDIATES] == [
        fixture("google_ek_ak_intermediate_us-central1.der"),
        fixture("google_ek_ak_intermediate_us-east1.der"),
    ]
    assert base64.b64decode(vg.GCE_TCB_ROOT) == fixture("gce_cc_tcb_root_1.der")
    assert vg.GCE_TCB_ROOT_SHA256 == hashlib.sha256(fixture("gce_cc_tcb_root_1.der")).hexdigest()


def test_only_the_official_repository_is_fetched_for_the_compose():
    ok = "https://github.com/fugal-ai/fugal-gateway/blob/gateway-tdx-v1/deploy/tdx/a.json"
    assert vg.raw_compose_url(ok) == (
        "https://raw.githubusercontent.com/fugal-ai/fugal-gateway/gateway-tdx-v1/deploy/tdx/a.json"
    )
    for bad in (
        "https://github.com/evil/fugal-gateway/blob/x/a.json",
        "https://github.com/fugal-ai/fugal-gateway/blob/../../x.json",
        "https://github.com/fugal-ai/fugal-gateway/blob/x/a.json?x=1",
        "",
        None,
    ):
        assert vg.raw_compose_url(bad) is None


# --------------------------------------------------------------------------- the CLI, live


def test_the_cli_checks_a_saved_mock_document(front, tmp_path, capsys):
    pem, srv = front
    att = _attestor(pem, srv.port)
    nonce = secrets.token_hex(16)
    with TestClient(service.build_public_app(att)) as c:
        (tmp_path / "att.json").write_text(c.get("/attestation", params={"nonce": nonce}).text)
    spki = _presented(pem).spki_sha256
    args = ["--file", str(tmp_path / "att.json"), "--nonce", nonce, "--spki", spki]
    assert vg.main(args) == 1  # a mock is never accepted by default
    assert "MOCK" in capsys.readouterr().out
    assert vg.main([*args, "--allow-mock"]) == 0
    out = capsys.readouterr().out
    assert "PASS  tls-key" in out and "ALL CHECKS PASSED" in out
    assert vg.main(["--file", str(tmp_path / "att.json")]) == 2


def test_live_end_to_end_over_real_tls(tmp_path):
    """uvicorn serves /attestation over TLS and is also the TLS front the attest process
    reads: the verifier fetches over one connection and compares that connection's key."""
    import socket

    import uvicorn

    pem = self_signed(tmp_path)
    sock = socket.create_server(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    cfg = _cfg(port, public_host="localhost")
    att = service.Attestor(
        cfg,
        sealed.MockQuoteSource(),
        service.TlsProbe("localhost", ("127.0.0.1", port), cafile=str(pem)),
        service.Suppliers(()),
    )
    server = uvicorn.Server(
        uvicorn.Config(service.build_public_app(att), ssl_certfile=str(pem), log_level="warning")
    )
    t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    t.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        nonce = secrets.token_hex(16)
        doc, presented = vg.fetch_live(f"https://localhost:{port}", nonce, cafile=str(pem))
        checks, _ = vg.verify_document(doc, nonce, presented, vg.Options(allow_mock=True))
        assert {c.name: c.status for c in checks}["tls-key"] == "PASS"
        assert not [c for c in checks if c.status == "FAIL"]
        out = []

        class Out:
            def write(self, s):
                out.append(s)

        assert (
            vg.main([f"https://localhost:{port}", "--cafile", str(pem), "--allow-mock"], out=Out())
            == 0
        )
    finally:
        server.should_exit = True
        t.join(5)


def test_the_schema_file_and_the_verifier_agree_on_required_fields():
    assert set(SCHEMA["required"]) >= {
        "schema",
        "nonce",
        "tls",
        "report_data",
        "tdx_quote",
        "dstack",
        "event_log",
        "measurements",
        "build",
        "router",
        "suppliers",
    }
    assert SCHEMA["properties"]["schema"]["const"] == vg.SCHEMA
    assert FIXTURES.is_dir() and provision.PROVISION_PORT == 8444
