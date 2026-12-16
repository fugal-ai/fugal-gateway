"""The two things a parity run compares: a router entry's pinned call, and a candidate
supplier route.

Router entry file (JSON)::

    {"entry_id": "openai/gpt-6.1-sol@high",
     "request_fields": {"model": "openai/gpt-6.1-sol", "max_tokens": 4096,
                        "reasoning": {"effort": "high"},
                        "provider": {"order": ["openai"], "allow_fallbacks": false}},
     "system_prompt": "...the house system prompt the router sends...",
     "temperature": null,                     # optional; null = the provider default
     "timeout_s": 180,                        # optional
     "price": {"in_pico": 1250000, "out_pico": 10000000},   # the menu price (estimates)
     "request_sha256": "...",                 # optional; checked if present
     "menu_hash": "...", "protocol": 4}       # optional; copied into the record

``request_fields`` is the entry's OWN pinned request, ``Fugal.worker_request(entry, None)``
verbatim: the entry's own ``max_tokens``, never a value a buyer lowered. Its hash is what a
record is keyed on and what ``RouterPick.request_sha256`` carries for every pick of that
entry, capped or not, so one record covers every ``max_tokens`` a buyer may ask for. It is
computed by the same function the router pick and the selector use.

Candidate route file (JSON)::

    {"route": {"route_id": "host-example:example/open-70b", "supplier_id": "host-example",
               "class": "attested_host", "product_id": "example/open-70b",
               "upstream_model": "org/open-70b-instruct", "cost_source": "priced",
               "price": {"in_pico": 300000, "out_pico": 1000000}},
     "upstream_host": "llm.host-example.test",
     "transform_id": "...", "transform_version": "...",      # optional
     "supplier": { ...OpenAICompatSupplier.from_config mapping... }}   # live runs only

The ``route`` object has the catalog's route shape (``data/catalog.example.json``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fugal_gateway.catalog.products import PER_CALL_ZDR_SUPPLIERS
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    CostSource,
    RouterPick,
    SupplierClass,
    SupplierRoute,
    request_sha256,
)
from fugal_gateway.selection.router_pick import pick_model, pinned_route

MAX_INPUT_BYTES = 1024 * 1024
_HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}(:\d{1,5})?$")


class InputError(ValueError):
    """A router entry or candidate route that cannot be used."""


def _read_json(path: str | Path) -> Any:
    p = Path(path)
    if p.stat().st_size > MAX_INPUT_BYTES:
        raise InputError(f"{p.name}: too large")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise InputError(f"{p.name}: not JSON") from None


def _price_row(d: Any, where: str) -> PriceRow:
    if not isinstance(d, Mapping):
        raise InputError(f"{where}: price must be an object")
    try:
        return PriceRow(
            in_pico=d["in_pico"],
            out_pico=d["out_pico"],
            cached_in_pico=d.get("cached_in_pico"),
            row_id=str(d.get("row_id", "")),
            sha256=str(d.get("sha256", "")),
        )
    except (KeyError, ValueError, TypeError):
        raise InputError(f"{where}: price needs integer in_pico and out_pico") from None


def entry_request_hash(entry_request_fields: Mapping[str, Any]) -> str:
    """The hash a parity record is keyed on: ``request_sha256`` over the router entry's OWN
    pinned request (``Fugal.worker_request(entry, None)``), which is what
    ``RouterPick.request_sha256`` is for every pick of that entry. It is NOT the hash of a
    call whose ``max_tokens`` a buyer lowered: such a call is still the same entry, and
    ``select.DefaultSelector`` matches it to this hash after checking that nothing but
    ``max_tokens`` differs. Never re-derived here: if the notion of the pinned request
    changes, it changes in ``contracts.types`` and ``selection``, in one place."""
    return request_sha256(entry_request_fields)


@dataclass(frozen=True)
class RouterEntry:
    entry_id: str
    request_fields: Mapping[str, Any]
    system_prompt: str
    temperature: float | None = None
    timeout_s: float = 180.0
    price: PriceRow | None = None
    menu_hash: str | None = None
    protocol: int | None = None

    @property
    def request_sha256(self) -> str:
        return entry_request_hash(self.request_fields)

    @property
    def model(self) -> str:
        return pick_model(self.as_pick())

    @property
    def max_tokens(self) -> int:
        return int(self.request_fields["max_tokens"])

    def as_pick(self) -> RouterPick:
        """The entry as the router would hand it to the selector when the buyer set no
        smaller ``max_tokens``: the call sent is the entry's own request."""
        return RouterPick(
            entry_id=self.entry_id,
            request_fields=self.request_fields,
            request_sha256=entry_request_hash(self.request_fields),
            p_solve=0.0,
            ranked=(self.entry_id,),
            scores_are_odds=True,
            system_prompt=self.system_prompt,
            timeout_s=self.timeout_s,
            temperature=self.temperature,
        )

    def pinned_route(self) -> SupplierRoute:
        """The exact call the head was scored on, built by the selector's own helper."""
        return pinned_route(self.as_pick(), price=self.price)


