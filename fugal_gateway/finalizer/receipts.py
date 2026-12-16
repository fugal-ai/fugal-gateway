"""The receipt bundle published with each epoch's ledger (RECEIPT-SPEC-2026-12-15, section 2).

Four EXTRA files beside the unchanged v1 files, in ``<base>/inference/v1/<epoch id>/``:

    receipts.jsonl           one leaf per receipt-backed request, sorted by (hotkey, request id)
    relays.jsonl             one line per (hotkey, TD key) a leaf names: its attestation document
    receipts_manifest.json   the two files' hashes, per-miner Merkle roots (RFC 6962), and the
                             sha256 of the v1 manifest.json
    receipts_manifest.sig    b64 ed25519 over receipts_manifest.json, the v1 ledger key

Written BEFORE the v1 files (``BUNDLE_ORDER`` then ``UPLOAD_ORDER``, ``_FINALIZED`` last).
The finalizer puts only receipt-backed requests in the v1 rows (``backed_rows``): a request
whose receipt is missing, or names another billing epoch, earns nothing in that ledger and is
logged, so an honest ledger's leaves sum exactly to its rows.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from ..contracts.money import pico_to_nano_earning

log = logging.getLogger("fugal_gateway.finalizer")

RECEIPTS = "receipts.jsonl"
RELAYS = "relays.jsonl"
RECEIPTS_MANIFEST = "receipts_manifest.json"
RECEIPTS_SIG = "receipts_manifest.sig"
BUNDLE_ORDER = (RECEIPTS, RELAYS, RECEIPTS_MANIFEST, RECEIPTS_SIG)
SCHEMA_LEAF = "fugal.inference.leaf/1"
SCHEMA_RELAY = "fugal.inference.relay/1"
SCHEMA_RECEIPTS_MANIFEST = "fugal.inference.receipts_manifest/1"
# The validator's caps (spec 2.1, 2.2). A bundle over any of them is refused WHOLE by
# upgraded validators, so the gateway enforces them line by line (review S2): an oversize
# leaf is dropped and its request earns nothing; an oversize relay document is omitted, so
# that key's leaves back nothing.
MAX_LEAVES = 100_000
MAX_LEAF_BYTES = 4096
MAX_RECEIPTS_BYTES = 32 << 20
MAX_RELAY_LINE_BYTES = 256 << 10
MAX_RELAY_LINES = 1024
MAX_RELAYS_BYTES = 16 << 20


class BundleError(ValueError):
    pass


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def merkle_root(leaves: Sequence[bytes]) -> bytes:
    """RFC 6962 section 2.1 Merkle Tree Hash over the leaves' data, in order."""
    if not leaves:
        raise BundleError("a Merkle tree needs at least one leaf")
    if len(leaves) == 1:
        return hashlib.sha256(b"\x00" + leaves[0]).digest()
    k = 1
    while k * 2 < len(leaves):
        k *= 2
    return hashlib.sha256(b"\x01" + merkle_root(leaves[:k]) + merkle_root(leaves[k:])).digest()


def leaf_line(
    row: Mapping[str, Any],
    receipt: Mapping[str, Any],
    provider_of: Callable[[Mapping[str, Any]], str],
    earn_pico: Callable[[Mapping[str, Any]], int],
) -> bytes:
    """One leaf of receipts.jsonl, without its newline (spec 2.1)."""
    return canonical(
        {
            "schema": SCHEMA_LEAF,
            "miner_hotkey": row["miner_hotkey"],
            "product": row["product_id"],
            "provider": provider_of(row),
            "request_id": row["request_id"],
            "earnings_ndollars": pico_to_nano_earning(earn_pico(row)),
            "receipt": receipt["payload_b64"],
            "signature": receipt["signature_b64"],
        }
    )


