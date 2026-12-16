"""Bittensor keys: SS58 addresses and sr25519 signatures. Shared by every package that
proves "this hotkey (or coldkey) signed this". No network, no wallet, verify only.
"""

from __future__ import annotations

import hashlib

import sr25519

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58)}
_SS58_PREFIX = b"SS58PRE"
SUBSTRATE_PREFIX = 42  # the address format Bittensor uses


class KeyError_(ValueError):
    """A malformed address or signature."""


def _b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        if ch not in _B58_INDEX:
            raise KeyError_("not a base58 string")
        n = n * 58 + _B58_INDEX[ch]
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return b"\x00" * (len(s) - len(s.lstrip("1"))) + raw


def _b58encode(b: bytes) -> str:
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\x00"))) + out


def ss58_decode(address: str, *, prefix: int = SUBSTRATE_PREFIX) -> bytes:
    """The 32-byte public key behind an SS58 address. Verifies the checksum and prefix."""
    if not isinstance(address, str):
        raise KeyError_("address must be text")
    raw = _b58decode(address)
    if len(raw) != 35:  # 1 prefix byte + 32 key bytes + 2 checksum bytes
        raise KeyError_("not a 32-byte SS58 address")
    if raw[0] != prefix:
        raise KeyError_(f"wrong SS58 prefix {raw[0]}, expected {prefix}")
    body, check = raw[:33], raw[33:]
    if hashlib.blake2b(_SS58_PREFIX + body, digest_size=64).digest()[:2] != check:
        raise KeyError_("bad SS58 checksum")
    return body[1:]


def ss58_encode(pubkey: bytes, *, prefix: int = SUBSTRATE_PREFIX) -> str:
    if len(pubkey) != 32:
        raise KeyError_("public key must be 32 bytes")
    body = bytes([prefix]) + pubkey
    check = hashlib.blake2b(_SS58_PREFIX + body, digest_size=64).digest()[:2]
    return _b58encode(body + check)


def _sig_bytes(signature: str | bytes) -> bytes:
    if isinstance(signature, bytes):
        sig = signature
    else:
        try:
            sig = bytes.fromhex(signature.removeprefix("0x"))
        except ValueError as e:
            raise KeyError_("signature is not hex") from e
    if len(sig) != 64:
        raise KeyError_("signature must be 64 bytes")
    return sig


def verify_sr25519(address: str, message: bytes, signature: str | bytes) -> bool:
    """True iff ``signature`` is ``address``'s sr25519 signature over ``message``.

    Browser wallets sign ``<Bytes>message</Bytes>`` rather than the raw bytes, so both
    forms are accepted. Malformed input raises ``KeyError_``; a wrong signature is False.
    """
    pub = ss58_decode(address)
    sig = _sig_bytes(signature)
    for msg in (message, b"<Bytes>" + message + b"</Bytes>"):
        try:
            if sr25519.verify(sig, msg, pub):
                return True
        except Exception:  # the binding raises on some malformed signatures
            continue
    return False
