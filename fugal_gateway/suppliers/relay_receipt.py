"""Relay receipts version 2 (relay 2.0.0, image 3): read, strip and verify.

The format is ``the receipt specification`` (version 1 of
that spec), sections 1.1 to 1.4. In short:

- A receipt is the canonical JSON of exactly ``RECEIPT_V2_FIELDS`` (schema
  ``fugal.inference.receipt/2``), signed with the relay's TD key (the ``td_pubkey`` its
  attestation bound) over ``b"fugal-inference-receipt/2\\n" + payload``.
- Whole JSON reply: headers ``x-fugal-receipt`` (b64 signature) and
  ``x-fugal-receipt-payload`` (b64 payload).
- SSE stream: after the upstream's last byte the relay writes ONE event, ``event:
  fugal_relay_receipt`` with ``data: {"payload": "<b64>", "signature": "<b64>"}``, preceded
  by one extra ``\\n`` when the bytes before it do not end in ``\\n\\n``, and ends the
  response. ``body_sha256``/``body_bytes`` cover every body byte before that optional
  ``\\n``.

``ReceiptTap`` wraps a relay response for the readers: it forwards every body byte except the
receipt event (so the buyer never sees it), hashes what it forwards, and keeps the event.
``verify_receipt_v2`` judges a receipt against what the gateway sent and received. Neither
logs a body, a key or a receipt.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from fugal_gateway.contracts.money import MoneyError, Usage
from fugal_gateway.stream.relay import model_matches

SCHEMA_V2 = "fugal.inference.receipt/2"
SIGN_PREFIX = b"fugal-inference-receipt/2\n"
H_EPOCH = "x-fugal-epoch"  # the gateway's billing epoch, echoed as the receipt's epoch_index
RECEIPT_EVENT = b"event: fugal_relay_receipt"
RECEIPT_V2_FIELDS = frozenset(
    {
        "schema",
        "relay_version",
        "hotkey",
        "td_pubkey",
        "epoch_index",
        "request_id",
        "provider",
        "upstream_host",
        "model_requested",
        "model_echo",
        "streamed",
        "status",
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "body_sha256",
        "body_bytes",
        "ts",
    }
)
MAX_RECEIPT_CHARS = 16384
MAX_TAIL_BYTES = 64 * 1024  # read after the answer's end, waiting for the receipt event
_INT_MAX = 2**63 - 1
_HEX64 = re.compile(r"[0-9a-f]{64}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Plain MAJOR.MINOR.PATCH only, the validator's grammar (review nit: a pre-release such as
# 2.0.0-rc1 is refused by validators, so its receipts must not be billed as valid here).
_SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)")

# Verdict reasons (stable names; journal and logs carry these, never the receipt).
OK = "valid"
ABSENT = "absent"
BAD_ENCODING = "bad_encoding"
BAD_SIGNATURE = "bad_signature"
BAD_FIELDS = "bad_fields"
NOT_CANONICAL = "not_canonical"
OLD_RELAY = "relay_version_below_2"
MISMATCH = "mismatch"
BODY_MISMATCH = "body_mismatch"
NO_KEY = "no_td_key"


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def b64_strict(text: Any) -> bytes:
    """Standard base64 with padding; refuses anything that does not re-encode to itself."""
    if not isinstance(text, str) or not text or len(text) > MAX_RECEIPT_CHARS:
        raise ValueError("not base64")
    raw = base64.b64decode(text, validate=True)
    if base64.b64encode(raw).decode() != text:
        raise ValueError("not canonical base64")
    return raw


def relay_major(version: Any) -> int | None:
    m = _SEMVER.fullmatch(version) if isinstance(version, str) else None
    return int(m.group(1)) if m else None


def version_at_least(version: Any, minimum: str) -> bool:
    """Semver comparison on (major, minor, patch); a version that does not parse is below."""
    a = _SEMVER.fullmatch(version) if isinstance(version, str) else None
    b = _SEMVER.fullmatch(minimum)
    if b is None:
        raise ValueError(f"not a version: {minimum!r}")
    if a is None:
        return False
    return tuple(int(x) for x in a.groups()[:3]) >= tuple(int(x) for x in b.groups()[:3])


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= _INT_MAX


@dataclass(frozen=True)
class Receipt:
    """A verified receipt: its exact bytes (for the ledger's leaves) and what it says."""

    payload: bytes
    signature: bytes
    fields: dict[str, Any]

    @property
    def payload_b64(self) -> str:
        return base64.b64encode(self.payload).decode()

    @property
    def signature_b64(self) -> str:
        return base64.b64encode(self.signature).decode()

    def usage(self) -> Usage:
        """The signed usage, in the gateway's terms (input is the whole prompt)."""
        f = self.fields
        return Usage(
            input_tokens=f["input_tokens"],
            output_tokens=f["output_tokens"],
            cached_tokens=f["cache_read_input_tokens"],
            cache_write_tokens=f["cache_creation_input_tokens"],
        )


@dataclass(frozen=True)
class Verdict:
    reason: str
    receipt: Receipt | None = None

    @property
    def valid(self) -> bool:
        return self.reason == OK and self.receipt is not None


def verify_receipt_v2(
    payload_b64: str | None,
    signature_b64: str | None,
    *,
    td_pubkey_hex: str | None,
    hotkey: str,
    request_id: str,
    epoch_index: int,
    provider: str,
    model_requested: str,
    streamed: bool,
    body_sha256: str | None,
    body_bytes: int | None,
    model_echo: str | None = None,
    upstream_host: str | None = None,
) -> Verdict:
    """Judge a version-2 receipt against this call. Never raises.

    ``body_sha256``/``body_bytes``: what this call received before the receipt (from
    ``ReceiptTap``); for a stream the receipt may name the length one byte short when the
    relay added the separator newline (``ReceiptTap.digest_for``), so pass the tap's
    digest for the receipt's own ``body_bytes``.
    """
    if payload_b64 is None and signature_b64 is None:
        return Verdict(ABSENT)
    if not td_pubkey_hex or not _HEX64.fullmatch(td_pubkey_hex.lower()):
        return Verdict(NO_KEY)
    try:
        payload = b64_strict(payload_b64)
        sig = b64_strict(signature_b64)
    except (ValueError, binascii.Error):
        return Verdict(BAD_ENCODING)
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(td_pubkey_hex.lower()))
        key.verify(sig, SIGN_PREFIX + payload)
    except (ValueError, InvalidSignature):
        return Verdict(BAD_SIGNATURE)
    try:
        obj = json.loads(payload)
    except (ValueError, RecursionError):
        return Verdict(BAD_FIELDS)
    if not isinstance(obj, dict) or set(obj) != RECEIPT_V2_FIELDS:
        return Verdict(BAD_FIELDS)
    if canonical(obj) != payload:
        return Verdict(NOT_CANONICAL)
    if obj["schema"] != SCHEMA_V2:
        return Verdict(BAD_FIELDS)
    if relay_major(obj["relay_version"]) != 2:
        return Verdict(OLD_RELAY)
    ints = (
        "epoch_index",
        "status",
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "body_bytes",
        "ts",
    )
    if not all(_int(obj[k]) for k in ints) or not isinstance(obj["streamed"], bool):
        return Verdict(BAD_FIELDS)
    strings = ("hotkey", "td_pubkey", "request_id", "provider", "upstream_host")
    if not all(isinstance(obj[k], str) and obj[k] for k in strings):
        return Verdict(BAD_FIELDS)
    if not isinstance(obj["model_requested"], str):
        return Verdict(BAD_FIELDS)
    echo = obj["model_echo"]
    if not isinstance(echo, str) or not 1 <= len(echo) <= 256:
        return Verdict(BAD_FIELDS)
    if not _HEX64.fullmatch(obj["td_pubkey"]) or not _HEX64.fullmatch(obj["body_sha256"]):
        return Verdict(BAD_FIELDS)
    if not _REQUEST_ID.fullmatch(obj["request_id"]):
        return Verdict(BAD_FIELDS)
    if obj["cache_read_input_tokens"] + obj["cache_creation_input_tokens"] > obj["input_tokens"]:
        return Verdict(BAD_FIELDS)
    # What this call sent and received.
    if (
        obj["td_pubkey"] != td_pubkey_hex.lower()
        or obj["hotkey"] != hotkey
        or obj["request_id"] != request_id
        or obj["epoch_index"] != epoch_index
        or obj["provider"] != provider
        or obj["model_requested"] != model_requested
        or obj["streamed"] is not streamed
        or obj["status"] != 200
    ):
        return Verdict(MISMATCH)
    if upstream_host is not None and obj["upstream_host"].lower() != upstream_host.lower():
        return Verdict(MISMATCH)
    if model_echo is not None and echo != model_echo:
        return Verdict(MISMATCH)
    if not model_matches(model_requested, echo):
        return Verdict(MISMATCH)
    if body_sha256 is None or body_bytes is None:
        return Verdict(BODY_MISMATCH)
    if obj["body_sha256"] != body_sha256 or obj["body_bytes"] != body_bytes:
        return Verdict(BODY_MISMATCH)
    try:
        receipt = Receipt(payload=payload, signature=sig, fields=obj)
        receipt.usage()
    except MoneyError:
        return Verdict(BAD_FIELDS)
    return Verdict(OK, receipt)


