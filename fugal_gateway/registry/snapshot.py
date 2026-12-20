"""The registry snapshot: the one file the serving process reads.

The control process owns the registry database. The serving process never opens it; it
reads ``registry_snapshot.json``, which holds only what serving needs: every ACTIVE
worker with its endpoint, the TLS key to pin, its node secret, its providers and slots,
and its eligible offers as route data.

Writing is atomic: the bytes go to a temporary file in the same directory, are fsynced,
and the file is renamed over the old one, so a reader sees the whole old file or the whole
new one and never a partial write.

Reading refuses rather than guesses: a file that is missing, not JSON, of another schema
or version, with a field of the wrong shape, or older than ``max_age_s`` raises
``SnapshotError``. A stale file means the control process has stopped, and with it the
attestation refresh and the health checks, so the serving side must stop using miner
routes rather than keep trusting an old list.

THE FILE HOLDS NODE SECRETS. It is created with mode 0600; keep it on a local disk that
only the gateway's user can read. The loader wraps each secret in ``NodeSecret`` so that
printing a loaded snapshot shows none of them, and the writer logs counts only.

Versions
--------
Version 5 (2026-12-19, tokenomics v8) adds the lockers' set-aside to ``pool``: two required
booleans, ``lockers_open`` and ``buyers_open`` (``control.MinerControl.pool_state``). It is
written only while a stake feature is on; otherwise the writer still writes version 4,
byte for byte what the build before wrote, so a serving build of either age reads it. A
version 4 file loads with both switches equal to its one gate (``open``). A serving build
older than version 5 refuses a version 5 file (and serves no miner): upgrade ``serve``
before switching a stake feature on in ``control``.

Version 2 adds ``td_pubkey`` to every worker: the relay's ed25519 receipt
key (a PUBLIC key, 64 lowercase hex), copied from the registry's worker row, which is the
key the relay's attestation bound (``attest`` refuses a worker whose attestation names any
other). The field is optional in a version 2 record: the registry always writes it, and a
record without it (hand-made or test files) loads with ``td_pubkey=None``. The serving
side verifies receipts with it (``suppliers.miner_relay``); with no key a receipt is
"unverifiable", never "valid".

Version 1 (written before receipt keys were carried) is still READ, deliberately: every
worker loads with ``td_pubkey=None``, so a receipt from it is judged "unverifiable" (never
"valid", never a fault), exactly as before; the loader logs a warning each time it loads
one, and ``RegistrySnapshot.version`` says which it was. A version 1 record that names a
``td_pubkey`` is refused as malformed. The writer only ever writes the current version.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from fugal_gateway.catalog.prices import PriceRowError, full_rates_from_json, full_rates_json
from fugal_gateway.contracts.money import MoneyError, PriceRow
from fugal_gateway.contracts.types import CostSource, SupplierClass, SupplierRoute

from .offers import OfferRoute
from .store import NodeSecret

log = logging.getLogger("fugal_gateway.registry")

SCHEMA_ID = "fugal.gateway.registry_snapshot/1"
VERSION = 5
# Read for compatibility, and still WRITTEN while no stake feature is on (production
# today): the pool object carries only ``open`` / ``fill_bp`` (no lockers' and buyers'
# switches, 2026-12-19). A version 5 file is written only when the switches are given.
VERSION_ONE_POOL_GATE = 4
VERSION_NO_TD_KEY = 1  # read for compatibility; workers load with no receipt key
VERSION_NO_TARGETS = 2  # read for compatibility; providers load with no target or logging
# Read for compatibility: a route's price carries only input, output and cached input (a
# miner's cache writes, long-context and windowed rates were dropped; fixed in version 4,
# 2026-12-13).
VERSION_BASE_PRICES = 3
DEFAULT_MAX_AGE_S = 120
MAX_FUTURE_SKEW_S = 30
DEFAULT_SUPPLIER_ID = "miner"
# A worker's reliability counts in route order once it has this many answers tallied.
RELIABILITY_MIN_COUNTED = 20

_HEX64 = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
_PICO = {"type": "integer", "minimum": 0}
_SNAPSHOT_SCHEMA_V1: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["schema", "version", "written_at", "workers"],
    "properties": {
        "schema": {"const": SCHEMA_ID},
        "version": {"const": VERSION_NO_TD_KEY},
        "written_at": {"type": "integer", "minimum": 0},
        "catalog_sha256": {"type": "string"},
        "workers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "worker_id",
                    "hotkey",
                    "endpoint",
                    "tls_spki_sha256",
                    "node_secret",
                    "providers",
                    "routes",
                ],
                "properties": {
                    "worker_id": {"type": "string", "minLength": 1},
                    "hotkey": {"type": "string", "pattern": "^[1-9A-HJ-NP-Za-km-z]{47,48}$"},
                    "endpoint": {"type": "string", "pattern": "^https://"},
                    "tls_spki_sha256": _HEX64,
                    "node_secret": {"type": "string", "pattern": "^(?:[0-9a-f]{2}){16,64}$"},
                    "reliability": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["ok", "fail", "since"],
                        "properties": {"ok": _PICO, "fail": _PICO, "since": _PICO},
                    },
                    "providers": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["provider", "slots"],
                            "properties": {
                                "provider": {"type": "string", "minLength": 1},
                                "slots": {
                                    "type": "array",
                                    "minItems": 1,
                                    "items": {"type": "string", "pattern": "^[a-z2-7]{12}$"},
                                },
                            },
                        },
                    },
                    "routes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": [
                                "route_id",
                                "product_id",
                                "upstream_model",
                                "provider",
                                "class",
                                "price",
                                "discount_bp",
                                "caps",
                            ],
                            "properties": {
                                "route_id": {"type": "string", "minLength": 1},
                                "product_id": {"type": "string", "minLength": 1},
                                "upstream_model": {"type": "string", "minLength": 1},
                                "provider": {"type": "string", "minLength": 1},
                                "class": {"const": "miner"},
                                "discount_bp": {"type": "integer", "minimum": 0, "maximum": 9990},
                                "caps": {"type": "array", "items": {"type": "string"}},
                                "price": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["row_id", "sha256", "in_pico", "out_pico"],
                                    "properties": {
                                        "row_id": {"type": "string"},
                                        "sha256": {"type": "string"},
                                        "in_pico": _PICO,
                                        "out_pico": _PICO,
                                        "cached_in_pico": {
                                            "type": ["integer", "null"],
                                            "minimum": 0,
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
    },
}


def _schema_v2() -> dict[str, Any]:
    """Version 1 plus an optional ``td_pubkey`` (64 lowercase hex) on each worker."""
    schema = copy.deepcopy(_SNAPSHOT_SCHEMA_V1)
    schema["properties"]["version"] = {"const": VERSION_NO_TARGETS}
    schema["properties"]["workers"]["items"]["properties"]["td_pubkey"] = _HEX64
    return schema


def _schema_v3() -> dict[str, Any]:
    """Version 2 plus, on each provider row, the optional bound ``target`` (a templated
    provider's host, region, project and models) and ``logging`` (the provider-side
    logging state the relay reported)."""
    schema = _schema_v2()
    schema["properties"]["version"] = {"const": VERSION_BASE_PRICES}
    row = schema["properties"]["workers"]["items"]["properties"]["providers"]["items"]
    row["properties"]["target"] = {"type": "object"}
    row["properties"]["logging"] = {"type": "object"}
    return schema


def _schema_v4() -> dict[str, Any]:
    """Version 3 plus, on each route's price, every rate the discounted retail row has
    (2026-12-13): the 5-minute and 1-hour cache-write rates, ``long_context`` and
    ``windows`` (the catalog's shapes, ``catalog.prices.full_rates_json``)."""
    schema = _schema_v3()
    schema["properties"]["version"] = {"const": VERSION_ONE_POOL_GATE}
    route = schema["properties"]["workers"]["items"]["properties"]["routes"]["items"]
    price = route["properties"]["price"]["properties"]
    price["cache_write_pico"] = {"type": ["integer", "null"], "minimum": 0}
    price["cache_write_1h_pico"] = {"type": ["integer", "null"], "minimum": 0}
    price["long_context"] = {"type": "object"}
    price["windows"] = {"type": "array"}
    schema["properties"]["pool"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["open"],
        "properties": {
            "open": {"type": "boolean"},
            "fill_bp": {"type": ["integer", "null"], "minimum": 0},
        },
    }
    # The new-miner ramp (2026-12-16, optional; registry/ramp.py): the worker's hotkey's
    # tier. Absent: no ramp for that worker.
    worker = schema["properties"]["workers"]["items"]["properties"]
    worker["ramp"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["tier", "successes", "max_concurrent", "open"],
        "properties": {
            "tier": {"type": "integer", "minimum": 0},
            "successes": {"type": "integer", "minimum": 0},
            "max_concurrent": {"type": ["integer", "null"], "minimum": 1},
            "open": {"type": "boolean"},
        },
    }
    # Receipts version 2 (2026-12-15, optional): the billing epoch the serving process
    # stamps on each relay call (``x-fugal-epoch``), the epoch of the control process's
    # finalized head when it wrote the file.
    schema["properties"]["epoch_index"] = {"type": "integer", "minimum": 0}
    return schema


def _schema_v5() -> dict[str, Any]:
    """Version 4 plus, in ``pool``, the lockers' set-aside (tokenomics v8, 2026-12-19):
    ``lockers_open`` (requests paid from a lock allowance may use miner routes) and
    ``buyers_open`` (card-paid and hotkey requests may), both required. ``open`` and
    ``fill_bp`` keep their version 4 meaning."""
    schema = _schema_v4()
    schema["properties"]["version"] = {"const": VERSION}
    pool = schema["properties"]["pool"]
    pool["required"] = ["open", "lockers_open", "buyers_open"]
    pool["properties"]["lockers_open"] = {"type": "boolean"}
    pool["properties"]["buyers_open"] = {"type": "boolean"}
    return schema


_SNAPSHOT_SCHEMA: dict[str, Any] = _schema_v5()
_VALIDATORS = {
    VERSION: jsonschema.Draft202012Validator(_SNAPSHOT_SCHEMA),
    VERSION_ONE_POOL_GATE: jsonschema.Draft202012Validator(_schema_v4()),
    VERSION_BASE_PRICES: jsonschema.Draft202012Validator(_schema_v3()),
    VERSION_NO_TARGETS: jsonschema.Draft202012Validator(_schema_v2()),
    VERSION_NO_TD_KEY: jsonschema.Draft202012Validator(_SNAPSHOT_SCHEMA_V1),
}


class SnapshotError(RuntimeError):
    """The snapshot must not be served from."""


class SnapshotMissing(SnapshotError):
    pass


class SnapshotMalformed(SnapshotError):
    pass


class SnapshotStale(SnapshotError):
    pass


@dataclass(frozen=True)
class SnapshotRoute:
    route_id: str
    product_id: str
    upstream_model: str
    provider: str
    # Retail less the discount (no cache-write rate where caching is not automatic:
    # registry.offers.miner_price); row_id and sha256 name the retail row.
    price: PriceRow
    discount_bp: int
    caps: frozenset[str]

    def supplier_route(
        self,
        worker: SnapshotWorker,
        supplier_id: str = DEFAULT_SUPPLIER_ID,
        upstream_class: SupplierClass | None = None,
    ) -> SupplierRoute:
        """The contract type the selector and the relay supplier work with.

        ``upstream_class``: the class of the upstream the relay calls for this route's
        ``provider``. The snapshot does not carry it: the serving side takes it from the
        approved upstream list (``ProbePlan.class_for``), the same file the control process
        reads, so the two cannot disagree. None means unknown (judged as a reseller)."""
        return SupplierRoute(
            route_id=self.route_id,
            supplier_id=supplier_id,
            cls=SupplierClass.MINER,
            product_id=self.product_id,
            upstream_model=self.upstream_model,
            cost_source=CostSource.PRICED,
            price=self.price,
            caps=self.caps,
            miner_hotkey=worker.hotkey,
            worker_id=worker.worker_id,
            upstream_class=upstream_class,
            reliability_fail_bp=worker.fail_bp(),
        )


@dataclass(frozen=True)
class SnapshotWorker:
    worker_id: str
    hotkey: str
    endpoint: str
    tls_spki_sha256: str  # pin this on every connection (attest.PinnedTransport)
    node_secret: NodeSecret  # sent as the x-fugal-node-key header; never log it
    providers: Mapping[str, tuple[str, ...]]  # provider -> slot ids
    routes: tuple[SnapshotRoute, ...]
    reliability: tuple[int, int, int] = (0, 0, 0)  # ok, fail, counted since
    # The relay's ed25519 receipt key (public; hex), the one its attestation bound. None:
    # the snapshot named none (version 1, or left out), and receipts are "unverifiable".
    td_pubkey: str | None = None
    # provider -> its bound target (templated providers) and its logging row; empty when
    # the snapshot names none (version 1 and 2 files, fixed-host providers).
    targets: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    logging: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    # The hotkey's new-miner ramp entry (registry/ramp.py): tier, successes,
    # max_concurrent (None: no cap), open. None: no ramp.
    ramp: Mapping[str, Any] | None = None

    def supplier_routes(self, supplier_id: str = DEFAULT_SUPPLIER_ID) -> list[SupplierRoute]:
        return [r.supplier_route(self, supplier_id) for r in self.routes]

    def fail_bp(self) -> int | None:
        """The worker's measured failure share in basis points, or None while it has
        counted fewer than ``RELIABILITY_MIN_COUNTED`` answers (2026-12-13)."""
        ok, fail, _since = self.reliability
        counted = int(ok) + int(fail)
        if counted < RELIABILITY_MIN_COUNTED:
            return None
        return int(fail) * 10_000 // counted


@dataclass(frozen=True)
class RegistrySnapshot:
    written_at: int
    workers: tuple[SnapshotWorker, ...]
    catalog_sha256: str = ""
    version: int = VERSION  # VERSION_NO_TD_KEY: an older file, no receipt keys in it
    # The epoch's pool (2026-12-13, version 4, optional): ``pool_open`` False when the
    # miners' earnings so far this epoch have reached the closing share of the pool, so the
    # serving side offers no miner route until the next epoch (miners are never quietly paid
    # below their price by an over-full pool). ``pool_fill_bp``: earnings over the pool, in
    # basis points, or None when unknown (the pool is then treated as open).
    pool_open: bool = True
    pool_fill_bp: int | None = None
    # The lockers' set-aside (tokenomics v8, version 5, 2026-12-19): whether requests paid
    # from a lock allowance (``lockers_open``) and card-paid or hotkey requests
    # (``buyers_open``) may use miner routes this epoch. A version 4 file (or one with no
    # pool) carries neither: both are then ``pool_open``, the one gate it does carry.
    lockers_open: bool = True
    buyers_open: bool = True
    # The billing epoch to stamp on relay calls (receipts version 2), or None (an older
    # control process, or the chain unreadable when the file was written).
    epoch_index: int | None = None

    def worker(self, worker_id: str) -> SnapshotWorker | None:
        for w in self.workers:
            if w.worker_id == worker_id:
                return w
        return None

    def supplier_routes(self, supplier_id: str = DEFAULT_SUPPLIER_ID) -> list[SupplierRoute]:
        return [r for w in self.workers for r in w.supplier_routes(supplier_id)]


def _price_of(p: Mapping[str, Any], where: str) -> PriceRow:
    try:
        return full_rates_from_json(p, where)
    except (PriceRowError, MoneyError, KeyError, ValueError) as e:
        raise SnapshotMalformed(f"{where}: {type(e).__name__}") from e


def _price_json(row: PriceRow) -> dict[str, Any]:
    # Every rate (version 4, 2026-12-13): a miner is paid each token class at its own
    # discounted rate, never the base rate for a dearer one.
    return full_rates_json(row)


def worker_document(
    *,
    worker_id: str,
    hotkey: str,
    endpoint: str,
    tls_spki_sha256: str,
    node_secret: NodeSecret,
    providers: Mapping[str, Sequence[str]],
    routes: Sequence[OfferRoute],
    reliability: tuple[int, int, int] = (0, 0, 0),
    td_pubkey: str | None = None,
    targets: Mapping[str, Mapping[str, Any]] | None = None,
    logging: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """One worker's entry. The only place a node secret is turned back into text.

    ``td_pubkey``: the registry's stored TD key for the worker, the one its attestation
    bound; pass exactly that value (``RegistryService.build_snapshot`` does). None leaves
    the field out: receipts from the worker will be "unverifiable"."""
    doc: dict[str, Any] = {
        "worker_id": worker_id,
        "hotkey": hotkey,
        "endpoint": endpoint,
        "tls_spki_sha256": tls_spki_sha256,
        "node_secret": node_secret.reveal(),
        "reliability": {"ok": reliability[0], "fail": reliability[1], "since": reliability[2]},
        "providers": [
            _provider_doc(p, slots, (targets or {}).get(p), (logging or {}).get(p))
            for p, slots in sorted(providers.items())
        ],
        "routes": [
            {
                "route_id": r.route_id,
                "product_id": r.product_id,
                "upstream_model": r.upstream_model,
                "provider": r.provider,
                "class": SupplierClass.MINER.value,
                "price": _price_json(r.price),
                "discount_bp": r.discount_bp,
                "caps": sorted(r.caps),
            }
            for r in sorted(routes, key=lambda r: r.route_id)
        ],
    }
    if td_pubkey is not None:
        doc["td_pubkey"] = td_pubkey
    return doc


def _provider_doc(
    provider: str,
    slots: Sequence[str],
    target: Mapping[str, Any] | None,
    logging_row: Mapping[str, Any] | None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {"provider": provider, "slots": list(slots)}
    if target is not None:
        doc["target"] = dict(target)
    if logging_row is not None:
        doc["logging"] = dict(logging_row)
    return doc


def snapshot_document(
    workers: Sequence[Mapping[str, Any]],
    *,
    written_at: int,
    catalog_sha256: str = "",
    pool: Mapping[str, Any] | None = None,
    epoch_index: int | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": SCHEMA_ID,
        "version": VERSION,
        "written_at": int(written_at),
        "catalog_sha256": catalog_sha256,
        "workers": sorted(workers, key=lambda w: w["worker_id"]),
    }
    if pool is not None:
        doc["pool"] = {"open": bool(pool["open"]), "fill_bp": pool.get("fill_bp")}
        if "lockers_open" in pool or "buyers_open" in pool:
            # The two switches (version 5). Without them the file stays version 4, which
            # every serving build reads (a restart in either order keeps its miners).
            doc["pool"]["lockers_open"] = bool(pool["lockers_open"])
            doc["pool"]["buyers_open"] = bool(pool["buyers_open"])
        else:
            doc["version"] = VERSION_ONE_POOL_GATE
    else:
        doc["version"] = VERSION_ONE_POOL_GATE
    if epoch_index is not None:
        doc["epoch_index"] = int(epoch_index)
    return doc


def write_snapshot(path: str | os.PathLike[str], document: Mapping[str, Any]) -> None:
    """Write the document atomically: temp file in the same directory, fsync, rename.

    The document is checked against the snapshot schema first, so the writer can never
    publish a file its own loader would refuse.
    """
    _validate(document, writing=True)
    target = Path(path)
    data = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:  # make the rename itself durable; best effort
        dfd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
    routes = sum(len(w["routes"]) for w in document["workers"])
    log.info("registry: snapshot written: %d workers, %d routes", len(document["workers"]), routes)


def _refuse_float(text: str) -> Any:
    raise SnapshotMalformed("a float in the snapshot: amounts are integer picodollars")


# What the writer may write: the current version, or version 4 while no stake feature is on
# (``snapshot_document``), so a serving build from before the switches still reads it.
_WRITABLE = (VERSION, VERSION_ONE_POOL_GATE)


def _validate(document: Any, *, writing: bool = False) -> int:
    """Check the document against the schema of its version; return the version. A writer
    is held to the current version (or version 4, ``_WRITABLE``); a reader also accepts the
    older ones."""
    version = document.get("version") if isinstance(document, dict) else None
    allowed = _WRITABLE if writing else _VALIDATORS
    if type(version) is not int or version not in allowed:
        version = VERSION  # an unknown version fails this schema's "const" rule
    validator = _VALIDATORS[version]
    err = jsonschema.exceptions.best_match(validator.iter_errors(document))
    if err is not None:
        # The path and the failed rule only: the message can quote the value, and the
        # value can be a node secret.
        where = "/".join(str(p) for p in err.absolute_path) or "<root>"
        raise SnapshotMalformed(f"snapshot schema: at {where}: failed {err.validator!r}")
    return version


def parse_snapshot(raw: bytes | str, *, now: int, max_age_s: int = DEFAULT_MAX_AGE_S):
    """Parse and check snapshot bytes. Raises ``SnapshotMalformed`` or ``SnapshotStale``."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        doc = json.loads(text, parse_float=_refuse_float, parse_constant=_refuse_float)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise SnapshotMalformed("the snapshot is not JSON") from e
    version = _validate(doc)
    age = int(now) - doc["written_at"]
    if age > max_age_s:
        raise SnapshotStale(f"the snapshot is {age} s old; the limit is {max_age_s} s")
    if age < -MAX_FUTURE_SKEW_S:
        raise SnapshotStale(f"the snapshot is dated {-age} s in the future")

    workers: list[SnapshotWorker] = []
    seen_workers: set[str] = set()
    seen_routes: set[str] = set()
    for w in doc["workers"]:
        if w["worker_id"] in seen_workers:
            raise SnapshotMalformed(f"duplicate worker {w['worker_id']}")
        seen_workers.add(w["worker_id"])
        providers = {p["provider"]: tuple(p["slots"]) for p in w["providers"]}
        if len(providers) != len(w["providers"]):
            raise SnapshotMalformed(f"worker {w['worker_id']}: duplicate provider")
        routes: list[SnapshotRoute] = []
        for r in w["routes"]:
            if r["route_id"] in seen_routes:
                raise SnapshotMalformed(f"duplicate route {r['route_id']}")
            seen_routes.add(r["route_id"])
            if r["provider"] not in providers:
                raise SnapshotMalformed(f"route {r['route_id']}: the worker has no such provider")
            p = r["price"]
            routes.append(
                SnapshotRoute(
                    route_id=r["route_id"],
                    product_id=r["product_id"],
                    upstream_model=r["upstream_model"],
                    provider=r["provider"],
                    price=_price_of(p, f"route {r['route_id']} price"),
                    discount_bp=r["discount_bp"],
                    caps=frozenset(r["caps"]),
                )
            )
        rel = w.get("reliability") or {"ok": 0, "fail": 0, "since": 0}
        workers.append(
            SnapshotWorker(
                worker_id=w["worker_id"],
                hotkey=w["hotkey"],
                endpoint=w["endpoint"],
                tls_spki_sha256=w["tls_spki_sha256"],
                node_secret=NodeSecret(w["node_secret"]),
                providers=providers,
                routes=tuple(routes),
                reliability=(rel["ok"], rel["fail"], rel["since"]),
                td_pubkey=w.get("td_pubkey"),  # never in version 1 (its schema refuses it)
                targets={p["provider"]: p["target"] for p in w["providers"] if "target" in p},
                logging={p["provider"]: p["logging"] for p in w["providers"] if "logging" in p},
                ramp=w.get("ramp"),
            )
        )
    if version == VERSION_NO_TD_KEY:
        log.warning(
            "registry: snapshot version %d carries no TD keys; receipts from its %d workers "
            "are 'unverifiable' until the control process writes version %d",
            version,
            len(workers),
            VERSION,
        )
    pool = doc.get("pool") or {}
    pool_open = bool(pool.get("open", True))
    return RegistrySnapshot(
        written_at=doc["written_at"],
        workers=tuple(workers),
        catalog_sha256=doc.get("catalog_sha256", ""),
        version=version,
        pool_open=pool_open,
        pool_fill_bp=pool.get("fill_bp"),
        # An older file (version 4, or no pool): the one gate it carries is both switches.
        lockers_open=bool(pool.get("lockers_open", pool_open)),
        buyers_open=bool(pool.get("buyers_open", pool_open)),
        epoch_index=doc.get("epoch_index"),
    )


def load_snapshot(
    path: str | os.PathLike[str], *, now: int, max_age_s: int = DEFAULT_MAX_AGE_S
) -> RegistrySnapshot:
    """The serving side's loader. Raises ``SnapshotError`` unless the file is whole,
    well-formed and fresh; on any refusal, serve no miner routes."""
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError as e:
        raise SnapshotMissing("there is no registry snapshot") from e
    except OSError as e:
        raise SnapshotMissing(f"the registry snapshot cannot be read: {type(e).__name__}") from e
    return parse_snapshot(raw, now=now, max_age_s=max_age_s)