def parse_entry(obj: Any) -> RouterEntry:
    if not isinstance(obj, Mapping):
        raise InputError("router entry must be a JSON object")
    entry_id = obj.get("entry_id")
    fields_ = obj.get("request_fields")
    system = obj.get("system_prompt")
    if not isinstance(entry_id, str) or not entry_id:
        raise InputError("router entry needs entry_id")
    if not isinstance(fields_, Mapping):
        raise InputError(
            "router entry needs request_fields (the entry's own request: "
            "Fugal.worker_request(entry, None) verbatim)"
        )
    model, mtok = fields_.get("model"), fields_.get("max_tokens")
    if not isinstance(model, str) or not model:
        raise InputError("request_fields must name the model")
    if isinstance(mtok, bool) or not isinstance(mtok, int) or mtok < 1:
        raise InputError("request_fields.max_tokens must be a positive integer")
    if not isinstance(system, str):
        raise InputError("router entry needs system_prompt (the house prompt the router sends)")
    temp = obj.get("temperature")
    if temp is not None and (isinstance(temp, bool) or not isinstance(temp, int | float)):
        raise InputError("temperature must be a number or null")
    timeout = obj.get("timeout_s", 180)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        raise InputError("timeout_s must be a positive number")
    protocol = obj.get("protocol")
    if protocol is not None and (isinstance(protocol, bool) or not isinstance(protocol, int)):
        raise InputError("protocol must be an integer")
    menu_hash = obj.get("menu_hash")
    if menu_hash is not None and not isinstance(menu_hash, str):
        raise InputError("menu_hash must be text")
    entry = RouterEntry(
        entry_id=entry_id,
        request_fields=json.loads(json.dumps(fields_)),  # a private plain-JSON copy
        system_prompt=system,
        temperature=None if temp is None else float(temp),
        timeout_s=float(timeout),
        price=_price_row(obj["price"], "router entry") if obj.get("price") is not None else None,
        menu_hash=menu_hash,
        protocol=protocol,
    )
    claimed = obj.get("request_sha256")
    if claimed is not None and claimed != entry.request_sha256:
        raise InputError(
            "request_sha256 in the entry file does not match its request_fields under the "
            "selector's hash: the file is stale or was edited"
        )
    return entry


def load_entry(path: str | Path) -> RouterEntry:
    return parse_entry(_read_json(path))


@dataclass(frozen=True)
class CandidateRoute:
    route: SupplierRoute
    upstream_host: str
    transform_id: str | None = None
    transform_version: str | None = None
    supplier_config: Mapping[str, Any] | None = field(default=None, repr=False)
    # Miner routes only: the relay path (``provider``, ``wire``, ``extra_allowlist``) as
    # the gateway's approved upstream list states it, and how to reach the gateway that
    # serves it (``base_url``, ``key_env``, ``product_max_output_tokens``).
    relay: Mapping[str, Any] | None = None
    gateway: Mapping[str, Any] | None = field(default=None, repr=False)


