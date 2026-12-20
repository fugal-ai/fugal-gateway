"""The sealed gateway's own attestation: the contract, and where quotes come from.

Design: docs/SEALED_GATEWAY_DESIGN.md section 2; reader's guide: docs/ATTESTATION.md.

The contract (held equal to the public verifier, ``verify/verify_gateway.py``, by
tests/attest/test_sealed_attest.py):

- ``GET /attestation?nonce=<16 to 64 bytes, lower-case hex>`` returns a document of schema
  ``fugal-gateway-attestation/1`` whose quote's ``report_data`` is
  ``SHA-512("fugal-gateway-attest/1" || sha256(TLS SPKI) || nonce)`` (64 bytes, raw).
- The operator's provisioning port binds its X25519 key the same way under its own domain:
  ``SHA-512("fugal-gateway-provision/1" || sha256(X25519 public key) || nonce)`` with a
  32-byte nonce. Two domains, so a public quote can never be passed off as a provisioning
  quote or the other way round. (The relay's channel puts ``nonce || sha256(key)`` in the
  field raw; ours is hashed and domain-separated, the safer of the two shapes.)

Quote sources:

- ``DstackQuoteSource`` asks the dstack guest agent over its unix socket. That is the only
  correct source in a dstack TD: its answer carries the event log a reader replays to the
  compose hash and, on GCP, the TPM quote. There is no fallback to configfs: a quote with no
  event log would read to every verifier as an unapproved image.
- ``MockQuoteSource`` builds the repository's synthetic quote (no hardware, nothing a real
  verifier accepts) for tests and rehearsals. Every document it backs says ``"mock": true``.

Ported from fugal-subnet (MIT) at validator-v0.16.0 (9743fd3): ``dstack_client.attest``
(fugal_subnet/tee/dstack_client.py), the synthetic quote (fugal_subnet/tee/runtime.py
``_mock_quote``), and the SCALE decoding of the quote and event log
(fugal_subnet/scale.py). See NOTICE.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import socket
import struct
from typing import Any, Protocol

log = logging.getLogger("fugal_gateway.attest.sealed")

SCHEMA = "fugal-gateway-attestation/1"
DOMAIN = b"fugal-gateway-attest/1"
PROVISION_DOMAIN = b"fugal-gateway-provision/1"
NONCE_MIN_BYTES = 16
NONCE_MAX_BYTES = 64
PROVISION_NONCE_BYTES = 32
ATTESTATION_PATH = "/attestation"

_NONCE = re.compile(r"(?:[0-9a-f]{2}){16,64}")
_PROVISION_NONCE = re.compile(r"[0-9a-f]{64}")


class AttestError(RuntimeError):
    """A quote could not be made or read. The message never holds a secret."""


def parse_nonce(text: object) -> bytes:
    """The nonce of an attestation request. ValueError unless 16 to 64 bytes of lower-case
    hex."""
    if not isinstance(text, str) or not _NONCE.fullmatch(text):
        raise ValueError("nonce must be 32 to 128 lower-case hex characters, an even number")
    return bytes.fromhex(text)


def parse_provision_nonce(text: object) -> bytes:
    if not isinstance(text, str) or not _PROVISION_NONCE.fullmatch(text):
        raise ValueError("a provisioning nonce is 32 bytes of lower-case hex")
    return bytes.fromhex(text)


def report_data(spki_sha256: bytes, nonce: bytes) -> bytes:
    """SHA-512(DOMAIN || sha256(TLS SPKI) || nonce): what the public quote binds."""
    if len(spki_sha256) != 32:
        raise ValueError("spki_sha256 must be 32 bytes")
    if not NONCE_MIN_BYTES <= len(nonce) <= NONCE_MAX_BYTES:
        raise ValueError(f"nonce must be {NONCE_MIN_BYTES}..{NONCE_MAX_BYTES} bytes")
    return hashlib.sha512(DOMAIN + spki_sha256 + nonce).digest()


def provision_report_data(x25519_pub: bytes, nonce: bytes) -> bytes:
    """SHA-512(PROVISION_DOMAIN || sha256(X25519 public key) || nonce)."""
    if len(x25519_pub) != 32:
        raise ValueError("X25519 public key must be 32 bytes")
    if len(nonce) != PROVISION_NONCE_BYTES:
        raise ValueError(f"a provisioning nonce is {PROVISION_NONCE_BYTES} bytes")
    return hashlib.sha512(PROVISION_DOMAIN + hashlib.sha256(x25519_pub).digest() + nonce).digest()


# --------------------------------------------------------------------------- quote sources


class QuoteSource(Protocol):
    mock: bool

    def quote(self, report_data: bytes) -> bytes:
        """The whole attestation over 64 bytes of report_data. Blocking."""
        ...


DEFAULT_DSTACK_SOCKET = "/var/run/dstack.sock"
_MAX_AGENT_RESPONSE = 8 * 1024 * 1024
_AGENT_TIMEOUT_S = 30


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


class DstackQuoteSource:
    """``POST /v1/Attest {"report_data": "<hex>"}`` on the dstack guest agent's socket,
    answered with ``{"attestation": "<hex>"}`` (verified on a running deploy, fugal-subnet
    dstack_client.py). The 64 bytes are sent exactly: nothing is left to the agent's own
    padding."""

    mock = False

    def __init__(self, socket_path: str = DEFAULT_DSTACK_SOCKET) -> None:
        self.socket_path = socket_path

    def quote(self, report_data: bytes) -> bytes:
        if len(report_data) != 64:
            raise ValueError("report_data must be 64 bytes")
        conn = _UnixConnection(self.socket_path, _AGENT_TIMEOUT_S)
        try:
            conn.request(
                "POST",
                "/v1/Attest",
                body=json.dumps({"report_data": report_data.hex()}).encode(),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            raw = resp.read(_MAX_AGENT_RESPONSE + 1)
        except OSError as e:
            raise AttestError(
                f"cannot reach the dstack guest agent at {self.socket_path}: "
                f"{type(e).__name__}. Mount /var/run/dstack.sock into this container."
            ) from e
        finally:
            conn.close()
        if len(raw) > _MAX_AGENT_RESPONSE:
            raise AttestError("the guest agent's answer is too large")
        if resp.status != 200:
            raise AttestError(f"the guest agent answered HTTP {resp.status}")
        try:
            blob = bytes.fromhex(json.loads(raw)["attestation"])
        except (ValueError, KeyError, TypeError) as e:
            raise AttestError("the guest agent's answer holds no attestation") from e
        if not blob:
            raise AttestError("the guest agent's answer holds no attestation")
        return blob


class MockQuoteSource:
    """The synthetic TDX v4 quote: a valid header, zero registers, our report_data at its
    offset, a zero signature area. No verifier that checks Intel's signature accepts it."""

    mock = True

    def quote(self, report_data: bytes) -> bytes:
        if len(report_data) != 64:
            raise ValueError("report_data must be 64 bytes")
        header = struct.pack("<HHI", 4, 0, 0x00000081) + b"\x00" * 40
        return header + b"\x00" * 520 + report_data + b"\x00" * 368