class ReceiptTap:
    """Wraps a relay response for the readers (``aiter_bytes``), forwarding every body
    byte but the receipt event, hashing what it forwards, and keeping the event.

    Line-based: a complete line is forwarded at once (no added latency); the partial last
    line waits for its newline. The line ``event: fugal_relay_receipt`` and everything
    after it is held back. ``finish()`` reads the rest of the body after the reader's end
    (the event comes after the upstream's last byte), at most ``MAX_TAIL_BYTES``.
    """

    def __init__(self, resp: Any, *, sse: bool) -> None:
        self._src = resp.aiter_bytes()
        self._sse = sse
        self._hash = hashlib.sha256()
        self._count = 0
        self._pending = b""
        self._captured: bytearray | None = None
        # The hash before the last forwarded byte when that byte is "\n" (see _forward).
        self._before_blank: tuple[Any, int] | None = None
        self._eof = False

    def _forward(self, data: bytes) -> bytes:
        if not data:
            return b""
        if data.endswith(b"\n"):
            # Keep the hash as it was before this final newline: the relay adds one "\n"
            # before the event when the body does not end in "\n\n", and the receipt's
            # body_sha256 does not cover it.
            self._hash.update(data[:-1])
            self._count += len(data) - 1
            self._before_blank = (self._hash.copy(), self._count)
            self._hash.update(b"\n")
            self._count += 1
        else:
            self._before_blank = None
            self._hash.update(data)
            self._count += len(data)
        return data

    def _take(self, chunk: bytes) -> bytes:
        """The part of ``chunk`` to forward now."""
        if self._captured is not None:
            if len(self._captured) + len(chunk) <= MAX_RECEIPT_CHARS + 256:
                self._captured += chunk
            return b""
        if not self._sse:
            return self._forward(chunk)
        data = self._pending + chunk
        out = bytearray()
        start = 0
        while True:
            nl = data.find(b"\n", start)
            if nl < 0:
                break
            line = data[start : nl + 1]
            if line.rstrip(b"\r\n") == RECEIPT_EVENT:
                self._captured = bytearray(data[start:])
                self._pending = b""
                return bytes(out)
            # One line at a time, so a lone "\n" is seen as a blank line by _forward.
            out += self._forward(line)
            start = nl + 1
        self._pending = data[start:]
        return bytes(out)

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        async for chunk in self._src:
            out = self._take(chunk)
            if out:
                yield out
        self._eof = True
        if self._pending and self._captured is None:
            tail, self._pending = self._pending, b""
            yield self._forward(tail)

    async def finish(self) -> None:
        """Read the rest of the body (after the reader stopped at the answer's end)."""
        if self._eof:
            return
        n = 0
        async for chunk in self._src:
            n += len(chunk)
            self._take(chunk)  # nothing more reaches the buyer: the answer has ended
            if n > MAX_TAIL_BYTES:
                break
        else:
            self._eof = True
        if self._pending and self._captured is None:
            tail, self._pending = self._pending, b""
            self._forward(tail)

    def stream_receipt(self) -> tuple[str | None, str | None]:
        """(payload b64, signature b64) from the receipt event, or (None, None)."""
        if self._captured is None:
            return None, None
        text = bytes(self._captured).decode("utf-8", errors="replace")
        data = None
        lines = text.split("\n")
        if len(lines) < 2 or lines[0].rstrip("\r") != RECEIPT_EVENT.decode():
            return "", ""  # a malformed event: judged invalid, never absent
        for line in lines[1:]:
            line = line.rstrip("\r")
            if line.startswith("data:"):
                data = line[5:].lstrip(" ")
                break
        try:
            obj = json.loads(data) if data is not None else None
        except ValueError:
            obj = None
        if not isinstance(obj, dict) or set(obj) != {"payload", "signature"}:
            return "", ""
        if canonical(obj).decode() != data:
            return "", ""
        p, s = obj["payload"], obj["signature"]
        return (p if isinstance(p, str) else ""), (s if isinstance(s, str) else "")

    def digest_for(self, body_bytes: Any) -> str | None:
        """The sha256 of the body bytes the receipt says it covers: all forwarded bytes, or
        (before a receipt event) all but a final newline the relay added. None if neither
        length fits."""
        if body_bytes == self._count:
            return self._hash.hexdigest()
        if (
            self._captured is not None
            and self._before_blank is not None
            and body_bytes == self._before_blank[1]
        ):
            return self._before_blank[0].hexdigest()
        return None

    @property
    def forwarded_bytes(self) -> int:
        return self._count
