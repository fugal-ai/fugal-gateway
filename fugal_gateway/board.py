"""The price board: every route that could serve each catalog product right now, what it
costs, what a buyer would pay, whether selection admits it, and which one selection would
choose (``fugal-gateway routes``).

The board does not re-implement selection. For each product it calls the selector's own
``select`` (the method every answer request calls) for a request whose API key allows every
supplier (the ``all`` tier: since 2026-12-14 every request is selected under it, narrowed
only by the key's supplier list), and reads the reasons a route is dropped from
``DefaultSelector.refusal``, which is the admission rule ``select`` applies. Prices a
buyer would pay come from ``billing.pricing.compute_charge``, the function that bills real requests.

What the board cannot know by itself: the serving process's circuit marks (routes out after
recent failures, or saturated). ``fugal-gateway routes`` reads them from the running
gateway's operator ``/health`` (``routes_out``) when it can, and says so when it cannot.

Rules selection applies besides "cheapest eligible route" (shown on the board):

- the order key is the buyer's expected charge for one million input plus one million
  output tokens (``DefaultSelector.order_amount``), not the input or output price alone;
- a route without its own price row (OpenRouter, which reports what it charged after the
  call) is estimated at the product's list price for ordering;
- exact ties are broken by a fixed rule (class: maker, cloud, attested host, host,
  aggregator, then miners, resellers, marketplaces; then route id), except between miner
  workers, who share the traffic by a uniform random shuffle on every request (the miner
  "lottery");
- a key's supplier list drops every route of a supplier it does not list (the board shows
  the order for a key that allows every supplier: who serves first, who is failover);
- the markup in force is the billing configuration's own (``PricingConfig.describe``),
  per class, the same the order key uses;
- the buyer prices include the demand fee (tokenomics v8, rule 2) at the ``u`` serve holds
  now (``demand_u_ppb``; 0 or the switch off: today's prices) and the card share
  (``FUGAL_CARD_FEE_BPS``, 0 by default), as a card-paying buyer is charged, and so does the
  order key (``DefaultSelector.with_demand``): routes are ordered by the buyer's price, fee
  included, exactly as a paying request admitted now is ordered;
- a miner worker offering several routes for one product keeps only its cheapest;
- rate-limited (saturated) routes go last; a conversation's previous route goes first
  while it is eligible and not saturated (prompt-cache affinity);
- miner routes serve only paid requests that hold a worst-case reservation, never the
  free tier;
- ``fugal/auto``: every router pick is served on the pinned OpenRouter call for the
  picked entry; another route is used only with a passing, signed parity record.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fugal_gateway import labels
from fugal_gateway.attest.venice_e2ee import DEFAULT_MAX_AGE_S
from fugal_gateway.billing.pricing import (
    PricingConfig,
    PricingError,
    compute_charge,
    miner_row_above,
)
from fugal_gateway.catalog import Catalog
from fugal_gateway.contracts.money import PriceRow, Usage, pico_to_usd_text, price
from fugal_gateway.contracts.types import (
    AUTO_PRODUCT_ID,
    E2EE_ATTESTATIONS,
    Cost,
    CostSource,
    PayTier,
    Product,
    ProductKind,
    SelectionInput,
    SupplierClass,
    SupplierRoute,
    TrustTier,
    effective_class,
    tier_needed,
    zdr_admits_class,
)

MILLION_IN = Usage(input_tokens=1_000_000)
MILLION_OUT = Usage(output_tokens=1_000_000)
MILLION_CACHED = Usage(input_tokens=1_000_000, cached_tokens=1_000_000)


def usd(pico: int | None) -> str | None:
    """Picodollars as dollars with up to six places, for display; None stays None."""
    if pico is None:
        return None
    text = pico_to_usd_text(pico, 6)
    return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass
class RouteLine:
    route_id: str
    supplier_id: str
    supplier_class: str
    kind: str  # "pinned aggregator", "gateway-side <class>", "miner <hotkey prefix>"
    tier_needed: str  # the lowest supply tier that admits it: direct or all
    cost_source: str
    supplier_in: str | None  # USD per million tokens; None when reported after the call
    supplier_out: str | None
    buyer_in: str | None  # what a paid buyer would be charged, USD per million tokens
    buyer_out: str | None
    # Selection's key: 1M in + 1M out, the buyer's expected charge (with the demand fee at
    # the board's ``u``, as selection orders a paying request: ``DefaultSelector.with_demand``).
    order_amount: str | None
    eligible_all: str  # "yes", or why not (for a key that allows every supplier)
    saturated: bool
    note: str = ""
    upstream_class: str | None = None  # a miner route: the class of its relay's upstream
    markup: str = ""  # the rule in force: "cost x 1.4" or "cost + 5% (capped at list)"
    price_source: str = "catalog"  # "catalog", or "refreshed" when the price book's row is used
    # The buyer's charge for one million input (output) tokens, exact integer picodollars:
    # what ``buyer_in`` / ``buyer_out`` show rounded to 6 places.
    buyer_in_pico: int | None = None
    buyer_out_pico: int | None = None
    # A miner route: the provider-side logging state behind it (verified_off, enabled,
    # unknown, not_verifiable); None for other routes.
    upstream_logging: str | None = None
    # A miner route: its worker's reported/estimated input ratio on this model over the
    # last hour (``billing.input_ratio``); None without samples or for other routes.
    input_ratio: float | None = None
    # The route's properties (``SupplierRoute.zdr``: keeps nothing; ``.attested``: sealed)
    # and its public name (``labels``): a company, or "Independent operator (TEE)" for a
    # miner, with the company it resells in ``resold_from`` when known. What the public feed
    # shows.
    zdr: bool = False
    attested: bool = False
    # End-to-end encrypted to the TEE right now (2026-12-15, additive): the route's
    # ``attested_by`` is one of ``E2EE_ATTESTATIONS`` (a Venice e2ee-* route, offered only
    # while its model's attestation is fresh).
    e2ee: bool = False
    # Zero retention a buyer can opt into (2026-12-15, additive): the route keeps nothing
    # (``zdr``) AND its class is on the zero-retention whitelist (``zdr_admits_class``: never
    # a reseller, a marketplace, or an aggregator behind a miner).
    zero_retention: bool = False
    label: str = ""
    resold_from: str | None = None
    # When the supplier's own price source last showed this route's price (Unix seconds),
    # from the price refresh; None when no refresh confirmed it (a hand-entered row).
    price_checked_at: int | None = None
    # The most a request through this route is charged at current offers (the feed's
    # ``price_max``, 2026-12-15 seventh entry; before it, the figure the feed showed as the
    # price): SayGM's highest current offer under the billing code where it is known; else,
    # for a route whose cost is reported after the call, the official price (the only bound
    # on its bill); else (a route priced from its own row) None: the max is buyer_*.
    # Selection never reads it.
    shown_in_pico: int | None = None
    shown_out_pico: int | None = None
    # The buyer charge for one million cached-read input tokens at the max (2026-12-14, the
    # feed's per-supplier ``cached_in``; since 2026-12-15 seventh entry the cached side of
    # ``price_max``): from the shown row where there is one, else for a reported-cost route
    # the official cached rate, else the route's own row.
    cached_in_pico: int | None = None
    # The TYPICAL buyer charge per million tokens (2026-12-15, seventh entry: the feed's
    # ``price``): what a request through this route is usually charged. A route that reports
    # its cost: the measured median share of the official price customers were charged
    # (``typical.py``) where there is one, else its own price row (SayGM: its floor, the
    # offer its cheapest routing takes); never above the max (``shown_*`` / ``buyer_*``).
    # A route priced from its own row: the same as ``buyer_*`` (exact). None when unpriced.
    typical_in_pico: int | None = None
    typical_out_pico: int | None = None
    typical_cached_in_pico: int | None = None
    # Where the typical figure comes from: "measured" (the journal's median), "estimate"
    # (the route's own estimate row; its cost is reported after the call), "list" (no row of
    # its own: estimated at the official price), "exact" (the route's own row is the bill).
    price_basis: str | None = None
    # With "measured": {"requests" (at least), "window_s", "as_of"}; else None.
    price_measured: dict[str, int] | None = None


@dataclass
class ProductBoard:
    product_id: str
    kind: str
    list_in: str | None
    list_out: str | None
    routes: list[RouteLine] = field(default_factory=list)
    # The route id selection calls first for a key that allows every supplier, or None
    # (503), and the route ids sharing first place (the miner lottery).
    choice_all: str | None = None
    ties_all: list[str] = field(default_factory=list)
    # Every admitted route id in selection's order for such a key (the first serves, the
    # rest are failover, in order): what the feed's ``suppliers`` follows.
    order_all: list[str] = field(default_factory=list)
    note: str = ""
    # Miner offers of this product not served because the offered model failed its own
    # check (``model_checks``), each "<worker> <provider>: <plain reason>".
    unavailable: list[str] = field(default_factory=list)


def _kind(r: SupplierRoute, pinned_supplier_id: str) -> str:
    if r.cls is SupplierClass.MINER:
        return f"miner {(r.miner_hotkey or '')[:8]} -> {effective_class(r).value}"
    if r.supplier_id == pinned_supplier_id and r.cls is SupplierClass.AGGREGATOR:
        return "pinned aggregator"
    return f"gateway-side {r.cls.value}"


def _list_now(row: PriceRow | None, when: Any = None) -> PriceRow | None:
    """The official rates in force at ``when`` (now by default: a maker's time windows),
    short context."""
    if row is None:
        return None
    import datetime as dt

    return row.in_force(when or dt.datetime.now(dt.UTC)).for_input(0)


def _per_million(row: PriceRow | None) -> tuple[str | None, str | None]:
    if row is None:
        return None, None
    return usd(price(row, MILLION_IN)), usd(price(row, MILLION_OUT))


def _miner_rates(r: SupplierRoute, product: Product) -> SupplierRoute | None:
    """A miner route as the price list reads it: its row at its SHORT-context rates, the
    same reading ``_list_now`` gives the official row it is capped at. Other routes, and a
    miner route without a row or on a product without an official row, are unchanged.

    The billing code checks a miner's row against the official row at every request size
    (``billing.pricing.miner_row_above``) and earns it at the rates for the request's size
    (``price_for_size``). Against the short-context official row alone, a miner row that
    carries the maker's long-context rates (every miner row on such a product:
    ``registry.offers.miner_price`` discounts every rate) was refused as "priced above
    retail" and its figures were None, so the model's price on ``/v1/prices`` was null
    whenever a miner came first (2026-12-20). None (no figure, as before) when the row is
    above the official row in force now at any size: ``compute_charge`` refuses such a row
    on every request (``handlers/charge.py`` bills it capped and records the anomaly), so
    the list shows no price for it, exactly as before."""
    if r.cls is not SupplierClass.MINER or r.price is None or product.retail is None:
        return r
    import datetime as dt

    if miner_row_above(r, product.retail.in_force(dt.datetime.now(dt.UTC))):
        return None
    return dataclasses.replace(r, price=r.price.for_input(0))


def _buyer(
    r: SupplierRoute, product: Product, pricing: PricingConfig, demand_u_ppb: int = 0
) -> tuple[int | None, int | None, str]:
    """What a paid buyer is charged per million tokens in and out, from the billing code.
    A route with no price row is estimated at the list price, as selection estimates it.

    These are RATES, so the official price they are capped at is the one the board prints
    as the list price (``_list_now``: the rates in force now, short context). A million
    tokens is only the unit: priced as one request against the product's whole row, the
    input figure would cross a maker's long-context threshold and be capped at the
    long-context rate, above the list price shown beside it (2026-12-10: 16 models showed
    an input price 5% over official while their bills were capped). A miner route's own
    row is read the same way (``_miner_rates``)."""
    retail = _list_now(product.retail)
    read = _miner_rates(r, product)
    if read is None:
        return None, None, ""
    r = read
    row = r.price if r.price is not None else retail
    note = "" if r.price is not None else "cost reported after each call; estimated at list"
    if row is None:
        return None, None, "no price known before the call"
    out: list[int | None] = []
    for usage in (MILLION_IN, MILLION_OUT):
        cost = Cost(pico=price(row, usage), source=CostSource.PRICED)
        try:
            charge = compute_charge(
                r,
                usage,
                cost,
                retail,
                PayTier.PAID,
                pricing,
                demand_u_ppb=demand_u_ppb,
                card_funded=True,
            )
            out.append(charge.bill_pico)
        except PricingError:
            out.append(None)
    return out[0], out[1], note


def _buyer_cached(
    r: SupplierRoute,
    row: PriceRow | None,
    product: Product,
    pricing: PricingConfig,
    demand_u_ppb: int = 0,
) -> int | None:
    """What a paid buyer is charged for one million cached-read input tokens through ``r``
    priced at ``row`` (its shown row, else its own), by the billing code and under the same
    official cap as ``_buyer`` (the rates in force now, short context). None when the route
    has no own row (a reported cost: the cached rate is not known before the call) or the
    billing code cannot price it. A miner route's row is read at its short-context rates
    (``_miner_rates``)."""
    if row is None:
        return None
    retail = _list_now(product.retail)
    read = _miner_rates(dataclasses.replace(r, price=row), product)
    if read is None or read.price is None:
        return None
    row = read.price
    cost = Cost(pico=price(row, MILLION_CACHED), source=CostSource.PRICED)
    try:
        return compute_charge(
            read,
            MILLION_CACHED,
            cost,
            retail,
            PayTier.PAID,
            pricing,
            demand_u_ppb=demand_u_ppb,
            card_funded=True,
        ).bill_pico
    except PricingError:
        return None


def _ceil(share: Any, pico: int) -> int:
    """``share * pico`` rounded up to a whole picodollar (never shows less than measured)."""
    num, den = share.numerator * pico, share.denominator
    return -(-num // den)


def _typical(
    r: SupplierRoute,
    product: Product,
    figure: Any,
    buyer: tuple[int | None, int | None],
    own_cached: int | None,
    most: tuple[int | None, int | None, int | None],
) -> tuple[int | None, int | None, int | None, str | None, dict[str, int] | None]:
    """A route's typical charge per million tokens in, out and cached in, its basis and the
    sample behind a measured figure. ``figure``: the route's measured ``typical.Typical`` for
    its supplier, or None; ``buyer``: its ordering row through the billing code;
    ``own_cached``: the cached rate of that row; ``most``: the max (in, out, cached). Each
    side is held at or below the max, which is itself at or below the official price."""

    def held(v: int | None, cap: int | None) -> int | None:
        return v if v is None or cap is None else min(v, cap)

    reported = r.cost_source is CostSource.REPORTED
    retail = _list_now(product.retail)
    if reported and figure is not None and retail is not None:
        share = figure.share
        return (
            held(_ceil(share, price(retail, MILLION_IN)), most[0]),
            held(_ceil(share, price(retail, MILLION_OUT)), most[1]),
            None if most[2] is None else held(_ceil(share, price(retail, MILLION_CACHED)), most[2]),
            "measured",
            figure.public(),
        )
    if buyer[0] is None or buyer[1] is None:
        return None, None, None, None, None
    basis = "exact" if not reported else ("estimate" if r.price is not None else "list")
    return (
        held(buyer[0], most[0]),
        held(buyer[1], most[1]),
        held(own_cached, most[2]),
        basis,
        None,
    )


def _first_place(selector: Any, ordered: Sequence[SupplierRoute], inp: SelectionInput) -> list[str]:
    """Miner routes that tie with the first one on selection's order key: the uniform
    shuffle decides among them on every request. Ties between other routes are broken by
    the fixed rule, so they are never "random"."""
    if len(ordered) < 2 or ordered[0].cls is not SupplierClass.MINER:
        return []
    head = ordered[0]

    def key(r: SupplierRoute) -> tuple[Any, ...]:
        # The selector's own tie: the amount, then the fee-free amount (rule 2), which
        # breaks ties between routes whose fee made their amounts equal.
        base = getattr(selector, "base_amount", None)
        return (
            selector.saturated(r.route_id),
            selector.order_amount(r, inp),
            base(r, inp) if callable(base) else None,
        )

    first = key(head)
    same = [r.route_id for r in ordered if r.cls is SupplierClass.MINER and key(r) == first]
    return same if len(same) > 1 else []


def _logging_line(selector: Any, r: SupplierRoute) -> str | None:
    if r.cls is not SupplierClass.MINER:
        return None
    supplier = next(
        (s for s in getattr(selector, "_suppliers", ()) if s.supplier_id == r.supplier_id), None
    )
    read = getattr(supplier, "logging_for", None)
    return str(read(r)) if callable(read) else None


def _resold_from(selector: Any, r: SupplierRoute) -> str | None:
    """A miner route: the company of the relay provider it calls, when known."""
    if r.cls is not SupplierClass.MINER:
        return None
    supplier = next(
        (s for s in getattr(selector, "_suppliers", ()) if s.supplier_id == r.supplier_id), None
    )
    read = getattr(supplier, "upstream_provider", None)
    provider = read(r) if callable(read) else None
    return labels.company(provider or labels.miner_provider(r.route_id))


def _price_source(r: SupplierRoute, catalog: Catalog) -> str:
    """ "refreshed" when the route offers a row other than its catalog row (the price
    refresh applied a new one), else "catalog" (miner rows come from the registry)."""
    if r.cls is SupplierClass.MINER:
        return "registry"
    try:
        listed = catalog.route(r.route_id).price
    except LookupError:
        return "catalog"
    return "refreshed" if r.price is not None and r.price != listed else "catalog"


def build_board(
    catalog: Catalog,
    selector: Any,
    pricing: PricingConfig,
    *,
    pinned_supplier_id: str = "openrouter",
    input_ratios: Any = None,
    unavailable: Mapping[str, Sequence[str]] | None = None,
    checked_at: Callable[[str], int | None] | None = None,
    shown_for: Callable[[str], tuple[PriceRow, int | None] | None] | None = None,
    typical_for: Callable[[str, str], Any] | None = None,
    demand_u_ppb: int = 0,
) -> list[ProductBoard]:
    """One ``ProductBoard`` per catalog product, the router product first. ``checked_at``:
    the price book's ``checked_at`` (when the refresh last confirmed a route's price).
    ``shown_for``: a route's SHOWN row (its max: SayGM's highest current offer) and its
    confirmation time, where the feed's max is not the ordering row. ``typical_for``:
    ``(product id, supplier id)`` -> the measured ``typical.Typical`` or None
    (``TypicalPrices.get``). ``demand_u_ppb``: the demand fee's ``u`` now (0: no fee), in
    every buyer price shown. The order and every eligibility stay selection's."""
    boards: list[ProductBoard] = []
    u = int(demand_u_ppb or 0)
    with_demand = getattr(selector, "with_demand", None)
    if callable(with_demand):
        # The order a paying (card) buyer's request is given now: the fee at the same u.
        selector = with_demand(u, True)
    products = sorted(
        catalog.products.values(), key=lambda p: (p.kind is not ProductKind.AUTO, p.id)
    )
    for product in products:
        li, lo = _per_million(_list_now(product.retail))
        board = ProductBoard(product.id, product.kind.value, li, lo)
        board.unavailable = list((unavailable or {}).get(product.id, ()))
        boards.append(board)
        if product.kind is ProductKind.AUTO:
            board.note = (
                "Router picks stay on the pinned OpenRouter call for the entry the router "
                "chose (that entry's provider order, no fallbacks), priced at what OpenRouter "
                "reports. Another route serves a pick only with a passing, signed parity "
                "record for that exact request; none is shown here because it depends on "
                "the pick. A router answer is charged "
                + pricing.describe(SupplierClass.AGGREGATOR)
                + " on the pinned call (the list price is the picked entry's menu price). "
                "A miner route serves a pick only with such a record, only when its price is "
                "at or below the entry's menu price on every rate, and only when the relay "
                "path carries every setting of the entry's pinned request (an entry with a "
                "reasoning setting cannot be carried today)."
            )
            continue
        every = SelectionInput(product=product, pick=None, tier=TrustTier.ALL)
        for r in selector.candidates(product.id):
            bi, bo, note = _buyer(r, product, pricing, u)
            shown = shown_for(r.route_id) if shown_for else None
            si_shown = so_shown = None
            checked = checked_at(r.route_id) if checked_at else None
            if shown is not None:
                si_shown, so_shown, _ = _buyer(
                    dataclasses.replace(r, price=shown[0]), product, pricing, u
                )
                checked = shown[1]
            si, so = _per_million(r.price)
            # The max (the feed's ``price_max``): a shown row where there is one (SayGM's
            # highest current offer); else a route priced from its own row bills exactly
            # that row; else (its cost is reported after the call and no ceiling is known)
            # only the official price bounds the bill.
            if shown is not None:
                max_row: PriceRow | None = shown[0]
                max_in, max_out = si_shown, so_shown
            elif r.cost_source is CostSource.REPORTED:
                max_row = _list_now(product.retail)
                max_in, max_out, _ = _buyer(dataclasses.replace(r, price=None), product, pricing, u)
            else:
                max_row, max_in, max_out = r.price, bi, bo
            cached_max = _buyer_cached(r, max_row, product, pricing, u)
            ti, to, tc, basis, sample = _typical(
                r,
                product,
                typical_for(product.id, r.supplier_id) if typical_for else None,
                (bi, bo),
                _buyer_cached(r, r.price, product, pricing, u),
                (max_in, max_out, cached_max),
            )
            reason = selector.refusal(r, every)
            amount = selector.order_amount(r, every)
            board.routes.append(
                RouteLine(
                    route_id=r.route_id,
                    supplier_id=r.supplier_id,
                    supplier_class=r.cls.value,
                    kind=_kind(r, pinned_supplier_id),
                    tier_needed=tier_needed(r).value,
                    cost_source=r.cost_source.value,
                    supplier_in=si,
                    supplier_out=so,
                    buyer_in=usd(bi),
                    buyer_out=usd(bo),
                    buyer_in_pico=bi,
                    buyer_out_pico=bo,
                    order_amount=usd(amount),
                    eligible_all=reason or "yes",
                    saturated=selector.saturated(r.route_id),
                    note=note,
                    upstream_class=effective_class(r).value
                    if r.cls is SupplierClass.MINER
                    else None,
                    markup=pricing.describe(r.cls),
                    price_source=_price_source(r, catalog),
                    upstream_logging=_logging_line(selector, r),
                    input_ratio=(
                        input_ratios.ratio(r.worker_id or "", r.product_id)
                        if input_ratios is not None and r.cls is SupplierClass.MINER
                        else None
                    ),
                    zdr=r.zdr,
                    attested=r.attested,
                    e2ee=r.attested and r.attested_by in E2EE_ATTESTATIONS,
                    zero_retention=r.zdr and zdr_admits_class(r),
                    label=labels.supplier_label(r.supplier_id, r.cls),
                    resold_from=_resold_from(selector, r),
                    price_checked_at=checked,
                    shown_in_pico=max_in,
                    shown_out_pico=max_out,
                    cached_in_pico=cached_max,
                    typical_in_pico=ti,
                    typical_out_pico=to,
                    typical_cached_in_pico=tc,
                    price_basis=basis,
                    price_measured=sample,
                )
            )
        ordered = list(selector.select(every))
        board.choice_all = ordered[0].route_id if ordered else None
        board.ties_all = _first_place(selector, ordered, every)
        board.order_all = [r.route_id for r in ordered]
        board.routes.sort(key=lambda line: line.route_id)
    return boards