# --------------------------------------------------------------------------- reading a blob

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
# Quote v5 (verify/verify_gateway.py has the same rule, held equal by a test): a body
# descriptor (u16 type, u32 size) at [48:54], then a TD report 1.0 (type 2, 584 bytes) or 1.5
# (type 3, 648 bytes); every field above at its v4 offset plus 6; in a type-3 body
# MRSERVICETD (body [600:648]) must be zero.
_V5_BODY_DESCRIPTOR = 48
_V5_BODY_SIZES = {2: 584, 3: 648}
_V5_SHIFT = 6
_V5_MRSERVICETD = (600, 48)


def quote_fields(quote: bytes) -> dict[str, str]:
    """The registers of a TDX v4 or v5 quote, as hex. AttestError if it is not one."""
    if len(quote) < _MIN_QUOTE_LEN:
        raise AttestError("the quote is too short")
    version = struct.unpack_from("<H", quote, 0)[0]
    if struct.unpack_from("<I", quote, 4)[0] != 0x00000081:
        raise AttestError("not a TDX quote")
    if version == 4:
        shift = 0
    elif version == 5:
        body_type, body_size = struct.unpack_from("<HI", quote, _V5_BODY_DESCRIPTOR)
        if _V5_BODY_SIZES.get(body_type) != body_size:
            raise AttestError("not a TDX v5 quote with a TD report body")
        body = _V5_BODY_DESCRIPTOR + _V5_SHIFT
        if len(quote) < body + body_size:
            raise AttestError("the quote is too short")
        if body_type == 3:
            off, size = _V5_MRSERVICETD
            if any(quote[body + off : body + off + size]):
                raise AttestError("the quote binds a service TD (MRSERVICETD is not zero)")
        shift = _V5_SHIFT
    else:
        raise AttestError("not a TDX v4 or v5 quote")
    return {name: quote[shift + off : shift + off + size].hex() for name, off, size in _FIELDS}


