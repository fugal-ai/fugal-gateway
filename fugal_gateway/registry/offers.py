"""Offers: what a miner sells and at what price, and whether an offer can be served.

Price
-----
A miner's price for a product is the catalog's retail row less the miner's discount
(``PriceRow.discounted``; each rate rounds down, because it is what we pay). There is no
other way to state a price, so a miner can never be paid more than the list price.

Cache writes (2026-12-20, owner decision, tokenomics v8 follow-up; ``miner_price``): for a
product whose prompt caching is not ``automatic`` (the catalog's ``prompt_caching`` is
``explicit`` or not recorded), the row carries NO cache-write rate, in its base rates, its
long-context part or any time window, so a cache write is priced at the miner's
discounted INPUT rate (``PriceRow.write_rate`` / ``write_1h_rate`` fall back to it). Why:
a relay strips every cache marker (``suppliers/miner_relay.py``), so on such a product a
write the relay reports is one nobody asked for, and Fugal bills those as plain input on
its own routes (``billing.pricing.official_price``). It is also what lets a miner pass
the cheapest-route guard (``billing/rate_guard.py``), whose Fugal floor for a write is
capped at the official input rate. A product with automatic caching keeps the discounted
write rates. Nothing a miner posts changes: a stored offer is priced this way at its next
evaluation.

Changing a price
----------------
- An equal or larger discount (the same price or a lower one) applies at once, and cancels
  any pending increase.
- A smaller discount (a price increase) takes effect only after ``increase_delay_s``. Until
  then the old, cheaper price stays active. When it takes effect, the reliability counters
  of the miner's workers that serve that provider are set to zero (``store.
  activate_due_offers``): standing earned at one price does not carry to a higher one.
- Withdrawing an offer keeps a mark with its last discount. Offering the same product
  again at a lower discount is still a price increase and still waits, so withdrawing and
  re-offering is not a way around the delay.

Eligibility
-----------
``evaluate`` gives every offer one reason and a hint a miner can act on. An offer makes a
route on each of the hotkey's workers that is ACTIVE, has a slot for the offer's provider,
and whose capability check for that provider is healthy.

The upstream model
------------------
The frozen offer schema names a provider and a product (``model``) but not the id the
provider itself uses for that model. ``upstream_model_for`` resolves it: an explicit
override, else the ``upstream_model`` of a catalog route for that product whose supplier
id is the provider, else (the provider is the product's own maker) the product id with its
leading ``<provider>/`` removed. Otherwise there is no catalog model id for that provider
and the offer is not eligible: on a relay route the gateway sends only an exact catalog id
(never a miner's or a buyer's choice, never ``USERNAME/...``, an ARN, a fine-tune or a
preset), so a provider without one serves nothing.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from fugal_gateway.catalog.products import Catalog, UnknownProduct
from fugal_gateway.contracts.money import LongContext, MoneyError, PriceRow
from fugal_gateway.contracts.types import AUTO_ALIASES, ProductKind

from .store import OfferRow

DEFAULT_INCREASE_DELAY_S = 24 * 3600


@dataclass(frozen=True)
class OfferPolicy:
    increase_delay_s: int = DEFAULT_INCREASE_DELAY_S
    # (provider, product id) -> the id the provider uses for that model
    upstream_models: Mapping[tuple[str, str], str] = field(default_factory=dict)
    # Relay provider ids the operator does not accept offers through
    # (FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS): a new offer is refused, a stored one serves
    # nothing. The relay image and its upstream list are unchanged.
    refused_providers: frozenset[str] = frozenset()
    # The other way round (FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS): when set, every provider
    # NOT named is refused the same way, so a provider a new relay image adds is refused
    # until the operator names it. Empty: no such list.
    accepted_providers: frozenset[str] = frozenset()

    def refuses(self, provider: str) -> bool:
        """Whether offers through ``provider`` are refused (either list)."""
        if provider in self.refused_providers:
            return True
        return bool(self.accepted_providers) and provider not in self.accepted_providers

    def __post_init__(self) -> None:
        if isinstance(self.increase_delay_s, bool) or not isinstance(self.increase_delay_s, int):
            raise ValueError("increase_delay_s must be an integer number of seconds")
        if self.increase_delay_s < 0:
            raise ValueError("increase_delay_s must not be negative")


class OfferReason(StrEnum):
    ELIGIBLE = "eligible"
    WITHDRAWN = "withdrawn"
    NOT_YET_ACTIVE = "not_yet_active"
    UNKNOWN_PRODUCT = "product_not_in_catalog"
    NOT_OFFERABLE = "product_not_offerable"
    PROVIDER_NOT_ACCEPTED = "provider_not_accepted"
    NO_UPSTREAM_MODEL = "no_catalog_model_id_for_provider"
    NO_SLOT = "no_slot_for_provider"
    NO_ACTIVE_WORKER = "no_active_worker"
    PROVIDER_CHECK_FAILING = "provider_check_failing"
    MODEL_CHECK_FAILING = "model_check_failing"


PROVIDER_NOT_ACCEPTED_HINT = (
    "The gateway does not accept offers through this provider at present (an operator "
    "setting). Offer the product through its maker's provider instead."
)

HINTS: Mapping[OfferReason, str] = {
    OfferReason.ELIGIBLE: "",
    OfferReason.WITHDRAWN: "Post the offer again to sell this product.",
    OfferReason.NOT_YET_ACTIVE: (
        "This offer was posted at a higher price than the one withdrawn; it starts when "
        "the price-increase delay ends."
    ),
    OfferReason.UNKNOWN_PRODUCT: (
        "The model is not a catalog product. Use a model id listed by GET /v1/models."
    ),
    OfferReason.NO_UPSTREAM_MODEL: (
        "The gateway has no catalog model id for this product at this provider, so it cannot "
        "be served there; offer it under the product's maker, or ask the operator to add it."
    ),
    OfferReason.NOT_OFFERABLE: (
        "This product has no list price of its own (the router product); offer a named model."
    ),
    OfferReason.PROVIDER_NOT_ACCEPTED: PROVIDER_NOT_ACCEPTED_HINT,
    OfferReason.NO_SLOT: (
        "None of your workers registered a slot for this provider. Add the provider's key "
        "to a relay and register the worker again with its slot id."
    ),
    OfferReason.NO_ACTIVE_WORKER: (
        "Your workers with this provider are not active yet. See each worker's state and "
        "reason in this status."
    ),
    OfferReason.MODEL_CHECK_FAILING: (
        "Your provider works, but this model has not passed its own check through your relay "
        "(yet). Each offered model is checked on its own; the detail says why."
    ),
    OfferReason.PROVIDER_CHECK_FAILING: (
        "The capability check through your relay is failing for this provider. Check the "
        "key in that slot, its quota, and that the provider serves this model."
    ),
}


# ------------------------------------------------------------------ price changes


def decide_offer(
    current: OfferRow | None,
    *,
    hotkey: str,
    provider: str,
    model: str,
    discount_bp: int,
    signed_ts: int,
    now: int,
    policy: OfferPolicy,
) -> OfferRow:
    """The offer row that follows ``current`` when the miner posts ``discount_bp``."""
    if isinstance(discount_bp, bool) or not isinstance(discount_bp, int):
        raise MoneyError("discount_bp must be an integer")
    if not 0 <= discount_bp <= 9990:
        raise MoneyError(f"discount_bp out of range 0..9990: {discount_bp}")

    def row(**kw: Any) -> OfferRow:
        base = {
            "hotkey": hotkey,
            "provider": provider,
            "model": model,
            "discount_bp": discount_bp,
            "active_from": now,
            "pending_discount_bp": None,
            "pending_active_at": None,
            "withdrawn_at": None,
            "signed_ts": signed_ts,
            "updated_at": now,
        }
        base.update(kw)
        return OfferRow(**base)

    if current is None:
        return row()  # a first offer is active at once
    if discount_bp >= current.discount_bp:
        # The same price or a lower one: at once, and any pending increase is cancelled.
        unchanged = discount_bp == current.discount_bp and current.withdrawn_at is None
        return row(active_from=current.active_from if unchanged else now)
    # A price increase. The current row (active, or the withdrawal mark) stays as it is
    # until the delay ends. Posting the same increase again does not restart the clock.
    if current.pending_discount_bp == discount_bp and current.pending_active_at is not None:
        active_at = current.pending_active_at
    else:
        active_at = now + policy.increase_delay_s
    return row(
        discount_bp=current.discount_bp,
        active_from=current.active_from,
        pending_discount_bp=discount_bp,
        pending_active_at=active_at,
        withdrawn_at=current.withdrawn_at,
    )


def decide_withdrawal(current: OfferRow, *, signed_ts: int, now: int) -> OfferRow:
    """Withdraw: nothing is served from now on; the last discount is remembered."""
    return OfferRow(
        hotkey=current.hotkey,
        provider=current.provider,
        model=current.model,
        discount_bp=current.discount_bp,
        active_from=current.active_from,
        pending_discount_bp=None,
        pending_active_at=None,
        withdrawn_at=current.withdrawn_at if current.withdrawn_at is not None else now,
        signed_ts=signed_ts,
        updated_at=now,
    )


# ------------------------------------------------------------------ eligibility


@dataclass(frozen=True)
class ProviderView:
    slots: tuple[str, ...]
    healthy: bool
    reason: str = ""
    # Not yet healthy, but no check has failed since the last success: the provider is
    # still proving itself, which is not a failure. ``hint`` then says so in plain words.
    proving: bool = False
    hint: str = ""


@dataclass(frozen=True)
class WorkerView:
    """A worker as eligibility sees it: is it ACTIVE, and which providers can it serve."""

    worker_id: str
    hotkey: str
    active: bool
    reason: str
    providers: Mapping[str, ProviderView]
    # (provider, product id) -> that model's own check (``Prober._check_models``); None:
    # model checks are not tracked (an offer then needs its provider's check only).
    models: Mapping[tuple[str, str], ProviderView] | None = None


@dataclass(frozen=True)
class OfferRoute:
    """One (worker, offer) pair that can be served: the data a ``SupplierRoute`` needs."""

    route_id: str
    worker_id: str
    hotkey: str
    provider: str
    product_id: str
    upstream_model: str
    price: PriceRow
    discount_bp: int
    caps: tuple[str, ...]


@dataclass(frozen=True)
class OfferStatus:
    offer: OfferRow
    reason: OfferReason
    detail: str = ""
    price: PriceRow | None = None
    routes: tuple[OfferRoute, ...] = ()
    hint_text: str = ""  # replaces the reason's standard hint when set

    @property
    def eligible(self) -> bool:
        return self.reason is OfferReason.ELIGIBLE

    @property
    def hint(self) -> str:
        return self.hint_text or HINTS[self.reason]


def upstream_model_for(
    catalog: Catalog, provider: str, product_id: str, overrides: Mapping[tuple[str, str], str]
) -> str | None:
    """The exact model id ``provider`` uses for ``product_id`` (module docstring), or None
    when the gateway has none for that provider."""
    override = overrides.get((provider, product_id))
    if override:
        return override
    for r in catalog.routes:
        if r.product_id == product_id and r.supplier_id == provider:
            return r.upstream_model
    prefix = provider + "/"
    if product_id.startswith(prefix) and len(product_id) > len(prefix):
        return product_id[len(prefix) :]
    return None


AUTOMATIC_CACHING = "automatic"


def without_writes(row: PriceRow) -> PriceRow:
    """``row`` with no cache-write rate anywhere a request can be priced from: its base
    rates, its long-context part and every time window (a write then bills at the input
    rate in force). Its identity (``row_id``, ``sha256``: the retail row's) is kept."""

    def strip(r: PriceRow) -> PriceRow:
        return dataclasses.replace(r, cache_write_pico=None, cache_write_1h_pico=None)

    lc = row.long_context
    return dataclasses.replace(
        strip(row),
        long_context=None
        if lc is None
        else LongContext(above_input_tokens=lc.above_input_tokens, rates=strip(lc.rates)),
        windows=tuple(dataclasses.replace(w, rates=strip(w.rates)) for w in row.windows),
    )


def miner_price(product: Any, discount_bp: int) -> PriceRow:
    """A miner's row for ``product`` at ``discount_bp`` (module docstring, "Price"): the
    retail row less the discount; without cache-write rates unless the product's prompt
    caching is automatic."""
    row = product.retail.discounted(discount_bp)
    if getattr(product, "prompt_caching", None) == AUTOMATIC_CACHING:
        return row
    return without_writes(row)


def route_id_for(worker_id: str, provider: str, product_id: str) -> str:
    return f"miner:{worker_id}:{provider}:{product_id}"


def evaluate(
    offer: OfferRow,
    catalog: Catalog,
    workers: Sequence[WorkerView],
    policy: OfferPolicy | None = None,
) -> OfferStatus:
    """Can this offer be served right now, and through which workers.

    ``workers`` are the offer's hotkey's workers. Run ``store.activate_due_offers`` first,
    so a price increase whose time has come is already the active price.
    """
    policy = policy or OfferPolicy()
    if offer.withdrawn_at is not None:
        pending = offer.pending_active_at is not None
        return OfferStatus(offer, OfferReason.NOT_YET_ACTIVE if pending else OfferReason.WITHDRAWN)
    if policy.refuses(offer.provider):
        # Before anything else: an offer stored before the setting makes no route at all.
        return OfferStatus(offer, OfferReason.PROVIDER_NOT_ACCEPTED)
    if offer.model in AUTO_ALIASES:
        return OfferStatus(offer, OfferReason.NOT_OFFERABLE)
    try:
        product = catalog.product(offer.model)
    except UnknownProduct:
        return OfferStatus(offer, OfferReason.UNKNOWN_PRODUCT)
    if product.kind is not ProductKind.MODEL or product.retail is None:
        return OfferStatus(offer, OfferReason.NOT_OFFERABLE)
    if getattr(product, "e2ee", False):
        # Served only end-to-end encrypted to an attested TEE by the gateway itself
        # (2026-12-15, docs/VENICE_E2EE.md): a relay would see the prompt in clear.
        return OfferStatus(offer, OfferReason.NOT_OFFERABLE)
    price = miner_price(product, offer.discount_bp)
    upstream = upstream_model_for(catalog, offer.provider, product.id, policy.upstream_models)
    if upstream is None:
        # Before the worker checks (2026-12-21): no model id at this provider is a property
        # of the offer, not of a worker. Checked after them, such an offer showed
        # ``model_check_failing`` "model check pending" forever (a model with no id is never
        # checked), which hid the real reason from the miner.
        return OfferStatus(offer, OfferReason.NO_UPSTREAM_MODEL, price=price)

    mine = [w for w in workers if w.hotkey == offer.hotkey]
    with_slot = [w for w in mine if w.providers.get(offer.provider, _NO_PROVIDER).slots]
    if not with_slot:
        return OfferStatus(offer, OfferReason.NO_SLOT, price=price)
    active = [w for w in with_slot if w.active]
    if not active:
        return OfferStatus(
            offer, OfferReason.NO_ACTIVE_WORKER, detail=with_slot[0].reason, price=price
        )
    serving = [w for w in active if w.providers[offer.provider].healthy]
    if not serving:
        # The reason code stays ``provider_check_failing`` (miner tooling reads it); a
        # provider that is only still proving itself says so in ``detail`` and ``hint``.
        proving = [w for w in active if w.providers[offer.provider].proving]
        view = (proving or active)[0].providers[offer.provider]
        return OfferStatus(
            offer,
            OfferReason.PROVIDER_CHECK_FAILING,
            detail=view.reason,
            price=price,
            hint_text=view.hint,
        )
    checked = [
        w
        for w in serving
        if w.models is None or w.models.get((offer.provider, product.id), _NO_PROVIDER).healthy
    ]
    if not checked:
        # Its own model check has not passed (yet): only this model's offer is out.
        view = serving[0].models.get((offer.provider, product.id)) if serving[0].models else None
        reason = view.reason if view is not None else "model check pending"
        return OfferStatus(
            offer,
            OfferReason.MODEL_CHECK_FAILING,
            detail=reason,
            price=price,
            hint_text=view.hint if view is not None else "",
        )
    serving = checked
    routes = tuple(
        OfferRoute(
            route_id=route_id_for(w.worker_id, offer.provider, product.id),
            worker_id=w.worker_id,
            hotkey=offer.hotkey,
            provider=offer.provider,
            product_id=product.id,
            upstream_model=upstream,
            price=price,
            discount_bp=offer.discount_bp,
            caps=tuple(sorted(product.caps)),
        )
        for w in serving
    )
    return OfferStatus(offer, OfferReason.ELIGIBLE, price=price, routes=routes)


_NO_PROVIDER = ProviderView(slots=(), healthy=False)
