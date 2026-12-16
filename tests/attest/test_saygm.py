"""SayGM gateway attestation (fugal_gateway/attest/saygm.py).

The fixture under tests/fixtures/saygm_attest/2026-12-03 is real: SayGM's public
``/attestation/info`` answer and ``/evidences/`` files, recorded 2026-12-03 12:48 UTC with
``python -m fugal_gateway.attest.saygm record``, and the TLS key each response came over.
Nothing here touches the network: DCAP (which needs Intel collateral) is a stand-in, and
the quote parsing and event-log replay are a faithful copy of the subnet's building blocks
(the subnet package is not installed in this environment; when it is, the last test runs
the real ones on the same bytes).
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import json
import os
import re
import ssl
from pathlib import Path

import httpx
import pytest

from fugal_gateway.attest import saygm
from fugal_gateway.attest.saygm import (
    ApprovedGateway,
    ApprovedList,
    AttestedPinTransport,
    Evidence,
    SaygmAttestationGate,
    StatusReader,
    Verdict,
    load_approved,
    next_status,
    parse_approved,
    read_status,
    refresh,
    verify_evidence,
    write_status,
)
from fugal_gateway.contracts.types import SupplierClass, SupplierRoute
from fugal_gateway.registry.attest import AttestationConfigError
from fugal_gateway.suppliers.base import RouteSpec
from fugal_gateway.suppliers.openai_compat import OpenAICompatSupplier
from tests.registry.test_tls_pin import TlsServer, expected_spki_hash, make_cert

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "saygm_attest" / "2026-12-03"
HOST = "api.saygm.com"
BASE = "970bb1d909d45bf6432d7e2241272445e714a6964bf995068f4b637412709fbc"
COMPOSE = "9fd0e3f14c92d4fea71254063c63956eb3c39c9617346a21ab27b0fcb4f6fc52"
APP = "8ece07d53706518089d9d4dace718acea0460433"
INSTANCE = "7183b7614dc509aa0c2c990aa5435db02764693a"
SPKI = "0d78caf5510cdceac4b92348f2b802c4852cbff7d1fdd1ff9ee557fa0e349848"
APPROVED = ApprovedList(HOST, (ApprovedGateway(BASE, COMPOSE, APP),))


def evidence(**change) -> Evidence:
    meta = json.loads((FIX / "meta.json").read_text())
    ev = Evidence(
        host=HOST,
        nonce=base64.b64decode(meta["nonce_b64"]),
        info=(FIX / "info.json").read_bytes(),
        evidence_quote=(FIX / "evidence_quote.json").read_bytes(),
        sums=(FIX / "sha256sum.txt").read_bytes(),
        cert_pem=(FIX / "served_cert.crt").read_bytes(),
        peer_spki=tuple(meta["peer_spki_sha256"]),
    )
    return dataclasses.replace(ev, **change)


def info_with(**fields) -> bytes:
    doc = json.loads((FIX / "info.json").read_bytes())
    doc.update(fields)
    return json.dumps(doc).encode()


# --------------------------------------------------------------- the building blocks


class CollateralUnavailable(Exception):
    pass


_EVENT_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")


def dstack_event_digest(name: str, payload: bytes, version: int = 2) -> str:
    if version == 1:
        blob = (0x08000001).to_bytes(4, "little") + b":" + name.encode() + b":" + payload
        return hashlib.sha384(blob).hexdigest()
    canonical = json.dumps(
        {"name": name, "payload": payload.hex(), "type": 0x08000001},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha384(canonical.encode()).hexdigest()


class Blocks:
    """The subnet's quote functions (fugal_subnet.tee.attestation), same offsets and
    rules, with DCAP as a switch. ``base_for`` overrides the measurement of one quote."""

    CollateralUnavailable = CollateralUnavailable
    dstack_event_digest = staticmethod(dstack_event_digest)

    def __init__(self, dcap=True, debug=False, base_for=None, dcap_raises=None):
        self.dcap, self.debug, self.base_for = dcap, debug, base_for or {}
        self.dcap_raises = dcap_raises
        self.dcap_calls = 0

    def parse_quote(self, data: bytes):
        if len(data) < 632 or int.from_bytes(data[:2], "little") != 4:
            raise ValueError("not a v4 quote")
        f = {
            "td_attributes": (168, 8),
            "mrtd": (184, 48),
            "rtmr1": (424, 48),
            "rtmr2": (472, 48),
            "rtmr3": (520, 48),
        }
        q = {k: data[o : o + n].hex() for k, (o, n) in f.items()}
        q["raw"] = data
        return type("Q", (), q)()

    def td_is_debug(self, quote) -> bool:
        return self.debug or bool(bytes.fromhex(quote.td_attributes)[0] & 1)

    def verify_dcap(self, quote_bytes, pccs_url=None):
        self.dcap_calls += 1
        if self.dcap_raises is not None:
            raise self.dcap_raises
        return self.dcap

    def measurement_id(self, quote) -> str:
        if quote.raw in self.base_for:
            return self.base_for[quote.raw]
        return hashlib.sha256(bytes.fromhex(quote.mrtd + quote.rtmr1 + quote.rtmr2)).hexdigest()

    def extract_report_data(self, quote_bytes: bytes) -> bytes:
        return quote_bytes[568:632]

    def replay_event_log(self, events, imr=3):
        reg, seen = b"\0" * 48, {}
        for ev in events:
            if int(ev.get("imr", -1)) != imr:
                continue
            digest = bytes.fromhex(ev["digest"])
            if len(digest) != 48:
                raise ValueError("digest width")
            reg = hashlib.sha384(reg + digest).digest()
            name = str(ev.get("event", ""))
            payload = bytes.fromhex(ev.get("event_payload", ""))
            if not _EVENT_NAME.fullmatch(name):
                raise ValueError("bad name")
            if digest.hex() not in (
                dstack_event_digest(name, payload, 1),
                dstack_event_digest(name, payload, 2),
            ):
                raise ValueError("digest does not bind")
            if name in seen:
                raise ValueError("repeat")
            seen[name] = payload
        return reg.hex(), seen


def check(ev=None, approved=APPROVED, blocks=None) -> Verdict:
    return verify_evidence(ev or evidence(), approved, blocks or Blocks(), "https://pccs.test")


# --------------------------------------------------------------- verification


def test_the_recorded_evidence_verifies():
    blocks = Blocks()
    v = check(blocks=blocks)
    assert v == Verdict(
        ok=True,
        spki_sha256=SPKI,
        base=BASE,
        compose_hash=COMPOSE,
        app_id=APP,
        instance_id=INSTANCE,
        gateway_id="gw-mainnet-2",
    )
    assert blocks.dcap_calls == 2  # the fresh quote and the TLS evidence quote


def test_the_production_allow_list_admits_the_recorded_gateway():
    approved = load_approved(str(ROOT / "deploy" / "saygm-attestation.production.json"))
    # 2026-12-03 gw-mainnet-2, and 2026-12-15 gw-mainnet-1 (provisional: a new app id).
    assert approved.host == APPROVED.host
    assert approved.entries[0] == APPROVED.entries[0]
    assert approved.entries[1] == ApprovedGateway(
        BASE,
        "0acf6c165323747f3d6b3a2f5c41fb41fc44bf68656b549bddf7c1d097abc78a",
        "3c97764f8f3e6e450f31240ffcd0a28c17dc00db",
    )
    assert check(approved=approved).ok


def test_observe_skips_only_the_allow_list():
    nobody = ApprovedList(HOST, (ApprovedGateway("aa" * 32, "bb" * 32, "cc" * 20),))
    assert check(approved=nobody).reason == saygm.R_MEASUREMENT
    v = check(approved=None)
    assert v.ok and (v.base, v.compose_hash, v.app_id) == (BASE, COMPOSE, APP)
    # Everything else is still required.
    assert check(evidence(peer_spki=("ab" * 32,) * 4), approved=None).reason == (
        saygm.R_TLS_NOT_BOUND
    )


OTHER_KEY = "ab" * 32
FAILURES = {
    "nonce": (dict(nonce=b"\x01" * 32), saygm.R_NONCE),
    "gateway key": (
        dict(info=info_with(gateway_pubkey=base64.b64encode(b"\x02" * 32).decode())),
        saygm.R_GATEWAY_BINDING,
    ),
    "platform": (dict(info=info_with(tee_platform="amd-sev")), saygm.R_PLATFORM),
    "info not json": (dict(info=b"<html>"), saygm.R_INFO),
    "info quote not base64": (dict(info=info_with(quote="!!")), saygm.R_INFO),
    # A plain TLS front: a valid certificate, but not the key the TD published.
    "tls front": (dict(peer_spki=(OTHER_KEY,) * 4), saygm.R_TLS_NOT_BOUND),
    "keys differ between responses": (
        dict(peer_spki=(SPKI, SPKI, OTHER_KEY, SPKI)),
        saygm.R_TLS_SPLIT,
    ),
    "checksums changed": (
        dict(sums=(FIX / "sha256sum.txt").read_bytes() + b"00" * 32 + b"  x.pem\n"),
        saygm.R_EVIDENCE_REPORT_DATA,
    ),
    "another certificate": (
        dict(cert_pem=(FIX / "served_cert.crt").read_bytes() + b"\n"),
        saygm.R_CERT_HASH,
    ),
    "evidence not json": (dict(evidence_quote=b"nope"), saygm.R_EVIDENCE),
}


@pytest.mark.parametrize("name", list(FAILURES))
def test_each_broken_link_fails_closed(name):
    change, reason = FAILURES[name]
    v = check(evidence(**change))
    assert not v.ok and v.reason == reason and not v.unverifiable and v.spki_sha256 == ""


def test_a_relabelled_event_never_passes_even_with_a_matching_digest():
    """The digest is filled from the label for dstack 0.5's empty digests; a relabelled
    compose hash then extends a different value and cannot reproduce RTMR3."""
    raw = json.loads((FIX / "info.json").read_bytes())
    log = json.loads(raw["event_log"])
    for e in log:
        if e["event"] == "compose-hash":
            e["event_payload"] = "aa" * 32
            e["digest"] = ""
    raw["event_log"] = json.dumps(log)
    v = check(evidence(info=json.dumps(raw).encode()))
    assert not v.ok and v.reason == saygm.R_RTMR


@pytest.mark.parametrize(
    "approved,reason",
    [
        (ApprovedList(HOST, (ApprovedGateway("aa" * 32, COMPOSE, APP),)), saygm.R_MEASUREMENT),
        (ApprovedList(HOST, (ApprovedGateway(BASE, "bb" * 32, APP),)), saygm.R_COMPOSE),
        (ApprovedList(HOST, (ApprovedGateway(BASE, COMPOSE, "cc" * 20),)), saygm.R_APP),
    ],
)
def test_the_allow_list_is_enforced(approved, reason):
    assert check(approved=approved).reason == reason


def test_quote_failures():
    assert check(blocks=Blocks(debug=True)).reason == saygm.R_DEBUG
    assert check(blocks=Blocks(dcap=False)).reason == saygm.R_DCAP
    assert check(blocks=Blocks(dcap_raises=RuntimeError("bad sig"))).reason == saygm.R_DCAP
    v = check(blocks=Blocks(dcap_raises=CollateralUnavailable("pccs down")))
    assert not v.ok and v.reason == saygm.R_COLLATERAL and v.unverifiable
    with pytest.raises(AttestationConfigError):
        check(blocks=Blocks(dcap_raises=ImportError("dcap_qvl")))


def test_tls_evidence_from_another_td_is_refused():
    evq = bytes.fromhex(json.loads((FIX / "evidence_quote.json").read_bytes())["quote"])
    v = check(blocks=Blocks(base_for={evq: "dd" * 32}))
    assert v.reason == saygm.R_EVIDENCE_OTHER_TD


def test_certificate_must_be_listed_for_the_host():
    ev = evidence(host="other.saygm.com")
    approved = ApprovedList("other.saygm.com", APPROVED.entries)
    assert check(ev, approved=approved).reason == saygm.R_CERT_NOT_LISTED


def test_evidence_for_another_host_is_a_setup_error():
    with pytest.raises(AttestationConfigError):
        check(evidence(host="evil.example"))


def test_no_responses_is_unverifiable():
    v = check(evidence(peer_spki=()))
    assert v.reason == saygm.R_UNREACHABLE and v.unverifiable


@pytest.mark.parametrize(
    "doc",
    [
        {},
        {"supplier_id": "saygm", "host": HOST, "entries": []},
        {"supplier_id": "other", "host": HOST, "entries": [{}]},
        {"supplier_id": "saygm", "host": "API.SAYGM.COM", "entries": [{}]},
        {
            "supplier_id": "saygm",
            "host": HOST,
            "entries": [{"base": BASE, "compose_hash": COMPOSE}],
        },
        {
            "supplier_id": "saygm",
            "host": HOST,
            "entries": [{"base": BASE.upper(), "compose_hash": COMPOSE, "app_id": APP}],
        },
    ],
)
def test_a_bad_allow_list_is_a_setup_error(doc):
    with pytest.raises(AttestationConfigError):
        parse_approved(doc)


def test_real_subnet_blocks_agree_on_the_fixture(monkeypatch):
    """With the subnet package installed (the control environment), the real parse,
    replay and measurement give the same verdict. DCAP is stubbed: it needs the network."""
    pytest.importorskip("fugal_subnet.tee.attestation")
    pytest.importorskip("dcap_qvl")
    blocks = saygm.load_blocks()
    monkeypatch.setattr(blocks, "verify_dcap", lambda q, pccs_url=None: True)
    assert check(blocks=blocks).ok


# --------------------------------------------------------------- status file


def ok_verdict(spki=SPKI) -> Verdict:
    return Verdict(ok=True, spki_sha256=spki, base=BASE, compose_hash=COMPOSE, app_id=APP)


def test_status_transitions():
    first = next_status(None, ok_verdict(), HOST, 1000)
    assert first["pin_spki_sha256"] == SPKI and first["verified_at"] == 1000
    # Our side failed: the pin and the time of the last success stay.
    flaky = next_status(first, Verdict(False, saygm.R_COLLATERAL, unverifiable=True), HOST, 1300)
    assert flaky["pin_spki_sha256"] == SPKI and flaky["verified_at"] == 1000
    assert flaky["checked_at"] == 1300 and flaky["last_reason"] == saygm.R_COLLATERAL
    # A definite failure withdraws the pin.
    bad = next_status(flaky, Verdict(False, saygm.R_TLS_NOT_BOUND), HOST, 1600)
    assert bad["pin_spki_sha256"] is None and bad["verified_at"] is None
    # Nothing carries over from another host.
    other = next_status(first, Verdict(False, saygm.R_UNREACHABLE, unverifiable=True), "x.y", 9)
    assert other["pin_spki_sha256"] is None


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_status_reader_fails_closed(tmp_path):
    path = str(tmp_path / "status.json")
    clock = Clock(1000)
    r = StatusReader(path, max_age_s=900, clock=clock, reread_s=0)
    assert not r.attested() and r.pin() is None  # no file
    write_status(path, next_status(None, ok_verdict(), HOST, 1000))
    assert r.attested() and r.pin() == SPKI
    clock.t = 1900
    assert r.attested()
    clock.t = 1901  # stale: not attested, but the pin (the key last verified) still holds
    assert not r.attested() and r.pin() == SPKI
    clock.t = 999  # a clock behind the file is not trusted either
    assert not r.attested()
    clock.t = 1000
    write_status(path, next_status(read_status(path), Verdict(False, saygm.R_APP), HOST, 1000))
    assert not r.attested() and r.pin() is None
    Path(path).write_text("{not json")
    assert not r.attested() and r.pin() is None
    write_status(path, next_status(None, ok_verdict(), "other.example", 1000))
    assert not r.attested() and r.pin() is None
    assert r.health()["attested"] is False


# --------------------------------------------------------------- refresh


class _SslObject:
    def __init__(self, der):
        self.der = der

    def getpeercert(self, binary_form=False):
        return self.der


class _Stream:
    def __init__(self, der):
        self.ssl = _SslObject(der)

    def get_extra_info(self, name):
        return self.ssl if name == "ssl_object" else None


def fixture_client(cert_der: bytes, nonce_holder: dict, status: int = 200) -> httpx.AsyncClient:
    """Serves the recorded files; echoes the info answer recorded for the fixture's nonce
    (the refresh's own nonce is captured, then swapped for the fixture's in the test)."""

    def handler(request: httpx.Request) -> httpx.Response:
        files = {
            saygm.INFO_PATH: FIX / "info.json",
            saygm.EVIDENCE_QUOTE_PATH: FIX / "evidence_quote.json",
            saygm.EVIDENCE_SUMS_PATH: FIX / "sha256sum.txt",
            f"/evidences/cert-{HOST}.pem": FIX / "served_cert.crt",
        }
        if request.url.path == saygm.INFO_PATH:
            nonce_holder["sent"] = request.url.params["nonce"]
        return httpx.Response(
            status,
            content=files[request.url.path].read_bytes(),
            extensions={"network_stream": _Stream(cert_der)},
        )

    return httpx.AsyncClient(base_url=f"https://{HOST}", transport=httpx.MockTransport(handler))


def _fixture_cert_der() -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding

    pem = (FIX / "served_cert.crt").read_bytes()
    return x509.load_pem_x509_certificates(pem)[0].public_bytes(Encoding.DER)


async def test_fetch_records_the_tls_key_of_every_response():
    held: dict = {}
    nonce = base64.b64decode(json.loads((FIX / "meta.json").read_text())["nonce_b64"])
    async with fixture_client(_fixture_cert_der(), held) as c:
        ev = await saygm.fetch_evidence(HOST, client=c, nonce=nonce)
    assert ev == evidence()
    assert base64.b64decode(held["sent"]) == nonce


async def test_refresh_writes_the_status(tmp_path, monkeypatch):
    path = str(tmp_path / "status.json")
    nonce = base64.b64decode(json.loads((FIX / "meta.json").read_text())["nonce_b64"])
    monkeypatch.setattr(saygm.secrets, "token_bytes", lambda n: nonce)
    held: dict = {}
    async with fixture_client(_fixture_cert_der(), held) as c:
        v = await refresh(
            approved=APPROVED,
            status_path=path,
            blocks=Blocks(),
            pccs_url=None,
            client=c,
            clock=lambda: 5000,
        )
    assert v.ok
    doc = read_status(path)
    assert doc["pin_spki_sha256"] == SPKI and doc["verified_at"] == 5000
    assert oct(os.stat(path).st_mode & 0o777) == "0o644"

    # A fresh nonce that the (recorded) answer does not echo: a definite failure.
    monkeypatch.setattr(saygm.secrets, "token_bytes", lambda n: b"\x07" * n)
    async with fixture_client(_fixture_cert_der(), held) as c:
        v = await refresh(
            approved=APPROVED, status_path=path, blocks=Blocks(), pccs_url=None, client=c
        )
    assert v.reason == saygm.R_NONCE
    assert read_status(path)["pin_spki_sha256"] is None


async def test_an_unreachable_endpoint_keeps_the_pin(tmp_path):
    path = str(tmp_path / "status.json")
    write_status(path, next_status(None, ok_verdict(), HOST, 1000))
    async with fixture_client(_fixture_cert_der(), {}, status=429) as c:
        v = await refresh(
            approved=APPROVED,
            status_path=path,
            blocks=Blocks(),
            pccs_url=None,
            client=c,
            clock=lambda: 1200,
        )
    assert v.unverifiable and v.reason == saygm.R_UNREACHABLE
    doc = read_status(path)
    assert doc["pin_spki_sha256"] == SPKI and doc["verified_at"] == 1000


# --------------------------------------------------------------- the pinned transport


def _loose_ctx() -> ssl.SSLContext:
    """The test server's certificate is self-signed for 127.0.0.1; the CA check is the
    library's, the pin is what is under test."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _status_for(tmp_path, spki) -> StatusReader:
    path = str(tmp_path / "status.json")
    if spki is not None:
        write_status(path, next_status(None, ok_verdict(spki), "127.0.0.1", 1000))
    return StatusReader(path, host="127.0.0.1", clock=lambda: 1000, reread_s=0)