def backed_rows(
    journal_rows: Iterable[Mapping[str, Any]],
    receipts: Mapping[str, Mapping[str, Any]],
    epoch_index: int,
    earn_pico: Callable[[Mapping[str, Any]], int],
    provider_of: Callable[[Mapping[str, Any]], str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(rows for the v1 aggregation, rows that have a leaf). A served row with an earning
    and no receipt stamped with this epoch, or whose leaf would exceed the validator's line
    cap, keeps its counts but earns nothing here (logged with its miner)."""
    rows, leafed = [], []
    for r in journal_rows:
        row = dict(r)
        rec = receipts.get(row["request_id"])
        backed = rec is not None and rec.get("epoch_stamp") == epoch_index
        why = "no receipt for this epoch"
        if backed and provider_of is not None:
            if len(leaf_line(row, rec, provider_of, earn_pico)) > MAX_LEAF_BYTES:
                backed, why = False, f"its leaf is over {MAX_LEAF_BYTES} bytes"
        if row.get("state") in ("settled", "rejected"):
            if backed:
                leafed.append(row)
            elif earn_pico(row) > 0:
                log.error(
                    "finalizer: miner %s request %s: %s (epoch index %d); its earning "
                    "(%d pico) is not paid",
                    row.get("miner_hotkey"),
                    row["request_id"],
                    why,
                    epoch_index,
                    earn_pico(row),
                )
                row["miner_earn_pico"] = 0
        rows.append(row)
    return rows, leafed


def build_bundle(
    *,
    netuid: int,
    mechid: int,
    epoch_index: int,
    epoch_id: str,
    leafed: Sequence[Mapping[str, Any]],
    receipts: Mapping[str, Mapping[str, Any]],
    relays: Mapping[tuple[str, str], Mapping[str, Any]],
    provider_of: Callable[[Mapping[str, Any]], str],
    earn_pico: Callable[[Mapping[str, Any]], int],
    manifest_bytes: bytes,
    signer: Any,
) -> dict[str, bytes]:
    """The four bundle files for one epoch (pure: same inputs, same bytes)."""
    leaves: list[tuple[str, str, bytes]] = []
    used: set[tuple[str, str]] = set()
    for r in leafed:
        rec = receipts[r["request_id"]]
        data = leaf_line(r, rec, provider_of, earn_pico)
        if len(data) > MAX_LEAF_BYTES:  # backed_rows already zeroed it; never published
            raise BundleError(f"request {r['request_id']}: leaf over {MAX_LEAF_BYTES} bytes")
        leaves.append((r["miner_hotkey"], r["request_id"], data))
        used.add((rec["miner_hotkey"], rec["td_pubkey"]))
    leaves.sort(key=lambda x: (x[0], x[1]))
    if len(leaves) > MAX_LEAVES:
        raise BundleError(f"{len(leaves)} leaves: more than {MAX_LEAVES}")
    receipts_bytes = b"".join(d + b"\n" for _h, _r, d in leaves)
    if len(receipts_bytes) > MAX_RECEIPTS_BYTES:
        raise BundleError(f"receipts.jsonl over {MAX_RECEIPTS_BYTES} bytes")
    relay_lines = []
    for hotkey, td in sorted(used):
        doc = relays.get((hotkey, td))
        if doc is None:
            # A leaf whose relay has no stored attestation backs nothing at the validator;
            # it is still published (the miner can see why).
            log.error(
                "finalizer: no attestation stored for relay key %s of %s (epoch index %d)",
                td[:16],
                hotkey,
                epoch_index,
            )
            continue
        line = canonical(
            {
                "schema": SCHEMA_RELAY,
                "miner_hotkey": hotkey,
                "td_pubkey": td,
                "attestation_info": doc["attestation_info"],
                "tpm_intermediates": list(doc.get("tpm_intermediates") or []),
            }
        )
        size = sum(len(x) + 1 for x in relay_lines) + len(line) + 1
        if (
            len(line) > MAX_RELAY_LINE_BYTES
            or len(relay_lines) >= MAX_RELAY_LINES
            or size > MAX_RELAYS_BYTES
        ):
            # Over the validator's caps: omitted, so this key's leaves back nothing (the
            # alternative, a bundle refused whole, would back nothing for every miner).
            log.error(
                "finalizer: attestation for relay key %s of %s omitted: %d bytes is over the "
                "validator's caps (epoch index %d)",
                td[:16],
                hotkey,
                len(line),
                epoch_index,
            )
            continue
        relay_lines.append(line)
    relays_bytes = b"".join(line + b"\n" for line in relay_lines)
    miners: dict[str, list[tuple[bytes, int]]] = {}
    for hotkey, _rid, data in leaves:
        miners.setdefault(hotkey, []).append((data, json.loads(data)["earnings_ndollars"]))
    manifest = {
        "schema": SCHEMA_RECEIPTS_MANIFEST,
        "netuid": netuid,
        "mechid": mechid,
        "epoch_id": epoch_id,
        "epoch_index": epoch_index,
        "key_id": signer.key_id,
        "ledger_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "files": [
            {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            for name, data in sorted(((RECEIPTS, receipts_bytes), (RELAYS, relays_bytes)))
        ],
        "miners": [
            {
                "miner_hotkey": hotkey,
                "leaves": len(items),
                "earnings_ndollars": sum(e for _d, e in items),
                "merkle_root": merkle_root([d for d, _e in items]).hex(),
            }
            for hotkey, items in sorted(miners.items())
        ],
    }
    manifest_out = canonical(manifest)
    return {
        RECEIPTS: receipts_bytes,
        RELAYS: relays_bytes,
        RECEIPTS_MANIFEST: manifest_out,
        RECEIPTS_SIG: base64.b64encode(signer.sign(manifest_out)),
    }