def _compact(buf: bytes, off: int) -> tuple[int, int]:
    if off >= len(buf):
        raise AttestError("compact integer past the end")
    first = buf[off]
    mode = first & 0b11
    widths = {0: 1, 1: 2, 2: 4}
    if mode in widths:
        n = widths[mode]
        if off + n > len(buf):
            raise AttestError("truncated compact integer")
        return int.from_bytes(buf[off : off + n], "little") >> 2, n
    n = (first >> 2) + 4
    if off + 1 + n > len(buf):
        raise AttestError("truncated compact integer")
    return int.from_bytes(buf[off + 1 : off + 1 + n], "little"), 1 + n


def _bytes(buf: bytes, off: int) -> tuple[bytes, int]:
    n, used = _compact(buf, off)
    if off + used + n > len(buf):
        raise AttestError("byte string runs past the end")
    return buf[off + used : off + used + n], used + n


def _u32(buf: bytes, off: int) -> tuple[int, int]:
    if off + 4 > len(buf):
        raise AttestError("truncated u32")
    return int.from_bytes(buf[off : off + 4], "little"), 4


def split_attestation(blob: bytes) -> tuple[bytes, list[dict[str, Any]]]:
    """(TDX quote, event log) out of the guest agent's answer, or out of a bare quote
    (then the log is empty). This decides nothing about trust: the reader replays the log
    against the quote's RTMR3 before believing a payload."""
    if len(blob) >= 2 and int.from_bytes(blob[:2], "little") in (4, 5):
        return blob, []
    if len(blob) < 2:
        raise AttestError("the attestation is too short")
    pos = 2
    quote, n = _bytes(blob, pos)
    pos += n
    count, n = _compact(blob, pos)
    pos += n
    if count > len(blob) - pos:
        raise AttestError("the event log claims more events than bytes")
    events = []
    for _ in range(count):
        imr, n = _u32(blob, pos)
        pos += n
        event_type, n = _u32(blob, pos)
        pos += n
        digest, n = _bytes(blob, pos)
        pos += n
        name, n = _bytes(blob, pos)
        pos += n
        payload, n = _bytes(blob, pos)
        pos += n
        try:
            event = name.decode("utf-8")
        except UnicodeDecodeError as e:
            raise AttestError("an event name is not UTF-8") from e
        events.append(
            {
                "imr": imr,
                "event_type": event_type,
                "digest": digest.hex(),
                "event": event,
                "event_payload": payload.hex(),
            }
        )
    return quote, events


def compose_hash_of(events: list[dict[str, Any]]) -> str | None:
    """The compose-hash payload of the RTMR3 log, as the TD reports it (the reader checks
    it by replay; here it is only echoed into ``build.compose_hash``)."""
    for ev in events:
        if ev.get("imr") == 3 and ev.get("event") == "compose-hash":
            value = ev.get("event_payload")
            if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
                return value
    return None


def is_memory_filesystem(path: str) -> bool:
    """Whether `path` lives on tmpfs or ramfs (read from /proc/self/mounts). Pushed secrets
    are written for the sibling containers only there, so they never reach a disk."""
    try:
        real = os.path.realpath(path)
        with open("/proc/self/mounts", encoding="utf-8") as f:
            mounts = [line.split() for line in f]
    except OSError:
        return False
    best, fstype = "", ""
    for parts in mounts:
        if len(parts) < 3:
            continue
        point = parts[1].replace("\\040", " ")
        if (real == point or real.startswith(point.rstrip("/") + "/")) and len(point) > len(best):
            best, fstype = point, parts[2]
    return fstype in ("tmpfs", "ramfs")