async def test_transport_sends_only_to_the_attested_key(tmp_path):
    key, cert = make_cert()
    other, _ = make_cert()
    async with TlsServer(tmp_path, key, cert) as server:
        good = AttestedPinTransport(
            _status_for(tmp_path, expected_spki_hash(key)), ssl_context=_loose_ctx()
        )
        async with httpx.AsyncClient(transport=good) as c:
            assert (await c.post(server.url + "/v1/chat/completions", json={})).status_code == 200
        assert len(server.heads) == 1

        for spki in (expected_spki_hash(other), None):
            sub = tmp_path / ("other" if spki else "none")
            sub.mkdir()
            bad = AttestedPinTransport(_status_for(sub, spki), ssl_context=_loose_ctx())
            async with httpx.AsyncClient(transport=bad) as c:
                with pytest.raises(httpx.ConnectError):
                    await c.post(server.url + "/v1/chat/completions", json={"secret": 1})
        await asyncio.sleep(0.05)
        assert len(server.heads) == 1  # nothing was written to the unpinned connections


async def test_transport_refuses_other_hosts_and_plain_http(tmp_path):
    t = AttestedPinTransport(_status_for(tmp_path, SPKI), ssl_context=_loose_ctx())
    async with httpx.AsyncClient(transport=t) as c:
        for url in ("http://127.0.0.1/v1/models", "https://elsewhere.example/v1/models"):
            with pytest.raises(httpx.UnsupportedProtocol):
                await c.get(url)