def board_json(boards: Sequence[ProductBoard]) -> list[dict[str, Any]]:
    out = []
    for b in boards:
        d = dict(b.__dict__)
        d["routes"] = [dict(r.__dict__) for r in b.routes]
        out.append(d)
    return out


def _cell(v: Any) -> str:
    return "-" if v is None or v == "" else str(v)


def board_text(boards: Sequence[ProductBoard], header: Sequence[str] = ()) -> str:
    """A plain-text table per product. Prices are USD per million tokens."""
    lines = list(header)
    for b in boards:
        lines.append("")
        lines.append(
            f"== {b.product_id} ({b.kind})  list in/out per 1M: "
            f"{_cell(b.list_in)} / {_cell(b.list_out)}"
        )
        if b.note:
            lines.append("   " + b.note)
        for u in b.unavailable:
            lines.append("   miner offer not served: " + u)
        if b.kind == ProductKind.AUTO.value:
            continue
        if not b.routes:
            lines.append("   no route offers this product: requests for it are answered 503")
            continue
        cols = (
            "route",
            "kind",
            "tier",
            "supplier in/out",
            "price",
            "markup",
            "buyer in/out",
            "order key",
            "admitted",
        )
        rows = [cols]
        for r in b.routes:
            rows.append(
                (
                    r.route_id,
                    r.kind
                    + (" (saturated)" if r.saturated else "")
                    + (f" [logging {r.upstream_logging}]" if r.upstream_logging else "")
                    + (" [attested]" if r.attested else "")
                    + (" [zdr]" if r.zdr else "")
                    + (f" [input x{r.input_ratio}]" if r.input_ratio is not None else ""),
                    r.tier_needed,
                    f"{_cell(r.supplier_in)} / {_cell(r.supplier_out)}"
                    if r.supplier_in is not None
                    else "reported",
                    r.price_source,
                    r.markup,
                    f"{_cell(r.buyer_in)} / {_cell(r.buyer_out)}",
                    _cell(r.order_amount),
                    r.eligible_all,
                )
            )
        widths = [max(len(str(row[i])) for row in rows) for i in range(len(cols) - 1)]
        for row in rows:
            head = "  ".join(str(c).ljust(w) for c, w in zip(row[:-1], widths, strict=True))
            lines.append(f"   {head}  admitted: {row[-1]}" if row is not rows[0] else "   " + head)
        what = "selection for a key that allows every supplier"
        if b.choice_all is None:
            lines.append(f"   {what}: none (the request is answered 503)")
        elif b.ties_all:
            lines.append(
                f"   {what}: a random pick each request among "
                + ", ".join(b.ties_all)
                + " (miner workers with an equal order key)"
            )
        else:
            lines.append(f"   {what}: {b.choice_all}")
        if len(b.order_all) > 1:
            lines.append("   then, on failure, in order: " + ", ".join(b.order_all[1:]))
        notes = {r.note for r in b.routes if r.note}
        for n in sorted(notes):
            lines.append(f"   note: {n}")
    return "\n".join(lines) + "\n"


