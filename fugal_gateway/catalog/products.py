"""Load the product catalog: products with their list price, and static supplier routes.

The catalog is a versioned JSON file validated against ``catalog.schema.json``. On top of
the schema the loader refuses: float literals anywhere (no float near money), duplicate
product, route or price-row ids, a price row whose stored sha256 does not match its
content, a route for a product that is not listed, a route whose price row (a priced
route's cost, or a reported route's estimate) exceeds its product's retail row on any
rate (the market policy would then sell below cost), and any catalog without exactly one
auto product named ``fugal/auto``.

``free_tier`` (optional, default false) marks a named model the free tier may ask for;
without it a free-tier request is served by ``fugal/auto`` only (``billing.exposure``).
``fugal/auto`` is always open to the free tier.

``max_input_tokens`` (optional, named models only) is a prompt size for a product whose
maker charges more above a size (Claude Haiku 5.5 above 100,000 tokens); the product's
``retail.long_context`` must start at or below it. Until 2026-12-13 the answer handler
refused a larger prompt with a 400; since then it serves it at the long-context rates and
only records it (``Catalog.max_input_tokens``). Since catalogue 15d it is the maker's input
limit wherever every route bills those rates (correction 2026-12-15).

Subsidized routes (2026-12-15, owner approval): a route flagged ``subsidized: true`` (with a
``subsidy_note`` saying who approved it, when and why) is the ONE exception to the rule
above: its price row may be above the product's retail row. The buyer is still billed at
most retail (the market policy's cap); the house pays the difference, within the gateway's
daily subsidy allowance (``billing.subsidy``). The loader refuses the flag on a route that is
not priced (its cost must be known before the call, so the subsidy can be bounded), on a
route that is NOT above retail (the flag would be noise), and without a note.

E2EE products (2026-12-15, owner approval): a product flagged ``e2ee: true`` is served only
end-to-end encrypted to an attested TEE. The loader requires at least one route, every route
a Venice ``e2ee-*`` route, no ``tools`` capability (on the product or any route), and no
``free_tier``.

``context`` (optional, 2026-12-15) is the model's context window as its maker publishes it:
``window_tokens`` (input and output together), ``max_output_tokens``, an optional
``input_limit_tokens`` (only where the maker states one apart from the window), the
``source`` page and the ``read`` date; a figure the maker does not publish is null with a
``missing`` reason; ``served_window_tokens`` (with ``served_note``) where every route of the
product serves less than that window. Information only, for the public feed (``Catalog.contexts``,
``board.context_object``): the gateway enforces the product's own ``max_input_tokens`` and
``max_output_tokens``, never these.

An unknown product is an error, never a free call: ``Catalog.product`` raises
``UnknownProduct`` for any id it does not list. ``fugal/auto`` and ``AUTO_ALIASES``
resolve to the one auto product.

Miner routes are not static; they come from the registry, so the catalog refuses class
``miner``.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from types import MappingProxyType
from typing import Any

import jsonschema

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    AUTO_ALIASES,
    AUTO_PRODUCT_ID,
    OPT_IN_ZDR_SUPPLIER_ID,
    CostSource,
    Product,
    ProductKind,
    SupplierClass,
    SupplierRoute,
    canonical_json,
)

from .capabilities import contradictions
from .prices import PriceRowError, price_row_from_json

SCHEMA_ID = "fugal.gateway.catalog/1"

# The one supplier and model prefix an e2ee product may be routed to
# (``attest.venice_e2ee``: SUPPLIER_ID, MODEL_PREFIX; repeated here so the loader does not
# import the attestation code).
E2EE_SUPPLIER_ID = "venice"
E2EE_MODEL_PREFIX = "e2ee-"
_SCHEMA_PATH = pathlib.Path(__file__).with_name("catalog.schema.json")

# The suppliers whose catalog zdr_endpoints restricts each call itself (provider.zdr and an
# allow-list): the pinned aggregator (selection.router_pick.PINNED_SUPPLIER_ID) and, since
# 2026-12-15, the opt-in zero-retention connection to the same aggregator.
PER_CALL_ZDR_SUPPLIER = "openrouter"
PER_CALL_ZDR_SUPPLIERS = frozenset({PER_CALL_ZDR_SUPPLIER, OPT_IN_ZDR_SUPPLIER_ID})


class CatalogError(ValueError):
    """A catalog file that must not be served from."""


class UnknownProduct(LookupError):
    """The catalog does not list this model. The app decides what that means: by default
    (since 2026-12-05) a 404; with FUGAL_GATEWAY_UNKNOWN_MODEL=auto the router picks."""

    def __init__(self, model_id: str) -> None:
        super().__init__(f"unknown model {model_id!r}")
        self.model_id = model_id


@cache
def catalog_schema() -> Mapping[str, Any]:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def resolve_product_id(model_id: str) -> str:
    """``fugal/auto`` and its pre-rename aliases map to ``fugal/auto``; others are unchanged."""
    return AUTO_PRODUCT_ID if model_id in AUTO_ALIASES else model_id


@dataclass(frozen=True)
class ProductContext:
    """A product's ``context`` block: the maker's published window (2026-12-15)."""

    window_tokens: int | None
    max_output_tokens: int | None
    read: str
    input_limit_tokens: int | None = None
    source: str | None = None
    missing: str | None = None
    note: str | None = None
    served_window_tokens: int | None = None  # every route serves less than the window
    served_note: str | None = None

    @property
    def maker_input_tokens(self) -> int | None:
        """The most input the maker accepts: its stated input limit, else its window."""
        if self.input_limit_tokens is not None:
            return self.input_limit_tokens
        return self.window_tokens


@dataclass(frozen=True)
class Catalog:
    version: str
    sha256: str  # sha256 of the canonical JSON of the whole document
    products: Mapping[str, Product]
    routes: Sequence[SupplierRoute]
    price_rows: Mapping[str, PriceRow] = field(default_factory=dict)  # by row_id
    note: str = ""
    free_tier_ids: frozenset[str] = frozenset()  # named models marked free_tier: true
    # product id -> the most prompt tokens its list price holds for (``max_input_tokens``)
    max_input_tokens: Mapping[str, int] = field(default_factory=dict)
    # route id -> the row the public feed shows for it, where the catalog gives one apart
    # from its ordering estimate (``shown_price``; never read by selection or billing)
    shown_prices: Mapping[str, PriceRow] = field(default_factory=dict)
    # model id -> the official row of a router-menu model that is not a named product
    # (``official_rows``, 2026-12-06): read only by the router's cap (``Gateway.router_cap``)
    official_rows: Mapping[str, PriceRow] = field(default_factory=dict)
    # model id -> a router-menu model's measured provider-side preamble
    # (``official_rows[].input_allowance_tokens``, 2026-12-06, review 2 F5)
    official_allowances: Mapping[str, int] = field(default_factory=dict)
    # model id -> why a router-menu model has no official row (``official_exceptions``)
    official_exceptions: Mapping[str, str] = field(default_factory=dict)
    # product id -> the maker's published context window (``context``, 2026-12-15)
    contexts: Mapping[str, ProductContext] = field(default_factory=dict)

    def menu_model_covered(self, model_id: str) -> bool:
        """Whether a router-menu model is priced by the catalog (a product or an official
        row) or listed as a documented exception (2026-12-06)."""
        return (
            model_id in self.products
            or model_id in self.official_rows
            or model_id in self.official_exceptions
        )

    def free_tier_allows(self, product_id: str) -> bool:
        """Whether a free-tier request may ask for this product: ``fugal/auto`` always, a
        named model only when the catalog marks it ``free_tier: true``."""
        pid = resolve_product_id(product_id)
        return pid == AUTO_PRODUCT_ID or pid in self.free_tier_ids

    def product(self, model_id: str) -> Product:
        """The product a buyer's ``model`` field names. Raises ``UnknownProduct``."""
        if not isinstance(model_id, str):
            raise UnknownProduct(repr(model_id))
        found = self.products.get(resolve_product_id(model_id))
        if found is None:
            raise UnknownProduct(model_id)
        return found

    def is_auto(self, model_id: str) -> bool:
        return resolve_product_id(model_id) == AUTO_PRODUCT_ID

    @property
    def auto(self) -> Product:
        return self.products[AUTO_PRODUCT_ID]

    def routes_for(self, product_id: str) -> tuple[SupplierRoute, ...]:
        pid = self.product(product_id).id
        return tuple(r for r in self.routes if r.product_id == pid)

    def route(self, route_id: str) -> SupplierRoute:
        for r in self.routes:
            if r.route_id == route_id:
                return r
        raise LookupError(f"unknown route {route_id!r}")