# --------------------------------------------------------------- the contract


def _route(**kw) -> SupplierRoute:
    from fugal_gateway.contracts.money import PriceRow
    from fugal_gateway.contracts.types import CostSource

    base = dict(
        route_id="saygm:x/y",
        supplier_id="saygm",
        cls=SupplierClass.MARKETPLACE,
        product_id="x/y",
        upstream_model="y",
        cost_source=CostSource.PRICED,
        price=PriceRow(in_pico=1, out_pico=2),
    )
    return SupplierRoute(**{**base, **kw})


def test_the_contract_admits_a_gateway_verified_supplier_only():
    assert _route(attested=True, attested_by="saygm-tdx").attested
    for bad in (
        dict(attested=True),  # no named check
        dict(attested=True, attested_by="trust-me"),  # an unknown check
        dict(attested_by="saygm-tdx"),  # a check named on an unattested route
    ):
        with pytest.raises(ValueError):
            _route(**bad)
    with pytest.raises(ValueError):  # miner and attested-host rules stay as they were
        _route(cls=SupplierClass.ATTESTED_HOST, attested_by="saygm-tdx", attested=True)


# --------------------------------------------------------------- the route hook


def supplier(transport=None, attested_transport=None) -> OpenAICompatSupplier:
    from fugal_gateway.contracts.money import PriceRow

    return OpenAICompatSupplier(
        supplier_id="saygm",
        cls=SupplierClass.MARKETPLACE,
        base_url=f"https://{HOST}/v1",
        key_env="SAYGM_TEST_KEY",
        routes=[
            RouteSpec(
                product_id="anthropic/claude-sonnet-5.5",
                upstream_model="claude-sonnet-5-5",
                price=PriceRow(in_pico=1, out_pico=2),
                route_id="saygm:anthropic/claude-sonnet-5.5",
            )
        ],
        transport=transport,
        attested_transport=attested_transport,
        max_retries=2,
        backoff_s=0.0,
    )


