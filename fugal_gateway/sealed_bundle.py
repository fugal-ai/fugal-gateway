"""The sealed bundle: the ONE field list for the gateway's secrets, and its reader.

docs/SEALED_GATEWAY_DESIGN.md section 4. In the sealed TDX VM nobody can write ``/etc``
files or set environment variables: the compose allows no outside variable
(``allowed_envs: []``). The secrets arrive over the sealed channel the miners' relay uses
(``fugal_gateway/attest/provision.py``, the ``attest`` container's port 8444): the operator's
tool checks the VM's quote, then seals the bundle to a key that exists only inside the VM.

ONE WRITER, ONE READER, ONE LIST:

- ``ALLOWED_FIELDS`` below is the whole security boundary. The provisioning port checks a
  push with ``validate`` (this module) before it writes anything; the processes that read
  the bundle check it again with the same function. The operator's tool
  (``verify/gateway_push.py``) keeps a copy, held equal to this one by a test.
- The writer is ``provision.SecretStore``, only. It writes the checked bundle, whole, to
  ``<secrets dir>/bundle.json`` on a tmpfs shared with ``gateway`` and ``control``
  (``FUGAL_GATEWAY_SEALED_BUNDLE`` names that file), and keeps a copy on the encrypted data
  disk. After a restart it is the attest service that reads the disk copy back and rewrites
  the memory copy; ``serve`` and ``control`` only ever read the memory copy.
- The reader is ``read_bundle`` / ``wait_for_bundle`` here.

WHAT MAY CROSS:

    supabase_service_key required. The ledger's service-role key -> FUGAL_SUPABASE_SERVICE_KEY
    operator_token       required. Opens the operator view (opsview.py); only its sha256 is
                         kept. At least 32 characters.
    supplier_keys        {supplier id: key}: venice, saygm, and "openrouter" for the router's
                         pinned call. Only ids of the baked supplier list (baked.py). Held in
                         memory; a supplier reads its own key at call time
                         (suppliers/base.py read_key).
    ledger_signing_key   the epoch ledger's ed25519 key (PEM, or 64 hex characters); held in
                         memory (control.build_signer)
    wallet_link_secret   signs wallet-link challenges -> FUGAL_WALLET_LINK_SECRET
    acme_dns_token       the DNS token for the TLS front's certificate (DNS-01). The gateway
                         processes never read it; the attest service also writes it alone to
                         ``<secrets dir>/acme_dns_token`` for the ``tls`` container's lego.

The Supabase anon key is public, so it is in the measured compose, not here.

WHAT CAN NEVER CROSS: a host, a URL, a path, a price, a flag, or anything that says where
a request goes or how it is billed. Settings that are not secret are in the compose, so
they are measured. A field this list does not name is a refusal, not an ignored extra, and
``tests/app/test_sealed_bundle.py`` reads ``ALLOWED_FIELDS`` out of this file's source, so
adding one is a failing test and a review. A refusal names the field and the rule, never a
value: the likeliest bad value is a secret in the wrong place.

The environment secrets are put into the process's own environment mapping before any
configuration is read, so every reader works unchanged; the environment must not already
set them (a secret comes from one place). Supplier keys, the ledger key and the operator
token never go into the environment or a file: they stay in this module's memory.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import stat
import time
from collections.abc import Callable, Collection, Iterable, Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("fugal_gateway.sealed")

# The complete set of fields a bundle may hold. The test named above reads this literal
# from the AST; verify/gateway_push.py holds a copy that a test keeps equal.
ALLOWED_FIELDS = frozenset(
    {
        "supabase_service_key",
        "operator_token",
        "supplier_keys",
        "ledger_signing_key",
        "wallet_link_secret",
        "acme_dns_token",
    }
)
REQUIRED_FIELDS = frozenset({"supabase_service_key", "operator_token"})

# The file names the attest service writes in the secrets directory (provision.py).
BUNDLE_FILE = "bundle.json"
ACME_TOKEN_FILE = "acme_dns_token"

# Bundle field -> the environment variable its value is given to.
ENV_FIELDS: Mapping[str, str] = {
    "supabase_service_key": "FUGAL_SUPABASE_SERVICE_KEY",
    "wallet_link_secret": "FUGAL_WALLET_LINK_SECRET",
}
# Variables a sealed process must not take from its environment: each is either given by
# the bundle or has no place in the sealed box (the supplier and S3 keys).
FORBIDDEN_ENV = (
    *ENV_FIELDS.values(),
    "FUGAL_API_KEY",
    "OPENROUTER_API_KEY",
    "FUGU_API_KEY",
    "FUGU_SUPABASE_SERVICE_KEY",
    "FUGAL_GATEWAY_LEDGER_KEY_FILE",
    "FUGAL_GATEWAY_LEDGER_S3_ACCESS_KEY_ID",
    "FUGAL_GATEWAY_LEDGER_S3_SECRET_ACCESS_KEY",
)

MAX_BUNDLE_BYTES = 64 << 10
MAX_SUPPLIERS = 32
# A key or token: printable ASCII with no space, as a credential header carries it.
_TOKEN = re.compile(r"[\x21-\x7e]{8,4096}")
_KEY_TEXT = re.compile(r"[\x20-\x7e\n]{16,8192}")
SUPPLIER_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_OPERATOR_TOKEN_MIN = 32  # characters: at least 128 bits as hex
MEMORY_FILESYSTEMS = ("tmpfs", "ramfs")
_TOKEN_FIELDS = ("supabase_service_key", "operator_token", "wallet_link_secret", "acme_dns_token")


class BundleError(ValueError):
    """A bundle that must not be used. The message never holds any part of a value."""


@dataclass(frozen=True)
class SealedSecrets:
    """A checked bundle. ``repr`` shows field names only."""

    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    supplier_keys: Mapping[str, str] = field(default_factory=dict, repr=False)
    ledger_signing_key: str = field(default="", repr=False)
    operator_token_sha256: str = ""
    acme_dns_token_present: bool = False
    source: str = ""  # the file it was read from ("" when checked in memory)

    def values(self) -> tuple[str, ...]:
        """Every secret value, for the log redaction filter (opsview.Redactor)."""
        return tuple(
            v
            for v in (*self.env.values(), *self.supplier_keys.values(), self.ledger_signing_key)
            if v
        )

    def describe(self) -> str:
        """A line for the start-up output: field names and supplier ids, never a value."""
        parts = [f"from {self.source}" if self.source else "loaded"]
        parts.append("env " + (", ".join(sorted(self.env)) or "none"))
        parts.append("supplier keys " + (", ".join(sorted(self.supplier_keys)) or "none"))
        parts.append("ledger key " + ("yes" if self.ledger_signing_key else "no"))
        parts.append("operator token " + ("yes" if self.operator_token_sha256 else "no"))
        return "; ".join(parts)


# --------------------------------------------------------------------------- the check


def _no_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise BundleError("a field is sent twice")
        seen[key] = value
    return seen


def _token(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise BundleError(
            f"{name} must be 8 to 4096 printable characters with no spaces or line breaks"
        )
    return value


def check(doc: Any, supplier_ids: Collection[str] | None = None) -> dict[str, Any]:
    """Accept exactly the allowed fields, each well formed; refuse the rest. Returns the
    bundle as it may be stored (a plain dict of the allowed fields).

    ``supplier_ids``: the supplier ids of the baked list (``baked.py``); ``supplier_keys``
    may name no other. None (outside the sealed box only): any well-formed id."""
    if not isinstance(doc, dict):
        raise BundleError(f"the bundle must be a JSON object, got {type(doc).__name__}")
    unknown = set(doc) - ALLOWED_FIELDS
    if unknown:
        # A field name is not a secret, but a value pasted where a name belongs could be:
        # names are cut short.
        raise BundleError(
            f"refusing unknown field(s): {sorted(str(k)[:40] for k in unknown)}. "
            f"Allowed: {sorted(ALLOWED_FIELDS)}"
        )
    missing = REQUIRED_FIELDS - set(doc)
    if missing:
        raise BundleError(f"missing field(s): {sorted(missing)}")
    out: dict[str, Any] = {name: _token(name, doc[name]) for name in _TOKEN_FIELDS if name in doc}
    if len(out["operator_token"]) < _OPERATOR_TOKEN_MIN:
        raise BundleError(f"operator_token must be at least {_OPERATOR_TOKEN_MIN} characters")
    if "supplier_keys" in doc:
        keys = doc["supplier_keys"]
        if not isinstance(keys, dict) or not 1 <= len(keys) <= MAX_SUPPLIERS:
            raise BundleError(
                f"supplier_keys must be an object of 1 to {MAX_SUPPLIERS} supplier ids to keys"
            )
        allowed = None if supplier_ids is None else set(supplier_ids)
        for sid, value in keys.items():
            # The id is not echoed: it may be a key pasted in the wrong place.
            if not isinstance(sid, str) or not SUPPLIER_ID.fullmatch(sid):
                raise BundleError(
                    "supplier_keys names a supplier id that is not one (a-z, 0-9, -, _)"
                )
            if allowed is not None and sid not in allowed:
                raise BundleError(
                    "supplier_keys names a supplier the baked supplier list does not have; "
                    f"it has {sorted(allowed)}"
                )
            _token(f"supplier_keys[{sid}]", value)
        out["supplier_keys"] = dict(keys)
    if "ledger_signing_key" in doc:
        ledger = doc["ledger_signing_key"]
        if not isinstance(ledger, str) or not _KEY_TEXT.fullmatch(ledger):
            raise BundleError("ledger_signing_key must be the key file's text (PEM or 64 hex)")
        from fugal_gateway.finalizer.sign import ArtifactSigner, SigningKeyError

        try:
            ArtifactSigner.from_bytes(ledger.encode())
        except SigningKeyError:
            raise BundleError("ledger_signing_key is not an ed25519 private key") from None
        out["ledger_signing_key"] = ledger
    values = [v for k, v in out.items() if k != "supplier_keys"]
    values += list(out.get("supplier_keys", {}).values())
    if len(set(values)) != len(values):
        raise BundleError("two fields hold the same secret: each key is used for one thing")
    return out


def validate(doc: Any, *, baked_suppliers: Iterable[str] | None = None) -> SealedSecrets:
    """``check``, as the secrets a process uses."""
    b = check(doc, None if baked_suppliers is None else set(baked_suppliers))
    return SealedSecrets(
        env={var: b[name] for name, var in ENV_FIELDS.items() if name in b},
        supplier_keys=dict(b.get("supplier_keys", {})),
        ledger_signing_key=b.get("ledger_signing_key", ""),
        operator_token_sha256=hashlib.sha256(b["operator_token"].encode()).hexdigest(),
        acme_dns_token_present="acme_dns_token" in b,
    )


def loads(data: bytes) -> Any:
    """The JSON of a bundle, refusing a field sent twice. BundleError, never a value."""
    if len(data) > MAX_BUNDLE_BYTES:
        raise BundleError(f"the bundle is larger than {MAX_BUNDLE_BYTES} bytes")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_no_repeated_keys)
    except BundleError:
        raise
    except (UnicodeDecodeError, ValueError):
        raise BundleError("the bundle is not JSON") from None


def dumps(bundle: Mapping[str, Any]) -> bytes:
    """The bytes the writer stores: canonical JSON of a checked bundle."""
    return json.dumps(dict(bundle), sort_keys=True, separators=(",", ":")).encode()


def parse(data: bytes, *, baked_suppliers: Iterable[str] | None = None) -> SealedSecrets:
    return validate(loads(data), baked_suppliers=baked_suppliers)


# --------------------------------------------------------------------------- the file


def read_file(path: str) -> bytes | None:
    """The bytes of the bundle file at ``path``; None when it does not exist. Refused: a
    symlink, anything but a regular file, a file another user could read, a large file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise BundleError(f"{path} is a symlink") from None
        raise BundleError(f"{path} cannot be read ({type(e).__name__})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BundleError(f"{path} is not a regular file")
        if st.st_mode & 0o077:
            raise BundleError(f"{path} is readable by others (mode {st.st_mode & 0o777:o})")
        if st.st_size > MAX_BUNDLE_BYTES:
            raise BundleError(f"{path} is larger than {MAX_BUNDLE_BYTES} bytes")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(MAX_BUNDLE_BYTES + 1)
    finally:
        os.close(fd)


def memory_problem(path: str, fstype: Callable[[Path], str | None] | None = None) -> str | None:
    """Why ``path`` is not on a memory filesystem, or None. The memory copy must never
    reach a disk (``cli.filesystem_type``)."""
    if fstype is None:
        from fugal_gateway.cli import filesystem_type as fstype
    kind = fstype(Path(path).expanduser().resolve().parent)
    if kind is None or kind.lower() not in MEMORY_FILESYSTEMS:
        return (
            f"FUGAL_GATEWAY_SEALED_BUNDLE's directory is on {kind or 'an unknown'} filesystem; "
            "the memory copy must be on tmpfs (a compose tmpfs volume), never a disk"
        )
    return None


def read_bundle(path: str, *, baked_suppliers: Iterable[str] | None = None) -> SealedSecrets | None:
    """The bundle the attest service wrote at ``path``; None when it is not there yet."""
    data = read_file(path)
    if data is None:
        return None
    s = parse(data, baked_suppliers=baked_suppliers)
    return SealedSecrets(
        env=s.env,
        supplier_keys=s.supplier_keys,
        ledger_signing_key=s.ledger_signing_key,
        operator_token_sha256=s.operator_token_sha256,
        acme_dns_token_present=s.acme_dns_token_present,
        source=path,
    )


def wait_for_bundle(
    path: str,
    *,
    wait_s: float = 0.0,
    baked_suppliers: Iterable[str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    poll_s: float = 2.0,
) -> SealedSecrets:
    """``read_bundle``, waiting up to ``wait_s`` seconds for it to appear (the push comes
    after boot; after a restart the attest service restores it from the disk copy within
    seconds). A bundle that is there but bad is refused at once, not waited out."""
    deadline = clock() + max(0.0, wait_s)
    next_note = clock()
    while True:
        s = read_bundle(path, baked_suppliers=baked_suppliers)
        if s is not None:
            return s
        now = clock()
        if now >= deadline:
            raise BundleError(
                "no sealed bundle at FUGAL_GATEWAY_SEALED_BUNDLE"
                + (f" after {wait_s:.0f} s" if wait_s > 0 else "")
                + ": push the secrets first (the attest service's provisioning port)"
            )
        if now >= next_note:
            log.info("waiting for the sealed bundle (the operator's push)")
            next_note = now + 60.0
        sleep(min(poll_s, max(0.0, deadline - now)))


# --------------------------------------------------------------------------- the process

_ACTIVE: SealedSecrets | None = None


def install(secrets: SealedSecrets, env: MutableMapping[str, str]) -> None:
    """Make ``secrets`` this process's: the environment secrets into ``env`` (which must
    not already hold any of ``FORBIDDEN_ENV``), the rest into this module's memory."""
    global _ACTIVE
    clash = [name for name in FORBIDDEN_ENV if (env.get(name) or "").strip()]
    if clash:
        raise BundleError(
            f"the environment sets {', '.join(clash)}: with the sealed bundle every secret "
            "comes from the bundle, and these have no other place in a sealed box"
        )
    for var, value in secrets.env.items():
        env[var] = value
    _ACTIVE = secrets


def uninstall() -> None:
    """For tests: forget the bundle."""
    global _ACTIVE
    _ACTIVE = None


def active() -> SealedSecrets | None:
    return _ACTIVE


def supplier_key(supplier_id: str) -> str | None:
    """The supplier's key from the bundle: None when no bundle is installed (read the key
    file or variable, as before), "" when one is and it holds no key for this supplier."""
    if _ACTIVE is None:
        return None
    return _ACTIVE.supplier_keys.get(supplier_id, "")


def ledger_signing_key() -> str | None:
    """The ledger key's text from the bundle; None when no bundle is installed."""
    if _ACTIVE is None:
        return None
    return _ACTIVE.ledger_signing_key


def operator_token_sha256() -> str:
    return "" if _ACTIVE is None else _ACTIVE.operator_token_sha256


__all__ = [
    "ALLOWED_FIELDS",
    "BundleError",
    "ENV_FIELDS",
    "FORBIDDEN_ENV",
    "ACME_TOKEN_FILE",
    "BUNDLE_FILE",
    "REQUIRED_FIELDS",
    "SealedSecrets",
    "active",
    "install",
    "ledger_signing_key",
    "memory_problem",
    "operator_token_sha256",
    "parse",
    "read_bundle",
    "supplier_key",
    "check",
    "dumps",
    "loads",
    "uninstall",
    "validate",
    "wait_for_bundle",
]