def apply_marks(health: Any, marks: Mapping[str, Sequence[str]]) -> None:
    """Copy the serving process's circuit marks (``/health`` ``routes_out``, including the
    supplier watch's ``suppliers_balance_out``) into a fresh health registry, so the
    board's selection sees the routes the live one sees."""
    for route_id in marks.get("open", ()):
        health.mark_down(str(route_id))
    for route_id in marks.get("saturated", ()):
        health.mark_saturated(str(route_id))
    down = getattr(health, "mark_supplier_down", None)
    if callable(down):
        # Both take the supplier out of the board's selection, as they do the live one's.
        for supplier_id in (
            *marks.get("suppliers_open", ()),
            *marks.get("suppliers_balance_out", ()),
        ):
            down(str(supplier_id))


# --------------------------------------------------------------------------- public feed

FEED_AUTO_NOTE = "priced per answer by the model the router picks"


def _per_million_number(pico: int | None) -> float | None:
    """A charge for one million tokens (integer picodollars) as dollars per million: exact
    to the picodollar (twelve decimal places), as a JSON number. No rounding beyond the
    charge's own (always up, to whole picodollars)."""
    if pico is None:
        return None
    from decimal import Decimal

    return float(Decimal(pico).scaleb(-12))


def _estimated(line: RouteLine) -> bool:
    """Exact (false) when the route's cost is its posted price row: miner routes at their
    posted price and priced gateway-side routes; the bill is that row times the tokens under
    the pricing rule. Estimated (true) when the supplier reports its cost per call
    (OpenRouter today): the figure is the list price (or the route's estimate row) under the
    rule, while the bill follows the reported cost."""
    return line.cost_source == CostSource.REPORTED.value