def _gate(tmp_path, clock, verdict=None) -> SaygmAttestationGate:
    path = str(tmp_path / "status.json")
    write_status(path, next_status(None, verdict or ok_verdict(), HOST, 1000))
    return SaygmAttestationGate(StatusReader(path, max_age_s=900, clock=clock, reread_s=0))


def test_install_needs_the_gate_transport(tmp_path):
    gate = _gate(tmp_path, Clock())
    with pytest.raises(ValueError):
        gate.install(supplier())  # no attested transport
    with pytest.raises(ValueError):
        gate.install(supplier(attested_transport=httpx.MockTransport(lambda r: None)))
    gate.install(supplier(attested_transport=gate.transport()))


async def test_a_rebuilt_attested_client_gets_a_fresh_pinned_pool(tmp_path):
    """Review 7, finding 2: the attested client was built on the gate's one transport, whose
    pool a rebuild kept (no heal), and whose close an hour later cut the live answers on the
    rebuilt client. A rebuild now gets a NEW pinned transport (its own pool), pinned to the
    same verification."""
    gate = _gate(tmp_path, Clock(1000))
    s = supplier(attested_transport=gate.transport())
    gate.install(s)
    route = dataclasses.replace(s.routes()[0], attested=True, attested_by="saygm-tdx")
    client = s._http_for(route, _req(True))
    first = client._inner._transport
    assert first is gate.transport()
    client._retire_after_s = 0.0
    client._rebuild(0.0)
    second = client._inner._transport
    assert isinstance(second, AttestedPinTransport) and second is not first
    assert second.status is first.status  # the same verified key, the same host check
    assert second._inner._pool is not first._inner._pool
    await asyncio.sleep(0.05)  # the replaced client is retired
    assert not client._retired
    await s.aclose()