def parse_candidate(obj: Any) -> CandidateRoute:
    if not isinstance(obj, Mapping) or not isinstance(obj.get("route"), Mapping):
        raise InputError("candidate file needs a route object")
    r = obj["route"]
    try:
        cls = SupplierClass(r["class"])
        source = CostSource(r["cost_source"])
        rid, sid, pid, model = r["route_id"], r["supplier_id"], r["product_id"], r["upstream_model"]
    except (KeyError, ValueError):
        raise InputError(
            "candidate route needs route_id, supplier_id, class, product_id, upstream_model "
            "and cost_source (catalog route shape)"
        ) from None
    if not all(isinstance(v, str) and v for v in (rid, sid, pid, model)):
        raise InputError("candidate route ids and model must be non-empty text")
    price_row = _price_row(r["price"], "candidate route") if r.get("price") is not None else None
    try:
        route = SupplierRoute(
            route_id=rid,
            supplier_id=sid,
            cls=cls,
            product_id=pid,
            upstream_model=model,
            cost_source=source,
            price=price_row,
            caps=frozenset(r.get("caps", ())),
            miner_hotkey=r.get("miner_hotkey"),
            worker_id=r.get("worker_id"),
            # A catalog zero-retention route keeps its restriction in the parity tool too
            # (2026-12-05): every call it makes carries provider.zdr and provider.only.
            # On a supplier other than OpenRouter the flag is the supplier's policy only
            # (catalog.products.PER_CALL_ZDR_SUPPLIERS; docs/CONTRACTS.md 3b).
            zdr=bool(r.get("zdr_endpoints", False)),
            zdr_request=bool(r.get("zdr_endpoints", False)) and sid in PER_CALL_ZDR_SUPPLIERS,
            zdr_providers=tuple(r.get("zdr_providers", ())),
        )
    except ValueError as e:
        raise InputError(f"candidate route: {e}") from None
    host = obj.get("upstream_host")
    if not isinstance(host, str) or not _HOST.match(host):
        raise InputError("candidate needs upstream_host (a host name, no scheme or path)")
    cfg = obj.get("supplier")
    if cfg is not None:
        if not isinstance(cfg, Mapping):
            raise InputError("candidate supplier config must be an object")
        base = cfg.get("base_url")
        cfg_host = urlsplit(base).netloc if isinstance(base, str) else ""
        if cfg_host != host:
            raise InputError("candidate supplier base_url host does not match upstream_host")
        if cfg.get("supplier_id") != sid or cfg.get("class") != cls.value:
            raise InputError("candidate supplier config names another supplier id or class")
    for k in ("transform_id", "transform_version"):
        if obj.get(k) is not None and not isinstance(obj.get(k), str):
            raise InputError(f"{k} must be text")
    relay, gateway = obj.get("relay"), obj.get("gateway")
    if cls is SupplierClass.MINER:
        if cfg is not None:
            raise InputError("a miner candidate is reached through a gateway, not a supplier")
        if not isinstance(relay, Mapping):
            raise InputError(
                "a miner candidate needs relay: {provider, wire[, extra_allowlist]} (the "
                "provider's entry in the gateway's approved upstream list)"
            )
        if not isinstance(relay.get("provider"), str) or relay.get("wire") not in (
            "openai",
            "anthropic",
            "gemini",
        ):
            raise InputError("relay needs provider (text) and wire (openai, anthropic, gemini)")
        allow = relay.get("extra_allowlist", [])
        if not isinstance(allow, list) or not all(isinstance(a, str) for a in allow):
            raise InputError("relay extra_allowlist must be a list of field names")
        for name in ("reasoning", "force_body", "force_body_siblings"):
            if relay.get(name) is not None and not isinstance(relay[name], Mapping):
                raise InputError(
                    f"relay {name} must be the provider entry's {name} object from upstreams.json"
                )
        if gateway is not None:
            if not isinstance(gateway, Mapping):
                raise InputError("gateway must be an object")
            base = gateway.get("base_url")
            if not isinstance(base, str) or not base.startswith(("https://", "http://")):
                raise InputError("gateway base_url must be an http(s) URL")
            if not isinstance(gateway.get("key_env"), str) or not gateway["key_env"]:
                raise InputError("gateway key_env must name the variable holding an API key")
            pte = gateway.get("parity_token_env")
            if not isinstance(pte, str) or not pte:
                raise InputError(
                    "gateway parity_token_env must name the variable holding the operator's "
                    "parity call token (the gateway's FUGAL_GATEWAY_PARITY_CALL_TOKEN_SHA256)"
                )
            mot = gateway.get("product_max_output_tokens")
            if isinstance(mot, bool) or not isinstance(mot, int) or mot < 1:
                raise InputError(
                    "gateway product_max_output_tokens must be the catalog's "
                    "max_output_tokens for the product (an integer)"
                )
    elif relay is not None or gateway is not None:
        raise InputError("relay and gateway are for miner candidates only")
    return CandidateRoute(
        route=route,
        upstream_host=host,
        transform_id=obj.get("transform_id"),
        transform_version=obj.get("transform_version"),
        supplier_config=cfg,
        relay=dict(relay) if isinstance(relay, Mapping) else None,
        gateway=dict(gateway) if isinstance(gateway, Mapping) else None,
    )


def load_candidate(path: str | Path) -> CandidateRoute:
    return parse_candidate(_read_json(path))
