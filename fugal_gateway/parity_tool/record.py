"""Turning a finished run into a signed parity record on disk.

The record follows ``schemas/parity_record.schema.json`` and is signed and written with the
helpers in ``selection/parity.py`` (``sign_record``, ``write_record``), so the gateway's
loader reads exactly what this writes. ``verdict`` is ``pass`` or ``fail`` for a live run
and ALWAYS ``mock`` for a mock run, whatever the statistic says.

Failures per arm have no field of their own in the schema (an arm is correct / n /
tokens / cost, and nothing else is allowed), so they are written into ``test.statistic``
as ``failed_pinned=<n> failed_candidate=<n>``. The results file's sha256 goes into
``run.artifacts_sha256``, so the per-question answers behind a record can be re-graded.

The signing key is read from a FILE. Its bytes never reach a log, an exception message or
the record; only the derived public key id does.
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from ulid import ULID

from fugal_gateway import __version__
from fugal_gateway.selection.parity import (
    ParityError,
    key_id_for,
    sign_record,
    verify_record,
    write_record,
)

from .inputs import CandidateRoute, RouterEntry
from .questions import QuestionSet
from .runner import Mode, RunOptions, RunOutcome

log = logging.getLogger("fugal_gateway.parity_tool")

SCHEMA_ID = "fugal.parity/1"
TOOL_VERSION = f"fugal-gateway/{__version__} parity_run/1"
MAX_KEY_FILE_BYTES = 16 * 1024


def new_record_id() -> str:
    return f"parity-{ULID()}"


def now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def load_signing_key(path: str | os.PathLike[str]) -> Ed25519PrivateKey:
    """An Ed25519 private key from a file: 32 raw bytes, 64 hex characters, base64 of the
    32 bytes, or an unencrypted PKCS#8 PEM. Errors never quote the file's content."""
    p = Path(path)
    try:
        st = p.stat()
        if st.st_size > MAX_KEY_FILE_BYTES:
            raise ParityError("signing key file is too large to be a key")
        raw = p.read_bytes()
    except OSError:
        raise ParityError("signing key file cannot be read") from None
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        log.warning("signing key file is readable by group or others; chmod 600 it")
    if len(raw) == 32:
        return Ed25519PrivateKey.from_private_bytes(raw)
    text = raw.strip()
    if text.startswith(b"-----BEGIN"):
        try:
            key = serialization.load_pem_private_key(text, password=None)
        except (ValueError, TypeError):
            raise ParityError("signing key file is not an unencrypted PEM private key") from None
        if not isinstance(key, Ed25519PrivateKey):
            raise ParityError("signing key file holds a key that is not Ed25519")
        return key
    seed: bytes | None = None
    try:
        if len(text) == 64:
            seed = bytes.fromhex(text.decode("ascii"))
        else:
            seed = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        seed = None
    if seed is None or len(seed) != 32:
        raise ParityError(
            "signing key file must hold an Ed25519 key: 32 raw bytes, hex, base64 or PEM"
        )
    return Ed25519PrivateKey.from_private_bytes(seed)


def build_record(
    *,
    outcome: RunOutcome,
    entry: RouterEntry,
    candidate: CandidateRoute,
    questions: QuestionSet,
    options: RunOptions,
    started_at: str,
    record_id: str | None = None,
) -> dict[str, Any]:
    """The unsigned record for a finished run."""
    live = options.mode is Mode.LIVE
    route: dict[str, Any] = {
        "route_id": candidate.route.route_id,
        "supplier_class": candidate.route.cls.value,
        "upstream_host": candidate.upstream_host,
        "upstream_model": candidate.route.upstream_model,
    }
    if candidate.transform_id is not None:
        route["transform_id"] = candidate.transform_id
    if candidate.transform_version is not None:
        route["transform_version"] = candidate.transform_version
    statistic = (
        f"{outcome.test.text()} failed_pinned={outcome.pinned.failed} "
        f"failed_candidate={outcome.candidate.failed}"
    )
    if candidate.relay is not None:
        # The relay allowlist the run assumed (from the candidate file, not read from the
        # gateway): written down so a mismatch with the gateway's is visible afterwards.
        allow = sorted(str(a) for a in candidate.relay.get("extra_allowlist", ()))
        statistic += f" relay_allowlist={','.join(allow) or '-'}"
    run: dict[str, Any] = {
        "started_at": started_at,
        "tool_version": TOOL_VERSION,
        "mode": options.mode.value,
        "artifacts_sha256": [outcome.results_sha256],
        "paid_pico": outcome.spent_pico if live else 0,
    }
    if live:
        run["approval_ref"] = str(options.approval_ref).strip()
    doc: dict[str, Any] = {
        "schema": SCHEMA_ID,
        "record_id": record_id or new_record_id(),
        "entry_id": entry.entry_id,
        "entry_request_sha256": entry.request_sha256,
        "route": route,
        "sample": {
            "set_id": questions.set_id,
            "set_sha256": questions.sha256,
            "n": outcome.test.n,
            "grader_id": questions.grader_id,
        },
        "pinned": outcome.pinned.as_record_arm(),
        "candidate": outcome.candidate.as_record_arm(),
        "test": {
            "kind": "tost",
            "margin_bp": options.margin_bp,
            "alpha_bp": options.alpha_bp,
            "statistic": statistic,
            "passed": outcome.test.passed,
        },
        "run": run,
        "verdict": ("pass" if outcome.test.passed else "fail") if live else "mock",
    }
    if entry.menu_hash is not None:
        doc["menu_hash_at_run"] = entry.menu_hash
    if entry.protocol is not None:
        doc["protocol"] = entry.protocol
    return doc


def sign_and_write(
    doc: dict[str, Any],
    key: Ed25519PrivateKey,
    out_root: str | os.PathLike[str],
    key_id: str | None = None,
) -> tuple[dict[str, Any], Path]:
    """Sign, check the signature verifies under the same key, and write the record to
    ``<out_root>/<entry_request_sha256>/<route_id>.json``."""
    kid = key_id or key_id_for(key.public_key())
    signed = sign_record(doc, key, kid)
    verify_record(signed, {kid: key.public_key()})  # raises if it would not load
    return signed, write_record(out_root, signed)
