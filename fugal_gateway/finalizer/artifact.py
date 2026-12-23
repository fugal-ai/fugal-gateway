"""Building and checking the five files of one epoch's artifact (docs/CONTRACTS.md, 8).

Everything here is integers and bytes. The validator recomputes weights from these files
and rejects any byte it does not expect, so the exact rules are written down:

Rounding and summing (``aggregated.jsonl``)
    ``earnings_ndollars`` of a row is the SUM, over the requests in that row's group, of
    each request's EFFECTIVE earning (below) rounded DOWN to a whole nanodollar with
    ``contracts.money.pico_to_nano_earning``. Round per request first, then sum. It is NOT
    the rounded sum of the picodollar amounts (which can be up to one nanodollar per
    request larger). ``total_earnings_ndollars`` in the summary is the sum of the rows.

Effective earning: a miner earns only on dollars actually collected
    For a SETTLED row, ``floor(miner_earn_pico * collected_micro / bill_micro)``, where
    ``collected_micro`` is what billing collected of the row's ``bill_micro`` (the
    journal records it at settlement from the balance billing returned; see
    ``ledger.journal``). A buyer whose credit did not cover the bill paid only part of
    it, and the miner earns that fraction. A REJECTED row (billing refused the charge
    for good) and an ABANDONED row earn nothing. A settled row with no recorded
    collection earns nothing either (logged): money is never paid on a guess.

Promo bonus (``finalizer.promo``; owner decision 2026-12-23)
    In an epoch the bonus setting names, a qualifying request's ledger earning is its
    effective earning plus ``floor(effective x bonus_bp / 10000)`` picodollars, added
    BEFORE the rounding to a nanodollar (``ledger_earn_pico``). Qualifying: settled, paid
    tier, an account that has bought credit, nothing from a lock allowance, the bill
    collected in full and at least $0.0005. The bonus is inside ``earnings_ndollars``; the
    files have no field of their own for it. With no bonus set the bytes are exactly what
    they were. The epoch of the ledger that pays a request decides, so a late epoch
    carried into a later ledger takes that ledger's bonus.

What a row counts
    A group is (miner hotkey, product, provider). ``successful_requests`` counts the
    group's SETTLED and REJECTED journal rows: the miner served them (REJECTED means
    billing refused the buyer's charge afterwards, so it carries no earning).
    ``failed_requests`` counts its ABANDONED rows: no usage, no earning, no tokens.
    ``input_tokens`` and ``output_tokens`` sum the served rows (cached input tokens are
    part of ``input_tokens``). A group with only failed requests still gets a row.

Product and provider
    ``product`` is the journal row's ``product_id``. The journal has no provider column,
    so ``provider`` is read from the route id the miner registry writes,
    ``miner:<worker_id>:<provider>:<product>``; a route id of another form gives the
    provider ``unknown`` (and an error in the log), because a wrong label must not hold
    back a miner's dollars.

Bytes
    - Canonical JSON is ``contracts.types.canonical_json``: keys sorted, separators
      ``,`` and ``:``, no spaces, non-ASCII characters written as themselves, UTF-8.
    - ``aggregated.jsonl``: rows sorted ascending by (miner_hotkey, product, provider)
      compared as Unicode code points (the same order as their UTF-8 bytes); each line
      is the canonical JSON of the row followed by one ``\\n``. No rows means an empty
      file (zero bytes).
    - ``epoch_summary.json`` and ``manifest.json``: the canonical JSON, no trailing
      newline. ``manifest.files`` lists ``aggregated.jsonl`` first, then
      ``epoch_summary.json``.
    - ``manifest.sig``: base64 (standard alphabet, padded, no newline) of the ed25519
      signature over the exact bytes of ``manifest.json``.
    - ``_FINALIZED``: the 64 lower-case hex characters of sha256(``manifest.json``), no
      newline. It is uploaded last.

Pool (integers, exactly as in the contract)
    ``pool_alpha_rao = emission_alpha_rao * miner_share_ppb // 10**9 * mech_split_u16 // 65535``
    ``pool_ndollars  = pool_alpha_rao * alpha_price_tao_ppb * tao_usd_micro // 10**15``
    evaluated left to right. Where the five inputs come from is in
    ``chain/substrate.py``. ``sources`` carries what the chain reader says of them: for
    the real reader ``price_alpha_spot_ppb`` and ``price_alpha_moving_ppb`` (decimal
    strings) and ``price_alpha_rule`` = ``max_spot_moving/1``, which the validator
    requires and which are checked here against ``alpha_price_tao_ppb``.

JSON Schema alone would let ``1.0`` or ``true`` pass as an integer, so every number is
also checked to be a Python ``int`` that is not a ``bool``, both on the objects before
they are written and on the bytes after (parsed with floats refused).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Any

import jsonschema

from .. import schemas
from ..chain.reader import PoolInputs
from ..chain.substrate import PRICE_RULE, SOURCE_MOVING, SOURCE_RULE, SOURCE_SPOT
from ..contracts.money import MoneyError, pico_to_nano_earning
from ..contracts.types import canonical_json
from .promo import bonus_pico
from .sign import ArtifactSigner, verify_b64

log = logging.getLogger("fugal_gateway.finalizer")

FINALIZER_VERSION = "fugal-gateway-finalizer/1"

SCHEMA_ROW = "fugal.inference.aggregated/1"
SCHEMA_SUMMARY = "fugal.inference.summary/1"
SCHEMA_MANIFEST = "fugal.inference.manifest/1"
MECHID = 1
MAX_CARRIED = 3

AGGREGATED = "aggregated.jsonl"
SUMMARY = "epoch_summary.json"
MANIFEST = "manifest.json"
SIGNATURE = "manifest.sig"
FINALIZED = "_FINALIZED"
# The order files are uploaded in. `_FINALIZED` is last: its presence says the rest is whole.
UPLOAD_ORDER = (AGGREGATED, SUMMARY, MANIFEST, SIGNATURE, FINALIZED)
# The receipt bundle (finalizer/receipts.py), uploaded BEFORE the five when present.
BUNDLE_ORDER = ("receipts.jsonl", "relays.jsonl", "receipts_manifest.json", "receipts_manifest.sig")


def upload_order(files: Mapping[str, bytes]) -> tuple[str, ...]:
    """The five files, or the bundle's four then the five; anything else raises."""
    names = set(files)
    if names == set(UPLOAD_ORDER):
        return UPLOAD_ORDER
    if names == set(UPLOAD_ORDER) | set(BUNDLE_ORDER):
        return BUNDLE_ORDER + UPLOAD_ORDER
    raise ArtifactError("an artifact is exactly five files (or those five and the bundle's four)")