def _refuse_float(text: str) -> Any:
    raise CatalogError(f"float literal {text!r} in catalog: amounts are integer picodollars")


def _refuse_constant(text: str) -> Any:
    raise CatalogError(f"non-JSON constant {text} in catalog")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise CatalogError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def parse_catalog_text(text: str | bytes) -> Catalog:
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    try:
        obj = json.loads(
            text,
            parse_float=_refuse_float,
            parse_constant=_refuse_constant,
            object_pairs_hook=_no_duplicate_keys,
        )
    except json.JSONDecodeError as e:
        raise CatalogError(f"catalog is not JSON: {e}") from e
    return parse_catalog(obj)


def load_catalog(path: str | pathlib.Path) -> Catalog:
    return parse_catalog_text(pathlib.Path(path).read_bytes())


def _row(d: Any, where: str, rows: dict[str, PriceRow]) -> PriceRow:
    try:
        row = price_row_from_json(d, where=where)
    except PriceRowError as e:
        raise CatalogError(str(e)) from e
    if row.row_id in rows:
        raise CatalogError(f"{where}: duplicate price row id {row.row_id!r}")
    rows[row.row_id] = row
    return row


def parse_catalog(obj: Any) -> Catalog:
    """Validate a parsed catalog document and build the typed objects."""
    validator = jsonschema.Draft202012Validator(catalog_schema())
    err = jsonschema.exceptions.best_match(validator.iter_errors(obj))
    if err is not None:
        where = "/".join(str(p) for p in err.absolute_path) or "<root>"
        raise CatalogError(f"catalog schema: at {where}: {err.message}")
    if obj["schema"] != SCHEMA_ID:  # the schema pins it; kept explicit
        raise CatalogError(f"unsupported catalog schema {obj['schema']!r}")

    rows: dict[str, PriceRow] = {}
    products: dict[str, Product] = {}
    free_tier: set[str] = set()
    max_input: dict[str, int] = {}
    contexts: dict[str, ProductContext] = {}
    for i, p in enumerate(obj["products"]):
        pid = p["id"]
        where = f"products[{i}] {pid!r}"
        if pid in products:
            raise CatalogError(f"{where}: duplicate product id")
        kind = ProductKind(p["kind"])
        if kind is ProductKind.AUTO and pid != AUTO_PRODUCT_ID:
            raise CatalogError(f"{where}: the auto product must be {AUTO_PRODUCT_ID!r}")
        if kind is ProductKind.MODEL and (pid == AUTO_PRODUCT_ID or pid in AUTO_ALIASES):
            raise CatalogError(f"{where}: {pid!r} is reserved for the auto product")
        retail = None
        if kind is ProductKind.MODEL:
            if "retail" not in p:  # the schema requires it; kept explicit
                raise CatalogError(f"{where}: a named model needs a retail price row")
            retail = _row(p["retail"], f"{where} retail", rows)
        elif "retail" in p:
            raise CatalogError(f"{where}: the auto product's retail is the picked entry's")
        max_out = p.get("max_output_tokens")
        if max_out is not None and (isinstance(max_out, bool) or not isinstance(max_out, int)):
            raise CatalogError(f"{where}: max_output_tokens must be an integer")
        allowance = p.get("input_allowance_tokens")
        if allowance is not None and (
            isinstance(allowance, bool) or not isinstance(allowance, int)
        ):
            raise CatalogError(f"{where}: input_allowance_tokens must be an integer")
        tools_allowance = p.get("tools_allowance_tokens")
        if tools_allowance is not None and (
            isinstance(tools_allowance, bool)
            or not isinstance(tools_allowance, int)
            or tools_allowance < 0
        ):
            raise CatalogError(f"{where}: tools_allowance_tokens must be a whole number")
        if kind is ProductKind.MODEL and tools_allowance is None:
            # Every named model says what its maker adds when tools are present, 0 included,
            # so a new product cannot skip the decision (2026-12-05, review of a5e4f28).
            raise CatalogError(
                f"{where}: a named model needs tools_allowance_tokens (0 when its maker adds "
                "nothing for tools; else the maker's published tool-use prompt with a margin)"
            )
        max_in = p.get("max_input_tokens")
        if max_in is not None:
            if isinstance(max_in, bool) or not isinstance(max_in, int):
                raise CatalogError(f"{where}: max_input_tokens must be an integer")
            if kind is ProductKind.AUTO:
                raise CatalogError(
                    f"{where}: max_input_tokens is for a named model (the auto product's "
                    "price is the picked entry's)"
                )
            # A prompt limit is where the maker's list price stops holding (its dearer
            # long-context tier): the product must carry that tier's rates, starting at or
            # below the limit, so the house never silently absorbs the dearer rate
            # (2026-12-05, review of a5e4f28).
            lc = retail.long_context if retail is not None else None
            if lc is None:
                raise CatalogError(
                    f"{where}: max_input_tokens needs the maker's long-context rates "
                    "(retail.long_context) for prompts above it"
                )
            if lc.above_input_tokens > max_in:
                raise CatalogError(
                    f"{where}: retail.long_context starts above max_input_tokens "
                    f"({lc.above_input_tokens} > {max_in})"
                )
            max_input[pid] = max_in
        if "context" in p:
            contexts[pid] = _context(p["context"], kind, where)
        bad = contradictions(p.get("capabilities"))
        if bad:
            raise CatalogError(f"{where}: capabilities contradict themselves: {'; '.join(bad)}")
        mode = _prompt_caching(p.get("prompt_caching"), where)
        low_write = writes_below_input(retail) if mode != "automatic" else None
        if low_write:
            # A miner's row for such a product has no write rate (registry.offers.miner_price):
            # it earns a write at its discounted input rate while the buyer's cap prices the
            # write at the official write rate; a write rate below the input rate could put
            # the bill under the earning (2026-12-20, tokenomics v8 follow-up).
            raise CatalogError(
                f"{where}: retail {low_write} is below the input rate (a product without "
                "automatic prompt caching needs every write rate at or above input)"
            )
        products[pid] = Product(
            id=pid,
            kind=kind,
            retail=retail,
            caps=frozenset(p.get("caps", ())),
            max_output_tokens=max_out,
            input_allowance_tokens=allowance,
            tools_allowance_tokens=tools_allowance,
            capabilities=dict(p["capabilities"]) if "capabilities" in p else None,
            prompt_caching=mode,
            e2ee=p.get("e2ee") is True,
        )
        if p.get("free_tier") is True and kind is ProductKind.MODEL:
            free_tier.add(pid)
        if p.get("e2ee") is True:
            if kind is not ProductKind.MODEL:
                raise CatalogError(f"{where}: e2ee is for a named model")
            if "tools" in products[pid].caps:
                raise CatalogError(
                    f"{where}: an e2ee product cannot carry tools (both TEE operators drop tool "
                    "definitions under E2EE, docs/VENICE_E2EE.md): remove the tools capability"
                )
            if p.get("free_tier") is True:
                raise CatalogError(f"{where}: an e2ee product is never on the free tier")
    if AUTO_PRODUCT_ID not in products:
        raise CatalogError(f"catalog has no {AUTO_PRODUCT_ID!r} product")

    routes: list[SupplierRoute] = []
    shown: dict[str, PriceRow] = {}
    seen_routes: set[str] = set()
    for i, r in enumerate(obj["routes"]):
        rid = r["route_id"]
        where = f"routes[{i}] {rid!r}"
        if rid in seen_routes:
            raise CatalogError(f"{where}: duplicate route id")
        seen_routes.add(rid)
        product = products.get(r["product_id"])
        if product is None:
            raise CatalogError(f"{where}: unknown product {r['product_id']!r}")
        if r["supplier_id"] == OPT_IN_ZDR_SUPPLIER_ID and not (
            r.get("zdr_endpoints") is True and r.get("zdr_providers")
        ):
            # 2026-12-15: every route of the opt-in zero-retention supplier is restricted to
            # zero-retention endpoints of named providers; it never serves unrestricted.
            raise CatalogError(
                f"{where}: a {OPT_IN_ZDR_SUPPLIER_ID} route needs zdr_endpoints and a "
                "non-empty zdr_providers allow-list"
            )
        cls = SupplierClass(r["class"])
        if cls is SupplierClass.MINER:  # the schema excludes it; kept explicit
            raise CatalogError(f"{where}: miner routes come from the registry, not the catalog")
        source = CostSource(r["cost_source"])
        price_row = _row(r["price"], f"{where} price", rows) if "price" in r else None
        if source is CostSource.PRICED and price_row is None:
            raise CatalogError(f"{where}: a priced route needs a price row")
        subsidized = r.get("subsidized") is True
        if "subsidy_note" in r and not subsidized:
            raise CatalogError(f"{where}: subsidy_note without subsidized: true")
        if subsidized:
            if not str(r.get("subsidy_note") or "").strip():
                raise CatalogError(
                    f"{where}: a subsidized route needs subsidy_note (who approved it, when, why)"
                )
            if source is not CostSource.PRICED or price_row is None:
                raise CatalogError(
                    f"{where}: only a priced route can be subsidized (its cost must be known "
                    "before the call, so the subsidy can be bounded and reserved)"
                )
            if product.retail is None or not above_retail(price_row, product.retail):
                raise CatalogError(
                    f"{where}: subsidized, but its price row is not above the product's retail "
                    "row on any rate: drop the flag"
                )
        if price_row is not None and product.retail is not None and not subsidized:
            # A reported route's row is its estimate (it orders selection; settlement uses
            # the reported cost); a row above list is refused for it all the same.
            above = above_retail(price_row, product.retail)
            if above:
                raise CatalogError(
                    f"{where}: its {above} rate is above the product's retail rate; the "
                    "market policy caps the bill at retail, so every call would sell below cost "
                    "(unless the route is flagged subsidized, with a subsidy_note)"
                )
        if "shown_price" in r:
            if price_row is None:
                raise CatalogError(f"{where}: a shown_price needs a price (the ordering row)")
            shown_row = _row(r["shown_price"], f"{where} shown_price", rows)
            if product.retail is not None and (above := above_retail(shown_row, product.retail)):
                raise CatalogError(f"{where}: its shown {above} rate is above the product's retail")
            shown[rid] = shown_row
        # Route caps default to the product's caps when the route does not list its own.
        caps = frozenset(r["caps"]) if "caps" in r else product.caps
        if product.e2ee:
            if r["supplier_id"] != E2EE_SUPPLIER_ID or not str(r["upstream_model"]).startswith(
                E2EE_MODEL_PREFIX
            ):
                raise CatalogError(
                    f"{where}: product {product.id!r} is e2ee: its only routes are "
                    f"{E2EE_SUPPLIER_ID} {E2EE_MODEL_PREFIX}* routes"
                )
            if "tools" in caps:
                raise CatalogError(f"{where}: a route of an e2ee product cannot carry tools")
        try:
            routes.append(
                SupplierRoute(
                    route_id=rid,
                    supplier_id=r["supplier_id"],
                    cls=cls,
                    product_id=product.id,
                    upstream_model=r["upstream_model"],
                    cost_source=source,
                    price=price_row,
                    caps=caps,
                    pinned=bool(r.get("pinned", False)),
                    # zdr_endpoints: on OpenRouter (the pinned aggregator) every call is
                    # restricted to its zero-retention endpoints, so such a route is a
                    # Zero-retention-only copy (zdr_request). On any other supplier nothing
                    # is sent: the route is zero-retention by the supplier's own policy
                    # (Venice's "private" models) and serves every preset its class admits.
                    zdr=bool(r.get("zdr_endpoints", False)),
                    zdr_request=bool(r.get("zdr_endpoints", False))
                    and r["supplier_id"] in PER_CALL_ZDR_SUPPLIERS,
                    zdr_providers=tuple(r.get("zdr_providers", ())),
                    subsidized=subsidized,
                )
            )
        except ValueError as e:
            raise CatalogError(f"{where}: {e}") from e

    for pid, product in products.items():
        if product.e2ee and not any(r.product_id == pid for r in routes):
            raise CatalogError(f"product {pid!r} is e2ee but has no route")

    official: dict[str, PriceRow] = {}
    allowances: dict[str, int] = {}
    seen: set[str] = set()
    for i, o in enumerate(obj.get("official_rows", ())):
        mid = o["model"]
        where = f"official_rows[{i}] {mid!r}"
        if mid in products or mid in seen:
            raise CatalogError(f"{where}: already priced (a product or an earlier row)")
        seen.add(mid)
        if "retail" not in o and "input_allowance_tokens" not in o:
            raise CatalogError(f"{where}: needs a retail row, an input allowance, or both")
        if "retail" in o:
            row = _row(o["retail"], f"{where} retail", rows)
            if row.cached_in_pico is None:
                raise CatalogError(
                    f"{where}: an official row needs the maker's cached-input rate (without "
                    "one, a router answer's cache reads would be capped at the input rate, "
                    "not 0)"
                )
            official[mid] = row
        if "input_allowance_tokens" in o:
            allowances[mid] = int(o["input_allowance_tokens"])

    return Catalog(
        version=obj["version"],
        sha256=hashlib.sha256(canonical_json(obj)).hexdigest(),
        products=MappingProxyType(products),
        routes=tuple(routes),
        price_rows=MappingProxyType(rows),
        note=obj.get("note", ""),
        free_tier_ids=frozenset(free_tier),
        max_input_tokens=MappingProxyType(max_input),
        shown_prices=MappingProxyType(shown),
        official_rows=MappingProxyType(official),
        official_allowances=MappingProxyType(allowances),
        official_exceptions=MappingProxyType(dict(obj.get("official_exceptions", {}))),
        contexts=MappingProxyType(contexts),
    )


