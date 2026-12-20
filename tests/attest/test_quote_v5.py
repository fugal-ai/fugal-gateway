"""TDX quote v5 in the gateway's two standalone quote readers: the public verifier and push
tool (verify/verify_gateway.py) and the attest service's own reader (attest/sealed.py).

Recorded fixtures (no network in any test):

- tests/fixtures/sealed/tdx_quote_v5_2026-12-20.json: a real TDX quote v5 (TD report 1.5,
  body type 3, 648 bytes) from a GCP TDX VM on 2026-12-20, its RTMR3 event log and the
  report_data it binds. The bare quote only (the same file as fugal-subnet's).
- tests/fixtures/sealed/collateral_v5_relay_2026-12-20.json: DCAP collateral for that
  quote's platform, recorded from Intel's PCS at COLLATERAL_AT.
- tests/fixtures/private/attestation_v5_relay_2026-12-20.json: PRIVATE, never in the public
  copy of this repository. The whole dstack envelope the quote came in: its Google vTPM
  attestation-key certificate names the cloud project, machine and zone. The tests that
  need the TPM half skip without it.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest
import verify_gateway as vg

from fugal_gateway.attest import sealed
from fugal_gateway.attest.sealed import AttestError
from tests.attest.sealed_helpers import FIXTURES

COLLATERAL_AT = 1797804267  # 2026-12-20T22:04:27Z, when the collateral was recorded
BASE = "19420d69ab3736d24d2c1009d12b6855bc591e24fc48f1be985389fcac05f10e"
COMPOSE = "a4264d9051e413ffa6aca8d2c31f527cfc4fae0985465223b575812b551dd018"
BARE = json.loads((FIXTURES / "tdx_quote_v5_2026-12-20.json").read_text())
QUOTE = bytes.fromhex(BARE["quote"])
EVENTS = BARE["event_log"]
REPORT_DATA = BARE["report_data"]
PRIVATE = Path(__file__).resolve().parents[1] / "fixtures" / "private"
ENVELOPE_FILE = PRIVATE / "attestation_v5_relay_2026-12-20.json"
needs_envelope = pytest.mark.skipif(
    not ENVELOPE_FILE.exists(), reason="the private dstack envelope is not in this copy"
)


def _envelope() -> bytes:
    doc = json.loads(ENVELOPE_FILE.read_text())["response"]
    return bytes.fromhex(doc["attestation"]["quote"])


def _collateral(_quote: bytes = b""):
    import dcap_qvl

    return dcap_qvl.QuoteCollateralV3.from_json(
        (FIXTURES / "collateral_v5_relay_2026-12-20.json").read_text()
    )


def test_the_real_v5_quote_reads_the_same_in_both_readers():
    assert struct.unpack_from("<HI", QUOTE, 48) == (3, 648)
    assert sealed.split_attestation(QUOTE) == (QUOTE, [])  # a bare quote passes through
    q = vg.parse_quote(QUOTE)
    assert q.base == BASE and not q.debug
    fields = sealed.quote_fields(QUOTE)
    assert {k: fields[k] for k in ("mrtd", "rtmr0", "rtmr1", "rtmr2", "rtmr3")} == (
        q.measurements()
    )
    assert fields["report_data"] == q.report_data == REPORT_DATA
    replayed, seen = vg.replay_rtmr3(EVENTS)
    assert replayed == q.rtmr3
    assert seen["compose-hash"].hex() == COMPOSE
    assert sealed.compose_hash_of(EVENTS) == COMPOSE


def test_the_real_v5_quote_passes_intels_chain_offline():
    """dcap-qvl (the pinned version) verifies a v5 quote's signature chain and TCB."""
    ok, status, _advisories, detail = vg.dcap_verify(QUOTE, _collateral(), COLLATERAL_AT)
    assert ok, detail
    assert status == "UpToDate"
    flipped = bytearray(QUOTE)
    flipped[54 + 520] ^= 1  # one bit of report_data, inside the signed body
    assert not vg.dcap_verify(bytes(flipped), _collateral(), COLLATERAL_AT)[0]


@needs_envelope
def test_the_envelope_reads_the_same_in_both_readers():
    blob = _envelope()
    quote, events = sealed.split_attestation(blob)
    parts = vg.decode_dstack(blob)
    assert quote == parts["quote"] == QUOTE and events == parts["events"] == EVENTS