PREFIX = "inference/v1"

UNKNOWN_PROVIDER = "unknown"
_SERVED = ("settled", "rejected")
_PAID = "settled"  # the only state whose earning is paid, scaled by what was collected
_FAILED = "abandoned"


class ArtifactError(ValueError):
    """Something that must not be published: a wrong type, a wrong sum, a wrong byte."""


def epoch_prefix(epoch_id: str) -> str:
    """Where an epoch's files live: ``inference/v1/<epoch_id>``."""
    if not isinstance(epoch_id, str) or not epoch_id or "/" in epoch_id or epoch_id in (".", ".."):
        raise ArtifactError("unusable epoch id")
    return f"{PREFIX}/{epoch_id}"


# ------------------------------------------------------------------------ integers


def _int(n: Any, what: str) -> int:
    """A non-negative integer and nothing else: not a bool, not a float that happens to
    be whole."""
    if type(n) is not int:
        raise ArtifactError(f"{what} must be an integer, got {type(n).__name__}")
    if n < 0:
        raise ArtifactError(f"{what} must not be negative")
    return n


def _only_integers(obj: Any, where: str) -> None:
    """No float and no bool anywhere in ``obj``. None of the three schemas has a boolean
    or fractional field, so either one is a mistake."""
    if isinstance(obj, bool):
        raise ArtifactError(f"{where}: a boolean where a number or text belongs")
    if isinstance(obj, float):
        raise ArtifactError(f"{where}: a float; artifact numbers are integers")
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _only_integers(v, f"{where}.{k}")
    elif isinstance(obj, list | tuple):
        for i, v in enumerate(obj):
            _only_integers(v, f"{where}[{i}]")
    elif obj is not None and type(obj) not in (int, str):
        raise ArtifactError(f"{where}: unexpected {type(obj).__name__}")


@cache
def _validator(schema: str) -> jsonschema.Draft202012Validator:
    """The frozen schema, compiled once. ``schemas.validate`` re-checks the schema itself
    on every call, which is too slow for one call per row; the result is the same."""
    return jsonschema.Draft202012Validator(
        schemas.load(schema), format_checker=jsonschema.FormatChecker()
    )