def test_the_flag_follows_the_status(tmp_path):
    clock = Clock(1000)
    gate = _gate(tmp_path, clock)
    s = supplier(attested_transport=gate.transport())
    gate.install(s)
    (r,) = s.routes()
    assert (r.attested, r.attested_by) == (True, "saygm-tdx")
    clock.t = 1000 + 901  # stale
    assert [(r.attested, r.attested_by) for r in s.routes()] == [(False, None)]
    (tmp_path / "f").mkdir()
    failed = _gate(tmp_path / "f", Clock(1000), Verdict(False, saygm.R_COMPOSE))
    s2 = supplier(attested_transport=failed.transport())
    failed.install(s2)
    assert [r.attested for r in s2.routes()] == [False]


def test_fail_closed_switches_only_saygm_off_and_says_so(tmp_path, caplog):
    """The sealed gateway (baked rule saygm-tdx): while the check fails or is stale, SayGM
    has no routes at all, with one ERROR line naming the reason; back on when it passes."""
    clock = Clock(1000)
    path = str(tmp_path / "status.json")
    write_status(path, next_status(None, Verdict(False, saygm.R_COMPOSE), HOST, 1000))
    gate = SaygmAttestationGate(
        StatusReader(path, max_age_s=900, clock=clock, reread_s=0), fail_closed=True
    )
    s = supplier(attested_transport=gate.transport())
    gate.install(s)
    with caplog.at_level("ERROR", logger=saygm.log.name):
        assert s.routes() == ()
        assert s.routes() == ()
    errors = [r for r in caplog.records if "SayGM routes are OFF" in r.getMessage()]
    assert len(errors) == 1 and saygm.R_COMPOSE in errors[0].getMessage()
    write_status(path, next_status(None, ok_verdict(), HOST, 1000))
    (r,) = s.routes()
    assert (r.attested, r.attested_by) == (True, "saygm-tdx")
    clock.t = 1000 + 901  # stale again: off again
    assert s.routes() == ()