def _feed_side(by_id: Mapping[str, RouteLine], route_id: str | None) -> dict[str, Any] | None:
    """The deprecated ``best`` object (2026-12-02 shape, kept while fugal-web moves to
    ``price``): the chosen route's typical buyer charge and class (the same figure as
    ``price``)."""
    line = by_id.get(route_id) if route_id else None
    shown = None if line is None else _typical_pair(line)
    if line is None or shown is None:
        return None
    shown_in, shown_out = shown
    out: dict[str, Any] = {
        "in": _per_million_number(shown_in),
        "out": _per_million_number(shown_out),
        "supplier_class": line.supplier_class,
        "estimated": _estimated(line),
        "price_checked_at": line.price_checked_at,
    }
    if line.supplier_class == SupplierClass.MINER.value:
        out["upstream_class"] = line.upstream_class
    return out


# Per-model values the 10-minute smoothing applies to (``smooth_feed``).
FEED_MODES = ("price", "price_max", "price_basis", "price_measured", "best", "suppliers")

# ``price_basis`` values (2026-12-15, seventh entry).
BASIS_MEASURED = "measured"
BASIS_ESTIMATE = "estimate"
BASIS_LIST = "list"
BASIS_EXACT = "exact"


def _max_pair(line: RouteLine) -> tuple[int, int] | None:
    """A route's max (``price_max``): ``shown_*`` where set (SayGM's highest current offer;
    for another route whose cost is reported after the call, the official price), else the
    buyer charge of its own row (exact); None when unpriced. Never above the official
    price."""
    if line.shown_in_pico is not None and line.shown_out_pico is not None:
        return line.shown_in_pico, line.shown_out_pico
    if line.buyer_in_pico is None or line.buyer_out_pico is None:
        return None
    return line.buyer_in_pico, line.buyer_out_pico