def _validate(schema: str, obj: Any, where: str) -> None:
    _only_integers(obj, where)
    error = jsonschema.exceptions.best_match(_validator(schema).iter_errors(obj))
    if error is not None:
        raise ArtifactError(f"{where} does not match the {schema} schema: {error.message}")


def validate_row(row: Any) -> None:
    _validate("aggregated_row", row, "aggregated row")


def validate_summary(summary: Any) -> None:
    _validate("epoch_summary", summary, "epoch summary")
    if len(set(summary["carried_from"])) != len(summary["carried_from"]):
        raise ArtifactError("epoch summary: carried_from repeats an epoch")
    if summary["epoch_id"] in summary["carried_from"]:
        raise ArtifactError("epoch summary: an epoch cannot carry itself")
    alpha = pool_alpha_rao(
        summary["emission_alpha_rao"], summary["miner_share_ppb"], summary["mech_split_u16"]
    )
    if summary["pool_alpha_rao"] != alpha:
        raise ArtifactError("epoch summary: pool_alpha_rao does not follow from its inputs")
    if summary["pool_ndollars"] != pool_ndollars(
        alpha, summary["alpha_price_tao_ppb"], summary["tao_usd_micro"]
    ):
        raise ArtifactError("epoch summary: pool_ndollars does not follow from its inputs")
    _check_price_sources(summary)


def _decimal(text: Any, what: str) -> int:
    if not isinstance(text, str) or not text.isascii() or not text.isdigit():
        raise ArtifactError(f"epoch summary: sources.{what} is not a decimal string")
    if str(int(text)) != text:
        raise ArtifactError(f"epoch summary: sources.{what} has leading zeros")
    return int(text)


def _check_price_sources(summary: Mapping[str, Any]) -> None:
    """When the summary says which two prices the alpha price was chosen from, the
    choice must follow the rule it names (``max_spot_moving/1``: the larger one)."""
    sources = summary["sources"]
    stated = [k for k in (SOURCE_SPOT, SOURCE_MOVING, SOURCE_RULE) if k in sources]
    if not stated:
        return
    if len(stated) != 3 or sources[SOURCE_RULE] != PRICE_RULE:
        raise ArtifactError("epoch summary: sources must give both alpha prices and a known rule")
    chosen = max(
        _decimal(sources[SOURCE_SPOT], SOURCE_SPOT), _decimal(sources[SOURCE_MOVING], SOURCE_MOVING)
    )
    if summary["alpha_price_tao_ppb"] != chosen:
        raise ArtifactError("epoch summary: alpha_price_tao_ppb is not max(spot, moving)")


def validate_manifest(manifest: Any) -> None:
    _validate("manifest", manifest, "manifest")
    if [f["name"] for f in manifest["files"]] != [AGGREGATED, SUMMARY]:
        raise ArtifactError("manifest: files must be aggregated.jsonl then epoch_summary.json")


# ---------------------------------------------------------------------------- pool


def pool_alpha_rao(emission_alpha_rao: int, miner_share_ppb: int, mech_split_u16: int) -> int:
    e = _int(emission_alpha_rao, "emission_alpha_rao")
    m = _int(miner_share_ppb, "miner_share_ppb")
    s = _int(mech_split_u16, "mech_split_u16")
    return e * m // 10**9 * s // 65535


def pool_ndollars(pool_alpha: int, alpha_price_tao_ppb: int, tao_usd_micro: int) -> int:
    a = _int(pool_alpha, "pool_alpha_rao")
    p = _int(alpha_price_tao_ppb, "alpha_price_tao_ppb")
    t = _int(tao_usd_micro, "tao_usd_micro")
    return a * p * t // 10**15


# ---------------------------------------------------------------------- aggregation


def provider_from_route_id(row: Mapping[str, Any]) -> str:
    """The provider named in a registry route id, ``miner:<worker_id>:<provider>:<rest>``.

    The worker id is taken from the row itself, so a worker id with a colon in it cannot
    shift the fields. Anything else is ``unknown``."""
    route_id, worker = row.get("route_id"), row.get("worker_id")
    if isinstance(route_id, str) and isinstance(worker, str) and worker:
        head = f"miner:{worker}:"
        if route_id.startswith(head):
            provider, sep, rest = route_id[len(head) :].partition(":")
            if provider and sep and rest:
                return provider
    log.error(
        "finalizer: no provider in route id %r (request %s); writing %r",
        route_id,
        row.get("request_id"),
        UNKNOWN_PROVIDER,
    )
    return UNKNOWN_PROVIDER