def test_not_fail_closed_keeps_serving_unattested(tmp_path):
    failed = _gate(tmp_path, Clock(1000), Verdict(False, saygm.R_COMPOSE))
    s = supplier(attested_transport=failed.transport())
    failed.install(s)
    assert [r.attested for r in s.routes()] == [False]


class Recorder:
    """An upstream that answers one OpenAI stream, or raises what it is told to."""

    def __init__(self, raise_exc=None):
        self.calls = 0
        self.raise_exc = raise_exc

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.raise_exc is not None:
            raise self.raise_exc
        body = (
            b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}],'
            b'"model":"claude-sonnet-5-5"}\n\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":1},'
            b'"model":"claude-sonnet-5-5"}\n\ndata: [DONE]\n\n'
        )
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})


def _req(need_attested: bool):
    from fugal_gateway.contracts.types import UpstreamRequest

    return UpstreamRequest(
        model="claude-sonnet-5-5",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=8,
        need_attested=need_attested,
    )


async def _kinds(s, route, req):
    from fugal_gateway.contracts.types import DeltaKind

    out = [d async for d in s.stream(route, req, request_id="t")]
    return [d.kind for d in out], DeltaKind, out


async def test_only_verified_requests_use_the_pinned_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("SAYGM_TEST_KEY", "sk-test")
    normal, pinned = Recorder(), Recorder()
    s = supplier(httpx.MockTransport(normal), httpx.MockTransport(pinned))
    plain = s.routes()[0]
    attested = dataclasses.replace(plain, attested=True, attested_by="saygm-tdx")
    try:
        for route, need, expect in (
            (attested, False, (1, 0)),  # Best price on an attested route: normal line
            (attested, True, (1, 1)),  # Verified: the pinned line
            (plain, False, (2, 1)),  # not attested: normal line
        ):
            kinds, DK, _ = await _kinds(s, route, _req(need))
            assert DK.DONE in kinds and DK.ERROR not in kinds
            assert (normal.calls, pinned.calls) == expect
    finally:
        await s.aclose()