def _typical_pair(line: RouteLine) -> tuple[int, int] | None:
    """A route's typical charge (the feed's ``price``); a line built without one (not by
    ``build_board``) falls back to its buyer charge; None when unpriced."""
    if line.typical_in_pico is not None and line.typical_out_pico is not None:
        return line.typical_in_pico, line.typical_out_pico
    if line.buyer_in_pico is None or line.buyer_out_pico is None:
        return None
    return line.buyer_in_pico, line.buyer_out_pico


def _rates(pair: tuple[int, int] | None, cached: int | None) -> dict[str, Any] | None:
    if pair is None:
        return None
    out: dict[str, Any] = {
        "in": _per_million_number(pair[0]),
        "out": _per_million_number(pair[1]),
    }
    if cached is not None:
        out["cached_in"] = _per_million_number(cached)
    return out


def _price_object(line: RouteLine) -> dict[str, Any] | None:
    """One route's TYPICAL figure in the feed, per million tokens: ``in``, ``out``, and
    ``cached_in`` where the route's cached rate is known before the call (absent otherwise)."""
    pair = _typical_pair(line)
    built = line.typical_in_pico is not None
    return _rates(pair, line.typical_cached_in_pico if built else line.cached_in_pico)


def _max_object(line: RouteLine) -> dict[str, Any] | None:
    """One route's max in the feed (``price_max``), the same shape as ``_price_object``."""
    return _rates(_max_pair(line), line.cached_in_pico)


def _price_extras(line: RouteLine | None) -> dict[str, Any]:
    """``price_max``, ``price_basis`` and ``price_measured`` of a route (all null without
    one), beside its ``price``."""
    if line is None or _typical_pair(line) is None:
        return {"price_max": None, "price_basis": None, "price_measured": None}
    return {
        "price_max": _max_object(line),
        "price_basis": line.price_basis,
        "price_measured": None if line.price_measured is None else dict(line.price_measured),
    }


def feed_price(by_id: Mapping[str, RouteLine], route_id: str | None) -> dict[str, Any] | None:
    """A model's one price (2026-12-14, launch gate 11; TYPICAL since 2026-12-15, seventh
    entry): what a paid request whose API key allows every supplier is usually charged right
    now through the route selection calls first (``RouteLine.typical_*``), never above that
    route's ``price_max``, itself never above the official price under the market policy.
    None when no priced route is eligible."""
    line = by_id.get(route_id) if route_id else None
    price_obj = None if line is None else _price_object(line)
    if line is None or price_obj is None:
        return None
    return {**price_obj, "estimated": _estimated(line), "price_checked_at": line.price_checked_at}


