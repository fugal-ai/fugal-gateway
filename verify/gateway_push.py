#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["cryptography>=42", "dcap-qvl==0.6.3"]
# ///
"""The operator's tool: check a sealed gateway TD, then push its secrets, sealed to it.

    fugal-gateway-push --address http://<td address>:8444 --secrets ~/gateway-secrets.json \\
        --approved <base>:<compose hash> --instance-id <hex> [--dry-run]

Run from the machine the provisioning port is firewalled to. The order is the security
property (adapted from fugal-subnet ``fugal_subnet/tee/provision.py push``, MIT; NOTICE):

1. The secrets file is read and checked against the closed field list before anything is
   contacted. It must be mode 0600 (no group or other bits).
2. ``POST /provision/attest`` with a fresh 32-byte nonce returns the TD's attestation and
   the X25519 key it made at start.
3. The same hardware checks the public verifier runs (``verify_gateway.quote_checks``):
   Google's TPM half, the quote's report_data equal to
   ``SHA-512("fugal-gateway-provision/1" || sha256(that key) || our nonce)``, not a debug
   TD, Intel's DCAP signature with TCB status UpToDate (``--allow-tcb-status`` widens it),
   and the RTMR3 event log replayed to the quote. Every one must pass.
4. Only then are the log's payloads read: ``<base>:<compose hash>`` must be on
   ``--approved``, and the instance id must be ``--instance-id``, the instance we booted. The
   second check is what stops a correctly imaged TD that someone else started from being
   handed our keys.
5. The bundle is sealed to the attested key (X25519, HKDF-SHA256 salted with the nonce,
   ChaCha20-Poly1305 with the nonce as associated data) and posted once.

It prints field NAMES and check lines, never a value. ``--dry-run`` stops after step 4.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import stat
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from typing import Any

import verify_gateway as vg

# Held equal to fugal_gateway.sealed_bundle.ALLOWED_FIELDS / REQUIRED_FIELDS (the one list
# the TD checks) by tests/attest/test_sealed_provision.py: the TD refuses anything else
# anyway. The OpenRouter key goes in supplier_keys as "openrouter".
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

ATTEST_PATH = "/provision/attest"
PUSH_PATH = "/provision"
STATUS_PATH = "/provision/status"
_HKDF_INFO = b"fugal-gateway-provision-v1/key"
_HEX64 = re.compile(r"[0-9a-f]{64}")
MAX_ANSWER_BYTES = 4 * 1024 * 1024


class PushError(RuntimeError):
    """The push was refused here. Never carries a secret."""


def parse_approved(entries: Iterable[str]) -> set[tuple[str, str]]:
    """``<base>:<compose hash>``, 64 hex characters each. A bare base is refused: it would
    approve any application on that image."""
    out = set()
    for raw in entries:
        base, sep, compose = str(raw).strip().lower().partition(":")
        if not sep or not _HEX64.fullmatch(base) or not _HEX64.fullmatch(compose):
            raise PushError(
                f"--approved {str(raw)[:20]}...: must be <base>:<compose hash>, 64 hex each"
            )
        out.add((base, compose))
    if not out:
        raise PushError("give at least one --approved <base>:<compose hash>")
    return out


def check_bundle(payload: Any) -> list[str]:
    """The field-list check, before anything is contacted. Returns the field names."""
    if not isinstance(payload, dict):
        raise PushError("the secrets file must hold a JSON object")
    unknown = set(payload) - ALLOWED_FIELDS
    if unknown:
        raise PushError(
            f"unknown field(s) {sorted(str(k)[:40] for k in unknown)}; "
            f"allowed: {sorted(ALLOWED_FIELDS)}"
        )
    missing = REQUIRED_FIELDS - set(payload)
    if missing:
        raise PushError(f"missing field(s): {sorted(missing)}")
    return sorted(payload)


def read_secrets(path: str) -> dict[str, Any]:
    try:
        with open(path, "rb") as f:
            mode = os.fstat(f.fileno()).st_mode
            data = f.read(1024 * 1024)
    except OSError as e:
        raise PushError(f"cannot read {path}: {type(e).__name__}") from None
    if os.name == "posix" and stat.S_IMODE(mode) & 0o077:
        raise PushError(f"{path} is readable by group or others; chmod 600 it first")
    try:
        payload = json.loads(data)
    except ValueError:
        raise PushError(f"{path} is not JSON") from None
    finally:
        del data
    check_bundle(payload)
    return payload


def seal(payload: dict, td_pubkey: bytes, nonce_hex: str) -> dict[str, str]:
    """Encrypt `payload` to the TD's attested X25519 key. The envelope holds nothing
    secret: our ephemeral public key, the AEAD nonce, the ciphertext, the nonce."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import x25519
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    nonce = bytes.fromhex(nonce_hex)
    if len(nonce) != 32:
        raise PushError("a provisioning nonce is 32 bytes")
    eph = x25519.X25519PrivateKey.generate()
    shared = eph.exchange(x25519.X25519PublicKey.from_public_bytes(td_pubkey))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=nonce, info=_HKDF_INFO).derive(shared)
    iv = secrets.token_bytes(12)
    ct = ChaCha20Poly1305(key).encrypt(iv, json.dumps(payload).encode(), nonce)
    return {
        "nonce": nonce_hex,
        "epk": eph.public_key().public_bytes_raw().hex(),
        "iv": iv.hex(),
        "ct": ct.hex(),
    }


