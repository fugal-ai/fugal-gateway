"""The sealed channel a state archive crosses from one TD to the next.

Design: docs/SEALED_STATE_CARRYOVER.md. Both ends are attested; the operator carries only
ciphertext between them.

- The receiving TD (the *target*) makes an X25519 key at start and binds it in a quote:
  ``report_data = SHA-512("fugal-gateway-carryover/1" || sha256(target key) || nonce)``.
- The sending TD (the *source*) verifies that quote against the signed peers list, makes an
  ephemeral X25519 key for this one archive and binds THAT in its own quote:
  ``report_data = SHA-512("fugal-gateway-carryover-source/1" || sha256(ephemeral key) ||
  sha256(target key) || nonce)``. Its quote goes in the envelope header.
- The AEAD key is HKDF-SHA256(X25519(ephemeral, target), salt = nonce, info = label ||
  sha256(header)). Only the two TDs can compute it, so a ciphertext that opens was written by
  the attested source, for this target, under this header. Anyone can encrypt to a public
  key; nobody else can produce a source quote over their own ephemeral key from an approved
  image. That is what stops a forged journal or registry from being imported.

The body is cut into chunks (``CHUNK`` bytes of plaintext each), each sealed with
ChaCha20-Poly1305 under a counter nonce whose last byte marks the final chunk. A final chunk
is always written (possibly empty), so a truncated stream never opens. Nothing is held in
memory beyond one chunk: the attest container's memory limit is 512 MiB.

Envelope: ``MAGIC || u32 header length || header JSON || (u32 length || chunk)*``.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
from collections.abc import Callable
from typing import Any, BinaryIO

SCHEMA = "fugal-gateway-carryover/1"
TARGET_DOMAIN = b"fugal-gateway-carryover/1"
SOURCE_DOMAIN = b"fugal-gateway-carryover-source/1"
MAGIC = b"FGCARRY1"
NONCE_BYTES = 32
CHUNK = 1 << 20
TAG = 16
MAX_HEADER = 16 << 20  # a dstack attestation (quote, event log, TPM quote) is far smaller
_HKDF_LABEL = b"fugal-gateway-carryover-v1/key"
_HEX = re.compile(r"[0-9a-f]*")


class ChannelError(RuntimeError):
    """The envelope is malformed, not for us, or does not open. Never carries a value."""


def parse_nonce(text: object) -> bytes:
    if not isinstance(text, str) or not re.fullmatch(r"[0-9a-f]{64}", text):
        raise ChannelError("a carryover nonce is 32 bytes of lower-case hex")
    return bytes.fromhex(text)


def target_report_data(target_pub: bytes, nonce: bytes) -> bytes:
    if len(target_pub) != 32 or len(nonce) != NONCE_BYTES:
        raise ChannelError("bad key or nonce length")
    return hashlib.sha512(TARGET_DOMAIN + hashlib.sha256(target_pub).digest() + nonce).digest()


def source_report_data(epk: bytes, target_pub: bytes, nonce: bytes) -> bytes:
    if len(epk) != 32 or len(target_pub) != 32 or len(nonce) != NONCE_BYTES:
        raise ChannelError("bad key or nonce length")
    return hashlib.sha512(
        SOURCE_DOMAIN + hashlib.sha256(epk).digest() + hashlib.sha256(target_pub).digest() + nonce
    ).digest()


def _crypto():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import x25519
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return hashes, x25519, ChaCha20Poly1305, HKDF


def new_private_key() -> Any:
    return _crypto()[1].X25519PrivateKey.generate()


def public_bytes(private_key: Any) -> bytes:
    return private_key.public_key().public_bytes_raw()


def _key(shared: bytes, nonce: bytes, header: bytes) -> bytes:
    hashes, _x, _c, HKDF = _crypto()
    info = _HKDF_LABEL + hashlib.sha256(header).digest()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=nonce, info=info).derive(shared)


def _aead_nonce(counter: int, last: bool) -> bytes:
    return counter.to_bytes(11, "big") + (b"\x01" if last else b"\x00")


def seal_stream(
    src: BinaryIO,
    dst: BinaryIO,
    *,
    target_pub: bytes,
    nonce: bytes,
    source_quote: Callable[[bytes], bytes],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Seal everything read from ``src`` to the target's key, writing the envelope to
    ``dst``. ``source_quote(report_data)`` is this TD's quote source. Returns the header."""
    _h, x25519, ChaCha20Poly1305, _k = _crypto()
    if len(nonce) != NONCE_BYTES:
        raise ChannelError("a carryover nonce is 32 bytes")
    eph = x25519.X25519PrivateKey.generate()
    epk = eph.public_key().public_bytes_raw()
    attestation = source_quote(source_report_data(epk, target_pub, nonce))
    header_doc = {
        "schema": SCHEMA,
        "nonce": nonce.hex(),
        "epk": epk.hex(),
        "target_pub": target_pub.hex(),
        "source_attestation": attestation.hex(),
        "chunk": CHUNK,
        **(extra or {}),
    }
    header = json.dumps(header_doc, sort_keys=True, separators=(",", ":")).encode()
    shared = eph.exchange(x25519.X25519PublicKey.from_public_bytes(target_pub))
    aead = ChaCha20Poly1305(_key(shared, nonce, header))
    del shared
    dst.write(MAGIC + struct.pack(">I", len(header)) + header)
    counter = 0
    block = src.read(CHUNK)
    while True:
        nxt = src.read(CHUNK) if len(block) == CHUNK else b""
        last = not nxt
        ct = aead.encrypt(_aead_nonce(counter, last), block, None)
        dst.write(struct.pack(">I", len(ct)) + ct)
        if last:
            break
        counter += 1
        block = nxt
    return header_doc