def feed_suppliers(board: ProductBoard) -> list[dict[str, Any]]:
    """Who can serve a model right now (2026-12-14; replaces ``providers``): one entry per
    supplier id (the id an API key's supplier list names), in selection's own order for a
    key that allows every supplier (``ProductBoard.order_all``: the first serves each
    request, the next serves if it fails, and so on; never another model). Each entry is at
    its first route in that order. ``sealed``: every eligible route of that supplier for the
    model runs on attested hardware right now (``SupplierRoute.attested``);
    ``keeps_nothing``: every such route keeps nothing (``SupplierRoute.zdr``); ``e2ee``
    (2026-12-15, additive): every such route is end-to-end encrypted to an attested TEE
    right now (``RouteLine.e2ee``). ``price`` is the supplier's TYPICAL charge, with
    ``price_max``, ``price_basis`` and ``price_measured`` beside it (2026-12-15, seventh
    entry; ``feed_price``). Subnet miners are one supplier, "Independent operator (TEE)".
    Never a route id or a hotkey."""
    by_id = {r.route_id: r for r in board.routes}
    entries: dict[str, dict[str, Any]] = {}
    lines_of: dict[str, list[RouteLine]] = {}
    for route_id in board.order_all:
        line = by_id.get(route_id)
        if line is None:
            continue
        lines_of.setdefault(line.supplier_id, []).append(line)
        if line.supplier_id in entries:
            continue
        price_obj = _price_object(line)
        if price_obj is None:
            continue
        entries[line.supplier_id] = {
            "id": line.supplier_id,
            "label": line.label,
            "price": price_obj,
            **_price_extras(line),
            "estimated": _estimated(line),
            "price_checked_at": line.price_checked_at,
        }
    for sid, entry in entries.items():
        lines = lines_of[sid]
        entry["sealed"] = all(r.attested for r in lines)
        entry["keeps_nothing"] = all(r.zdr for r in lines)
        entry["e2ee"] = all(r.e2ee for r in lines)
        entry["zero_retention"] = all(r.zero_retention for r in lines)
    return list(entries.values())


def price_feed(
    boards: Sequence[ProductBoard],
    catalog: Catalog,
    *,
    paused_until: Callable[[str], int | None] | None = None,
) -> list[dict[str, Any]]:
    """``GET /v1/prices`` rows from the board itself (``build_board``: the selector's own
    choice and order for a key that allows every supplier, charged by the billing code),
    with the suppliers that can serve each model. No route id or miner hotkey is in a row;
    since 2026-12-14 supplier ids are (they are what an API key's supplier list names).

    Per named model (2026-12-15, additive): ``e2ee`` and ``sealed``, the catalog's promise
    for the product (an E2EE product is served only end-to-end encrypted to an attested TEE,
    so only ever sealed; false for every other product, whose ``suppliers`` entries say it
    per supplier); ``paused``, null or ``{"reason": "daily_subsidy_allowance_used", "until":
    <Unix seconds, the next 00:00 UTC>}`` for a product served only by subsidized routes
    whose day's allowance is used up (``paused_until``)."""
    rows: list[dict[str, Any]] = []
    for b in boards:
        product = catalog.products[b.product_id]
        caps = sorted(product.caps)
        if b.kind == ProductKind.AUTO.value:
            rows.append(
                {
                    "id": b.product_id,
                    "maker": "fugal",
                    "list": None,
                    "price": None,
                    "price_max": None,
                    "price_basis": None,
                    "price_measured": None,
                    "best": None,
                    "suppliers": [],
                    "capabilities": caps,
                    # A pick is served on its pinned call, which keeps what OpenRouter's
                    # default providers keep: never claimed zero-retention.
                    "zero_retention": False,
                    "note": FEED_AUTO_NOTE,
                    "context": context_object(catalog, product),
                }
            )
            continue
        retail = _list_now(product.retail)
        by_id = {r.route_id: r for r in b.routes}

        rows.append(
            {
                "id": b.product_id,
                "maker": b.product_id.split("/", 1)[0] if "/" in b.product_id else "fugal",
                "list": None
                if retail is None
                else {
                    "in": _per_million_number(price(retail, MILLION_IN)),
                    "out": _per_million_number(price(retail, MILLION_OUT)),
                    # The official cached-read and cache-write rates (2026-12-05, additive;
                    # the input rate where the maker states none), per million tokens.
                    "cached_in": _per_million_number(retail.cached_rate * 1_000_000),
                    "cache_write": _per_million_number(retail.write_rate * 1_000_000),
                },
                "price": feed_price(by_id, b.choice_all),
                # 2026-12-15, seventh entry (additive): ``price`` is the TYPICAL charge;
                # ``price_max`` the most at current offers (never above ``list``);
                # ``price_basis`` where ``price`` comes from; ``price_measured`` its sample.
                **_price_extras(by_id.get(b.choice_all) if b.choice_all else None),
                # DEPRECATED (2026-12-14): the old Best-price object, the same figure as
                # ``price`` in its old shape, kept until fugal-web reads ``price``.
                "best": _feed_side(by_id, b.choice_all),
                "suppliers": feed_suppliers(b),
                "capabilities": caps,
                "e2ee": bool(getattr(product, "e2ee", False)),
                "sealed": bool(getattr(product, "e2ee", False)),
                "paused": _paused(paused_until, b.product_id),
                # 2026-12-15 (additive): zero retention available (``row_zero_retention``).
                "zero_retention": False,
                **context_fields(catalog, product),
                "context": context_object(catalog, product),
            }
        )
    for row in rows:
        row["zero_retention"] = row_zero_retention(row)
    return rows


def row_zero_retention(row: Mapping[str, Any]) -> bool:
    """A model row's ``zero_retention`` (2026-12-15, additive): zero retention is AVAILABLE
    for it right now, i.e. at least one supplier listed for it has ``zero_retention`` true (a
    key whose supplier list allows only such suppliers is served it with zero retention). Not
    the default: a key that allows every supplier is served cheapest first. Always false for
    ``fugal/auto`` (a pick is served on its pinned call)."""
    if row.get("id") == AUTO_PRODUCT_ID:
        return False
    listed = row.get("suppliers") or ()
    return any(isinstance(e, Mapping) and e.get("zero_retention") is True for e in listed)


def _paused(paused_until: Callable[[str], int | None] | None, pid: str) -> dict[str, Any] | None:
    until = paused_until(pid) if paused_until is not None else None
    if until is None:
        return None
    from fugal_gateway.billing.subsidy import PAUSED_REASON

    return {"reason": PAUSED_REASON, "until": int(until)}