def effective_earn_pico(row: Mapping[str, Any]) -> int:
    """What a journal row actually pays its miner, in picodollars: the earning scaled by
    the fraction of the bill that was collected, rounded down. 0 for anything but a
    SETTLED row (see the module docstring)."""
    rid = row.get("request_id")
    if row.get("state") != _PAID:
        return 0
    earn = _int(row.get("miner_earn_pico"), f"request {rid} miner_earn_pico")
    if earn == 0:
        return 0
    bill, collected = row.get("bill_micro"), row.get("collected_micro")
    if bill is None or collected is None:
        log.error("finalizer: request %s has no recorded collection; it earns nothing", rid)
        return 0
    bill = _int(bill, f"request {rid} bill_micro")
    collected = _int(collected, f"request {rid} collected_micro")
    if bill == 0:
        return 0
    return earn * min(collected, bill) // bill


def ledger_earn_pico(row: Mapping[str, Any], bonus_bp: int = 0) -> int:
    """What the epoch's ledger pays for a journal row, in picodollars: its effective
    earning, plus the promo bonus on it when the epoch carries one and the row qualifies
    (``finalizer.promo``). With ``bonus_bp`` 0 this is ``effective_earn_pico``. The rows
    and the receipt leaves take a request's pay from here; the pool gate
    (``control.MinerControl.pool_state``) adds the same ``promo.bonus_pico`` to the
    effective earning it already reads row by row."""
    effective = effective_earn_pico(row)
    return effective + bonus_pico(row, effective, bonus_bp)


def aggregate(
    journal_rows: Iterable[Mapping[str, Any]],
    *,
    epoch_id: str,
    epoch_index: int,
    provider_of: Callable[[Mapping[str, Any]], str] = provider_from_route_id,
    bonus_bp: int = 0,
) -> list[dict[str, Any]]:
    """Journal rows to artifact rows, sorted. See the module docstring for the rules;
    the one that matters most: round each request down to a nanodollar, THEN sum.
    ``bonus_bp``: the promo bonus this epoch's ledger pays (0: none)."""
    _int(epoch_index, "epoch_index")
    groups: dict[tuple[str, str, str], list[int]] = {}
    seen: set[str] = set()
    for r in journal_rows:
        rid = r["request_id"]
        if rid in seen:
            raise ArtifactError(f"request {rid} appears twice in one artifact")
        seen.add(rid)
        hotkey, product = r["miner_hotkey"], r["product_id"]
        if not isinstance(hotkey, str) or not isinstance(product, str):
            raise ArtifactError(f"request {rid} is not a miner row")
        provider = provider_of(r)
        if not isinstance(provider, str) or not provider:
            raise ArtifactError(f"request {rid}: no provider")
        g = groups.setdefault((hotkey, product, provider), [0, 0, 0, 0, 0])
        state = r["state"]
        if state in _SERVED:
            try:
                g[0] += pico_to_nano_earning(ledger_earn_pico(r, bonus_bp))
            except MoneyError as e:
                raise ArtifactError(f"request {rid}: {e}") from None
            g[1] += 1
            g[3] += _int(r["input_tokens"], f"request {rid} input_tokens")
            g[4] += _int(r["output_tokens"], f"request {rid} output_tokens")
        elif state == _FAILED:
            g[2] += 1
        else:
            raise ArtifactError(f"request {rid} is {state}; only finished rows are in an epoch")
    out = []
    for hotkey, product, provider in sorted(groups):
        earn, ok, failed, tokens_in, tokens_out = groups[(hotkey, product, provider)]
        row = {
            "schema": SCHEMA_ROW,
            "epoch_id": epoch_id,
            "epoch_index": epoch_index,
            "miner_hotkey": hotkey,
            "product": product,
            "provider": provider,
            "earnings_ndollars": earn,
            "successful_requests": ok,
            "failed_requests": failed,
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
        }
        validate_row(row)
        out.append(row)
    return out


# --------------------------------------------------------------------------- build


@dataclass(frozen=True)
class EpochArtifact:
    epoch_index: int
    epoch_id: str
    files: Mapping[str, bytes]  # the five files, keyed by name, in UPLOAD_ORDER
    rows: tuple[Mapping[str, Any], ...]
    summary: Mapping[str, Any]
    manifest: Mapping[str, Any]

    @property
    def manifest_sha256(self) -> str:
        return hashlib.sha256(self.files[MANIFEST]).hexdigest()

    @property
    def total_earnings_ndollars(self) -> int:
        return self.summary["total_earnings_ndollars"]