def read_header(src: BinaryIO) -> tuple[dict[str, Any], bytes]:
    """The envelope's header (parsed, and its raw bytes). Checks shape only: nothing in it
    is trusted until the caller has verified ``source_attestation``."""
    if src.read(len(MAGIC)) != MAGIC:
        raise ChannelError("not a carryover envelope")
    raw_len = src.read(4)
    if len(raw_len) != 4:
        raise ChannelError("the envelope is truncated")
    (n,) = struct.unpack(">I", raw_len)
    if not 0 < n <= MAX_HEADER:
        raise ChannelError("the envelope header has a bad length")
    header = src.read(n)
    if len(header) != n:
        raise ChannelError("the envelope is truncated")
    try:
        doc = json.loads(header)
    except ValueError:
        raise ChannelError("the envelope header is not JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise ChannelError(f"the envelope header is not {SCHEMA}")
    for name, size in (("nonce", 64), ("epk", 64), ("target_pub", 64)):
        value = doc.get(name)
        if not isinstance(value, str) or len(value) != size or not _HEX.fullmatch(value):
            raise ChannelError(f"the envelope header's {name} is malformed")
    att = doc.get("source_attestation")
    if not isinstance(att, str) or not att or len(att) % 2 or not _HEX.fullmatch(att):
        raise ChannelError("the envelope header's source_attestation is malformed")
    if doc.get("chunk") != CHUNK:
        raise ChannelError("the envelope's chunk size is not this version's")
    return doc, header


def open_stream(
    src: BinaryIO,
    dst: BinaryIO,
    *,
    private_key: Any,
    check_header: Callable[[dict[str, Any]], None],
    max_bytes: int,
) -> dict[str, Any]:
    """Open an envelope addressed to ``private_key``. ``check_header`` runs BEFORE any
    decryption and must raise unless the source attestation and the nonce are good. Writes
    the plaintext to ``dst`` (the caller discards it on any error). Returns the header."""
    _h, x25519, ChaCha20Poly1305, _k = _crypto()
    doc, header = read_header(src)
    target_pub = bytes.fromhex(doc["target_pub"])
    if target_pub != public_bytes(private_key):
        raise ChannelError("the envelope is sealed to another TD's key")
    check_header(doc)
    nonce = bytes.fromhex(doc["nonce"])
    epk = bytes.fromhex(doc["epk"])
    shared = private_key.exchange(x25519.X25519PublicKey.from_public_bytes(epk))
    aead = ChaCha20Poly1305(_key(shared, nonce, header))
    del shared
    counter, total = 0, 0
    while True:
        raw_len = src.read(4)
        if len(raw_len) != 4:
            raise ChannelError("the envelope is truncated (no final chunk)")
        (n,) = struct.unpack(">I", raw_len)
        if not TAG <= n <= CHUNK + TAG:
            raise ChannelError("a chunk has a bad length")
        ct = src.read(n)
        if len(ct) != n:
            raise ChannelError("the envelope is truncated")
        last = None
        for flag in (False, True):
            try:
                pt = aead.decrypt(_aead_nonce(counter, flag), ct, None)
            except Exception:  # noqa: BLE001 - one answer, no detail
                continue
            last = flag
            break
        if last is None:
            raise ChannelError("a chunk does not open: wrong key, reordered or tampered")
        total += len(pt)
        if total > max_bytes:
            raise ChannelError("the archive is larger than allowed")
        dst.write(pt)
        if last:
            break
        if len(pt) != CHUNK:
            raise ChannelError("a chunk before the last is short")
        counter += 1
    if src.read(1):
        raise ChannelError("bytes after the final chunk")
    return doc