Post = Callable[[str, dict], dict]


def http_post(address: str, timeout: float) -> Post:
    if not re.match(r"https?://", address):
        raise PushError("--address must be http://<host>:<port> or https://...")

    def post(path: str, body: dict) -> dict:
        req = urllib.request.Request(
            address.rstrip("/") + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - http(s) only
                raw = r.read(MAX_ANSWER_BYTES + 1)
        except urllib.error.HTTPError as e:
            detail = e.read(500).decode("utf-8", "replace")
            raise PushError(f"{path} answered HTTP {e.code}: {detail}") from None
        except OSError as e:
            raise PushError(f"cannot reach {address}{path}: {e}") from None
        if len(raw) > MAX_ANSWER_BYTES:
            raise PushError(f"{path} answered with too much")
        try:
            return json.loads(raw)
        except ValueError:
            raise PushError(f"{path} did not answer JSON") from None

    return post


def check_td(
    answer: Any,
    nonce_hex: str,
    *,
    approved: set[tuple[str, str]],
    instance_id: str,
    opts: vg.Options,
    allow_mock: bool = False,
    say: Callable[[str], None] = print,
) -> bytes:
    """Steps 3 and 4. Returns the X25519 key to seal to, or raises PushError."""
    if not isinstance(answer, dict):
        raise PushError("the TD's answer is not an object")
    try:
        pubkey = bytes.fromhex(answer.get("pubkey", ""))
        blob = bytes.fromhex(answer.get("attestation", ""))
    except (ValueError, TypeError):
        raise PushError("the TD's answer is not hex") from None
    if len(pubkey) != 32 or not blob:
        raise PushError("the TD's answer has no X25519 key or no attestation; refusing")
    expected = vg.provision_report_data(pubkey, bytes.fromhex(nonce_hex))

    if answer.get("mock") is True:
        if not allow_mock:
            raise PushError("the TD says it is a MOCK; refusing (rehearsals: --allow-mock)")
        quote = vg.parse_quote(vg.decode_dstack(blob)["quote"])
        if quote.report_data != expected.hex():
            raise PushError("the mock quote does not bind our nonce and the TD's key")
        say("WARN  mock           a MOCK TD: binding checked, hardware checks skipped")
        return pubkey

    checks, facts = vg.quote_checks(blob, expected, opts)
    for c in checks:
        say(c.line())
    failed = [c.name for c in checks if c.status != vg.PASS]
    if failed:
        raise PushError(f"refusing: check(s) {', '.join(failed)} did not pass")
    # Only now, with the log authenticated, are its payloads read.
    if (facts.base, facts.compose_hash) not in approved:
        raise PushError(
            f"refusing: the TD runs base {facts.base[:16]}... compose "
            f"{facts.compose_hash[:16]}..., which is not on --approved"
        )
    say(f"PASS  approved       base {facts.base[:16]}... compose {facts.compose_hash[:16]}...")
    if facts.instance_id != instance_id.lower():
        raise PushError(
            f"refusing: the TD is instance {facts.instance_id[:16] or '(none)'}..., not the one "
            "we booted. A correctly imaged TD someone else started must not get our keys."
        )
    say(f"PASS  instance       {facts.instance_id}")
    return pubkey


def inspect(post: Post, *, opts: vg.Options, say: Callable[[str], None] = print) -> Any:
    """Run the hardware checks on a fresh quote and print what the TD says it runs (base,
    compose hash, instance id). Pushes nothing. For "measure before you publish": compare
    the instance id with the one the VM's serial console printed at boot, and the compose
    hash with the release's frozen file, before putting them on --approved."""
    nonce = secrets.token_hex(32)
    answer = post(ATTEST_PATH, {"nonce": nonce})
    if not isinstance(answer, dict) or answer.get("mock") is True:
        raise PushError("the TD gave no answer to inspect, or says it is a MOCK")
    try:
        pubkey = bytes.fromhex(answer.get("pubkey", ""))
        blob = bytes.fromhex(answer.get("attestation", ""))
    except (ValueError, TypeError):
        raise PushError("the TD's answer is not hex") from None
    checks, facts = vg.quote_checks(
        blob, vg.provision_report_data(pubkey, bytes.fromhex(nonce)), opts
    )
    for c in checks:
        say(c.line())
    if any(c.status != vg.PASS for c in checks):
        raise PushError("a hardware check did not pass: nothing this TD says can be trusted")
    say(f"base          {facts.base}")
    say(f"compose hash  {facts.compose_hash}")
    say(f"instance id   {facts.instance_id}")
    say(f"quote version {facts.quote_version}")
    if facts.quote_version != 4:
        say(
            "WARN  quote v5     a TD of release gateway-tdx-v2026.12.17b or older reads only "
            "v4 quotes: it cannot hand its state to this TD, or take it back from it"
        )
    say(f"approved      {facts.base}:{facts.compose_hash}")
    return facts


def push(
    post: Post,
    payload: dict,
    *,
    approved: set[tuple[str, str]],
    instance_id: str,
    opts: vg.Options,
    allow_mock: bool = False,
    dry_run: bool = False,
    say: Callable[[str], None] = print,
) -> list[str]:
    names = check_bundle(payload)
    if not allow_mock and not re.fullmatch(r"[0-9a-f]{2,128}", instance_id.lower()):
        raise PushError("--instance-id must be the hex instance id of the TD you booted")
    nonce = secrets.token_hex(32)
    answer = post(ATTEST_PATH, {"nonce": nonce})
    pubkey = check_td(
        answer,
        nonce,
        approved=approved,
        instance_id=instance_id,
        opts=opts,
        allow_mock=allow_mock,
        say=say,
    )
    if dry_run:
        say(f"dry run: would push fields {', '.join(names)}")
        return names
    result = post(PUSH_PATH, seal(payload, pubkey, nonce))
    if not isinstance(result, dict) or result.get("provisioned") is not True:
        raise PushError("the TD did not confirm the push")
    say(f"pushed fields: {', '.join(names)} (sealed to the attested key)")
    return names


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="fugal-gateway-push", description=__doc__.split("\n")[0])
    p.add_argument("--address", required=True, help="http://<td address>:8444")
    p.add_argument("--secrets", help="the JSON bundle, mode 0600 (not needed with --status)")
    p.add_argument("--approved", action="append", default=[], help="<base>:<compose hash>")
    p.add_argument("--instance-id", default="", help="the instance id of the TD you booted")
    p.add_argument("--allow-tcb-status", action="append", default=[], metavar="STATUS")
    p.add_argument("--pccs-url", default=vg.INTEL_PCS_URL)
    p.add_argument("--allow-mock", action="store_true", help="rehearsals against a mock TD")
    p.add_argument("--dry-run", action="store_true", help="check the TD, push nothing")
    p.add_argument("--status", action="store_true", help="only ask whether it is provisioned")
    p.add_argument(
        "--inspect",
        action="store_true",
        help="check the quote and print base, compose hash and instance id; push nothing",
    )
    p.add_argument("--timeout", type=float, default=30.0)
    args = p.parse_args(argv)
    try:
        if args.status:
            req = urllib.request.Request(args.address.rstrip("/") + STATUS_PATH)
            with urllib.request.urlopen(req, timeout=args.timeout) as r:  # noqa: S310
                print(r.read(4096).decode("utf-8", "replace"))
            return 0
        opts = vg.Options(
            pccs_url=args.pccs_url,
            tcb_ok=frozenset({"UpToDate", *args.allow_tcb_status}),
            timeout=args.timeout,
        )
        if args.inspect:
            inspect(http_post(args.address, args.timeout), opts=opts)
            return 0
        if not args.secrets:
            raise PushError("--secrets is required")
        payload = read_secrets(args.secrets)
        approved = set() if args.allow_mock and not args.approved else parse_approved(args.approved)
        push(
            http_post(args.address, args.timeout),
            payload,
            approved=approved,
            instance_id=args.instance_id,
            opts=opts,
            allow_mock=args.allow_mock,
            dry_run=args.dry_run,
        )
    except (PushError, OSError) as e:
        print(f"fugal-gateway-push: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
