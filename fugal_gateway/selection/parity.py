"""Parity records: the signed same-answers checks that let a route serve a router pick.

A router head's odds describe one exact call. Another route may serve that pick only if
somebody ran the same questions through both, the answers were statistically the same, and
the result was signed with a key this gateway pins. docs/CONTRACTS.md section 6.

Layout on disk::

    <root>/<entry_request_sha256>/<route_id>.json

A record makes ``route_id`` eligible for the request hash only when ALL of these hold:

- it matches the ``parity_record`` schema;
- it sits at the path its own content names (hash directory and route id);
- ``signature.key_id`` is one of the pinned keys, and the ed25519 signature verifies over
  the canonical JSON of the record without its ``signature`` field;
- ``verdict`` is ``"pass"``, and the record does not contradict itself: ``test.passed`` is
  true, ``run.mode`` is ``"live"`` and ``run.approval_ref`` is set (a live run needs the
  owner's approval, so a "pass" without one was never a real run);
- it is not older than ``max_age_s``, when the index is given one.

Everything else is ineligible, and the reason is kept in ``FileParityIndex.rejected`` for
the operator. Failure is always closed: a file that cannot be read, parsed or verified
only ever removes a route.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import jsonschema
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from fugal_gateway import schemas
from fugal_gateway.contracts.types import ParityRecord, canonical_json

log = logging.getLogger(__name__)

SCHEMA_NAME = "parity_record"
MAX_RECORD_BYTES = 256 * 1024  # a record is a few hundred bytes; anything huge is not one
_HASH = re.compile(r"^[0-9a-f]{64}$")

PublicKeyLike = Ed25519PublicKey | bytes | str
PrivateKeyLike = Ed25519PrivateKey | bytes


class ParityError(ValueError):
    """A record, key or path that cannot be trusted. The message never holds key material."""


@dataclass(frozen=True)
class VerifiedParityRecord(ParityRecord):
    """A ``ParityRecord`` plus the signed facts about the route it was run against, so the
    selector can refuse a record whose route has since changed class or upstream model."""

    upstream_model: str = ""
    supplier_class: str = ""
    upstream_host: str = ""
    mode: str = ""
    started_at: str = ""


@cache
def _validator() -> jsonschema.Draft202012Validator:
    """The compiled ``parity_record`` schema. ``schemas.validate`` re-checks the schema
    itself on every call, which costs far more than checking one record against it."""
    schema = schemas.load(SCHEMA_NAME)
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())


def _schema_problem(doc: Any) -> str | None:
    err = jsonschema.exceptions.best_match(_validator().iter_errors(doc))
    return None if err is None else err.message[:200]


# --------------------------------------------------------------------------- keys


def load_public_key(value: PublicKeyLike) -> Ed25519PublicKey:
    """A pinned public key from configuration: a key object, 32 raw bytes, 64 hex
    characters, or base64 of the 32 bytes."""
    if isinstance(value, Ed25519PublicKey):
        return value
    raw: bytes | None = None
    if isinstance(value, bytes | bytearray):
        raw = bytes(value)
    elif isinstance(value, str):
        text = value.strip()
        try:
            raw = bytes.fromhex(text) if len(text) == 64 else base64.b64decode(text, validate=True)
        except (ValueError, binascii.Error):
            raw = None
    if raw is None or len(raw) != 32:
        raise ParityError("a pinned parity key must be 32 bytes (raw, hex or base64)")
    return Ed25519PublicKey.from_public_bytes(raw)


def _load_private_key(value: PrivateKeyLike) -> Ed25519PrivateKey:
    if isinstance(value, Ed25519PrivateKey):
        return value
    if isinstance(value, bytes | bytearray) and len(value) == 32:
        return Ed25519PrivateKey.from_private_bytes(bytes(value))
    raise ParityError("a parity signing key must be an Ed25519 private key or its 32 bytes")


def public_key_bytes(key: Ed25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def key_id_for(key: Ed25519PublicKey) -> str:
    """The default key id: derived from the public key, so it cannot name another key."""
    return "ed25519:" + hashlib.sha256(public_key_bytes(key)).hexdigest()[:16]


# --------------------------------------------------------------------------- sign / verify


def signing_bytes(record: Mapping[str, Any]) -> bytes:
    """What is signed: canonical JSON of the record without its ``signature`` field."""
    return canonical_json({k: v for k, v in record.items() if k != "signature"})


def sign_record(
    record: Mapping[str, Any], private_key: PrivateKeyLike, key_id: str | None = None
) -> dict[str, Any]:
    """Return a copy of ``record`` with its ``signature`` set. Any signature already
    there is replaced. The result must match the schema, or ParityError is raised.

    This only signs. Whether the record may be signed at all (a live run needs the
    owner's approval and costs money) is the calling tool's job.
    """
    key = _load_private_key(private_key)
    body = {k: copy.deepcopy(v) for k, v in record.items() if k != "signature"}
    sig = key.sign(signing_bytes(body))
    body["signature"] = {
        "key_id": key_id or key_id_for(key.public_key()),
        "ed25519": base64.b64encode(sig).decode(),
    }
    problem = _schema_problem(body)
    if problem is not None:
        raise ParityError(f"record does not match the schema: {problem}")
    return body


def verify_record(
    doc: Any, public_keys: Mapping[str, Ed25519PublicKey]
) -> tuple[VerifiedParityRecord, str | None]:
    """Check schema and signature. Returns the record and, when it is authentic but does
    not make its route eligible, the reason (``None`` means eligible).

    Raises ParityError when the record is not authentic at all.
    """
    bad = _schema_problem(doc)
    if bad is not None:
        raise ParityError(f"schema: {bad}")
    sig = doc["signature"]
    key = public_keys.get(sig["key_id"])
    if key is None:
        raise ParityError("signed by a key that is not pinned")
    try:
        raw_sig = base64.b64decode(sig["ed25519"], validate=True)
    except (ValueError, binascii.Error):
        raise ParityError("signature is not base64") from None
    try:
        key.verify(raw_sig, signing_bytes(doc))
    except InvalidSignature:
        raise ParityError("signature does not verify") from None

    route, run = doc["route"], doc["run"]
    rec = VerifiedParityRecord(
        record_id=doc["record_id"],
        entry_id=doc["entry_id"],
        entry_request_sha256=doc["entry_request_sha256"],
        route_id=route["route_id"],
        verdict=doc["verdict"],
        key_id=sig["key_id"],
        upstream_model=route["upstream_model"],
        supplier_class=route["supplier_class"],
        upstream_host=route["upstream_host"],
        mode=run["mode"],
        started_at=run["started_at"],
    )
    problem = None
    if doc["verdict"] != "pass":
        problem = f"verdict is {doc['verdict']!r}"
    elif doc["test"]["passed"] is not True:
        problem = "verdict is pass but test.passed is false"
    elif run["mode"] != "live":
        problem = "verdict is pass but run.mode is not live"
    elif not str(run.get("approval_ref") or "").strip():
        problem = "verdict is pass but run.approval_ref is missing"
    return rec, problem


# --------------------------------------------------------------------------- paths


def _route_id_parts(route_id: str) -> list[str]:
    """A route id as path segments. Ids may contain ``/``; they may not climb out."""
    if not isinstance(route_id, str) or not route_id or "\\" in route_id or "\x00" in route_id:
        raise ParityError("route id cannot be used as a file name")
    parts = route_id.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ParityError("route id cannot be used as a file name")
    return parts


def record_path(root: str | os.PathLike[str], entry_request_sha256: str, route_id: str) -> Path:
    """Where the record for this pair lives: ``<root>/<hash>/<route_id>.json``."""
    if not _HASH.match(entry_request_sha256 or ""):
        raise ParityError("entry_request_sha256 must be 64 lowercase hex characters")
    parts = _route_id_parts(route_id)
    parts[-1] += ".json"
    return Path(root, entry_request_sha256, *parts)


def write_record(root: str | os.PathLike[str], record: Mapping[str, Any]) -> Path:
    """Write a signed record where the index will look for it (atomic replace)."""
    path = record_path(root, record["entry_request_sha256"], record["route"]["route_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(canonical_json(record) + b"\n")
    os.replace(tmp, path)
    return path


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _started_at_unix(text: str) -> float | None:
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


# --------------------------------------------------------------------------- index


class FileParityIndex:
    """``ParityIndex`` over a directory of signed records.

    ``public_keys`` maps key id to a pinned public key. The directory is re-read when a
    file in it is added, removed or changed; the check runs at most once every
    ``reload_interval_s`` and costs one ``stat`` per file. ``max_age_s`` (off by default)
    expires records by ``run.started_at``, for operators who want a pass to go stale.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        public_keys: Mapping[str, PublicKeyLike],
        *,
        reload_interval_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        max_age_s: float | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._root = Path(root)
        self._keys = {str(k): load_public_key(v) for k, v in public_keys.items()}
        self._interval = float(reload_interval_s)
        self._clock = clock
        self._max_age = max_age_s
        self._now = now
        self._lock = threading.Lock()
        self._stamp: tuple | None = None
        self._checked_at: float | None = None
        self._eligible: dict[tuple[str, str], tuple[VerifiedParityRecord, float | None]] = {}
        self.rejected: dict[str, str] = {}  # relative path -> why it grants nothing
        if not self._keys:
            log.warning("parity: no pinned keys; no route can hold a parity record")

    # ---- ParityIndex

    def eligible(self, entry_request_sha256: str, route_id: str) -> ParityRecord | None:
        """The passing, signature-verified record for this pair, or None."""
        with self._lock:
            self._refresh_locked(force=False)
            hit = self._eligible.get((entry_request_sha256, route_id))
            if hit is None:
                return None
            rec, started = hit
            if self._max_age is not None and (
                started is None or self._now() - started > self._max_age
            ):
                return None
            return rec

    # ---- loading

    def reload(self) -> None:
        """Re-read the directory now, whatever the interval says."""
        with self._lock:
            self._refresh_locked(force=True)

    def __len__(self) -> int:
        with self._lock:
            self._refresh_locked(force=False)
            return len(self._eligible)

    def _refresh_locked(self, *, force: bool) -> None:
        t = self._clock()
        if (
            not force
            and self._checked_at is not None
            and self._interval > 0
            and t - self._checked_at < self._interval
        ):
            return
        self._checked_at = t
        files = self._scan()
        stamp = tuple(sorted((rel, st) for rel, (_, st) in files.items()))
        if stamp == self._stamp and not force:
            return
        eligible: dict[tuple[str, str], tuple[VerifiedParityRecord, float | None]] = {}
        rejected: dict[str, str] = {}
        for rel, (path, _) in sorted(files.items()):
            try:
                rec = self._load_one(rel, path)
            except ParityError as e:
                rejected[rel] = str(e)
                continue
            eligible[(rec.entry_request_sha256, rec.route_id)] = (
                rec,
                _started_at_unix(rec.started_at),
            )
        for rel, why in rejected.items():
            if self.rejected.get(rel) != why:
                log.warning("parity: %s grants nothing: %s", rel, why)
        self._eligible, self.rejected, self._stamp = eligible, rejected, stamp

    def _scan(self) -> dict[str, tuple[Path, tuple[int, int, int]]]:
        """Every ``*.json`` under a hash directory, with what ``stat`` says about it."""
        out: dict[str, tuple[Path, tuple[int, int, int]]] = {}
        try:
            tops = sorted(os.scandir(self._root), key=lambda e: e.name)
        except OSError:
            return out  # no directory yet: nothing is eligible
        for top in tops:
            if not _HASH.match(top.name) or not top.is_dir(follow_symlinks=False):
                continue
            for dirpath, _dirs, names in os.walk(top.path, followlinks=False):
                for name in names:
                    if not name.endswith(".json"):
                        continue
                    path = Path(dirpath, name)
                    try:
                        st = path.stat()
                    except OSError:
                        continue
                    rel = path.relative_to(self._root).as_posix()
                    out[rel] = (path, (st.st_mtime_ns, st.st_size, st.st_ino))
        return out

    def _load_one(self, rel: str, path: Path) -> VerifiedParityRecord:
        try:
            with open(path, "rb") as f:
                raw = f.read(MAX_RECORD_BYTES + 1)
        except OSError:
            raise ParityError("cannot be read") from None
        if len(raw) > MAX_RECORD_BYTES:
            raise ParityError("too large to be a parity record")
        try:
            doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            raise ParityError("not JSON") from None
        rec, problem = verify_record(doc, self._keys)
        try:
            expected = record_path(self._root, rec.entry_request_sha256, rec.route_id)
        except ParityError:
            raise ParityError("its route id cannot be a file name") from None
        if expected.relative_to(self._root).as_posix() != rel:
            # A real record copied to another hash directory or renamed to another route.
            raise ParityError("is not at the path its content names")
        if problem is not None:
            raise ParityError(problem)
        if self._max_age is not None and _started_at_unix(rec.started_at) is None:
            raise ParityError("run.started_at is not a timestamp and records expire here")
        return rec
