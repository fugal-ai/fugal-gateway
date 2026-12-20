#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["cryptography>=42", "dcap-qvl==0.6.3"]
# ///
"""Check that https://api.fugalai.com is the sealed Fugal gateway, from your own machine.

Run it (any one of these):

    uv run verify_gateway.py https://api.fugalai.com
    uvx --from "git+https://github.com/fugal-ai/fugal-gateway@<tag>#subdirectory=verify" \\
        fugal-verify https://api.fugalai.com
    pip install cryptography dcap-qvl==0.6.3 && python verify_gateway.py https://api.fugalai.com

It sends a fresh random nonce to ``GET /attestation``, keeps the TLS certificate of THAT
connection, and prints one line per check (docs/ATTESTATION.md says what each proves):

    nonce            the answer echoes your nonce, so it was made now, for you
    tls-key          the key your connection used is the key the document names
    report-data      the document's report_data is SHA-512("fugal-gateway-attest/1" ||
                     tls.spki_sha256 || nonce), computed here from your values
    google-tpm       the quote came from a Google Confidential VM: its TPM half is signed by
                     a key chained to Google's EK/AK root (pinned below) and bound to it
    quote            the document's tdx_quote and measurements are the quote's own
    quote-binding    the quote's own report_data is the value computed above
    debug-off        the TD was not launched in debug mode (a debug TD's host can read it)
    intel-dcap       Intel signed the quote (collateral from Intel's PCS, checked by dcap-qvl)
    tcb-status       Intel's verdict on the platform's patch level is UpToDate
    event-log        the RTMR3 event log replays to the quote's RTMR3, so its compose hash,
                     app id and instance id are what the hardware measured
    compose          the compose hash is the sha256 of the published frozen compose, and
                     that compose names the image by digest
    rtmr1, rtmr2     the dstack OS image registers equal the published values
    mrtd-endorsed    Google signed a launch endorsement for this MRTD (its TDX firmware)

Exit status: 0 when no check failed (with --strict: and none was skipped), 1 when one
failed, 2 for a usage error. A check that could not be run is never a pass.

What it does NOT prove: what the published code does (read it, rebuild it and compare the
digest, docs/ATTESTATION.md), anything about the suppliers the gateway forwards to (their
own checks are listed in the document's ``suppliers``), and the ``build`` and ``router``
statements, which the measured code makes and the hardware does not sign.

Dependencies: Python 3.10+, ``cryptography`` and ``dcap-qvl`` (Intel quote verification,
Phala's open-source library). No other package. Network: the gateway, Intel's PCS
(api.trustedservices.intel.com) for DCAP collateral, Google's public storage for the
firmware endorsement, and raw.githubusercontent.com for the frozen compose.

Licence and provenance. The quote parsing, the dstack attestation decoding, the RTMR3
replay and the Google TPM checks below are ported from fugal-subnet (MIT,
https://github.com/fugal-ai/fugal-subnet) at tag validator-v0.16.0, commit
9743fd3f75f29864f8ae0b3faee63a46b8b4e82a: fugal_subnet/scale.py,
fugal_subnet/tee/attestation.py, fugal_subnet/tee/tpm.py and fugal_subnet/tee/verify.py
(unwrap_attestation). The pinned Google EK/AK certificates are that repository's
fugal_subnet/tee/roots/ and tests/fixtures/. Those parts: Copyright (c) 2026 jtdoherty, MIT
licence, full text in LICENSE-fugal-subnet.txt next to this file. See also NOTICE.
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime
import hashlib
import hmac
import http.client
import json
import re
import secrets
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
import warnings
from collections.abc import Callable, Iterable, Sequence
from typing import Any


def _quiet(fn: Callable) -> Callable:
    """Google's GCE-cc-tcb certificates carry a 3-letter country code ("USA"), which the
    cryptography package warns about on every name comparison. Harmless; silenced by text,
    only around the certificate code."""

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Attribute's length must be")
            return fn(*args, **kwargs)

    wrapper.__name__, wrapper.__doc__ = fn.__name__, fn.__doc__
    return wrapper


# ============================================================================ the contract

SCHEMA = "fugal-gateway-attestation/1"
DOMAIN = b"fugal-gateway-attest/1"
# The operator's provisioning channel binds its X25519 key the same way, under its own
# domain, so a quote made for one purpose can never stand in for the other.
PROVISION_DOMAIN = b"fugal-gateway-provision/1"
NONCE_MIN_BYTES = 16
NONCE_MAX_BYTES = 64
ATTESTATION_PATH = "/attestation"

INTEL_PCS_URL = "https://api.trustedservices.intel.com"
ENDORSEMENT_URL = (
    "https://storage.googleapis.com/gce_tcb_integrity/ovmf_x64_csm/tdx/{mrtd}.binarypb"
)
OFFICIAL_COMPOSE_PREFIX = "https://github.com/fugal-ai/fugal-gateway/blob/"
RAW_COMPOSE_PREFIX = "https://raw.githubusercontent.com/fugal-ai/fugal-gateway/"
DCAP_QVL_PIN = "0.6.3"

MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
MAX_FETCH_BYTES = 1024 * 1024
DEFAULT_TIMEOUT_S = 30.0

_HEX = re.compile(r"(?:[0-9a-f]{2})+")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_NONCE = re.compile(r"(?:[0-9a-f]{2}){16,64}")
_DIGEST_IMAGE = re.compile(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}")


def parse_nonce(text: object) -> bytes:
    """A nonce: lower-case hex, 16 to 64 bytes. ValueError on anything else."""
    if not isinstance(text, str) or not _NONCE.fullmatch(text):
        raise ValueError("nonce must be 32 to 128 lower-case hex characters, an even number")
    return bytes.fromhex(text)


def report_data(spki_sha256: bytes, nonce: bytes) -> bytes:
    """What the quote's report_data must be: SHA-512(DOMAIN || sha256(TLS SPKI) || nonce).
    64 bytes, the width of the field. The same bytes the shell check on /verify computes:
    ``{ printf 'fugal-gateway-attest/1'; printf '%s%s' "$spki" "$nonce" | xxd -r -p; }``."""
    if len(spki_sha256) != 32:
        raise ValueError("spki_sha256 must be 32 bytes")
    if not NONCE_MIN_BYTES <= len(nonce) <= NONCE_MAX_BYTES:
        raise ValueError(f"nonce must be {NONCE_MIN_BYTES}..{NONCE_MAX_BYTES} bytes")
    return hashlib.sha512(DOMAIN + spki_sha256 + nonce).digest()


def provision_report_data(x25519_pub: bytes, nonce: bytes) -> bytes:
    """What a provisioning quote's report_data must be:
    SHA-512("fugal-gateway-provision/1" || sha256(X25519 public key) || nonce)."""
    if len(x25519_pub) != 32:
        raise ValueError("X25519 public key must be 32 bytes")
    if len(nonce) != 32:
        raise ValueError("a provisioning nonce is 32 bytes")
    return hashlib.sha512(PROVISION_DOMAIN + hashlib.sha256(x25519_pub).digest() + nonce).digest()


def spki_sha256_of(cert_der: bytes) -> bytes:
    """SHA-256 of a DER certificate's SubjectPublicKeyInfo (what `openssl x509 -pubkey |
    openssl pkey -pubin -outform der | openssl dgst -sha256` prints)."""
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    cert = x509.load_der_x509_certificate(cert_der)
    spki = cert.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(spki).digest()


# ============================================================ ported from fugal-subnet
# SCALE decoding of dstack's attestation blob (fugal_subnet/scale.py). Strict: every
# length is checked against what is present, nothing returns a partial result.


class DecodeError(ValueError):
    """Malformed attestation bytes. Always a refusal."""


def _compact(buf: bytes, off: int) -> tuple[int, int]:
    if off >= len(buf):
        raise DecodeError("compact integer past the end")
    first = buf[off]
    mode = first & 0b11
    if mode == 0:
        return first >> 2, 1
    if mode == 1:
        if off + 2 > len(buf):
            raise DecodeError("truncated compact integer")
        return int.from_bytes(buf[off : off + 2], "little") >> 2, 2
    if mode == 2:
        if off + 4 > len(buf):
            raise DecodeError("truncated compact integer")
        return int.from_bytes(buf[off : off + 4], "little") >> 2, 4
    n = (first >> 2) + 4
    if off + 1 + n > len(buf):
        raise DecodeError("truncated big compact integer")
    return int.from_bytes(buf[off + 1 : off + 1 + n], "little"), 1 + n


def _bytes(buf: bytes, off: int) -> tuple[bytes, int]:
    n, used = _compact(buf, off)
    start = off + used
    if start + n > len(buf):
        raise DecodeError("byte string runs past the end")
    return buf[start : start + n], used + n


def _u32(buf: bytes, off: int) -> tuple[int, int]:
    if off + 4 > len(buf):
        raise DecodeError("truncated u32")
    return int.from_bytes(buf[off : off + 4], "little"), 4


def _vec(buf: bytes, off: int, item: Callable[[bytes, int], tuple[Any, int]]):
    count, used = _compact(buf, off)
    if count > len(buf) - off - used:
        raise DecodeError("vector claims more items than bytes remain")
    out, pos = [], off + used
    for _ in range(count):
        value, n = item(buf, pos)
        out.append(value)
        pos += n
    return out, pos - off


def _tdx_event(buf: bytes, off: int) -> tuple[dict, int]:
    pos = off
    imr, n = _u32(buf, pos)
    pos += n
    event_type, n = _u32(buf, pos)
    pos += n
    digest, n = _bytes(buf, pos)
    pos += n
    name, n = _bytes(buf, pos)
    pos += n
    payload, n = _bytes(buf, pos)
    pos += n
    try:
        event = name.decode("utf-8")
    except UnicodeDecodeError as e:
        raise DecodeError("event name is not UTF-8") from e
    return {
        "imr": imr,
        "event_type": event_type,
        "digest": digest.hex(),
        "event": event,
        "event_payload": payload.hex(),
    }, pos - off


def _pcr_value(buf: bytes, off: int) -> tuple[dict, int]:
    pos = off
    _index, n = _u32(buf, pos)
    pos += n
    _alg, n = _bytes(buf, pos)
    pos += n
    _value, n = _bytes(buf, pos)
    pos += n
    return {}, pos - off


TPM_MAGIC = b"\xffTCG"
_TDX_QUOTE_VERSIONS = (4, 5)


def decode_dstack(blob: bytes) -> dict:
    """Split dstack's attestation into the TDX quote, the event log and the TPM quote
    (decoded as far as the attestation key certificate). Decides nothing about trust.
    A bare TDX quote (no envelope) comes back with ``tpm`` None and ``events`` []."""
    if len(blob) >= 2 and int.from_bytes(blob[:2], "little") in _TDX_QUOTE_VERSIONS:
        return {"quote": blob, "events": [], "tpm": None}
    if len(blob) < 2:
        raise DecodeError("attestation is too short")
    pos = 2  # variant tag, version
    quote, n = _bytes(blob, pos)
    pos += n
    events, n = _vec(blob, pos, _tdx_event)
    pos += n
    message, n = _bytes(blob, pos)
    pos += n
    if message[:4] != TPM_MAGIC:
        raise DecodeError("the TPM quote does not start with the TCG magic")
    signature, n = _bytes(blob, pos)
    pos += n
    _pcrs, n = _vec(blob, pos, _pcr_value)
    pos += n
    ak_cert, n = _bytes(blob, pos)
    pos += n
    if ak_cert[:1] != b"\x30":
        raise DecodeError("the attestation key certificate is not DER")
    return {
        "quote": quote,
        "events": events,
        "tpm": {"message": message, "signature": signature, "ak_cert": ak_cert},
    }


# TDX quote fields (fugal_subnet/tee/attestation.py). Offsets into a v4 quote.
_FIELDS = (
    ("td_attributes", 168, 8),
    ("mrtd", 184, 48),
    ("rtmr0", 376, 48),
    ("rtmr1", 424, 48),
    ("rtmr2", 472, 48),
    ("rtmr3", 520, 48),
    ("report_data", 568, 64),
)
_MIN_QUOTE_LEN = 632
_TEE_TYPE_TDX = 0x00000081
# Quote v5 (GCP TDX hosts return it since December 2026): the v4 header, a body descriptor
# (u16 type, u32 size) at [48:54], then the TD report. Type 2 is a TD report 1.0 (584 bytes,
# the v4 body), type 3 a TD report 1.5 (648 bytes: the v4 body, then TEE_TCB_SVN2 and
# MRSERVICETD). Every field above sits at its v4 offset plus 6. In a type-3 body MRSERVICETD
# (the service TDs bound to this TD; the base does not cover it) must be all zero.
_TDX_QUOTE_V5 = 5
_V5_BODY_DESCRIPTOR = 48
_V5_BODY_SIZES = {2: 584, 3: 648}
_V5_SHIFT = 6
_V5_MRSERVICETD = (600, 48)


@dataclasses.dataclass(frozen=True)
class Quote:
    raw: bytes
    td_attributes: str
    mrtd: str
    rtmr0: str
    rtmr1: str
    rtmr2: str
    rtmr3: str
    report_data: str

    @property
    def debug(self) -> bool:
        """TDATTRIBUTES.DEBUG, bit 0 of a little-endian 64-bit field."""
        return bool(bytes.fromhex(self.td_attributes)[0] & 0x01)

    @property
    def base(self) -> str:
        """sha256(MRTD || RTMR1 || RTMR2): the subnet's ``measurement_id``, the "base" our
        release notes list. RTMR0 is left out (it moves with the VM's shape)."""
        return hashlib.sha256(bytes.fromhex(self.mrtd + self.rtmr1 + self.rtmr2)).hexdigest()

    def measurements(self) -> dict[str, str]:
        return {k: getattr(self, k) for k in ("mrtd", "rtmr0", "rtmr1", "rtmr2", "rtmr3")}


def quote_shift(data: bytes) -> int:
    """What to add to a ``_FIELDS`` offset for this quote: 0 for v4, 6 for v5. DecodeError,
    before any field is read, unless the version, body type and size are known, every byte
    of the body is present, the quote is TDX and (v5 type 3) MRSERVICETD is zero."""
    if len(data) < _MIN_QUOTE_LEN:
        raise DecodeError(f"quote is {len(data)} bytes, expected at least {_MIN_QUOTE_LEN}")
    version = struct.unpack_from("<H", data, 0)[0]
    tee_type = struct.unpack_from("<I", data, 4)[0]
    if version == 4:
        shift = 0
    elif version == _TDX_QUOTE_V5:
        body_type, body_size = struct.unpack_from("<HI", data, _V5_BODY_DESCRIPTOR)
        if _V5_BODY_SIZES.get(body_type) != body_size:
            raise DecodeError(
                f"quote v5 body is type {body_type} of {body_size} bytes, not a TD report"
            )
        body = _V5_BODY_DESCRIPTOR + _V5_SHIFT
        if len(data) < body + body_size:
            raise DecodeError(
                f"quote is {len(data)} bytes, expected at least {body + body_size} for v5"
            )
        if body_type == 3:
            off, size = _V5_MRSERVICETD
            if any(data[body + off : body + off + size]):
                raise DecodeError("quote v5 binds a service TD (MRSERVICETD is not zero)")
        shift = _V5_SHIFT
    else:
        raise DecodeError(f"quote version {version}, expected 4 or 5")
    if tee_type != _TEE_TYPE_TDX:
        raise DecodeError("quote is not a TDX quote")
    return shift


def parse_quote(data: bytes) -> Quote:
    shift = quote_shift(data)
    fields = {name: data[shift + off : shift + off + size].hex() for name, off, size in _FIELDS}
    return Quote(raw=data, **fields)


# RTMR3 replay (fugal_subnet/tee/attestation.py replay_event_log). The log is untrusted:
# nothing in it is read until the replay reproduces the register the CPU signed, and every
# event's digest must bind the name and payload it travels with.
_DSTACK_EVENT_TYPE = 0x08000001
_EVENT_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")


def event_digest(name: str, payload: bytes, version: int = 2) -> str:
    if version == 1:
        blob = struct.pack("<I", _DSTACK_EVENT_TYPE) + b":" + name.encode() + b":" + payload
        return hashlib.sha384(blob).hexdigest()
    canonical = json.dumps(
        {"name": name, "payload": payload.hex(), "type": _DSTACK_EVENT_TYPE},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha384(canonical.encode()).hexdigest()


def replay_rtmr3(events: Iterable[dict]) -> tuple[str, dict[str, bytes]]:
    """(the replayed RTMR3, {event name: payload}). Raises DecodeError on a malformed log.
    The caller compares the register with the quote BEFORE reading any payload."""
    reg = b"\x00" * 48
    seen: dict[str, bytes] = {}
    for i, ev in enumerate(events):
        if not isinstance(ev, dict):
            raise DecodeError(f"event {i} is not an object")
        try:
            imr = int(ev.get("imr", -1))
        except (TypeError, ValueError) as e:
            raise DecodeError(f"event {i} has no register number") from e
        if imr != 3:
            continue
        try:
            digest = bytes.fromhex(str(ev.get("digest", "")))
            payload = bytes.fromhex(str(ev.get("event_payload", "")))
        except ValueError as e:
            raise DecodeError(f"event {i} is not hex") from e
        if len(digest) != 48:
            raise DecodeError(f"event {i} digest is {len(digest)} bytes, need 48")
        reg = hashlib.sha384(reg + digest).digest()
        name = str(ev.get("event", ""))
        if not _EVENT_NAME.fullmatch(name):
            raise DecodeError(f"event {i} name is not an event name")
        if digest.hex() not in (event_digest(name, payload, 1), event_digest(name, payload, 2)):
            raise DecodeError(f"event {i} ({name}) digest does not bind its name and payload")
        if name in seen:
            raise DecodeError(f"event {i} repeats the name {name!r}")
        seen[name] = payload
    return reg.hex(), seen


# The Google TPM half (fugal_subnet/tee/tpm.py): an ECDSA P-256 signature over
# TPMS_ATTEST by an attestation key whose certificate chains to Google's EK/AK root, and
# TPMS_ATTEST.extra_data == sha256(tdx_quote), the only thing tying the two halves together.


def _parse_tpms_attest(message: bytes) -> dict:
    try:
        pos = 0
        magic, attest_type = struct.unpack_from(">IH", message, pos)
        pos += 6
        if magic.to_bytes(4, "big") != TPM_MAGIC or attest_type != 0x8018:
            raise DecodeError("not a TPM quote structure")

        def tpm2b() -> bytes:
            nonlocal pos
            (n,) = struct.unpack_from(">H", message, pos)
            pos += 2
            if pos + n > len(message):
                raise DecodeError("TPM2B field runs past the end")
            out = message[pos : pos + n]
            pos += n
            return out

        tpm2b()  # qualified signer
        extra = tpm2b()
        pos += 17 + 8  # clockInfo, firmwareVersion
        (count,) = struct.unpack_from(">I", message, pos)
        pos += 4
        for _ in range(count):
            pos += 2
            size = message[pos]
            pos += 1 + size
        tpm2b()  # PCR digest
    except DecodeError:
        raise
    except (struct.error, IndexError) as e:
        raise DecodeError("malformed TPMS_ATTEST") from e
    if pos != len(message):
        raise DecodeError("TPMS_ATTEST has trailing bytes")
    return {"extra_data": extra}


def _tpm_signature_ok(message: bytes, signature: bytes, ak_cert_der: bytes) -> bool:
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    if len(signature) < 8:
        raise DecodeError("TPM signature too short")
    sig_alg, hash_alg = struct.unpack_from(">HH", signature, 0)
    if sig_alg != 0x0018 or hash_alg != 0x000B:
        raise DecodeError("TPM signature is not ECDSA/SHA-256")
    pos = 4
    try:
        (rn,) = struct.unpack_from(">H", signature, pos)
        pos += 2
        r = int.from_bytes(signature[pos : pos + rn], "big")
        pos += rn
        (sn,) = struct.unpack_from(">H", signature, pos)
        pos += 2
        s = int.from_bytes(signature[pos : pos + sn], "big")
        pos += sn
    except struct.error as e:
        raise DecodeError("TPM signature truncated") from e
    if pos > len(signature):
        raise DecodeError("TPM signature truncated")
    key = x509.load_der_x509_certificate(ak_cert_der).public_key()
    if not isinstance(key, ec.EllipticCurvePublicKey):
        raise DecodeError("attestation key is not EC")
    try:
        key.verify(utils.encode_dss_signature(r, s), message, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return False
    return True


def _cert(der_b64: str):
    from cryptography import x509

    return x509.load_der_x509_certificate(base64.b64decode(der_b64))


def _pinned(der_b64: str, sha256_hex: str, what: str):
    raw = base64.b64decode(der_b64)
    if hashlib.sha256(raw).hexdigest() != sha256_hex:
        raise RuntimeError(f"the pinned {what} does not have its pinned hash; refusing")
    return _cert(der_b64)


def _issued_by(cert, issuer, at: datetime.datetime) -> bool:
    """`issuer` may issue (a CA, valid at `at`) and its key verifies `cert`'s signature."""
    from cryptography import x509

    try:
        if not issuer.not_valid_before_utc <= at <= issuer.not_valid_after_utc:
            return False
        bc = issuer.extensions.get_extension_for_class(x509.BasicConstraints).value
        if not bc.ca:
            return False
        cert.verify_directly_issued_by(issuer)
    except Exception:  # noqa: BLE001 - any failure means "not the issuer"
        return False
    return True


@_quiet
def _chains_to(leaf, root, pool: Sequence, at: datetime.datetime) -> bool:
    """Walk leaf -> ... -> root by signature (names are shared across Google's CA
    instances, so a name lookup alone picks the wrong one). Depth-bounded."""
    cert = leaf
    for _ in range(8):
        if not cert.not_valid_before_utc <= at <= cert.not_valid_after_utc:
            return False
        if cert.issuer == root.subject and _issued_by(cert, root, at):
            return True
        nxt = next((c for c in pool if c.subject == cert.issuer and _issued_by(cert, c, at)), None)
        if nxt is None or nxt is cert:
            return False
        cert = nxt
    return False


def google_tpm_ok(tpm: dict, quote: bytes, at: datetime.datetime) -> tuple[bool, str]:
    """Both halves of the TPM check, and its binding to `quote`."""
    from cryptography import x509

    try:
        leaf = x509.load_der_x509_certificate(tpm["ak_cert"])
    except Exception:  # noqa: BLE001
        return False, "the attestation key certificate does not parse"
    root = _pinned(GOOGLE_EK_AK_ROOT, GOOGLE_EK_AK_ROOT_SHA256, "Google EK/AK root")
    pool = [_cert(c) for c in GOOGLE_EK_AK_INTERMEDIATES]
    if not _chains_to(leaf, root, pool, at):
        return False, "the attestation key does not chain to Google's pinned EK/AK root"
    try:
        if not _tpm_signature_ok(tpm["message"], tpm["signature"], tpm["ak_cert"]):
            return False, "the TPM quote's signature does not verify"
        extra = _parse_tpms_attest(tpm["message"])["extra_data"]
    except DecodeError as e:
        return False, str(e)
    if not hmac.compare_digest(extra, hashlib.sha256(quote).digest()):
        return False, "the TPM quote is not bound to this TDX quote"
    return True, f"Google-signed, bound to this quote ({leaf.subject.rfc4514_string()[:80]})"


# ===================================================================== Intel DCAP


class Unavailable(Exception):
    """A check could not be run (a fetch failed). Never a pass."""


def _run_async(make_coro: Callable[[], Any], timeout: float) -> Any:
    """Run a dcap-qvl coroutine with a bound. The work runs in a daemon thread and only
    the join is bounded: cancelling a pyo3 future crashes the interpreter (measured in
    fugal-subnet, attestation._run_coro)."""
    import asyncio

    box: dict[str, Any] = {}

    async def outer() -> Any:
        return await make_coro()

    def work() -> None:
        try:
            box["value"] = asyncio.run(outer())
        except BaseException as e:  # noqa: BLE001 - re-raised below
            box["error"] = e

    t = threading.Thread(target=work, daemon=True, name="dcap-collateral")
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise Unavailable(f"the collateral fetch took over {timeout:g} s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def fetch_collateral(quote: bytes, pccs_url: str = INTEL_PCS_URL, timeout: float = 30.0):
    """DCAP collateral for this quote's platform, from Intel's PCS by default."""
    try:
        import dcap_qvl
    except ImportError as e:
        raise Unavailable("dcap-qvl is not installed (pip install dcap-qvl==0.6.3)") from e
    try:
        return _run_async(lambda: dcap_qvl.get_collateral(pccs_url, quote), timeout)
    except Unavailable:
        raise
    except Exception as e:  # noqa: BLE001 - network, DNS, TLS, upstream errors
        raise Unavailable(f"could not fetch DCAP collateral from {pccs_url}: {e}") from e


def dcap_verify(quote: bytes, collateral: Any, now: int) -> tuple[bool, str, list[str], str]:
    """(genuine, TCB status, advisories, detail) from dcap-qvl."""
    import dcap_qvl

    try:
        report = dcap_qvl.verify(quote, collateral, now)
    except Exception as e:  # noqa: BLE001 - the library raises ValueError for every refusal
        return False, "", [], f"refused: {e}"
    status = str(getattr(report, "status", ""))
    advisories = [str(a) for a in (getattr(report, "advisory_ids", None) or [])]
    return True, status, advisories, "signature chain verified to Intel's root"


# ================================================ Google's signed firmware endorsement
# gs://gce_tcb_integrity/ovmf_x64_csm/tdx/<MRTD>.binarypb is a VMLaunchEndorsement
# (google/gce-tcb-verifier proto/endorsement.proto): serialized_uefi_golden = 1,
# signature = 2. The golden is a VMGoldenMeasurement: cert = 4 (DER), ca_bundle = 6 (PEM),
# tdx = 8 (VMTdx: svn = 1, measurements = 2, each Measurement: mrtd = 3). The signature is
# RSA-PSS (SHA-256, MGF1-SHA-256, 32-byte salt) over the golden, by `cert`, which chains to
# GCE-cc-tcb-root (https://pki.goog/cloud_integrity/GCE-cc-tcb-root_1.crt, pinned below).
# This is what `gcetcbendorsement verify --show` prints as openssl commands.


def _pb_fields(buf: bytes) -> list[tuple[int, int, Any]]:
    out, i = [], 0

    def varint() -> int:
        nonlocal i
        value = shift = 0
        while True:
            if i >= len(buf) or shift > 63:
                raise DecodeError("bad protobuf varint")
            c = buf[i]
            i += 1
            value |= (c & 0x7F) << shift
            shift += 7
            if c < 0x80:
                return value

    while i < len(buf):
        key = varint()
        field, wire = key >> 3, key & 7
        if wire == 0:
            value: Any = varint()
        elif wire == 2:
            n = varint()
            if i + n > len(buf):
                raise DecodeError("protobuf field runs past the end")
            value = buf[i : i + n]
            i += n
        elif wire == 1:
            value, i = buf[i : i + 8], i + 8
        elif wire == 5:
            value, i = buf[i : i + 4], i + 4
        else:
            raise DecodeError(f"protobuf wire type {wire} is not supported")
        out.append((field, wire, value))
    if i != len(buf):
        raise DecodeError("protobuf runs past the end")
    return out


def _one(fields: list, number: int) -> bytes:
    found = [v for f, w, v in fields if f == number and w == 2]
    if len(found) != 1:
        raise DecodeError(f"protobuf field {number} must appear once")
    return found[0]


@_quiet
def verify_endorsement(raw: bytes, mrtd_hex: str, at: datetime.datetime) -> tuple[bool, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        outer = _pb_fields(raw)
        golden = _one(outer, 1)
        signature = _one(outer, 2)
        g = _pb_fields(golden)
        signer = x509.load_der_x509_certificate(_one(g, 4))
        bundle_pem = [v for f, w, v in g if f == 6 and w == 2]
        pool = []
        for pem in bundle_pem:
            pool += x509.load_pem_x509_certificates(pem)
        tdx = _pb_fields(_one(g, 8))
        svn = next((v for f, w, v in tdx if f == 1 and w == 0), 0)
        mrtds = [_one(_pb_fields(m), 3).hex() for f, w, m in tdx if f == 2 and w == 2]
    except (DecodeError, ValueError) as e:
        return False, f"the endorsement does not decode: {e}"
    root = _pinned(GCE_TCB_ROOT, GCE_TCB_ROOT_SHA256, "GCE-cc-tcb-root")
    if not _chains_to(signer, root, pool, at):
        return False, "the endorsement's signer does not chain to Google's GCE-cc-tcb-root"
    try:
        signer.public_key().verify(
            signature,
            golden,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
            hashes.SHA256(),
        )
    except Exception:  # noqa: BLE001 - InvalidSignature, or a key that is not RSA
        return False, "the endorsement's signature does not verify"
    if mrtd_hex not in mrtds:
        return False, "Google's signed endorsement does not list this MRTD"
    return True, f"Google-signed TDX firmware, svn {svn}"


# ======================================================================== fetching


def _get(url: str, timeout: float, cap: int = MAX_FETCH_BYTES) -> bytes:
    if not url.startswith("https://"):
        raise Unavailable("only https is fetched")
    req = urllib.request.Request(url, headers={"User-Agent": "fugal-verify/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - https only
            body = r.read(cap + 1)
    except Exception as e:  # noqa: BLE001
        raise Unavailable(f"could not fetch {url}: {e}") from e
    if len(body) > cap:
        raise Unavailable(f"{url} is larger than {cap} bytes")
    return body


@dataclasses.dataclass(frozen=True)
class Presented:
    """The certificate the server presented on the connection the document came over."""

    host: str
    spki_sha256: str
    cert_sha256: str


def fetch_live(
    base_url: str,
    nonce_hex: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    cafile: str | None = None,
    connect: tuple[str, int] | None = None,
) -> tuple[dict, Presented]:
    """GET /attestation over one TLS connection (CA and host name checked as any client
    would), keeping that connection's certificate. ``connect`` dials another address with
    the same name, SNI and certificate check (curl's --resolve): a new TD on its own IP,
    before the public address moves to it."""
    url = urllib.parse.urlsplit(base_url)
    if url.scheme != "https" or not url.hostname:
        raise ValueError("the gateway address must be https://<host>")
    host, port = url.hostname, url.port or 443
    ctx = ssl.create_default_context(cafile=cafile)
    conn = http.client.HTTPSConnection(host, port, context=ctx, timeout=timeout)
    if connect is not None:
        target = connect
        conn._create_connection = (  # type: ignore[attr-defined]
            lambda _addr, timeout=timeout, source_address=None: socket.create_connection(
                target, timeout, source_address
            )
        )
    try:
        conn.connect()
        der = conn.sock.getpeercert(binary_form=True)  # type: ignore[union-attr]
        if not der:
            raise Unavailable("the server presented no certificate")
        conn.request(
            "GET",
            f"{ATTESTATION_PATH}?nonce={nonce_hex}",
            headers={"Accept": "application/json", "User-Agent": "fugal-verify/1"},
        )
        resp = conn.getresponse()
        body = resp.read(MAX_DOCUMENT_BYTES + 1)
    except (OSError, http.client.HTTPException) as e:
        raise Unavailable(f"could not fetch the attestation from {host}: {e}") from e
    finally:
        conn.close()
    if resp.status != 200:
        raise Unavailable(f"{host} answered HTTP {resp.status}: {body[:200]!r}")
    if len(body) > MAX_DOCUMENT_BYTES:
        raise Unavailable("the attestation document is too large")
    try:
        doc = json.loads(body)
    except ValueError as e:
        raise Unavailable("the attestation document is not JSON") from e
    presented = Presented(
        host=host,
        spki_sha256=spki_sha256_of(der).hex(),
        cert_sha256=hashlib.sha256(der).hexdigest(),
    )
    return doc, presented


def raw_compose_url(app_compose_url: str) -> str | None:
    """The raw.githubusercontent.com address of a frozen compose, only when the document
    names one in the official repository (the server chooses the address, so nothing
    else is fetched)."""
    if not isinstance(app_compose_url, str) or not app_compose_url.startswith(
        OFFICIAL_COMPOSE_PREFIX
    ):
        return None
    rest = app_compose_url[len(OFFICIAL_COMPOSE_PREFIX) :]
    if not re.fullmatch(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)+\.json", rest) or ".." in rest:
        return None
    return RAW_COMPOSE_PREFIX + rest


# ========================================================================== checks

PASS, FAIL, SKIP, WARN = "PASS", "FAIL", "SKIP", "WARN"


@dataclasses.dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str

    def line(self) -> str:
        return f"{self.status:<5} {self.name:<14} {self.detail}"


@dataclasses.dataclass
class Options:
    allow_mock: bool = False
    pccs_url: str = INTEL_PCS_URL
    at: int | None = None  # unix seconds; None = now
    tcb_ok: frozenset[str] = frozenset({"UpToDate"})
    compose: bytes | None = None
    fetch_compose: bool = True
    expect_rtmr1: str | None = None
    expect_rtmr2: str | None = None
    endorsement: bool = True
    timeout: float = DEFAULT_TIMEOUT_S
    collateral_fn: Callable[[bytes], Any] | None = None
    endorsement_fn: Callable[[str], bytes] | None = None
    compose_fn: Callable[[str], bytes] | None = None

    def now(self) -> int:
        return int(time.time()) if self.at is None else int(self.at)

    def when(self) -> datetime.datetime:
        return datetime.datetime.fromtimestamp(self.now(), datetime.UTC)


@dataclasses.dataclass
class Facts:
    """What the hardware-checked part of the quote says, for the summary and callers."""

    base: str = ""
    mrtd: str = ""
    rtmr1: str = ""
    rtmr2: str = ""
    compose_hash: str = ""
    app_id: str = ""
    instance_id: str = ""
    tcb_status: str = ""
    quote_version: int = 0  # 4 or 5 (the format the TD's host returned)
    events_imr3: list = dataclasses.field(default_factory=list)


def quote_checks(
    blob: bytes,
    expected_report_data: bytes,
    opts: Options,
    *,
    claimed_quote: bytes | None = None,
    claimed_measurements: dict | None = None,
) -> tuple[list[Check], Facts]:
    """The hardware checks of one dstack attestation, in the order that matters: nothing
    a payload says is read before the bytes that carry it are authenticated. Shared with
    the operator's push tool (gateway_push.py)."""
    checks: list[Check] = []
    facts = Facts()
    try:
        parts = decode_dstack(blob)
        quote = parse_quote(parts["quote"])
    except DecodeError as e:
        return [Check("quote", FAIL, f"the attestation does not decode: {e}")], facts
    facts.quote_version = struct.unpack_from("<H", parts["quote"], 0)[0]

    # 1. Google's TPM half, bound to this quote.
    if parts["tpm"] is None:
        checks.append(Check("google-tpm", FAIL, "no Google TPM quote in the attestation"))
    else:
        ok, detail = google_tpm_ok(parts["tpm"], parts["quote"], opts.when())
        checks.append(Check("google-tpm", PASS if ok else FAIL, detail))

    # 2. What the document claims is the quote's own.
    problems = []
    if claimed_quote is not None and claimed_quote != parts["quote"]:
        problems.append("tdx_quote is not the quote inside the dstack attestation")
    if claimed_measurements is not None and claimed_measurements != quote.measurements():
        problems.append("measurements are not the quote's registers")
    if claimed_quote is not None or claimed_measurements is not None:
        checks.append(
            Check("quote", FAIL if problems else PASS, "; ".join(problems) or "consistent")
        )

    # 3. The binding.
    if hmac.compare_digest(bytes.fromhex(quote.report_data), expected_report_data):
        checks.append(Check("quote-binding", PASS, "the quote's report_data is the expected value"))
    else:
        checks.append(
            Check("quote-binding", FAIL, "the quote's report_data is NOT the expected value")
        )

    # 4. Not a debug TD.
    checks.append(
        Check("debug-off", FAIL, "the TD runs in DEBUG mode: its host can read and change it")
        if quote.debug
        else Check("debug-off", PASS, "TDATTRIBUTES.DEBUG is clear")
    )

    # 5. Intel's signature, and the platform's TCB status.
    try:
        collateral = (
            opts.collateral_fn or (lambda q: fetch_collateral(q, opts.pccs_url, opts.timeout))
        )(parts["quote"])
    except Unavailable as e:
        checks.append(Check("intel-dcap", FAIL, f"could not check: {e}"))
        checks.append(Check("tcb-status", FAIL, "could not check (no collateral)"))
    else:
        ok, status, advisories, detail = dcap_verify(parts["quote"], collateral, opts.now())
        facts.tcb_status = status
        checks.append(Check("intel-dcap", PASS if ok else FAIL, detail))
        if not ok:
            checks.append(Check("tcb-status", FAIL, "no verdict (the signature check failed)"))
        else:
            note = f"{status}" + (f" (advisories: {', '.join(advisories)})" if advisories else "")
            checks.append(Check("tcb-status", PASS if status in opts.tcb_ok else FAIL, note))

    # 6. The event log, authenticated by the register before one payload is read.
    facts.base, facts.mrtd = quote.base, quote.mrtd
    facts.rtmr1, facts.rtmr2 = quote.rtmr1, quote.rtmr2
    try:
        replayed, seen = replay_rtmr3(parts["events"])
    except DecodeError as e:
        checks.append(Check("event-log", FAIL, f"malformed: {e}"))
    else:
        if not parts["events"]:
            checks.append(Check("event-log", FAIL, "the attestation carries no event log"))
        elif not hmac.compare_digest(replayed, quote.rtmr3):
            checks.append(Check("event-log", FAIL, "does not replay to the quote's RTMR3"))
        else:
            facts.events_imr3 = [e for e in parts["events"] if e.get("imr") == 3]
            facts.compose_hash = seen.get("compose-hash", b"").hex()
            facts.app_id = seen.get("app-id", b"").hex()
            facts.instance_id = seen.get("instance-id", b"").hex()
            if not _HEX64.fullmatch(facts.compose_hash):
                checks.append(Check("event-log", FAIL, "replays, but names no compose hash"))
                facts.compose_hash = ""
            else:
                checks.append(
                    Check("event-log", PASS, f"replays to RTMR3; compose hash {facts.compose_hash}")
                )
    return checks, facts


def verify_document(
    doc: Any, nonce_hex: str, presented: Presented | None, opts: Options
) -> tuple[list[Check], Facts]:
    """Every check of one attestation document, as the lines the CLI prints."""
    checks: list[Check] = []
    facts = Facts()
    shape = _shape_problem(doc)
    if shape:
        return [Check("document", FAIL, shape)], facts

    # Freshness.
    if hmac.compare_digest(doc["nonce"], nonce_hex):
        checks.append(Check("nonce", PASS, "the document echoes your nonce"))
    else:
        checks.append(Check("nonce", FAIL, "the document does not echo your nonce"))

    # The key of your own connection.
    tls = doc["tls"]
    if presented is None:
        checks.append(
            Check("tls-key", SKIP, "no connection key to compare (run live, or pass --spki)")
        )
    else:
        problems = []
        if presented.host and tls["host"] != presented.host:
            problems.append(f"the document names {tls['host']}, you connected to {presented.host}")
        if not hmac.compare_digest(tls["spki_sha256"], presented.spki_sha256):
            problems.append("the key your connection used is NOT the key the document names")
        if presented.cert_sha256 and not hmac.compare_digest(
            tls["cert_sha256"], presented.cert_sha256
        ):
            problems.append("the certificate your connection used is not the one named")
        checks.append(
            Check(
                "tls-key",
                FAIL if problems else PASS,
                "; ".join(problems) or f"your connection's key is {presented.spki_sha256}",
            )
        )

    # report_data, computed here from your values.
    expected = report_data(bytes.fromhex(tls["spki_sha256"]), bytes.fromhex(doc["nonce"]))
    if hmac.compare_digest(doc["report_data"], expected.hex()):
        checks.append(Check("report-data", PASS, "SHA-512(domain || TLS key || nonce) matches"))
    else:
        checks.append(
            Check("report-data", FAIL, "report_data is NOT SHA-512(domain || key || nonce)")
        )

    quote_bytes = bytes.fromhex(doc["tdx_quote"])
    if doc.get("mock") is True:
        if not opts.allow_mock:
            checks.append(Check("mock", FAIL, "a MOCK document: no hardware stands behind it"))
            return checks, facts
        try:
            q = parse_quote(quote_bytes)
            bound = hmac.compare_digest(bytes.fromhex(q.report_data), expected)
        except DecodeError:
            bound = False
        checks.append(
            Check("quote-binding", PASS if bound else FAIL, "mock quote carries the binding")
        )
        checks.append(Check("mock", WARN, "a MOCK document: hardware checks skipped, not evidence"))
        return checks, facts

    hw, facts = quote_checks(
        bytes.fromhex(doc["dstack"]),
        expected,
        opts,
        claimed_quote=quote_bytes,
        claimed_measurements=doc["measurements"],
    )
    checks += hw
    if facts.compose_hash and doc["event_log"] != facts.events_imr3:
        checks.append(Check("event-log", FAIL, "the document's event_log is not the quote's"))

    checks.append(_compose_check(doc, facts, opts))
    checks += _rtmr_checks(facts, opts)
    checks.append(_endorsement_check(facts, opts))
    return checks, facts


def _compose_check(doc: dict, facts: Facts, opts: Options) -> Check:
    if not facts.compose_hash:
        return Check("compose", FAIL, "no authenticated compose hash to compare")
    build = doc.get("build") if isinstance(doc.get("build"), dict) else {}
    claimed = build.get("compose_hash")
    if claimed is not None and claimed != facts.compose_hash:
        return Check("compose", FAIL, "build.compose_hash is not the hash the event log names")
    compose = opts.compose
    source = "your file"
    if compose is None:
        raw_url = raw_compose_url(build.get("app_compose_url", ""))
        if raw_url is None or not opts.fetch_compose:
            return Check(
                "compose",
                SKIP,
                "no frozen compose to compare (pass --compose-file from your clone of the "
                "release tag)",
            )
        try:
            compose = (opts.compose_fn or (lambda u: _get(u, opts.timeout)))(raw_url)
            source = raw_url
        except Unavailable as e:
            return Check("compose", SKIP, f"{e} (the repository may not be public yet)")
    if hashlib.sha256(compose).hexdigest() != facts.compose_hash:
        return Check(
            "compose", FAIL, f"the compose from {source} does not hash to the measured one"
        )
    image = build.get("image")
    if not isinstance(image, str) or not _DIGEST_IMAGE.fullmatch(image):
        return Check("compose", FAIL, "compose matches, but build.image is not pinned by digest")
    try:
        app = json.loads(compose)
        services = str(app.get("docker_compose_file", ""))
    except (ValueError, AttributeError):
        return Check("compose", FAIL, "compose matches, but it is not an app-compose.json")
    if image not in services:
        return Check("compose", FAIL, "compose matches, but it does not name build.image")
    return Check("compose", PASS, f"sha256 of the frozen compose; it runs {image}")


def _rtmr_checks(facts: Facts, opts: Options) -> list[Check]:
    out = []
    for name, got, want in (
        ("rtmr1", facts.rtmr1, opts.expect_rtmr1),
        ("rtmr2", facts.rtmr2, opts.expect_rtmr2),
    ):
        if not got:
            continue
        if want is None:
            out.append(
                Check(name, SKIP, f"{got} (compare with the release notes: --expect-{name})")
            )
        elif hmac.compare_digest(got, want.lower()):
            out.append(Check(name, PASS, "equals the published dstack OS image value"))
        else:
            out.append(Check(name, FAIL, f"{got} is not the published value"))
    return out


def _endorsement_check(facts: Facts, opts: Options) -> Check:
    if not facts.mrtd:
        return Check("mrtd-endorsed", FAIL, "no MRTD")
    if not opts.endorsement:
        return Check("mrtd-endorsed", SKIP, f"not checked (--no-endorsement); MRTD {facts.mrtd}")
    url = ENDORSEMENT_URL.format(mrtd=facts.mrtd)
    try:
        raw = (opts.endorsement_fn or (lambda m: _get(url, opts.timeout)))(facts.mrtd)
    except Unavailable as e:
        return Check("mrtd-endorsed", FAIL, f"could not check: {e}")
    ok, detail = verify_endorsement(raw, facts.mrtd, opts.when())
    return Check("mrtd-endorsed", PASS if ok else FAIL, detail)


def _is_hex(v: Any, n: int | None = None) -> bool:
    return isinstance(v, str) and bool(_HEX.fullmatch(v)) and (n is None or len(v) == n)


def _shape_problem(doc: Any) -> str:
    if not isinstance(doc, dict):
        return "the answer is not a JSON object"
    if doc.get("schema") != SCHEMA:
        return f"schema is {doc.get('schema')!r}, this verifier reads {SCHEMA!r}"
    if not isinstance(doc.get("nonce"), str) or not _NONCE.fullmatch(doc["nonce"]):
        return "nonce is not 16 to 64 bytes of lower-case hex"
    tls = doc.get("tls")
    if not isinstance(tls, dict) or not isinstance(tls.get("host"), str):
        return "tls is missing or has no host"
    if not _is_hex(tls.get("spki_sha256"), 64) or not _is_hex(tls.get("cert_sha256"), 64):
        return "tls.spki_sha256 and tls.cert_sha256 must be 64 hex characters"
    if not _is_hex(doc.get("report_data"), 128):
        return "report_data must be 128 hex characters"
    if not _is_hex(doc.get("tdx_quote")) or not _is_hex(doc.get("dstack")):
        return "tdx_quote and dstack must be hex"
    if not isinstance(doc.get("event_log"), list):
        return "event_log must be a list"
    if not isinstance(doc.get("measurements"), dict):
        return "measurements must be an object"
    return ""


# ============================================================================ CLI


def _summary(doc: dict, facts: Facts) -> list[str]:
    build = doc.get("build") if isinstance(doc.get("build"), dict) else {}
    router = doc.get("router") if isinstance(doc.get("router"), dict) else {}
    lines = [
        f"gateway   {doc.get('tls', {}).get('host')}  release {build.get('release')}  "
        f"commit {build.get('commit')}",
        f"image     {build.get('image')}",
    ]
    if facts.base:
        lines += [
            f"base      {facts.base}  (sha256 of MRTD || RTMR1 || RTMR2)",
            f"compose   {facts.compose_hash or '(none)'}   app-id {facts.app_id or '(none)'}",
            f"instance  {facts.instance_id or '(none)'}",
        ]
    if router:
        lines.append(
            f"router    head {router.get('head_sha256')}  protocol {router.get('protocol')}  "
            f"epoch {router.get('epoch')}  (a statement: check it against the subnet's reveal)"
        )
    for s in doc.get("suppliers") or []:
        if isinstance(s, dict):
            lines.append(
                f"supplier  {s.get('id')}: sealed={s.get('sealed')} "
                f"checked_at={s.get('checked_at')}  (a statement: rerun that supplier's own check)"
            )
    return lines


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fugal-verify",
        description="Check the Fugal gateway's attestation from your own machine.",
    )
    p.add_argument("gateway", nargs="?", help="https://api.fugalai.com (live check)")
    p.add_argument("--file", help="check a saved document instead of fetching (needs --nonce)")
    p.add_argument("--nonce", help="the nonce the saved document was fetched with")
    p.add_argument("--spki", help="with --file: sha256 of the TLS key your connection saw")
    p.add_argument("--host", help="with --file: the host you connected to")
    p.add_argument("--compose-file", help="the frozen app-compose JSON from the release tag")
    p.add_argument("--no-fetch-compose", action="store_true", help="never fetch the compose")
    p.add_argument("--expect-rtmr1", help="RTMR1 from the release notes")
    p.add_argument("--expect-rtmr2", help="RTMR2 from the release notes")
    p.add_argument("--no-endorsement", action="store_true", help="skip Google's MRTD check")
    p.add_argument("--pccs-url", default=INTEL_PCS_URL, help="DCAP collateral source")
    p.add_argument(
        "--allow-tcb-status",
        action="append",
        default=[],
        metavar="STATUS",
        help="accept this TCB status as well as UpToDate (e.g. SWHardeningNeeded)",
    )
    p.add_argument("--at-time", type=int, help="judge at this unix time (reproducible runs)")
    p.add_argument("--cafile", help="extra CA bundle for the live TLS connection (tests)")
    p.add_argument(
        "--connect",
        metavar="IP[:PORT]",
        help="dial this address instead of the name's DNS answer, still checking the "
        "certificate for the name (a new TD before the IP move)",
    )
    p.add_argument("--allow-mock", action="store_true", help="accept a MOCK document (tests)")
    p.add_argument("--strict", action="store_true", help="a skipped check also fails")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    p.add_argument("--json", action="store_true", help="print the checks as JSON")
    return p


def main(argv: Sequence[str] | None = None, out: Any = None) -> int:
    out = out or sys.stdout
    args = build_parser().parse_args(argv)
    if bool(args.gateway) == bool(args.file):
        print("give either a gateway address or --file", file=sys.stderr)
        return 2
    opts = Options(
        allow_mock=args.allow_mock,
        pccs_url=args.pccs_url,
        at=args.at_time,
        tcb_ok=frozenset({"UpToDate", *args.allow_tcb_status}),
        fetch_compose=not args.no_fetch_compose,
        expect_rtmr1=args.expect_rtmr1,
        expect_rtmr2=args.expect_rtmr2,
        endorsement=not args.no_endorsement,
        timeout=args.timeout,
    )
    if args.compose_file:
        with open(args.compose_file, "rb") as f:
            opts.compose = f.read()
    try:
        if args.file:
            if not args.nonce:
                print("--file needs --nonce", file=sys.stderr)
                return 2
            nonce = args.nonce.strip().lower()
            parse_nonce(nonce)
            with open(args.file, "rb") as f:
                doc = json.loads(f.read(MAX_DOCUMENT_BYTES + 1))
            presented = None
            if args.spki:
                presented = Presented(args.host or "", args.spki.strip().lower(), "")
        else:
            nonce = secrets.token_hex(16)
            connect = None
            if args.connect:
                h, _, p = (
                    args.connect.rpartition(":")
                    if ":" in args.connect
                    else (
                        args.connect,
                        "",
                        "443",
                    )
                )
                connect = (h.strip("[]"), int(p or 443))
            doc, presented = fetch_live(
                args.gateway, nonce, timeout=args.timeout, cafile=args.cafile, connect=connect
            )
    except (ValueError, OSError, Unavailable) as e:
        print(f"fugal-verify: {e}", file=sys.stderr)
        return 1 if isinstance(e, Unavailable) else 2
    checks, facts = verify_document(doc, nonce, presented, opts)
    failed = any(c.status == FAIL for c in checks)
    skipped = any(c.status == SKIP for c in checks)
    ok = not failed and not (args.strict and skipped)
    if args.json:
        print(
            json.dumps(
                {"ok": ok, "nonce": nonce, "checks": [dataclasses.asdict(c) for c in checks]},
                indent=2,
            ),
            file=out,
        )
    else:
        if isinstance(doc, dict) and doc.get("schema") == SCHEMA:
            for line in _summary(doc, facts):
                print(line, file=out)
            print("", file=out)
        for c in checks:
            print(c.line(), file=out)
        print("", file=out)
        verdict = "ALL CHECKS PASSED" if ok else "NOT VERIFIED"
        if ok and skipped:
            verdict += " (some were skipped: see SKIP lines, or run with --strict)"
        print(verdict, file=out)
    return 0 if ok else 1


# ================================================================= pinned certificates
# Google EK/AK CA root and intermediates (fugal-subnet fugal_subnet/tee/roots/ and
# tests/fixtures/, MIT) and Google's GCE-cc-tcb-root_1
# (https://pki.goog/cloud_integrity/GCE-cc-tcb-root_1.crt, fetched 2026-12-14). DER, base64.
# tests/attest/test_verify_gateway.py holds each to its file and hash.

GOOGLE_EK_AK_ROOT = (
    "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"
    "tPotSvkuB5TljbKYPR+lq7hQav16U4E="
)
GOOGLE_EK_AK_ROOT_SHA256 = "594759594b9b61524f6c8ef668f7177f7b9066bc0674f2f49fe9e052be78beb2"
_US_CENTRAL1 = (
    "MIIHIzCCBQugAwIBAgIUAIEMdzd6uXzKurDBG+Dt26arP/gwDQYJKoZIhvcNAQELBQAwfjELMAkGA1UEBhMCVVMx"
    "EzARBgNVBAgTCkNhbGlmb3JuaWExFjAUBgNVBAcTDU1vdW50YWluIFZpZXcxEzARBgNVBAoTCkdvb2dsZSBMTEMx"
    "FTATBgNVBAsTDEdvb2dsZSBDbG91ZDEWMBQGA1UEAxMNRUsvQUsgQ0EgUm9vdDAgFw0yNjA1MTkyMjIyMjBaGA8y"
    "MTIyMDcwODA1NTcyM1owgYYxCzAJBgNVBAYTAlVTMRMwEQYDVQQIEwpDYWxpZm9ybmlhMRYwFAYDVQQHEw1Nb3Vu"
    "dGFpbiBWaWV3MRMwEQYDVQQKEwpHb29nbGUgTExDMRUwEwYDVQQLEwxHb29nbGUgQ2xvdWQxHjAcBgNVBAMTFUVL"
    "L0FLIENBIEludGVybWVkaWF0ZTCCAiIwDQYJKoZIhvcNAQEBBQADggIPADCCAgoCggIBAMu2rPfkfRO7WRaMal5X"
    "7or7rJbEu0ymV0FFN9LSo+M+4+m0KVvYvsu/G5tMp2UwTOTYHLhJ72nGn79SINaQWNQqFxiYl5+0HUXVDa1EI8qP"
    "cgpqIFH+9tGx3qYL76JVjMoZJpCnQPraYNXOvK1Vnm17gPEBLLZbh2toh3c/ZeEG8979i4uBFCE2u7i8Nh16/97N"
    "vosJPe915vFTrxPwFuKtJZjIeimL1gwBmcltCE6dFh4WcfRmnXptoFG2ZZK2pz9X/KVN4IPOm5PZ8L0lEZ+4vAO1"
    "SStbw2F5Qf6tQltDi4Ofv2a6NRm2UurmyqreUSyCvkvg/dJ1GKX0szh4E8PrBsnBLZauXHr+xwtay35CFyqYs0gL"
    "fmcM31Cqcnc5uTj7qZhyJJDc6IzY4Ti2wpWvxNlwE4DbnUuy7OvQzZ4SMkXUqFq4OjMcsJxHNjyyTSby5NDTRcLp"
    "9C9BAj7W5s9S+cVq5OGmtd+jBImHXyUrfw5xspBLZ5tD1gi2swlQMdGPEr+vFrt7U2LWkghETcwGEz4eNC0D4OZV"
    "IOyI7wIlF+Sq3Fn5jVmlY2MAEirjrC52w+wOxOlb5wuFZkX7OxBgONYUuxr7Yk8yOSSyHGZWvf1bEZPN5N7IIaNL"
    "U/KsKQuLwe0DQfCfUy5K7IpXmj/1JAmtFKSqvXLxn29RAA4rAgMBAAGjggGMMIIBiDAOBgNVHQ8BAf8EBAMCAQYw"
    "EAYDVR0lBAkwBwYFZ4EFCAEwDwYDVR0TAQH/BAUwAwEB/zAdBgNVHQ4EFgQUVjTBCORkZub1UawjzXA6gdgsJa0w"
    "HwYDVR0jBBgwFoAUSedKW1Yp9Z15t6YwPAOyj+cU3UwwgY0GCCsGAQUFBwEBBIGAMH4wfAYIKwYBBQUHMAKGcGh0"
    "dHA6Ly9wcml2YXRlY2EtY29udGVudC02MmQ3MTc3My0wMDAwLTIxZGEtODUyZS1mNGY1ZTgwZDc3Nzguc3RvcmFn"
    "ZS5nb29nbGVhcGlzLmNvbS8wMzJiZjlkMzlkYjRmYTA2YWFkZS9jYS5jcnQwgYIGA1UdHwR7MHkwd6B1oHOGcWh0"
    "dHA6Ly9wcml2YXRlY2EtY29udGVudC02MmQ3MTc3My0wMDAwLTIxZGEtODUyZS1mNGY1ZTgwZDc3Nzguc3RvcmFn"
    "ZS5nb29nbGVhcGlzLmNvbS8wMzJiZjlkMzlkYjRmYTA2YWFkZS9jcmwuY3JsMA0GCSqGSIb3DQEBCwUAA4ICAQBo"
    "975MNElonvxS4flpRB5ykii3otWMMA1xt1xca3gzapU6QjF6yfQliDdhoI3NaWSaLyWRrMtaa8WfUwr8kpwUukCA"
    "nftNQqzyhE0obgjmMLLbSxIhVTTjlCJyFshD7Hic1xY1r0/QrC+HkzJKeFMIl8vmAPT98sxTSmFY9FmQUeur+IXX"
    "wvMIFGhzshqo3gXNVxYw7DyBf/ey3jEV/jQQQqSvrR7O5vEVECXa9hlQkeq6ueZdPvkEY840b4zk9oDI6JzGTTSk"
    "bigCDzIRN+vCNuB+0JWKYmKiqLh+Lia9l0qNhsZf3SxMbglJJM0spFmFMfYWig/Cx90+BEMv468T1M8iMWSPim8R"
    "72w8zoDWQIkYm7h5M/9ie7OzVen6lr1BlNuOENEciG/6tkoLPuyQJNexJdGC/DMQ0GeJnoznVUDY/OX9Td49gQEq"
    "r3wF8bxBC/nSd1EZKyWVoCwuVDGj5MOlOoHH8kkDkBfEFfIAdyZLRWUJ/oJBuMgBHlcWM1NVGsaA8w4hJi0M6aI/"
    "cXg+uA2H0zVEbrH4ht8HwCCkG9taS2hjtOJkygXJmHfP3F6XIs19FCUyqDm6eKZzcuhF1759W1CPeu1o1PQogxY5"
    "EuNryG+pkxadqGHV0N0gr8PQr8xeiSkUnH+nUfyXY3CJKpFpKwxkp6aqg+eZMkMkLg=="
)
_US_EAST1 = (
    "MIIHIzCCBQugAwIBAgIUAO5kZIM8dFHjCNxG8QP03iZtO5gwDQYJKoZIhvcNAQELBQAwfjELMAkGA1UEBhMCVVMx"
    "EzARBgNVBAgTCkNhbGlmb3JuaWExFjAUBgNVBAcTDU1vdW50YWluIFZpZXcxEzARBgNVBAoTCkdvb2dsZSBMTEMx"
    "FTATBgNVBAsTDEdvb2dsZSBDbG91ZDEWMBQGA1UEAxMNRUsvQUsgQ0EgUm9vdDAgFw0yNjA1MTkyMjI2NTZaGA8y"
    "MTIyMDcwODA1NTcyM1owgYYxCzAJBgNVBAYTAlVTMRMwEQYDVQQIEwpDYWxpZm9ybmlhMRYwFAYDVQQHEw1Nb3Vu"
    "dGFpbiBWaWV3MRMwEQYDVQQKEwpHb29nbGUgTExDMRUwEwYDVQQLEwxHb29nbGUgQ2xvdWQxHjAcBgNVBAMTFUVL"
    "L0FLIENBIEludGVybWVkaWF0ZTCCAiIwDQYJKoZIhvcNAQEBBQADggIPADCCAgoCggIBAMB+M63hh1X1dHRJH3rk"
    "6k0TQgqmPWWt8gJl/guZajRHFY16gaAmmVh3cNo9llQwkpkaGC7ihbySws5BELhNJflW+TbO0pD4Ip1Xv+O7k728"
    "nH5Z2xNPNk7MJfptWvu31A5O7dJzXqFXaNDB9+sjSZWk+va4oMGIjYX+qIBRhMQosPxlM9N2lOeoCq8yS3Rt+1sq"
    "yztMWpAGZSLouaoybf0/dz405rVWG0OETq0qyAsNlgu4gCK1TvFG+HNDfi4Dut1/f3SkxKdjo6jZz952xx5p5YOa"
    "tVtO7xtFLQkHmhVK2Bp1YOSi+GbOivTTV6C1f2zKScOUiawRSU7r3sZ8uBFK3wGPv6OCkC1hivRWxo+/+HMFqXNO"
    "iRii5V+KmNLcrXD+zxgFhJrVoy/yhRSA+GRjHAS5drqvHg6hIYPX5sLbUbsusrJPhTdy97z5+Wo7HunlAdLZDe4l"
    "kkz2MLpy8xHF+4wihs7riG98sCnAHio6eQnhawFPCVKdSd9GibBH7iarEJFAwsMgfUF385Lr7hHft69tN4MgYNX0"
    "G+y5KmHtdkG9rje8O5zCD7Y9QAARFWlrSuWe4vo2VdZN/WtIX53shoo98XTaRZ+hvGOTbXRAZltTY/9bq3/tO0P8"
    "+HLAomkhaCP3F0wUFO9+0NbB22PxSeaiQTAiN5A3GkWV36QhAgMBAAGjggGMMIIBiDAOBgNVHQ8BAf8EBAMCAQYw"
    "EAYDVR0lBAkwBwYFZ4EFCAEwDwYDVR0TAQH/BAUwAwEB/zAdBgNVHQ4EFgQUdA163tbbnm4yZcnau1Rq+YqQwscw"
    "HwYDVR0jBBgwFoAUSedKW1Yp9Z15t6YwPAOyj+cU3UwwgY0GCCsGAQUFBwEBBIGAMH4wfAYIKwYBBQUHMAKGcGh0"
    "dHA6Ly9wcml2YXRlY2EtY29udGVudC02MmQ3MTc3My0wMDAwLTIxZGEtODUyZS1mNGY1ZTgwZDc3Nzguc3RvcmFn"
    "ZS5nb29nbGVhcGlzLmNvbS8wMzJiZjlkMzlkYjRmYTA2YWFkZS9jYS5jcnQwgYIGA1UdHwR7MHkwd6B1oHOGcWh0"
    "dHA6Ly9wcml2YXRlY2EtY29udGVudC02MmQ3MTc3My0wMDAwLTIxZGEtODUyZS1mNGY1ZTgwZDc3Nzguc3RvcmFn"
    "ZS5nb29nbGVhcGlzLmNvbS8wMzJiZjlkMzlkYjRmYTA2YWFkZS9jcmwuY3JsMA0GCSqGSIb3DQEBCwUAA4ICAQA6"
    "wJovzQwyI6HnBz1SWbXAeYhTT6ljjiSdQYsKn5r6JVjf367biFwIr0oj5vjnswVy4KW49AlqgRM3Uf05uxAFiI4p"
    "GSNczE2ze4yh4cBlCu9gOtM0qT1haIVPvR+z1jK/Re0gASW0eddIpWIjWeFc057MvCuBTObteqmKGW+RzEcFLyqy"
    "ox8IdKPyF4MV8ipKNdcu+QjAH72SLfm3Ob5A78ROdWugLufJX1qrTiTR8TeE/O7t7+NRNH4jURaBbCNVxBnQxHJd"
    "7C4G6WK+iW1An9f24NfblwAtAslJldCNdRyCdoAOnDibF4Srv3R3f6ay5AaEeZnFrApgemjqwy/6pwdaOol2Td3m"
    "AjsqzSRC3QZS0t4Vbqa17N8F//xEw11k+oZaJEQn3fCKyESiCM1zZxF+1SbvAXnZ1liXaZkzsw4jYGLshlmGrNQx"
    "2fmqHfvmiEP9A7AxStIeIRhGRWHfuUrpj7buVrr5q6O2CXeVjkRDskHKQJKP7ASl2QVJ1FZqS3oYIM133TpobuDF"
    "VnXb8z5u6LOI4bJqfwWp7JpeCUc7ho7CgpdErkaNdK6UMIcBygQw1H6cnOSmq/KBzmvDWpY2Vm6YZmn4I6eqFOkw"
    "OhYwM1pj2Bpz8y8guJ6sP1S9bzx5eW813KmFouaqkWWp5QfcUjL7ft2qmmsZcDFBpw=="
)
GOOGLE_EK_AK_INTERMEDIATES = (_US_CENTRAL1, _US_EAST1)
GCE_TCB_ROOT = (
    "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"
)
GCE_TCB_ROOT_SHA256 = "e876bc6978bf4f3da445f98a0a82363c8c0bae5a1fc033c6df65846a6cb0f18c"

if __name__ == "__main__":
    sys.exit(main())