def key_suppliers(
    models: Sequence[Mapping[str, Any]], *, router_supplier: tuple[str, str] | None = None
) -> list[dict[str, Any]]:
    """Every supplier an API key's list can name (2026-12-14, launch gate 11), for the API
    keys page: built from the feed's rows AS SHOWN (after the 10-minute smoothing), so its
    counts always agree with the models' ``suppliers``. ``models``: how many named models it
    can serve right now; ``cheapest_on``: on how many it is first (it serves them for a key
    that allows every supplier); ``sealed`` / ``keeps_nothing``: true only when true on
    every model it is listed for. ``router_supplier`` (id, label): the supplier of the
    router's pinned call (OpenRouter), listed even when it serves no named model, with
    ``router: true`` (a key that leaves it out can be served a ``fugal/auto`` pick only by a
    parity-approved or vetted route). Sorted by label, then id."""
    out: dict[str, dict[str, Any]] = {}
    for m in models:
        listed = m.get("suppliers") or ()
        for i, e in enumerate(listed):
            if not isinstance(e, Mapping) or not isinstance(e.get("id"), str):
                continue
            entry = out.setdefault(
                e["id"],
                {
                    "id": e["id"],
                    "label": e.get("label"),
                    "sealed": True,
                    "keeps_nothing": True,
                    "e2ee": True,
                    "zero_retention": True,
                    "models": 0,
                    "cheapest_on": 0,
                    "router": False,
                },
            )
            entry["models"] += 1
            entry["cheapest_on"] += 1 if i == 0 else 0
            entry["sealed"] = entry["sealed"] and e.get("sealed") is True
            entry["keeps_nothing"] = entry["keeps_nothing"] and e.get("keeps_nothing") is True
            entry["e2ee"] = entry["e2ee"] and e.get("e2ee") is True
            entry["zero_retention"] = entry["zero_retention"] and e.get("zero_retention") is True
    if router_supplier is not None:
        sid, label = router_supplier
        entry = out.setdefault(
            sid,
            {
                "id": sid,
                "label": label,
                "sealed": False,
                "keeps_nothing": False,
                "e2ee": False,
                "zero_retention": False,
                "models": 0,
                "cheapest_on": 0,
                "router": False,
            },
        )
        # The pinned call is neither attested nor zero-retention, whatever its named routes.
        entry["router"] = True
        entry["sealed"] = entry["keeps_nothing"] = entry["e2ee"] = False
        entry["zero_retention"] = False
    return sorted(out.values(), key=lambda e: (str(e["label"]), e["id"]))


# The open-model makers the site's "Open models" card names (fugal-web site.json
# market.home.makers.open), by the maker part of a product id.
E2EE_OPEN_MAKERS = ("deepseek", "qwen", "moonshotai", "z-ai")


def e2ee_open_models(
    models: Sequence[Mapping[str, Any]], makers: Sequence[str] = E2EE_OPEN_MAKERS
) -> dict[str, Any]:
    """The site's one signal for the "Open models: end-to-end encrypted" card, from the
    feed's rows AS SHOWN. Since the third 2026-12-15 change (owner decision: E2EE is sold as
    its own products, ``<model>:e2ee``): ``on`` is true when at least one E2EE product
    (a row with ``e2ee: true``, catalog ``e2ee``) is on sale and attested now: it has a
    supplier, and every supplier it lists is ``e2ee`` (end-to-end encrypted to a TEE whose
    attestation the gateway checked within the last 15 minutes; a route whose check is
    older is not offered at all, so it cannot be listed). ``models``: those product ids.
    ``paused``: the E2EE products paused by the daily subsidy allowance (``paused`` on the
    row). ``off``: the other E2EE products, not on sale now (no fresh attestation, or no
    supplier). ``makers``: per maker of ``makers``, ``on`` (one of its E2EE products is on
    sale) and the counts. Never a route id, a key or a measurement."""
    per: dict[str, dict[str, Any]] = {
        m: {"on": False, "models": 0, "e2ee_models": 0} for m in makers
    }
    on_sale: list[str] = []
    paused: list[str] = []
    off: list[str] = []
    for row in models:
        if row.get("e2ee") is not True:
            continue
        pid = str(row.get("id"))
        maker = row.get("maker")
        listed = row.get("suppliers") or ()
        live = bool(listed) and all(
            isinstance(e, Mapping) and e.get("e2ee") is True for e in listed
        )
        if maker in per:
            per[maker]["models"] += 1
            per[maker]["e2ee_models"] += 1 if live else 0
        if live:
            on_sale.append(pid)
        elif row.get("paused"):
            paused.append(pid)
        else:
            off.append(pid)
    for m in per.values():
        m["on"] = m["e2ee_models"] > 0
    return {
        "on": bool(on_sale),
        "models": sorted(on_sale),
        "paused": sorted(paused),
        "off": sorted(off),
        "makers": per,
        "max_attestation_age_s": DEFAULT_MAX_AGE_S,
    }


# The makers of closed models (2026-12-15), by the maker part of a product id, and the id
# prefixes of those makers' open-weight families, which are not closed products: Claude, GPT,
# Gemini (the owner's zero-retention decision) and Grok (closed too).
ZDR_CLOSED_MAKERS = ("anthropic", "openai", "google", "x-ai")
OPEN_WEIGHT_PREFIXES = ("google/gemma", "openai/gpt-oss")


def is_closed_model(product_id: str, makers: Sequence[str] = ZDR_CLOSED_MAKERS) -> bool:
    """Whether ``product_id`` is a closed model of one of ``makers`` (its open-weight
    families excluded)."""
    maker = product_id.split("/", 1)[0] if "/" in product_id else ""
    return maker in makers and not product_id.startswith(OPEN_WEIGHT_PREFIXES)


def zdr_closed_models_available(
    models: Sequence[Mapping[str, Any]], makers: Sequence[str] = ZDR_CLOSED_MAKERS
) -> dict[str, Any]:
    """The site's one signal for "zero retention is AVAILABLE for every closed model on sale"
    (2026-12-15, additive; zero retention is opt-in, by an API key's supplier list), from the
    feed's rows AS SHOWN. ``on`` is true only when at least one closed model of ``makers`` is
    on sale (``suppliers`` not empty) and EVERY such model on sale has ``zero_retention``
    true (a zero-retention supplier serves it right now). ``makers``: per maker, ``on`` by the
    same rule, and the counts. ``not_available``: the ids on sale without it. ``suppliers``:
    the ids of the suppliers that are ``zero_retention`` on at least one closed model on sale
    (what a key must allow, and only those, to be served them with zero retention). It never
    says what a key that allows every supplier gets: that is cheapest first. A model that is
    not on sale is neither counted nor blocking. Never a route id or a provider."""
    per: dict[str, dict[str, Any]] = {
        m: {"on": False, "models": 0, "zero_retention_models": 0} for m in makers
    }
    blocking: list[str] = []
    suppliers: set[str] = set()
    for row in models:
        mid = str(row.get("id"))
        listed = row.get("suppliers") or ()
        if not listed or not is_closed_model(mid, makers):
            continue
        maker = mid.split("/", 1)[0]
        per[maker]["models"] += 1
        zr = [e for e in listed if isinstance(e, Mapping) and e.get("zero_retention") is True]
        suppliers.update(str(e.get("id")) for e in zr)
        if zr:
            per[maker]["zero_retention_models"] += 1
        else:
            blocking.append(mid)
    for m in per.values():
        m["on"] = m["models"] > 0 and m["zero_retention_models"] == m["models"]
    total = sum(m["models"] for m in per.values())
    return {
        "on": total > 0 and not blocking,
        "makers": per,
        "not_available": sorted(blocking),
        "suppliers": sorted(suppliers),
    }


