"""Shared builders for the selection tests: fake suppliers, routes, picks, records.

The signing keys are generated fresh in memory for each test run. Nothing here is a real
key and nothing is written outside a test's temporary directory.
"""

from __future__ import annotations

import base64
import copy
from collections.abc import Mapping, Sequence
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    CostSource,
    Product,
    ProductKind,
    RouterPick,
    SupplierClass,
    SupplierRoute,
    request_sha256,
)
from fugal_gateway.selection.parity import public_key_bytes, sign_record, write_record

TRUSTED = Ed25519PrivateKey.generate()
UNTRUSTED = Ed25519PrivateKey.generate()
TRUSTED_ID = "parity-test-1"
UNTRUSTED_ID = "somebody-else"
PUBLIC_KEYS = {TRUSTED_ID: public_key_bytes(TRUSTED.public_key())}

AUTO = Product(id="fugal/auto", kind=ProductKind.AUTO, caps=frozenset({"tools", "stream"}))
RETAIL = PriceRow(in_pico=1_000_000, out_pico=3_000_000, row_id="retail")
HOTKEY_A = "5" + "A" * 47
HOTKEY_B = "5" + "B" * 47

PICK_FIELDS: dict[str, Any] = {
    "model": "m/a",
    "max_tokens": 4096,
    "reasoning": {"effort": "high"},
    "provider": {"order": ["alpha", "beta"], "allow_fallbacks": False},
}


UPSTREAM_HOST = "api.example.test"


class FakeSupplier:
    """Lists routes. ``stream`` and ``cost`` are never reached by selection. Its
    ``base_url`` host is the one ``record_doc`` signs by default."""

    def __init__(
        self, supplier_id: str, cls: SupplierClass, routes: Sequence[SupplierRoute] = ()
    ) -> None:
        self.supplier_id = supplier_id
        self.cls = cls
        self.base_url = f"https://{UPSTREAM_HOST}/v1"
        self._routes = list(routes)
        self.fail = False

    def routes(self) -> Sequence[SupplierRoute]:
        if self.fail:
            raise RuntimeError("registry unreachable")
        return list(self._routes)

    def add(self, *routes: SupplierRoute) -> None:
        self._routes.extend(routes)

    def stream(self, route, req, *, request_id):  # pragma: no cover
        raise AssertionError("selection never streams")

    def cost(self, route, usage, raw_cost):  # pragma: no cover
        raise AssertionError("selection never prices a real call")


def named(product_id: str = "m/a", retail: PriceRow | None = RETAIL, caps=frozenset()) -> Product:
    return Product(id=product_id, kind=ProductKind.MODEL, retail=retail, caps=frozenset(caps))


def route(
    route_id: str,
    supplier_id: str,
    cls: SupplierClass,
    *,
    product_id: str = "m/a",
    upstream_model: str | None = None,
    in_pico: int | None = None,
    out_pico: int | None = None,
    caps=frozenset(),
    pinned: bool = False,
    hotkey: str | None = None,
    worker_id: str | None = None,
    upstream_class: SupplierClass | None = SupplierClass.MAKER,
) -> SupplierRoute:
    """A route; priced when ``in_pico`` is given, cost-reported otherwise. A miner route's
    relay calls a maker unless ``upstream_class`` says otherwise (None: unknown)."""
    row = None
    if in_pico is not None:
        row = PriceRow(in_pico=in_pico, out_pico=in_pico if out_pico is None else out_pico)
    if cls is SupplierClass.MINER and hotkey is None:
        hotkey = HOTKEY_A
    return SupplierRoute(
        route_id=route_id,
        supplier_id=supplier_id,
        cls=cls,
        product_id=product_id,
        upstream_model=upstream_model or product_id,
        cost_source=CostSource.PRICED if row is not None else CostSource.REPORTED,
        price=row,
        caps=frozenset(caps),
        pinned=pinned,
        miner_hotkey=hotkey,
        worker_id=worker_id,
        upstream_class=upstream_class if cls is SupplierClass.MINER else None,
    )


def make_pick(
    fields: Mapping[str, Any] | None = None, entry_id: str = "m/a@high", **over: Any
) -> RouterPick:
    request = copy.deepcopy(dict(PICK_FIELDS if fields is None else fields))
    kw: dict[str, Any] = {
        "entry_id": entry_id,
        "request_fields": request,
        "request_sha256": request_sha256(request),
        "p_solve": 0.8,
        "ranked": (entry_id,),
        "scores_are_odds": True,
        "system_prompt": "house",
        "timeout_s": 180.0,
        "temperature": None,
    }
    kw.update(over)
    return RouterPick(**kw)


def record_doc(
    *,
    request_hash: str,
    route_id: str,
    entry_id: str = "m/a@high",
    supplier_class: str = "maker",
    upstream_model: str = "m/a",
    verdict: str = "pass",
    mode: str = "live",
    passed: bool = True,
    approval_ref: str | None = "owner-approval-0001",
    started_at: str = "2026-11-26T12:00:00+00:00",
    record_id: str = "parity-0001",
    upstream_host: str = UPSTREAM_HOST,
) -> dict[str, Any]:
    """An unsigned record. The defaults describe a real, approved, passing run."""
    arm = {"correct": 180, "n": 200, "tokens_in": 40_000, "tokens_out": 90_000, "cost_pico": 7}
    run: dict[str, Any] = {"started_at": started_at, "tool_version": "0.0.1", "mode": mode}
    if approval_ref is not None:
        run["approval_ref"] = approval_ref
    return {
        "schema": "fugal.parity/1",
        "record_id": record_id,
        "entry_id": entry_id,
        "entry_request_sha256": request_hash,
        "route": {
            "route_id": route_id,
            "supplier_class": supplier_class,
            "upstream_host": upstream_host,
            "upstream_model": upstream_model,
        },
        "sample": {"set_id": "set-1", "set_sha256": "ab" * 32, "n": 200, "grader_id": "exact"},
        "pinned": dict(arm),
        "candidate": dict(arm),
        "test": {"kind": "tost", "margin_bp": 300, "alpha_bp": 500, "passed": passed},
        "run": run,
        "verdict": verdict,
    }


def doc_for(r: SupplierRoute, pick: RouterPick, **over: Any) -> dict[str, Any]:
    """An unsigned passing record for this route and this pick."""
    kw: dict[str, Any] = {
        "request_hash": pick.request_sha256,
        "route_id": r.route_id,
        "entry_id": pick.entry_id,
        "supplier_class": r.cls.value,
        "upstream_model": r.upstream_model,
    }
    kw.update(over)
    return record_doc(**kw)


def signed(doc: Mapping[str, Any], key: Ed25519PrivateKey = TRUSTED, key_id: str = TRUSTED_ID):
    return sign_record(doc, key, key_id)


def grant(root, r: SupplierRoute, pick: RouterPick, **over: Any):
    """Write a genuine passing record that lets ``r`` serve ``pick``."""
    return write_record(root, signed(doc_for(r, pick, **over)))


def break_signature(doc: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(dict(doc))
    raw = bytearray(base64.b64decode(out["signature"]["ed25519"]))
    raw[0] ^= 0x01
    out["signature"]["ed25519"] = base64.b64encode(bytes(raw)).decode()
    return out