def _context(c: Mapping[str, Any], kind: ProductKind, where: str) -> ProductContext:
    """A product's ``context`` block, checked beyond the schema: every figure has a source,
    every null figure a reason, and the figures agree with each other."""
    where = f"{where} context"
    window, out, inp = c["window_tokens"], c["max_output_tokens"], c.get("input_limit_tokens")
    for name, v in (("window_tokens", window), ("max_output_tokens", out)):
        if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
            raise CatalogError(f"{where}: {name} must be an integer or null")
    if kind is ProductKind.AUTO and any(
        v is not None for v in (window, out, inp, c.get("served_window_tokens"))
    ):
        raise CatalogError(
            f"{where}: the auto product has no window of its own (it is the picked model's)"
        )
    if (window is not None or out is not None) and not c.get("source"):
        raise CatalogError(f"{where}: a figure needs the maker's source page")
    if window is None or out is None:
        if not c.get("missing"):
            raise CatalogError(f"{where}: a null figure needs a missing reason")
    elif "missing" in c:
        raise CatalogError(f"{where}: missing is for a null figure; both figures are set")
    if inp is not None and window is None:
        raise CatalogError(f"{where}: input_limit_tokens needs the window it sits inside")
    if window is not None:
        if out is not None and out > window:
            raise CatalogError(f"{where}: max_output_tokens is above the window ({out} > {window})")
        if inp is not None and inp > window:
            raise CatalogError(
                f"{where}: input_limit_tokens is above the window ({inp} > {window})"
            )
    served = c.get("served_window_tokens")
    if (served is None) != (not c.get("served_note")):
        raise CatalogError(f"{where}: served_window_tokens and served_note go together")
    if served is not None and window is not None and served >= window:
        raise CatalogError(
            f"{where}: served_window_tokens is for a window below the maker's "
            f"({served} >= {window})"
        )
    return ProductContext(
        served_window_tokens=served,
        served_note=c.get("served_note"),
        window_tokens=window,
        max_output_tokens=out,
        read=c["read"],
        input_limit_tokens=inp,
        source=c.get("source"),
        missing=c.get("missing"),
        note=c.get("note"),
    )