async def test_verified_without_a_pinned_line_fails_closed(monkeypatch):
    monkeypatch.setenv("SAYGM_TEST_KEY", "sk-test")
    normal = Recorder()
    s = supplier(httpx.MockTransport(normal))
    route = dataclasses.replace(s.routes()[0], attested=True, attested_by="saygm-tdx")
    kinds, DK, out = await _kinds(s, route, _req(True))
    assert kinds == [DK.ERROR] and out[0].retryable and normal.calls == 0
    await s.aclose()


async def test_a_pin_refusal_is_not_retried(monkeypatch):
    from fugal_gateway.registry.attest import PIN_MISMATCH

    monkeypatch.setenv("SAYGM_TEST_KEY", "sk-test")
    pinned = Recorder(raise_exc=httpx.ConnectError(PIN_MISMATCH))
    s = supplier(httpx.MockTransport(Recorder()), httpx.MockTransport(pinned))
    route = dataclasses.replace(s.routes()[0], attested=True, attested_by="saygm-tdx")
    kinds, DK, out = await _kinds(s, route, _req(True))
    assert kinds == [DK.ERROR] and out[0].retryable and pinned.calls == 1
    await s.aclose()


async def test_the_pinned_transport_does_not_dial_without_a_pin(tmp_path):
    t = AttestedPinTransport(StatusReader(str(tmp_path / "none.json")))
    async with httpx.AsyncClient(transport=t) as c:
        with pytest.raises(httpx.ConnectError):
            await c.get(f"https://{HOST}/v1/models")
