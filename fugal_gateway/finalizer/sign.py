"""The key that signs ``manifest.json``.

- The ed25519 private key is read from a FILE whose path comes from configuration. There
  is no way to pass the key inline, so it cannot end up in a config dump, an environment
  listing or a process title.
- Accepted file contents: a PEM private key (PKCS#8, unencrypted), the raw 32-byte seed,
  or the seed as 64 hex characters (surrounding whitespace ignored).
- Nothing here logs, prints or formats key material. Errors name the path and the
  problem, never the content; ``repr`` shows only the key id.
- ``key_id`` is the first 16 hex characters of ``sha256(raw 32-byte public key)``. A
  validator pins the public key and can use the id to tell which key signed a manifest.
- ``manifest.sig`` is the base64 (standard alphabet, with padding, no newline) of the
  64-byte ed25519 signature over the exact bytes of ``manifest.json``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import stat

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

log = logging.getLogger("fugal_gateway.finalizer")

KEY_ID_HEX_CHARS = 16
_MAX_KEY_FILE_BYTES = 8192


class SigningKeyError(RuntimeError):
    """The key file is missing, unreadable or not an ed25519 private key."""


def key_id_for(public_key: bytes) -> str:
    """First 16 hex characters of the sha256 of the raw 32-byte public key."""
    if not isinstance(public_key, bytes | bytearray) or len(public_key) != 32:
        raise ValueError("an ed25519 public key is 32 raw bytes")
    return hashlib.sha256(bytes(public_key)).hexdigest()[:KEY_ID_HEX_CHARS]


def _parse(data: bytes) -> Ed25519PrivateKey:
    """Key bytes to a key object. Raises ValueError with no key material in it."""
    if b"-----BEGIN" in data:
        try:
            key = serialization.load_pem_private_key(data, password=None)
        except Exception:
            raise ValueError("not a readable unencrypted PEM private key") from None
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("the PEM key is not an ed25519 key")
        return key
    if len(data) == 32:
        return Ed25519PrivateKey.from_private_bytes(data)
    text = data.strip()
    if len(text) == 64:
        try:
            seed = binascii.unhexlify(text)
        except (binascii.Error, ValueError):
            raise ValueError("64 characters that are not hex") from None
        return Ed25519PrivateKey.from_private_bytes(seed)
    raise ValueError("expected a PEM key, 32 raw bytes or 64 hex characters")


class ArtifactSigner:
    """Holds the private key. Build it with ``from_file``; pass it only to the finalizer."""

    __slots__ = ("_key", "_public", "key_id")

    def __init__(self, key: Ed25519PrivateKey) -> None:
        if not isinstance(key, Ed25519PrivateKey):
            raise SigningKeyError("an ArtifactSigner needs an ed25519 private key object")
        self._key = key
        self._public = key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.key_id = key_id_for(self._public)

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> ArtifactSigner:
        if not isinstance(path, str | os.PathLike) or not str(path):
            raise SigningKeyError("the signing key is configured as a file path")
        try:
            with open(path, "rb") as f:
                mode = os.fstat(f.fileno()).st_mode
                data = f.read(_MAX_KEY_FILE_BYTES + 1)
        except OSError as e:
            raise SigningKeyError(
                f"cannot read the signing key file {os.fspath(path)!r}: {type(e).__name__}"
            ) from None
        if len(data) > _MAX_KEY_FILE_BYTES:
            raise SigningKeyError(f"signing key file {os.fspath(path)!r} is too large to be a key")
        try:
            key = _parse(data)
        except ValueError as e:
            # The message is one of the fixed strings above: it never holds key bytes.
            raise SigningKeyError(f"signing key file {os.fspath(path)!r}: {e}") from None
        finally:
            del data
        if stat.S_IMODE(mode) & 0o077:
            log.warning(
                "signing key file %s is readable by group or others; make it 0600",
                os.fspath(path),
            )
        return cls(key)

    @classmethod
    def from_bytes(cls, data: bytes) -> ArtifactSigner:
        """The key from its file's bytes held in memory (the sealed bundle's
        ``ledger_signing_key``, sealed_bundle.py): the same forms ``from_file`` reads."""
        if not isinstance(data, bytes) or len(data) > _MAX_KEY_FILE_BYTES:
            raise SigningKeyError("the signing key is not a key file's bytes")
        try:
            key = _parse(data)
        except ValueError as e:
            raise SigningKeyError(f"signing key: {e}") from None
        return cls(key)

    @property
    def public_key(self) -> bytes:
        """The raw 32-byte public key."""
        return self._public

    @property
    def public_key_hex(self) -> str:
        return self._public.hex()

    def sign(self, data: bytes) -> bytes:
        """The raw 64-byte signature over ``data``."""
        if not isinstance(data, bytes):
            raise TypeError("sign() takes the exact bytes that were written")
        return self._key.sign(data)

    def sign_b64(self, data: bytes) -> bytes:
        """What goes in ``manifest.sig``."""
        return base64.b64encode(self.sign(data))

    def __repr__(self) -> str:
        return f"ArtifactSigner(key_id={self.key_id!r})"

    def __reduce__(self):  # never serialise the key by accident
        raise TypeError("an ArtifactSigner cannot be pickled")


def verify_b64(public_key: bytes, data: bytes, signature_b64: bytes | str) -> bool:
    """True if ``signature_b64`` (the content of ``manifest.sig``) is a valid signature
    by ``public_key`` over ``data``. Strict base64: standard alphabet, padded, no
    whitespace."""
    try:
        raw = signature_b64.encode() if isinstance(signature_b64, str) else bytes(signature_b64)
        sig = base64.b64decode(raw, validate=True)
        if base64.b64encode(sig) != raw:
            return False
        Ed25519PublicKey.from_public_bytes(bytes(public_key)).verify(sig, data)
    except (InvalidSignature, ValueError, TypeError, binascii.Error):
        return False
    return True
