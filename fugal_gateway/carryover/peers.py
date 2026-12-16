"""The signed list of gateway images that may hold the state: who a TD may hand its state
to, and whose state it may take.

    signed document  {"schema": "fugal-gateway-peers/1",
                      "payload": "<the payload JSON, as a string>",
                      "signature": "<base64 ed25519 signature over the payload's UTF-8 bytes>",
                      "key_id": "<first 16 hex of sha256(public key)>"}
    payload          {"schema": "fugal-gateway-peers/1", "network": "finney" | "test",
                      "issued_at": <Unix s>, "expires_at": <Unix s, at most 30 days later>,
                      "entries": ["<base measurement hex64>:<compose hash hex64>", ...],
                      "note": "<at most 500 characters>"}

The public key is measured (``FUGAL_ATTEST_PEERS_PUBKEY`` in the compose); the private key
stays offline with the owner, as the relay approval key does (registry/approved_doc.py,
whose key-handling helpers this reuses). The operator token alone cannot approve an image to
receive the state. A list names both directions of a release (the old and the new gateway
compose), so the same document allows the hand-off and the hand-back (rollback). It expires,
so a list that approved a compose later found bad stops working by itself. Publish every
signed list next to the release note: it is the public record of who could hold the state.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature

from fugal_gateway.registry.approved_doc import NETWORKS, key_id_for, public_key

SCHEMA = "fugal-gateway-peers/1"
MAX_DOC_BYTES = 64 << 10
MAX_ENTRIES = 32
MAX_NOTE = 500
MAX_LIFETIME_S = 30 * 86400
_ENTRY = re.compile(r"[0-9a-f]{64}:[0-9a-f]{64}")
_KEYS = {"schema", "network", "issued_at", "expires_at", "entries", "note"}


class PeersError(ValueError):
    """A peers list that must not be used. Names the rule, never key material."""


@dataclass(frozen=True)
class Peers:
    network: str
    issued_at: int
    expires_at: int
    entries: tuple[str, ...]
    note: str
    key_id: str
    sha256: str

    def view(self) -> dict[str, Any]:
        return {
            "network": self.network,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "entries": list(self.entries),
            "note": self.note,
            "key_id": self.key_id,
            "sha256": self.sha256,
        }


def _int(v: Any, name: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        raise PeersError(f"{name}: positive Unix seconds")
    return v


def _entries(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ENTRIES:
        raise PeersError(f"entries: a list of 1 to {MAX_ENTRIES}")
    out: list[str] = []
    for e in raw:
        if not isinstance(e, str) or not _ENTRY.fullmatch(e):
            raise PeersError("entries: each is <base measurement hex64>:<compose hash hex64>")
        if e not in out:
            out.append(e)
    return tuple(out)


def make_payload(
    entries: list[str], issued_at: int, expires_at: int, note: str = "", network: str = "finney"
) -> bytes:
    body = {
        "schema": SCHEMA,
        "network": network,
        "issued_at": _int(issued_at, "issued_at"),
        "expires_at": _int(expires_at, "expires_at"),
        "entries": list(_entries([str(e).strip().lower() for e in entries])),
        "note": note,
    }
    _check_body(body, network)
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign(signer: Any, entries: list[str], issued_at: int, expires_at: int, **kw: Any) -> bytes:
    """A signed list. ``signer``: ``finalizer.sign.ArtifactSigner`` (any ed25519 signer)."""
    payload = make_payload(entries, issued_at, expires_at, **kw)
    doc = {
        "schema": SCHEMA,
        "payload": payload.decode(),
        "signature": base64.b64encode(signer.sign(payload)).decode(),
        "key_id": signer.key_id,
    }
    return (json.dumps(doc, sort_keys=True, indent=1) + "\n").encode()


def _check_body(body: dict[str, Any], network: str) -> None:
    if set(body) != _KEYS:
        raise PeersError(f"the payload takes exactly {', '.join(sorted(_KEYS))}")
    if body["schema"] != SCHEMA:
        raise PeersError(f"the payload's schema is not {SCHEMA}")
    if body["network"] not in NETWORKS or body["network"] != network:
        raise PeersError(f"the list was signed for another network (this gateway: {network})")
    issued, expires = _int(body["issued_at"], "issued_at"), _int(body["expires_at"], "expires_at")
    if not issued < expires <= issued + MAX_LIFETIME_S:
        raise PeersError("expires_at must be after issued_at and at most 30 days later")
    if not isinstance(body["note"], str) or len(body["note"]) > MAX_NOTE:
        raise PeersError(f"note: at most {MAX_NOTE} characters")


def verify(raw: bytes, pubkey_hex: str, *, network: str, now: int) -> Peers:
    """Check a signed list against the measured key, its network and its dates."""
    if not pubkey_hex:
        raise PeersError("no peers key is measured in this compose: hand-off is off")
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_DOC_BYTES:
        raise PeersError(f"a signed list is 1 to {MAX_DOC_BYTES} bytes")
    try:
        key = public_key(pubkey_hex)
    except ValueError as e:
        raise PeersError(str(e)) from None
    try:
        doc = json.loads(raw)
    except ValueError:
        raise PeersError("the signed list is not JSON") from None
    if not isinstance(doc, dict) or set(doc) != {"schema", "payload", "signature", "key_id"}:
        raise PeersError("the signed list takes schema, payload, signature, key_id")
    if doc["schema"] != SCHEMA:
        raise PeersError(f"the signed list's schema is not {SCHEMA}")
    payload, sig = doc["payload"], doc["signature"]
    if not isinstance(payload, str) or not isinstance(sig, str):
        raise PeersError("payload and signature are strings")
    try:
        key.verify(base64.b64decode(sig, validate=True), payload.encode())
    except (binascii.Error, ValueError, InvalidSignature):
        raise PeersError("the signature does not verify with the peers key") from None
    try:
        body = json.loads(payload)
    except ValueError:
        raise PeersError("the payload is not JSON") from None
    if not isinstance(body, dict):
        raise PeersError("the payload is not an object")
    _check_body(body, network)
    if now >= body["expires_at"]:
        raise PeersError("the signed list has expired")
    if now < body["issued_at"] - 600:
        raise PeersError("the signed list is issued in the future")
    from cryptography.hazmat.primitives import serialization

    raw_pub = key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return Peers(
        network=body["network"],
        issued_at=body["issued_at"],
        expires_at=body["expires_at"],
        entries=_entries(body["entries"]),
        note=body["note"],
        key_id=key_id_for(raw_pub),
        sha256=hashlib.sha256(raw).hexdigest(),
    )