def _block_hash(h: Any) -> str:
    if not isinstance(h, str):
        raise ArtifactError("block hash must be text")
    return h.lower()


def build_artifact(
    *,
    netuid: int,
    epoch_index: int,
    epoch_id: str,
    journal_rows: Iterable[Mapping[str, Any]],
    pool: PoolInputs,
    pinned_block: int,
    pinned_block_hash: str,
    published_at_block: int,
    carried_from: Sequence[str],
    sources: Mapping[str, str],
    signer: ArtifactSigner,
    provider_of: Callable[[Mapping[str, Any]], str] = provider_from_route_id,
    finalizer_version: str = FINALIZER_VERSION,
    bonus_bp: int = 0,
) -> EpochArtifact:
    """All five files for one epoch. A pure function of its arguments: the same inputs
    give the same bytes (ed25519 signatures are deterministic), which is what makes a
    re-run safe. Everything produced is checked by ``check_artifact`` before it is
    returned, so nothing that fails a check can reach a publisher."""
    epoch_prefix(epoch_id)
    rows = aggregate(
        journal_rows,
        epoch_id=epoch_id,
        epoch_index=epoch_index,
        provider_of=provider_of,
        bonus_bp=bonus_bp,
    )
    aggregated = b"".join(canonical_json(r) + b"\n" for r in rows)
    alpha = pool_alpha_rao(pool.emission_alpha_rao, pool.miner_share_ppb, pool.mech_split_u16)
    summary = {
        "schema": SCHEMA_SUMMARY,
        "netuid": netuid,
        "mechid": MECHID,
        "epoch_id": epoch_id,
        "epoch_index": epoch_index,
        "pinned_block": pinned_block,
        "pinned_block_hash": _block_hash(pinned_block_hash),
        "emission_alpha_rao": pool.emission_alpha_rao,
        "miner_share_ppb": pool.miner_share_ppb,
        "mech_split_u16": pool.mech_split_u16,
        "pool_alpha_rao": alpha,
        "alpha_price_tao_ppb": pool.alpha_price_tao_ppb,
        "tao_usd_micro": pool.tao_usd_micro,
        "pool_ndollars": pool_ndollars(alpha, pool.alpha_price_tao_ppb, pool.tao_usd_micro),
        "total_earnings_ndollars": sum(r["earnings_ndollars"] for r in rows),
        "rows": len(rows),
        "carried_from": list(carried_from),
        "sources": dict(sources),
        "finalizer_version": finalizer_version,
    }
    validate_summary(summary)
    summary_bytes = canonical_json(summary)
    manifest = {
        "schema": SCHEMA_MANIFEST,
        "netuid": netuid,
        "mechid": MECHID,
        "epoch_id": epoch_id,
        "epoch_index": epoch_index,
        "files": [
            {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            for name, data in ((AGGREGATED, aggregated), (SUMMARY, summary_bytes))
        ],
        "published_at_block": published_at_block,
        "key_id": signer.key_id,
    }
    validate_manifest(manifest)
    manifest_bytes = canonical_json(manifest)
    files = {
        AGGREGATED: aggregated,
        SUMMARY: summary_bytes,
        MANIFEST: manifest_bytes,
        SIGNATURE: signer.sign_b64(manifest_bytes),
        FINALIZED: hashlib.sha256(manifest_bytes).hexdigest().encode(),
    }
    check_artifact(files, public_key=signer.public_key)
    return EpochArtifact(
        epoch_index=epoch_index,
        epoch_id=epoch_id,
        files=files,
        rows=tuple(rows),
        summary=summary,
        manifest=manifest,
    )


# --------------------------------------------------------------------------- check


def _refuse_float(text: str) -> Any:
    raise ArtifactError("a float in an artifact file; numbers are integers")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ArtifactError("a JSON object repeats a key")
    return out


def strict_loads(data: bytes, where: str) -> Any:
    """Parse artifact bytes: UTF-8, no floats, no NaN, no repeated keys, and the bytes
    must be exactly the canonical form of what they parse to."""
    try:
        obj = json.loads(
            data.decode("utf-8"),
            parse_float=_refuse_float,
            parse_constant=_refuse_float,
            object_pairs_hook=_no_duplicate_keys,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ArtifactError(f"{where} is not JSON: {type(e).__name__}") from None
    _only_integers(obj, where)
    if canonical_json(obj) != data:
        raise ArtifactError(f"{where} is not in canonical form")
    return obj


def _check_bundle(files: Mapping[str, bytes], public_key: bytes | None) -> None:
    """The bundle's own consistency: its manifest names the v1 manifest and its two files,
    and (with ``public_key``) its signature verifies with the ledger key."""
    import base64 as _b64

    m = strict_loads(files["receipts_manifest.json"], "receipts_manifest.json")
    if (
        not isinstance(m, dict)
        or m.get("ledger_manifest_sha256") != hashlib.sha256(files[MANIFEST]).hexdigest()
    ):
        raise ArtifactError("the receipt bundle does not name this ledger's manifest")
    for entry in m.get("files", []):
        data = files.get(entry.get("name"))
        if data is None or hashlib.sha256(data).hexdigest() != entry.get("sha256"):
            raise ArtifactError("a receipt bundle file does not match its manifest")
    if public_key is not None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        try:
            Ed25519PublicKey.from_public_bytes(public_key).verify(
                _b64.b64decode(files["receipts_manifest.sig"].strip(), validate=True),
                files["receipts_manifest.json"],
            )
        except Exception:
            raise ArtifactError("the receipt bundle's signature does not verify") from None


def check_artifact(
    files: Mapping[str, bytes],
    *,
    public_key: bytes | None = None,
    netuid: int | None = None,
    epoch_index: int | None = None,
    epoch_id: str | None = None,
) -> dict[str, Any]:
    """Check five files as a validator would: bytes, schemas, integer types, order, sums,
    hashes, the signature (when ``public_key`` is given) and the ``_FINALIZED`` marker.
    Raises ``ArtifactError`` on the first problem; returns the parsed summary."""
    upload_order(files)
    if set(BUNDLE_ORDER) <= set(files):
        _check_bundle(files, public_key)
        files = {n: files[n] for n in UPLOAD_ORDER}
    for name, data in files.items():
        if not isinstance(data, bytes):
            raise ArtifactError(f"{name} must be bytes")

    summary = strict_loads(files[SUMMARY], SUMMARY)
    validate_summary(summary)
    manifest = strict_loads(files[MANIFEST], MANIFEST)
    validate_manifest(manifest)
    for key in ("netuid", "mechid", "epoch_id", "epoch_index"):
        if manifest[key] != summary[key]:
            raise ArtifactError(f"manifest and summary disagree on {key}")
    for key, want in (("netuid", netuid), ("epoch_index", epoch_index), ("epoch_id", epoch_id)):
        if want is not None and summary[key] != want:
            raise ArtifactError(f"artifact is for another {key}")

    body = files[AGGREGATED]
    if body and not body.endswith(b"\n"):
        raise ArtifactError("aggregated.jsonl must end with a newline")
    lines = body.split(b"\n")[:-1] if body else []
    total, previous = 0, None
    for n, line in enumerate(lines, 1):
        row = strict_loads(line, f"{AGGREGATED} line {n}")
        validate_row(row)
        if row["epoch_id"] != summary["epoch_id"] or row["epoch_index"] != summary["epoch_index"]:
            raise ArtifactError(f"{AGGREGATED} line {n} is for another epoch")
        key = (row["miner_hotkey"], row["product"], row["provider"])
        if previous is not None and key <= previous:
            raise ArtifactError(f"{AGGREGATED} line {n} is out of order or repeats a group")
        previous = key
        total += row["earnings_ndollars"]
    if summary["rows"] != len(lines):
        raise ArtifactError("summary.rows is not the number of lines")
    if summary["total_earnings_ndollars"] != total:
        raise ArtifactError("summary.total_earnings_ndollars is not the sum of the rows")

    for entry in manifest["files"]:
        data = files[entry["name"]]
        if entry["bytes"] != len(data) or entry["sha256"] != hashlib.sha256(data).hexdigest():
            raise ArtifactError(f"manifest does not describe {entry['name']}")
    if files[FINALIZED] != hashlib.sha256(files[MANIFEST]).hexdigest().encode():
        raise ArtifactError("_FINALIZED is not the sha256 of manifest.json")
    if public_key is not None and not verify_b64(public_key, files[MANIFEST], files[SIGNATURE]):
        raise ArtifactError("manifest.sig does not verify")
    return summary
