"""The approved relay images as signed runtime data (owner decision D7, 2026-12-14).

Why: a relay is admitted only if its TDX base measurement and compose hash are on the approved
list. On the production server that list is a file an operator edits
(``FUGAL_GATEWAY_RELAY_APPROVED``, re-read live). In the sealed TD nobody can edit a file, and
baking the list into the image would make every GCP firmware roll (it happened on 2026-11-03 and
2026-12-13) a gateway release while every relay is refused. So the list is data, pushed while
running, and SIGNED: the operator token alone (which opens the operator view) cannot approve an
image.

    signed document  {"schema": "fugal-relay-approved/1",
                      "payload": "<the payload JSON, as a string>",
                      "signature": "<base64 ed25519 signature over the payload's UTF-8 bytes>",
                      "key_id": "<first 16 hex of sha256(public key)>"}
    payload          {"schema": "fugal-relay-approved/1", "network": "finney" | "test",
                      "issued_at": <Unix seconds>,
                      "entries": ["<measurement hex>:<compose hash hex64>", ...],
                      "note": "<at most 500 characters>"}

- The public key is a measured setting (``FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY``, 64 hex, in
  the compose). The private key stays offline with the operator; ``fugal-gateway miners
  sign-approved`` makes a document from an entries file.
- The image may ship a signed seed (``FUGAL_GATEWAY_RELAY_APPROVED_SEED``); the document the
  operator pushed (``FUGAL_GATEWAY_RELAY_APPROVED``, on the encrypted disk) is used when it
  is newer. A newer document can never be replaced by an older one (``issued_at`` must
  rise), so a revoked image cannot come back by replaying an earlier signed list.
- A runtime document that exists but does not verify is an ERROR, not a fall-back to the
  seed: falling back could approve an image the operator had revoked. The control process
  keeps its previous list and reports the problem.
- The payload names its network: a list signed for the test network is refused on finney.
- A fresh TD has no runtime document to compare with, so "issued_at must rise" alone would
  let an older signed list (one that still approved a revoked image) be pushed to a new TD.
  The measured ``FUGAL_GATEWAY_RELAY_APPROVED_MIN_ISSUED_AT`` refuses any list issued before
  it: each release raises it to the newest list's ``issued_at``.
- ``sign-approved`` refuses an entry the subnet's validators would not accept
  (``fugal_subnet.inference.attested.approved_entries(network)``), so the gateway never
  admits a relay whose receipts validators would refuse.
- What to sign is the operator's check: each entry must come from a signed
  ``inference-image-*`` tag of fugal-subnet, measured on a live TD that day
  (docs/MINERS_OPERATIONS.md, "The approved relay images in the sealed gateway").
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

SCHEMA = "fugal-relay-approved/1"
MAX_DOC_BYTES = 256 << 10
MAX_ENTRIES = 256
MAX_NOTE = 500
_ENTRY = re.compile(r"[0-9a-f]{64}:[0-9a-f]{64}")  # the live shape (subnet tee/verify.py)
_HEX64 = re.compile(r"[0-9a-f]{64}")


class ApprovedDocError(ValueError):
    """A document that must not be used. The message names the rule, never key material."""


@dataclass(frozen=True)
class ApprovedDoc:
    issued_at: int
    entries: tuple[str, ...]
    note: str
    key_id: str
    sha256: str  # of the signed document's bytes
    source: str = ""  # "runtime", "seed" or "" (checked in memory)

    def view(self) -> dict[str, Any]:
        return {
            "issued_at": self.issued_at,
            "entries": list(self.entries),
            "note": self.note,
            "key_id": self.key_id,
            "sha256": self.sha256,
            "source": self.source,
        }


def key_id_for(public_key: bytes) -> str:
    return hashlib.sha256(public_key).hexdigest()[:16]


def public_key(pubkey_hex: str) -> Ed25519PublicKey:
    if not isinstance(pubkey_hex, str) or not _HEX64.fullmatch(pubkey_hex.strip().lower()):
        raise ApprovedDocError("the approval public key is 64 hex characters")
    return Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex.strip().lower()))


def _entries(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ENTRIES:
        raise ApprovedDocError(f"entries: a list of 1 to {MAX_ENTRIES} entries")
    out: list[str] = []
    for e in raw:
        if not isinstance(e, str) or not _ENTRY.fullmatch(e):
            raise ApprovedDocError("entries: each is <base measurement hex64>:<compose hash hex64>")
        if e not in out:
            out.append(e)
    return tuple(out)


NETWORKS = ("finney", "test")


def make_payload(
    entries: list[str], issued_at: int, note: str = "", network: str = "finney"
) -> bytes:
    if isinstance(issued_at, bool) or not isinstance(issued_at, int) or issued_at <= 0:
        raise ApprovedDocError("issued_at: positive Unix seconds")
    if network not in NETWORKS:
        raise ApprovedDocError(f"network: one of {NETWORKS}")
    if not isinstance(note, str) or len(note) > MAX_NOTE:
        raise ApprovedDocError(f"note: at most {MAX_NOTE} characters")
    doc = {
        "schema": SCHEMA,
        "network": network,
        "issued_at": issued_at,
        "entries": list(_entries([e.strip().lower() for e in entries])),
        "note": note,
    }
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()


def sign(
    signer: Any, entries: list[str], issued_at: int, note: str = "", network: str = "finney"
) -> bytes:
    """A signed document (bytes, ready to push). ``signer``: ``finalizer.sign.ArtifactSigner``."""
    payload = make_payload(entries, issued_at, note, network)
    doc = {
        "schema": SCHEMA,
        "payload": payload.decode(),
        "signature": base64.b64encode(signer.sign(payload)).decode(),
        "key_id": signer.key_id,
    }
    return (json.dumps(doc, sort_keys=True, indent=1) + "\n").encode()


def verify(
    raw: bytes,
    pubkey_hex: str,
    *,
    source: str = "",
    network: str = "finney",
    min_issued_at: int = 0,
) -> ApprovedDoc:
    """Check a signed document against the approval key; return what it approves."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_DOC_BYTES:
        raise ApprovedDocError(f"a signed document is 1 to {MAX_DOC_BYTES} bytes")
    key = public_key(pubkey_hex)
    try:
        doc = json.loads(raw)
    except ValueError:
        raise ApprovedDocError("the signed document is not JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise ApprovedDocError(f"the signed document's schema is not {SCHEMA}")
    if set(doc) - {"schema", "payload", "signature", "key_id"}:
        raise ApprovedDocError("the signed document takes schema, payload, signature, key_id")
    payload, sig = doc.get("payload"), doc.get("signature")
    if not isinstance(payload, str) or not isinstance(sig, str):
        raise ApprovedDocError("payload and signature are strings")
    try:
        signature = base64.b64decode(sig, validate=True)
    except (binascii.Error, ValueError):
        raise ApprovedDocError("the signature is not base64") from None
    try:
        key.verify(signature, payload.encode())
    except InvalidSignature:
        raise ApprovedDocError("the signature does not verify with the approval key") from None
    try:
        body = json.loads(payload)
    except ValueError:
        raise ApprovedDocError("the payload is not JSON") from None
    if not isinstance(body, dict) or body.get("schema") != SCHEMA:
        raise ApprovedDocError(f"the payload's schema is not {SCHEMA}")
    if set(body) != {"schema", "network", "issued_at", "entries", "note"}:
        raise ApprovedDocError(
            "the payload takes exactly schema, network, issued_at, entries, note"
        )
    if body.get("network") != network:
        raise ApprovedDocError(f"the list was signed for another network (this gateway: {network})")
    issued = body.get("issued_at")
    if isinstance(issued, bool) or not isinstance(issued, int) or issued <= 0:
        raise ApprovedDocError("issued_at: positive Unix seconds")
    if issued < min_issued_at:
        raise ApprovedDocError(
            f"issued_at {issued} is before this release's floor {min_issued_at}: an older list"
        )
    note = body.get("note", "")
    if not isinstance(note, str) or len(note) > MAX_NOTE:
        raise ApprovedDocError(f"note: at most {MAX_NOTE} characters")
    from cryptography.hazmat.primitives import serialization

    raw_pub = key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return ApprovedDoc(
        issued_at=issued,
        entries=_entries(body.get("entries")),
        note=note,
        key_id=key_id_for(raw_pub),
        sha256=hashlib.sha256(raw).hexdigest(),
        source=source,
    )


def _read(path: str) -> bytes | None:
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            return f.read(MAX_DOC_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ApprovedDocError(f"cannot read {path} ({type(e).__name__})") from None


def present(runtime_path: str, seed_path: str) -> bool:
    """Whether there is any document to load (a bad one counts: ``load`` reports it)."""
    return any(p and os.path.lexists(p) for p in (runtime_path, seed_path))


def load(
    runtime_path: str,
    seed_path: str,
    pubkey_hex: str,
    *,
    network: str = "finney",
    min_issued_at: int = 0,
) -> ApprovedDoc:
    """The document in force: the runtime one when it is at least as new as the seed,
    else the seed. A runtime document that exists and does not verify raises (see the
    module docstring); a seed that does not verify raises too. Neither present raises."""
    runtime_raw = _read(runtime_path)
    seed_raw = _read(seed_path)
    rules = {"network": network, "min_issued_at": min_issued_at}
    runtime = verify(runtime_raw, pubkey_hex, source="runtime", **rules) if runtime_raw else None
    seed = verify(seed_raw, pubkey_hex, source="seed", **rules) if seed_raw else None
    if runtime is None and seed is None:
        raise ApprovedDocError(
            "no signed approved relay list yet: push one (POST /ops/v1/miners/approved) or "
            "ship a seed in the image"
        )
    if runtime is None:
        return seed  # type: ignore[return-value]
    if seed is None or runtime.issued_at >= seed.issued_at:
        return runtime
    return seed


def install(
    runtime_path: str,
    seed_path: str,
    pubkey_hex: str,
    raw: bytes,
    *,
    network: str = "finney",
    min_issued_at: int = 0,
) -> ApprovedDoc:
    """Check ``raw`` and make it the runtime document (atomic replace). Refused unless it
    verifies and is strictly newer than the document in force."""
    rules = {"network": network, "min_issued_at": min_issued_at}
    new = verify(raw, pubkey_hex, source="runtime", **rules)
    try:
        current = load(runtime_path, seed_path, pubkey_hex, **rules)
    except ApprovedDocError as e:
        if _read(runtime_path) is not None:
            raise ApprovedDocError(f"the current runtime document is bad ({e})") from None
        current = None  # nothing in force yet, or only a bad seed: the push may start it
    if current is not None and new.issued_at <= current.issued_at:
        raise ApprovedDocError(
            f"issued_at {new.issued_at} is not newer than the list in force "
            f"({current.issued_at}): an older list cannot come back"
        )
    if not runtime_path:
        raise ApprovedDocError("FUGAL_GATEWAY_RELAY_APPROVED is not set")
    tmp = f"{runtime_path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, runtime_path)
    return new


def entries_file(path: str) -> list[str]:
    """An entries file for ``sign-approved``: the same format as the unsigned approved
    list (one entry per line, ``#`` comments)."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [e for e in (ln.split("#", 1)[0].strip() for ln in lines) if e]


def subnet_approved(network: str) -> dict[str, frozenset[str]]:
    """{base measurement: {compose hash}} the subnet's validators accept for relays on
    ``network`` (``fugal_subnet.inference.attested.approved_entries``). Needs the fugal-subnet
    package with relay receipts on the operator's machine."""
    try:
        from fugal_subnet.inference import attested  # type: ignore[import-not-found]
    except ImportError:
        raise ApprovedDocError(
            "sign-approved checks every entry against the validators' relay list: install "
            "the fugal-subnet package with relay receipts (fugal_subnet.inference.attested)"
        ) from None
    return {b: frozenset(a) for b, a in attested.approved_entries(network).entries.items()}


def not_accepted_by_validators(entries: list[str], network: str) -> list[str]:
    """The entries the subnet's validators on ``network`` would not accept."""
    accepted = subnet_approved(network)
    out = []
    for e in entries:
        base, _, compose = e.strip().lower().partition(":")
        if compose not in accepted.get(base, frozenset()):
            out.append(e)
    return out