def context_fields(catalog: Catalog, product: Any) -> dict[str, int]:
    """A named model's prompt limits, from the catalog only (2026-12-06, owner-approved,
    additive): ``context_tokens``, the catalog's ``max_input_tokens`` (until 2026-12-13 a
    larger prompt was refused 400; since then it is served at the long-context rates, so it
    is the prompt size the catalogue's figures were checked to, not a refusal; correction
    2026-12-15), and ``long_context_above_tokens``, the prompt size
    above which the maker's long-context rates apply (the list row's ``long_context``).
    Each key only where the catalog records the figure: none is guessed."""
    out: dict[str, int] = {}
    limit = catalog.max_input_tokens.get(product.id)
    if isinstance(limit, int) and limit > 0:
        out["context_tokens"] = limit
    retail = getattr(product, "retail", None)
    lc = getattr(retail, "long_context", None)
    if lc is not None:
        out["long_context_above_tokens"] = int(lc.above_input_tokens)
    return out


CONTEXT_NOT_RECORDED = "not recorded in the catalogue"


def context_object(catalog: Catalog, product: Any) -> dict[str, Any]:
    """Every model's ``context`` in the feed (2026-12-15, owner-approved, additive), from
    the catalog only: the maker's published window and what a customer can actually send.

    - ``window_tokens``: the maker's context window, input and output together;
    - ``max_output_tokens``: the most output one answer may have, as the maker states it;
    - ``served_window_tokens``: the most context the product's suppliers serve, only where
      every route serves less than the maker's window (else null);
    - ``max_prompt_tokens``: the most prompt (input) tokens a request naming the model can
      send through Fugal: the lower of the maker's input limit (its stated maximum input,
      else its window) and the served window. Null when neither is known. The catalogue's
      ``max_input_tokens`` (``context_tokens``) is NOT a limit here: since 2026-12-13 the
      gateway serves a larger prompt at the maker's long-context rates (``handlers.answer``);
    - ``prompt_limit``: which one sets it: ``"maker"`` (the maker's own limit; also on a
      tie) or ``"supplier"`` (the served window); null when ``max_prompt_tokens`` is;
    - ``max_answer_tokens``: the most output one answer can have through Fugal: the lower of
      the maker's ``max_output_tokens`` and the catalogue's own ceiling (the product's
      ``max_output_tokens``, which caps every request's ``max_tokens``); null when neither;
    - ``source``, ``read``: the maker's page and the date it was read;
    - ``missing``: why a figure is null (null when both are set).

    Every key is always present; a figure is null, never guessed."""
    ctx = catalog.contexts.get(product.id)
    # (limit, which), in tie order: the first listed wins an equal figure.
    limits = [
        (ctx.maker_input_tokens if ctx else None, "maker"),
        (ctx.served_window_tokens if ctx else None, "supplier"),
    ]
    known = [(v, which) for v, which in limits if v is not None]
    prompt, limit = min(known, key=lambda t: t[0]) if known else (None, None)
    # The auto product's ceiling is not an answer limit of its own (the pick's applies).
    ceiling = None if catalog.is_auto(product.id) else getattr(product, "max_output_tokens", None)
    outs = [v for v in (ctx.max_output_tokens if ctx else None, ceiling) if isinstance(v, int)]
    return {
        "window_tokens": ctx.window_tokens if ctx else None,
        "max_output_tokens": ctx.max_output_tokens if ctx else None,
        "served_window_tokens": ctx.served_window_tokens if ctx else None,
        "max_prompt_tokens": prompt,
        "prompt_limit": limit,
        "max_answer_tokens": min(outs) if outs else None,
        "source": ctx.source if ctx else None,
        "read": ctx.read if ctx else None,
        "missing": ctx.missing if ctx else CONTEXT_NOT_RECORDED,
    }


FEED_OUTAGE_GRACE_S = 600.0  # a route out for longer than this is shown as it is


def with_allowance(
    models: Sequence[dict[str, Any]], allowance: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Each feed row with its ``allowance`` (``handlers.answer.allowance_coverage``:
    ``{"covered": bool, "why": code}``), last in the row. A row the map does not name is
    left as it is. Nothing per route, per miner or per price is added."""
    out = []
    for m in models:
        flag = allowance.get(m.get("id"))
        out.append(m if flag is None else {**m, "allowance": dict(flag)})
    return out


def smooth_feed(
    live: Sequence[dict[str, Any]],
    healthy: Sequence[dict[str, Any]],
    outages: dict[tuple[str, str], float],
    now: float,
    grace_s: float = FEED_OUTAGE_GRACE_S,
) -> list[dict[str, Any]]:
    """The public feed without the flicker of short outages. ``live`` is the feed from the
    selector as it is; ``healthy`` from the same selector with every circuit closed (no
    route cooling down, none saturated). Where they differ only because of route health,
    the healthy figure is shown for up to ``grace_s`` after the difference first appeared;
    after that, or when the healthy figure changed too (a supplier switched off, a price
    changed, no eligible supplier at all), the live figure is shown. ``outages`` keeps when
    each (model, mode) difference started, between calls."""
    by_id = {m["id"]: m for m in healthy}
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in live:
        good = by_id.get(row["id"])
        row = dict(row)
        for mode in FEED_MODES:
            key = (row["id"], mode)
            if good is None or row.get(mode) == good.get(mode):
                continue
            seen.add(key)
            since = outages.setdefault(key, now)
            if now - since < grace_s:
                row[mode] = good.get(mode)
        if "zero_retention" in row:
            row["zero_retention"] = row_zero_retention(row)
        out.append(row)
    for key in [k for k in outages if k not in seen]:
        del outages[key]
    return out