PROMPT_CACHING_MODES = ("explicit", "automatic")


def _prompt_caching(value: Any, where: str) -> str | None:
    if value is None:
        return None
    if value not in PROMPT_CACHING_MODES:
        raise CatalogError(f"{where}: prompt_caching must be one of {PROMPT_CACHING_MODES}")
    return str(value)


def writes_below_input(retail: PriceRow | None) -> str | None:
    """The first write rate of ``retail`` (base, long-context or a time window's) that is
    below the input rate of the same rates, named, or None. A write with no rate of its own
    bills at the input rate, so only a stated rate can be below it."""
    if retail is None:
        return None
    blocks: list[tuple[str, PriceRow]] = [("", retail)]
    if retail.long_context is not None:
        blocks.append(("long_context ", retail.long_context.rates))
    blocks.extend((f"windows[{i}] ", w.rates) for i, w in enumerate(retail.windows))
    for label, r in blocks:
        if r.write_rate < r.in_pico:
            return f"{label}cache_write_pico"
        if r.write_1h_rate < r.in_pico:
            return f"{label}cache_write_1h_pico"
    return None


def above_retail(row: PriceRow, retail: PriceRow) -> str | None:
    """The first rate (``input``, ``output``, ``cached input``, ``cache write``, ``1-hour
    cache write``) on which ``row`` charges more than ``retail``, or None. A cached or write
    rate is compared only when the route states one (a route without one has no cache
    price of its own; a cached-heavy call on it may still bill under cost, and that
    shortfall is recorded at run time)."""
    if row.in_pico > retail.in_pico:
        return "input"
    if row.out_pico > retail.out_pico:
        return "output"
    if row.cached_in_pico is not None and row.cached_in_pico > retail.cached_rate:
        return "cached input"
    if row.cache_write_pico is not None and row.cache_write_pico > retail.write_rate:
        return "cache write"
    if row.cache_write_1h_pico is not None and row.cache_write_1h_pico > retail.write_1h_rate:
        return "1-hour cache write"
    return None