@needs_envelope
def test_the_real_v5_attestation_passes_every_hardware_check_offline():
    """What the push tool runs before it sends a secret (gateway_push.check_td uses
    quote_checks): the TPM half, the binding, DEBUG, Intel's chain, the TCB and the
    event log, all on a real v5 attestation with recorded collateral."""
    blob = _envelope()
    opts = vg.Options(at=COLLATERAL_AT, collateral_fn=_collateral, fetch_compose=False)
    checks, facts = vg.quote_checks(blob, bytes.fromhex(REPORT_DATA), opts)
    by = {c.name: c.status for c in checks}
    for name in (
        "google-tpm",
        "quote-binding",
        "debug-off",
        "intel-dcap",
        "tcb-status",
        "event-log",
    ):
        assert by[name] == vg.PASS, (name, checks)
    assert facts.base == BASE
    assert facts.quote_version == 5  # what push --inspect prints, with its hand-off warning
    wrong = bytearray.fromhex(REPORT_DATA)
    wrong[0] ^= 1
    checks, _ = vg.quote_checks(blob, bytes(wrong), opts)
    assert {c.name: c.status for c in checks}["quote-binding"] == vg.FAIL


def test_the_recorded_v4_attestation_reports_version_4():
    from tests.attest.sealed_helpers import FETCHED_AT, fixture, recorded_collateral

    opts = vg.Options(at=FETCHED_AT, collateral_fn=recorded_collateral, fetch_compose=False)
    _, facts = vg.quote_checks(fixture("attestation_A.bin"), b"\x00" * 64, opts)
    assert facts.quote_version == 4


def _v4() -> bytes:
    q = bytearray(sealed.MockQuoteSource().quote(b"r" * 64))
    q[184:232] = b"m" * 48
    q[424:472] = b"1" * 48
    q[520:568] = b"3" * 48
    return bytes(q)


def _v5(v4: bytes, body_type: int = 3, tail: bytes = b"\x00" * 64, size=None) -> bytes:
    body = v4[48:632] + (tail if body_type == 3 else b"")
    header = bytearray(v4[:48])
    struct.pack_into("<H", header, 0, 5)
    size = len(body) if size is None else size
    return bytes(header) + struct.pack("<HI", body_type, size) + body + v4[632:]


def _both(quote: bytes):
    """(verifier fields, sealed fields), or the two refusals' types."""
    try:
        a = vars(vg.parse_quote(quote))
        a = {k: v for k, v in a.items() if k != "raw"}
    except vg.DecodeError as e:
        a = type(e)
    try:
        b = sealed.quote_fields(quote)
    except AttestError as e:
        b = type(e)
    return a, b


@pytest.mark.parametrize("body_type", [2, 3])
def test_a_v5_quote_reads_as_its_v4_twin_in_both_readers(body_type):
    v4 = _v4()
    a4, b4 = _both(v4)
    a5, b5 = _both(_v5(v4, body_type))
    assert a5 == a4 and b5 == b4
    assert b5["report_data"] == (b"r" * 64).hex()


def _bad_quotes():
    v4 = _v4()
    out = {}
    for version in (3, 6):
        q = bytearray(v4)
        struct.pack_into("<H", q, 0, version)
        out[f"version {version}"] = bytes(q)
    relabelled = bytearray(v4)
    struct.pack_into("<H", relabelled, 0, 5)
    out["a v4 body labelled 5"] = bytes(relabelled)
    for t, size in ((1, 384), (2, 648), (3, 584), (4, 648)):
        q = bytearray(_v5(v4, 3, size=size))
        struct.pack_into("<H", q, 48, t)
        out[f"body type {t} of {size} bytes"] = bytes(q)
    out["v5 type 3 cut inside its body"] = _v5(v4, 3)[: 54 + 647]
    out["v5 type 2 cut inside its body"] = _v5(v4, 2)[: 54 + 583]
    out["v5 binding a service TD"] = _v5(v4, 3, tail=b"\x00" * 63 + b"\x01")
    not_tdx = bytearray(_v5(v4, 3))
    struct.pack_into("<I", not_tdx, 4, 0)
    out["v5 not TDX"] = bytes(not_tdx)
    return out


@pytest.mark.parametrize("name,quote", list(_bad_quotes().items()))
def test_both_readers_refuse_the_same_quotes(name, quote):
    a, b = _both(quote)
    assert (a, b) == (vg.DecodeError, AttestError), name


def test_the_service_td_rule_reads_only_mrservicetd():
    """TEE_TCB_SVN2 (body [584:600]) is a version number: any value reads."""
    q = _v5(_v4(), 3, tail=b"\x10\x01\x0a" + b"\x00" * 61)
    a, b = _both(q)
    assert isinstance(a, dict) and isinstance(b, dict)


def test_both_readers_hold_the_same_v5_layout():
    for name in ("_V5_BODY_DESCRIPTOR", "_V5_BODY_SIZES", "_V5_SHIFT", "_V5_MRSERVICETD"):
        assert getattr(vg, name) == getattr(sealed, name), name
    assert vg._FIELDS == sealed._FIELDS
