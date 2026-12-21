"""``POST /v1/chat/completions``, ``POST /v1/messages`` and ``POST /v1/responses``: one
path, three wire shapes (a Responses body is turned into the chat body first,
``wire.responses``; only its frames differ).

    authenticate (per-address limits first) -> rate limit (the account's last limit, no
      ledger read) -> allowance -> rate limit (its own) -> exposure slot -> counted -> body
      -> buyer headers -> product (free tier: the router only) -> pick (auto)
      -> select -> exposure admit (worst-case reservation, free in-flight spend)
      -> Run (journal, supplier, charge, settle)

Everything up to the exposure admit happens here and can still refuse the request with a
plain error, before any supplier is called. From the first supplier call on, the ``Run``
owns the request (and its exposure hold, released once the accounts are written) and this
module only turns its events into frames (streaming) or one JSON body (not streaming).

What the buyer is shown:

- ``meta.request_id`` is the id of the journal row that is settled: the attempt that
  produced the answer. Non-streaming answers also carry it as ``X-Request-Id`` and in the
  envelope id. A stream's chunk ids are fixed when the stream opens, before the supplier
  is called, so they carry the first attempt's id; the two differ only when a fallback to
  another route happened before the first byte.
- The ``route`` stage event goes out before the supplier is called; text deltas as the
  supplier sends them; tool calls whole, after the text; then the ``worker`` stage event
  with the cost, and the final frame with ``meta``.
- A failure after the stream has opened is an error frame (the HTTP status is already 200).
- **A model id the catalog does not list** is refused (owner decision 2026-12-05): a 404
  ``model_not_found`` naming the id, with ``error.suggestion`` when exactly one listed id is
  obviously meant (``suggest_model``), before anything is picked, reserved or billed. A
  missing or empty ``model`` and ``fugal/auto`` mean the router. The old behaviour stays
  available as ``FUGAL_GATEWAY_UNKNOWN_MODEL=auto``: the router picks, and so that nobody is
  misled about what answered such a request carries ``X-Fugal-Model-Fallback: router`` on
  its response, ``meta.requested_model`` (the id that was sent) and the same id in its log
  line (docs/CONTRACTS.md section 3, "Auto product").
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import Response

from fugal_gateway import labels
from fugal_gateway.billing.exposure import (
    CODE_TOO_MANY,
    CODE_WORST_CASE,
    MSG_UNPRICEABLE,
    MSG_WORST_CASE_FULL_BUDGET,
    MSG_WORST_CASE_FULL_BUDGET_ALLOWANCE,
    PROMPT_OVERHEAD_TOKENS,
    ExposureRefused,
    Unpriceable,
    input_bound,
    never_purchased,
    one_at_a_time,
    prompt_tokens,
    router_reserve_output,
    whole_micro,
    worst_case,
)
from fugal_gateway.billing.rate_guard import RateGuard, fugal_routes, official_rows
from fugal_gateway.billing.stake_window import (
    in_stake_cutoff,
    seconds_to_midnight,
    settle_margin_s,
    stake_cutoff_s,
    stake_ends_by,
)
from fugal_gateway.billing.subsidy import subsidy_bound
from fugal_gateway.catalog import UnknownProduct
from fugal_gateway.catalog.capabilities import refused_params, resolve_reasoning
from fugal_gateway.config import UNKNOWN_MODEL_AUTO
from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import (
    AUTO_ALIASES,
    AUTO_PRODUCT_ID,
    AllowanceCode,
    PayTier,
    PrincipalKind,
    ProductKind,
    SelectionInput,
    SupplierClass,
    SupplierRoute,
    TrustTier,
    effective_class,
)
from fugal_gateway.suppliers.carry import image_tokens_per, media_counts, pick_extra
from fugal_gateway.wire import anthropic as wire_a
from fugal_gateway.wire import openai as wire_o
from fugal_gateway.wire import responses as wire_r
from fugal_gateway.wire.common import (
    Step,
    build_meta,
    charge_header,
    cost_header,
    route_event,
    worker_event,
)
from fugal_gateway.wire.errors import (
    H_RETRY_AFTER,
    error_body,
    error_response,
    json_response,
    rate_limited,
)
from fugal_gateway.wire.middleware import CODE_BODY_TIMEOUT, read_json
from fugal_gateway.wire.sse import SSE_HEADERS, SSE_MEDIA_TYPE, data_frame, event_frame

from .admission import ticket_of
from .ask import (
    DEFAULT_MAX_TOKENS,
    Ask,
    AskError,
    check_body_shape,
    clamp_max_tokens,
    named_reasoning,
    read_ask,
    read_params,
    read_supply,
    router_ignored,
)
from .caller import CallerRefused, authenticate
from .picks import ClientGone, RouterBusy, TooManyQueued, prompt_bytes, unless_gone
from .run import GONE, Failed, Plan, Run, Served, Text, safe_id

log = logging.getLogger("fugal_gateway.answer")

H_REQUEST_ID = "x-request-id"
H_COST = "x-fugal-cost-usd"
H_CHARGE = "x-fugal-charge-usd"  # what the buyer is charged (additive, 2026-11-28)
# What the request holds from the balance while it runs (its reservation, whole
# micro-dollars); on a worst-case 402, what it would have held (additive, 2026-12-06).
H_HELD = "x-fugal-held-usd"
H_MODEL_FALLBACK = "x-fugal-model-fallback"
MODEL_FALLBACK_ROUTER = "router"

MSG_SIGN_IN = (
    "sign in or pass an API key to get answers; routing (POST /v1/route) stays free "
    "without an account"
)
MSG_RATE = "rate limit exceeded; try again in a minute"
MSG_RATE_LIMIT = (
    "rate limit exceeded: this account may start at most {limit} answers a minute; retry "
    "after the number of seconds in Retry-After"
)
CODE_RATE = "answers_per_min"
MSG_BILLING_DOWN = "billing is temporarily unavailable; try again shortly"
MSG_NO_BILLING = "this kind of credential is not enabled on this gateway"
MSG_UNKNOWN_MODEL = "unknown model; GET /v1/models lists the models this gateway serves"
MSG_UNKNOWN_MODEL_NAMED = (
    "the model '{model}' does not exist on this gateway: GET /v1/models lists the models "
    "it serves; send 'fugal/auto' (or no model) for the router"
)
MSG_UNKNOWN_MODEL_SUGGEST = (
    "the model '{model}' does not exist on this gateway: did you mean '{suggestion}'? "
    "GET /v1/models lists the models it serves; send 'fugal/auto' (or no model) for the "
    "router"
)
MSG_RETIRED_MODEL = (
    "the model '{model}' was retired: use 'fugal/auto' for the router, or a model id from "
    "GET /v1/models"
)
CODE_MODEL_NOT_FOUND = "model_not_found"
MSG_ROUTER_TEXT_ONLY = (
    "fugal/auto answers text only: name a model from GET /v1/models that accepts images"
)
CODE_ROUTER_NEEDS_NAMED = "router_needs_named_model"
MSG_UNSUPPORTED_CONTENT = (
    "{model}: content of type {kinds} is not supported: a named model is sent text, images, "
    "tool calls and tool results only (the input of a file, document, audio or video part "
    "cannot be bounded before the call); send the text, or images of the pages"
)
CODE_UNSUPPORTED_CONTENT = "unsupported_content"
# A named model the catalog does not give the ``tools`` capability (2026-12-15: the E2EE
# products, whose TEEs drop tool definitions), refused before anything is reserved or
# called, instead of the 503 ``no_route`` a request with tools used to get.
MSG_TOOLS_NOT_SUPPORTED = (
    "{model} does not take tools: {why}. Send the request without tools and without earlier "
    "tool calls, or use another model"
)
CODE_TOOLS_NOT_SUPPORTED = "tools_not_supported"
MSG_E2EE_TEXT_ONLY = (
    "{model} is end-to-end encrypted and carries text only: content of type {kinds} cannot "
    "be sent to it; send the text, or use another model"
)
# A product served only by subsidized routes once the day's subsidy allowance is used up
# (2026-12-15, billing.subsidy): 503 with Retry-After until 00:00 UTC.
MSG_PRODUCT_PAUSED = (
    "{model} is paused until 00:00 UTC: Fugal pays part of its supplier's price up to a daily "
    "amount, and today's is used up. Try again after 00:00 UTC (Retry-After), or use another "
    "model"
)
CODE_PRODUCT_PAUSED = "product_paused"
MSG_STARTER_ALLOWANCE_USED = (
    "this account can make no more paid requests on its starter credit; add credit at "
    "https://fugalai.com/credits to keep going"
)
CODE_STARTER_ALLOWANCE_USED = "starter_allowance_used"
MSG_ABSORBED_UNREADABLE = (
    "this account's starter credit could not be checked just now, so the request was not "
    "sent and nothing was charged; try again in a moment"
)
MSG_ROUTER_BUSY = "the router is busy; try again after the number of seconds in Retry-After"
CODE_ROUTER_BUSY = "router_busy"
MSG_ROUTER_SECONDS = (
    "rate limit exceeded: this account may use about {budget} seconds of router time a "
    "minute for fugal/auto (each pick counts the time its pass really took: a short question "
    "about 1 s, a message at the router's 2,048-token limit about 21 s, more under load); "
    "retry after the number of seconds in Retry-After, or name a model from GET /v1/models, "
    "which skips the router"
)
CODE_ROUTER_SECONDS = "router_seconds_per_min"
MSG_TOO_MANY_QUEUED = (
    "too many fugal/auto requests from this account are waiting for the router (at most "
    "{limit} at once); retry after the number of seconds in Retry-After, or name a model "
    "from GET /v1/models, which skips the router"
)
CODE_TOO_MANY_QUEUED = "too_many_queued_picks"
MSG_ROUTER_DOWN = "the router is unavailable; try again shortly"
MSG_NO_ROUTE = "no supplier is available for this model right now"
MSG_NO_ROUTE_RESTRICTED = "no supplier allowed by X-Fugal-Providers is available for this model"
MSG_CLIENT_GONE = "client closed the request"
MSG_KEY_LIMIT = (
    "this API key has reached its spend limit; raise or remove the limit in your account, "
    "or use another key"
)
CODE_KEY_LIMIT = "key_limit_reached"
# The API key's supplier list leaves no supplier that can serve the model (2026-12-14,
# launch gate 11; replaces ``no_route_for_preset`` and ``preset_not_allowed``). Refused
# before any supplier is called and before anything is reserved; never a fallback to a
# supplier the key does not allow, or to another model.
CODE_NO_ALLOWED_SUPPLIER = "no_allowed_supplier"
MSG_NO_ALLOWED_SUPPLIER = (
    "No supplier this key allows can serve this model. Nothing was called. Allow another "
    "supplier on the key, or name another model."
)


H_ERROR_CODE = "x-fugal-error-code"

# The miners-only rails (tokenomics v8, rule 3; design spec 4.4 A rows 1 and 2, section 6
# invariant 6): a request paid from a stake allowance, and a hotkey-signed request paid
# from gamma, are served by subnet miners only, never by a route Fugal pays dollars for.
RAIL_STAKE = "stake"
RAIL_HOTKEY = "hotkey"
# A named model paid from the allowance that no miner can serve for this account, and the
# account has no credit to fall back to.
CODE_ALLOWANCE_NEEDS_MINER = "allowance_needs_miner"
MSG_ALLOWANCE_NEEDS_MINER = (
    "{model}: a stake allowance pays only subnet miners, and no miner can serve this model "
    "for this account right now. Nothing was called or charged. Add credit at "
    "https://fugalai.com/credits to be served by other suppliers, or try again later"
)
# The midnight window (billing.stake_window): an allowance-funded request is not admitted
# in the last minutes before 00:00 UTC, and this account has no credit to go on with.
CODE_ALLOWANCE_MIDNIGHT = "allowance_midnight"
MSG_ALLOWANCE_MIDNIGHT = (
    "a stake allowance is not used in the last minutes before 00:00 UTC (it is debited on "
    "the day a request settles), and this account has no credit. Nothing was called or "
    "charged. Try again after 00:00 UTC (Retry-After), or add credit at "
    "https://fugalai.com/credits"
)
# Why the cheapest-route guard's check A failed (the request log's ``stake_guard``; never
# shown to the buyer): Fugal's only routes for the model have no listed price (their cost
# is reported after the call), or Fugal has no route for it at all.
CODE_ALLOWANCE_NO_PRICED_ROUTE = "allowance_no_priced_fugal_route"
CODE_ALLOWANCE_NO_FUGAL_ROUTE = "allowance_no_fugal_route"
# Why the stake tier was skipped for a named model (the request log's ``stake_skipped``;
# never shown to the buyer): no miner route the allowance may start from (none offers the
# model, its circuits are open, the lockers' switch is closed, or check A failed: then
# ``stake_guard`` says which), or miners offer it but none is priced below Fugal's lowest
# rates (the cheapest-route guard's check B).
SKIP_NO_MINER = "no_miner"
SKIP_MINER_PRICE = "miner_price_above_fugal"
# fugal/auto with a stake allowance and no credit: the allowance never pays a router pick.
CODE_ALLOWANCE_NOT_FOR_ROUTER = "allowance_not_for_router"
MSG_ALLOWANCE_NOT_FOR_ROUTER = (
    "fugal/auto is not paid from a stake allowance (it pays subnet miners for named models "
    "only) and this account has no credit. Nothing was called or charged. Name a model from "
    "GET /v1/models, or add credit at https://fugalai.com/credits"
)
# A hotkey-signed request for a model miners serve, none of them available right now: 503
# (transient, retryable); the wallet is not charged.
CODE_HOTKEY_NEEDS_MINER = "hotkey_needs_miner"
MSG_HOTKEY_NEEDS_MINER = (
    "{model}: a hotkey-signed request is served only by subnet miners, and none can serve "
    "it right now. Nothing was called or charged; try again shortly"
)
# A hotkey-signed request for a model no miner offers at all (or whose miners this request's
# supplier list excludes): 400, retrying does not help.
CODE_HOTKEY_NO_MINER_MODEL = "hotkey_no_miner_for_model"
MSG_HOTKEY_NO_MINER_MODEL = (
    "{model} is not served by any subnet miner, and a hotkey-signed request is served only "
    "by subnet miners. Nothing was called or charged. Name a model that miners serve"
)
# fugal/auto for a hotkey-signed request: a router pick reaches a miner only with a parity
# record for that pick (CLAUDE.md rule 4), so it is refused before the router runs.
CODE_ROUTER_NOT_FOR_HOTKEY = "router_not_for_hotkey"
MSG_ROUTER_NOT_FOR_HOTKEY = (
    "fugal/auto is not available to hotkey-signed requests: they are served only by subnet "
    "miners, and the router's picks are not. Nothing was called or charged. Name a model "
    "that miners serve"
)


def _allow_list_leaves_nothing(
    gw: Any, eligible: Callable[..., Any], allowed: frozenset[str]
) -> bool:
    """Whether the API key's supplier list itself is why no route is left: with every
    circuit closed (no route cooling down after failures, none saturated), every supplier
    allowed would give a route and the key's list still none. Routes that exist under the
    list but are only failing right now are an outage (503, which clients retry), never a
    400."""
    from fugal_gateway.selection import HealthRegistry

    with_health = getattr(gw.selector, "with_health", None)
    healthy = with_health(HealthRegistry()) if callable(with_health) else gw.selector
    if not eligible(None, healthy)[0]:
        return False
    return not eligible(allowed, healthy)[0]


def drop_unreserved_miners(
    routes: Sequence[SupplierRoute], *, reserved: bool
) -> list[SupplierRoute]:
    """A miner route may serve a request only when the request holds a worst-case
    reservation covering a miner route's bill (``Plan.holds_reservation``, taken by the
    exposure component with every miner route priced at retail): a miner is paid only on
    what is collected, so it must not be handed work whose bill the buyer may not cover.
    Without one, miner routes are dropped; the other routes may still serve the request."""
    if reserved:
        return list(routes)
    return [r for r in routes if r.cls is not SupplierClass.MINER]


@dataclasses.dataclass(frozen=True)
class RailDecision:
    """What ``miners_only_rail`` decided for one request.

    ``rail``: ``RAIL_STAKE`` or ``RAIL_HOTKEY`` when the request is held to miner routes,
    None when no miners-only rail applies (``routes`` then unchanged). ``pay_tier``: the
    tier the request goes on with (``PayTier.PAID`` when a stake-tier request may not be
    paid from the allowance and falls back to credit). ``refusal``: an error code when the
    request must be refused here, before anything is reserved or called (``routes`` is then
    empty). ``skipped``: why the stake tier was skipped (``"router"``, ``SKIP_NO_MINER``,
    ``SKIP_MINER_PRICE``), for the request log."""

    rail: str | None
    routes: tuple[SupplierRoute, ...]
    pay_tier: PayTier
    refusal: str | None = None
    skipped: str | None = None


# The lockers' set-aside (tokenomics v8, rule 3; control.MinerControl.pool_state): which
# of the snapshot's two switches a request's payer is held to.
PAYER_LOCKERS = "lockers"  # paid from a lock (stake) allowance
PAYER_BUYERS = "buyers"  # card credit, and hotkey (gamma) requests


def miner_switch_open(supplier: Any, payer: str) -> bool:
    """Whether ``supplier`` (a miner relay) may serve ``payer`` this epoch: its snapshot's
    ``lockers_open`` or ``buyers_open`` (``MinerRelaySupplier.pool_switches``). A supplier
    without switches (not a relay, a test double) or without a usable snapshot (it then
    offers no route anyway): open."""
    switches = getattr(supplier, "pool_switches", None)
    if not callable(switches):
        return True
    try:
        got = switches()
    except Exception:  # noqa: BLE001 - its routes() would have failed the same way
        log.error("miner relay: the pool switches could not be read")
        return False
    if got is None:
        return True
    lockers_open, buyers_open = got
    return bool(lockers_open if payer == PAYER_LOCKERS else buyers_open)


def drop_closed_miners(gw: Any, routes: Sequence[SupplierRoute], payer: str) -> list[SupplierRoute]:
    """``routes`` less the miner routes whose relay's switch for ``payer`` is closed. A miner
    relay offers its routes while EITHER switch is open (``Supplier.routes`` takes no payer:
    a frozen contract), so this is where a payer's own switch is applied."""
    suppliers = getattr(gw, "suppliers", {}) or {}
    closed: dict[str, bool] = {}
    out = []
    for r in routes:
        if r.cls is SupplierClass.MINER:
            sid = r.supplier_id
            if sid not in closed:
                supplier = suppliers.get(sid)
                closed[sid] = supplier is not None and not miner_switch_open(supplier, payer)
            if closed[sid]:
                continue
        out.append(r)
    return out


# The cheapest-route guard (tokenomics v8; closes a self-dealing hole: a miner priced at
# or above Fugal's own price must never be paid from an allowance). Rate by rate and
# independent of usage: ``billing.rate_guard`` (its docstring has the rule and why it is a
# strict sufficient condition). Anything with ``admits(route) -> bool`` is a guard.
# No Fugal route: check A failed, no miner route passes.
NO_CEILING = RateGuard((), (), None)


def cheapest_route_guard(gw: Any, product: Any) -> RateGuard:
    """The guard for a named product: Fugal's own routes for it as the CATALOG lists them
    (``Catalog.routes_for``), whatever this key allows and whatever circuit is open (a
    price ceiling, not an availability check), each priced at the lower of its catalog row
    and its refreshed price-book row (``gw.prices.row_for``, the prices Fugal sells at
    now), under the billing's pricing (``gw.pricing``), capped at the product's official
    rows."""
    try:
        listed = gw.catalog.routes_for(product.id)
    except Exception:  # noqa: BLE001 - a product the catalog does not list: no Fugal route
        listed = ()
    retail = getattr(product, "retail", None)
    pricing = getattr(gw, "pricing", None)
    if pricing is None:
        return NO_CEILING
    book = getattr(getattr(gw, "prices", None), "row_for", None)
    fugal = fugal_routes(listed, pricing, retail, book if callable(book) else None)
    others = sum(1 for r in listed if r.cls is not SupplierClass.MINER)
    return RateGuard(fugal, tuple(official_rows(retail)), pricing, others - len(fugal))


def allowance_miner_routes(
    routes: Sequence[SupplierRoute], *, readings: Any, guard: Any
) -> list[SupplierRoute]:
    """The routes a stake (lock) allowance may pay for: subnet miner routes only, each one
    billing STRICTLY less than every route Fugal itself sells the model on, for any
    request (the cheapest-route guard, ``billing.rate_guard.RateGuard``, rate by rate:
    checked for EVERY miner route separately, so a dear miner never serves an allowance,
    not even as failover when a cheap one is busy; a model the catalog gives no non-miner
    route keeps none). The one place that says which
    miner routes an allowance can buy.

    An account that never bought credit may spend its ALLOWANCE at miners (owner decision
    2026-12-19: the lock is enough); such a request is allowance-only (the answer path
    marks the hold, ``Hold.allowance_only``), and its starter credit still never reaches a
    miner (the never-purchased drop in ``_answer_held``). ``readings`` is kept for the
    callers; the rule no longer depends on it."""
    del readings
    return [r for r in routes if r.cls is SupplierClass.MINER and guard.admits(r)]


# ``GET /v1/prices`` per model ``allowance`` (2026-12-21, additive; docs/WEB_CONTRACT.md):
# whether a request naming the model, paid from a lock allowance, would be admitted to a
# miner route now, by price and switches. ``why`` when it would not, in the order the
# answer path decides (``miners_only_rail``):
ALLOWANCE_COVERED = "covered"
ALLOWANCE_NOT_NAMED = "not_a_named_model"  # fugal/auto: the allowance never pays a pick
ALLOWANCE_NO_FUGAL_ROUTE = "no_fugal_route"  # check A: no non-miner catalog route
ALLOWANCE_NO_PRICED_ROUTE = "no_priced_fugal_route"  # check A: none with a posted price
ALLOWANCE_NO_MINER = SKIP_NO_MINER  # no miner offers the model
ALLOWANCE_LOCKERS_CLOSED = "lockers_pool_closed"  # the lockers' switch is closed
ALLOWANCE_MINER_NOT_CHEAPER = "miner_not_cheaper"  # check B: no miner below on every rate


def allowance_cover(
    gw: Any, product: Any, miner_routes: Sequence[SupplierRoute]
) -> tuple[bool, str]:
    """``(covered, why)`` for one product: what the answer path decides for a stake-tier
    request naming it, from the same functions in the same order (``cheapest_route_guard``,
    ``drop_closed_miners(..., PAYER_LOCKERS)``, ``allowance_miner_routes``). ``miner_routes``
    are the miner routes offered for it by price and switches (``allowance_coverage``).
    Per account the answer path also checks the allowance left, the midnight window and the
    key's supplier list; those are not the model's."""
    if getattr(product, "kind", None) is ProductKind.AUTO or product.id in AUTO_ALIASES:
        return False, ALLOWANCE_NOT_NAMED
    guard = cheapest_route_guard(gw, product)
    if not guard.has_fugal_route:
        return False, ALLOWANCE_NO_PRICED_ROUTE if guard.unpriced_routes else (
            ALLOWANCE_NO_FUGAL_ROUTE
        )
    miners = [r for r in miner_routes if r.cls is SupplierClass.MINER]
    if not miners:
        return False, ALLOWANCE_NO_MINER
    open_ = drop_closed_miners(gw, miners, PAYER_LOCKERS)
    if not open_:
        return False, ALLOWANCE_LOCKERS_CLOSED
    if not allowance_miner_routes(open_, readings=None, guard=guard):
        return False, ALLOWANCE_MINER_NOT_CHEAPER
    return True, ALLOWANCE_COVERED


def allowance_coverage(gw: Any) -> dict[str, dict[str, Any]] | None:
    """``/v1/prices`` ``allowance`` for every catalog product: ``{"covered": bool, "why":
    code}``; None while the stake allowance is off (the feed then has no such field).

    The miner routes are each miner relay's ``offered_routes`` (``routes`` for a supplier
    without one): a miner only at its ramp cap on calls in flight still counts, so the flag
    says what price and switches allow and does not flicker with each call; a circuit
    cooling down is not looked at either (the request path fails over within the miners
    the allowance may pay). Reads only what serving already holds in memory: the catalog,
    the price book, the snapshot; no chain or database read."""
    credits = getattr(gw, "credits", None)
    stake = getattr(getattr(credits, "config", None), "stake", None)
    if not getattr(stake, "enabled", False):
        return None
    by_product: dict[str, list[SupplierRoute]] = {}
    for supplier in (getattr(gw, "suppliers", {}) or {}).values():
        if getattr(supplier, "cls", None) is not SupplierClass.MINER:
            continue
        listing = getattr(supplier, "offered_routes", None)
        try:
            routes = listing() if callable(listing) else supplier.routes()
        except Exception:  # noqa: BLE001 - a supplier that cannot list offers nothing
            log.error("allowance flag: a miner supplier could not list its routes")
            continue
        for r in routes:
            if isinstance(r, SupplierRoute) and r.cls is SupplierClass.MINER:
                by_product.setdefault(r.product_id, []).append(r)
    out: dict[str, dict[str, Any]] = {}
    for pid, product in gw.catalog.products.items():
        covered, why = allowance_cover(gw, product, by_product.get(pid, ()))
        out[pid] = {"covered": covered, "why": why}
    return out


def hotkey_miner_routes(routes: Sequence[SupplierRoute]) -> list[SupplierRoute]:
    """The routes a hotkey-signed (gamma-funded) request may use: subnet miner routes
    only. Gamma was burned on chain, so it must never be turned into dollars paid to a
    supplier of Fugal's (design spec section 6, invariant 6)."""
    return [r for r in routes if r.cls is SupplierClass.MINER]


def _has_credit(readings: Any) -> bool:
    account = getattr(readings, "account", None)
    return int(getattr(account, "credit_micro", 0) or 0) > 0


def stake_cutoff_for(gw: Any) -> int:
    """The midnight window's length for this gateway's configuration
    (``billing.stake_window.stake_cutoff_s``)."""
    from fugal_gateway.ledger.settle import DEFAULT_BILLING_TIMEOUT_S

    from .run import MAX_ATTEMPTS

    cfg = gw.config
    return stake_cutoff_s(
        named_timeout_s=float(cfg.named_timeout_s),
        grace_s=float(cfg.grace_s),
        attempts=MAX_ATTEMPTS,
        settle_timeout_s=float(getattr(gw, "settle_timeout_s", DEFAULT_BILLING_TIMEOUT_S)),
    )


def miners_offer(gw: Any, product_id: str) -> bool:
    """Whether any miner supplier lists a route for ``product_id`` right now, healthy or not
    (a hotkey request with no usable miner then waits for one: 503; otherwise 400)."""
    for supplier in getattr(gw, "suppliers", {}).values():
        if getattr(supplier, "cls", None) is not SupplierClass.MINER:
            continue
        try:
            if any(r.product_id == product_id for r in supplier.routes()):
                return True
        except Exception:  # a supplier that cannot list: treat as offering (transient)
            return True
    return False


def miners_only_rail(
    routes: Sequence[SupplierRoute],
    *,
    pay_tier: PayTier,
    principal_kind: PrincipalKind,
    auto: bool,
    readings: Any,
    guard: Any = None,
    stake_routes: Sequence[SupplierRoute] | None = None,
) -> RailDecision:
    """Tokenomics v8, the miners-only rails (design spec 4.4 A, section 6 invariant 6).

    ``routes`` are what a buyer (card credit, a hotkey) may use; ``stake_routes`` what an
    allowance may start from (the lockers' switch applied; None: ``routes``); ``guard``
    the cheapest-route guard (``RateGuard``, or anything with ``admits``; None: no miner
    passes, so a caller that forgets it never pays a miner from an allowance).

    - A **hotkey** (gamma) request keeps only miner routes (``hotkey_miner_routes``). None
      left: refused (``CODE_HOTKEY_NEEDS_MINER``: the answer path sends 503 when miners
      serve the model but none is usable now, else 400 ``CODE_HOTKEY_NO_MINER_MODEL``; the
      wallet is not charged). ``fugal/auto`` from a hotkey is refused before the pick.
    - A **stake-tier** request keeps only the miner routes the allowance may pay for
      (``allowance_miner_routes``: miners below Fugal's lowest rates). ``fugal/auto`` never
      uses the allowance. When the allowance cannot pay, the stake tier is skipped: a router
      pick goes on at the paid tier when the account has credit
      (``CODE_ALLOWANCE_NOT_FOR_ROUTER`` when it has none); a named model goes on at the
      paid tier, over every buyer route, when the account has credit, else it is refused
      (``CODE_ALLOWANCE_NEEDS_MINER``, 402). (Starter credit of an account that never bought
      credit still never reaches a miner: the never-purchased drop in ``_answer_held``.)
      So the allowance never makes an account worse off than it would be without one.
    - Anything else (free, paid card credit) is unchanged: ``rail`` None, same routes.

    Failover stays inside the rail: the run tries only the plan's routes, and this decides
    them. Pure: reads nothing, reserves nothing."""
    if principal_kind is PrincipalKind.HOTKEY:
        miners = tuple(hotkey_miner_routes(routes))
        refusal = None if miners else CODE_HOTKEY_NEEDS_MINER
        return RailDecision(RAIL_HOTKEY, miners, pay_tier, refusal=refusal)
    if pay_tier is not PayTier.STAKE:
        return RailDecision(None, tuple(routes), pay_tier)
    if not auto:
        if guard is None:
            guard = NO_CEILING  # fails closed: without the guard no miner is paid
        start = routes if stake_routes is None else stake_routes
        miners = tuple(allowance_miner_routes(start, readings=readings, guard=guard))
        if miners:
            return RailDecision(RAIL_STAKE, miners, PayTier.STAKE)
    has_credit = _has_credit(readings)
    if auto:
        if has_credit:
            return RailDecision(None, tuple(routes), PayTier.PAID, skipped="router")
        return RailDecision(
            None, (), pay_tier, refusal=CODE_ALLOWANCE_NOT_FOR_ROUTER, skipped="router"
        )
    skipped = SKIP_NO_MINER
    if getattr(guard, "has_fugal_route", True) and any(
        r.cls is SupplierClass.MINER for r in (routes if stake_routes is None else stake_routes)
    ):
        # A miner offers the model and Fugal has a priced route for it, but no miner is
        # priced below Fugal's lowest rates (the guard's check B): said apart from "no miner
        # offers it" in the request log (2026-12-20, rehearsal finding).
        skipped = SKIP_MINER_PRICE
    if has_credit:
        return RailDecision(None, tuple(routes), PayTier.PAID, skipped=skipped)
    return RailDecision(
        RAIL_STAKE, (), pay_tier, refusal=CODE_ALLOWANCE_NEEDS_MINER, skipped=skipped
    )


def tools_refusal(product: Any, ask: Ask) -> str | None:
    """Why a named model's catalog entry cannot take this request's tools (None: it can).
    A product without the ``tools`` capability refuses tool definitions; an E2EE product
    also refuses earlier tool calls in the conversation (their arguments would travel in
    clear: docs/VENICE_E2EE.md)."""
    if "tools" in getattr(product, "caps", ()):
        return None
    if ask.tools:
        return "the request carries tool definitions"
    if getattr(product, "e2ee", False):
        for m in ask.messages:
            if m.get("tool_calls") or m.get("function_call") or m.get("role") == "tool":
                return "the conversation holds earlier tool calls or tool results"
    return None


def e2ee_media(product: Any, ask: Ask) -> list[str]:
    """The non-text content kinds of a request to an E2EE product (empty: text only)."""
    if not getattr(product, "e2ee", False):
        return []
    kinds: set[str] = set()
    for m in ask.messages:
        c = m.get("content")
        if isinstance(c, list):
            for part in c:
                kind = part.get("type") if isinstance(part, Mapping) else None
                if kind != "text":
                    kinds.add(str(kind or "unknown"))
        elif c is not None and not isinstance(c, str):
            kinds.add("unknown")
    if not kinds and getattr(ask, "has_media", False):
        kinds.add("media")
    return sorted(kinds)


def paused_by_subsidy(gw: Any, product: Any) -> bool:
    """Whether a named product has catalog routes, every one subsidized, and the day's
    subsidy allowance is closed (``billing.subsidy``): the product is paused, not out."""
    try:
        routes = gw.catalog.routes_for(product.id)
    except Exception:
        return False
    if not routes or not all(getattr(r, "subsidized", False) for r in routes):
        return False
    budget = getattr(gw, "subsidy", None)
    return budget is None or not budget.is_open()


def _has_miner(routes: Sequence[SupplierRoute]) -> bool:
    return any(r.cls is SupplierClass.MINER for r in routes)


def listed_model_ids(catalog: Any) -> list[str]:
    """The ids ``GET /v1/models`` lists: ``fugal/auto`` and every named-model product."""
    ids = [AUTO_PRODUCT_ID]
    ids += [p.id for p in catalog.products.values() if p.kind is ProductKind.MODEL]
    return ids


def suggest_model(asked: str, listed: Sequence[str]) -> str | None:
    """The one listed id an unknown ``asked`` obviously meant, or None. Obvious is: the id
    with a lab prefix added (``gpt-4o-mini`` -> ``openai/gpt-4o-mini``), a difference in
    case only, or an ``@effort`` suffix sent as part of the id whose base id is listed
    (``openai/gpt-6.1-sol@high`` -> ``openai/gpt-6.1-sol``; the effort goes in
    ``reasoning``), and the first two applied to that base. Never a guess between two: when
    more than one listed id matches, None. The answer goes through ``safe_id``."""
    if not isinstance(asked, str) or not asked:
        return None

    def matches(name: str) -> set[str]:
        low = name.lower()
        found = {i for i in listed if i != name and i.lower() == low}
        if "/" not in name:
            found |= {i for i in listed if "/" in i and i.split("/", 1)[1].lower() == low}
        if name in listed:
            found.add(name)
        return found

    found = {i for i in matches(asked) if i != asked}
    if "@" in asked:
        base = asked.split("@", 1)[0]
        if base:
            found |= matches(base)
    if len(found) != 1:
        return None
    (only,) = found
    return safe_id(only)


def caller_cap(value: Any) -> int | None:
    """The caller's ``max_tokens`` as the router takes it: a positive integer, or None.
    Junk is None, as fugal-core treats it."""
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


async def watch_disconnect(receive: Callable[[], Awaitable[Any]], run: Run) -> None:
    """Tell the run when the buyer's connection closes. Once the request body has been
    read, the only thing ``receive`` can still deliver is the disconnect."""
    with contextlib.suppress(Exception):
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                run.client_gone()
                return


# --------------------------------------------------------------------------- the handler


H_PARITY_TOKEN = "x-fugal-parity-token"


def parity_call_allowed(gw: Any, request: Request) -> int | None:
    """None when the request carries the operator's parity token; else the status to
    answer: 404 when no token is configured (the path does not exist for anyone), 403 for
    a missing or wrong token, 429 for an address over its failed-credential limit (the
    same limit as failed sign-ins: wrong tokens are counted, right ones are not). The
    token is compared by its sha256, in constant time."""
    want = getattr(gw.config, "parity_call_token_sha256", "")
    if not want:
        return 404
    key = "parity|" + gw.address_key(request)
    limiter = gw.auth_fail_limiter
    if limiter.blocked(key):
        return 429
    got = request.headers.get(H_PARITY_TOKEN, "")
    digest = hashlib.sha256(got.encode()).hexdigest() if got else ""
    if got and hmac.compare_digest(digest, want):
        return None
    limiter.hit(key)
    return 403


async def answer(
    gw: Any,
    request: Request,
    *,
    anthropic: bool,
    parity_call: bool = False,
    responses: bool = False,
) -> Response:
    if parity_call:
        # The parity tool's operator-only path (``POST /v1/parity/chat/completions``):
        # a named model called with the entry's whole pinned request. Never for buyers.
        refused = parity_call_allowed(gw, request)
        if refused == 429:
            key = "parity|" + gw.address_key(request)
            limiter = gw.auth_fail_limiter
            return rate_limited(
                "too many failed attempts; try again later",
                code="auth_rate_limited",
                limit=limiter.limit,
                retry_after_s=limiter.retry_after(key),
            )
        if refused is not None:
            message = "not found" if refused == 404 else "operator token required"
            return error_response(refused, message, "not_found_error" if refused == 404 else None)
    rec = gw.new_record("responses" if responses else "messages" if anthropic else "chat", request)
    if parity_call:
        rec["parity_call"] = True
    try:
        return await _answer(
            gw, request, rec, anthropic=anthropic, parity_call=parity_call, responses=responses
        )
    except Exception:
        # The app turns this into a 500; the request still gets its one log line.
        rec.update(status=500, outcome="internal_error")
        gw.finish_record(rec)
        raise


async def _answer(
    gw: Any,
    request: Request,
    rec: dict[str, Any],
    *,
    anthropic: bool,
    parity_call: bool = False,
    responses: bool = False,
) -> Response:
    # The exposure hold is taken once the account is known and released here on every
    # path that does not hand it to a Run (refusals, errors, cancellation).
    state: dict[str, Any] = {"hold": None, "started": False}
    try:
        return await _answer_held(
            gw,
            request,
            rec,
            state,
            anthropic=anthropic,
            parity_call=parity_call,
            responses=responses,
        )
    finally:
        if state["hold"] is not None and not state["started"]:
            state["hold"].release()


async def _answer_held(
    gw: Any,
    request: Request,
    rec: dict[str, Any],
    state: dict[str, Any],
    *,
    anthropic: bool,
    parity_call: bool = False,
    responses: bool = False,
) -> Response:
    extra_headers: dict[str, str] = {}  # response headers decided along the way

    def refuse(
        status: int,
        message: str,
        type: str,
        outcome: str | None = None,
        code: str | None = None,
        *,
        limit: int | None = None,
        retry_after_s: int | None = None,
        max_tokens_fit: int | None = None,
        suggestion: str | None = None,
    ) -> Response:
        rec.update(status=status, outcome=outcome or code or type)
        gw.finish_record(rec)
        headers = {H_REQUEST_ID: rec["request_id"], **extra_headers}
        if code is not None:
            headers[H_ERROR_CODE] = code
        if retry_after_s is not None:
            headers[H_RETRY_AFTER] = str(max(1, int(retry_after_s)))
        body = error_body(
            message,
            type,
            code=code,
            limit=limit,
            max_tokens_fit=max_tokens_fit,
            suggestion=suggestion,
        )
        return json_response(status, body, headers=headers)

    def refuse_exposure(e: ExposureRefused) -> Response:
        if e.status == 429:
            return refuse(
                e.status,
                e.message,
                e.type,
                e.outcome,
                CODE_TOO_MANY,
                limit=e.limit,
                retry_after_s=e.retry_after_s,
            )
        return refuse(e.status, e.message, e.type, e.outcome)

    def refuse_paused() -> Response:
        budget = getattr(gw, "subsidy", None)
        resets = budget.resets_at() if budget is not None else int(time.time()) + 60
        return refuse(
            503,
            MSG_PRODUCT_PAUSED.format(model=rec.get("product") or ""),
            "service_error",
            CODE_PRODUCT_PAUSED,
            CODE_PRODUCT_PAUSED,
            retry_after_s=max(1, resets - int(time.time())),
        )

    def refuse_rate(limit: int) -> Response:
        return refuse(
            429,
            MSG_RATE_LIMIT.format(limit=limit),
            "rate_limit_error",
            code=CODE_RATE,
            limit=limit,
            retry_after_s=gw.user_limiter.retry_after(user_key, limit),
        )

    # 1. Who is calling. An outage is a 503, never a cached "invalid". Per-address limits
    # come first, so made-up credentials cannot flood the auth backend.
    user_key = ""
    try:
        principal = await authenticate(gw, request, sign_in_message=MSG_SIGN_IN)
    except CallerRefused as e:
        extra_headers.update(e.headers)  # credits: X-Fugal-Error-Code for a hotkey refusal
        if e.status == 429 and e.code is not None:
            extra_headers.pop(H_RETRY_AFTER, None)
            return refuse(
                e.status,
                e.message,
                e.type,
                e.outcome,
                e.code,
                limit=e.limit,
                retry_after_s=int(e.headers.get(H_RETRY_AFTER, "1")),
            )
        return refuse(e.status, e.message, e.type, e.outcome)
    rec.update(user_id=principal.user_id, principal=principal.kind.value, key_id=principal.key_id)
    # Answers per minute per account. The account's own limit is known once it is read
    # (below); the limiter remembers the last one it applied to the account and checks it
    # here first (the largest limit for an account it has not seen), so a refused flood
    # costs no ledger read. An account whose limit has risen since (it bought credit)
    # waits at most one window under its old one.
    user_key = "u|" + principal.user_id
    applied = gw.user_limiter.applied(user_key)
    if gw.user_limiter.blocked(user_key, applied):
        return refuse_rate(applied)
    # The API key's own spend limit (FUGAL_GATEWAY_KEY_SETTINGS), as of the cached lookup:
    # refused before anything is reserved or called.
    if getattr(principal, "over_key_limit", False):
        return refuse(402, MSG_KEY_LIMIT, "insufficient_credit", code=CODE_KEY_LIMIT)

    # 2. Who pays. The ledger failing closed is a 503; nothing left to spend is a 402.
    billing = gw.billing.for_kind(principal.kind)
    if billing is None:
        return refuse(503, MSG_NO_BILLING, "not_configured")
    exposure = gw.exposure
    # A running slot is taken BEFORE the ledger read (2026-12-05), against the cap last
    # applied to the account (the largest cap for one not seen in the last window), and
    # judged against its true cap once read: while an account's slots are full, a flood
    # (one after another or all at once) is refused without reading its row each time.
    try:
        hold = exposure.provisional(principal.user_id)
    except ExposureRefused as e:
        return refuse_exposure(e)
    state["hold"] = hold  # released on every path that does not start a Run
    read_at = exposure.now()  # the account reading below is no older than this
    try:
        allowance = await billing.allowance(principal)
    except Exception as e:
        log.warning("allowance failed (%s)", type(e).__name__)
        return refuse(503, MSG_BILLING_DOWN, "service_error", "ledger_unavailable")
    if not allowance.ok or allowance.pay_tier is None:
        if allowance.code is AllowanceCode.LEDGER_UNAVAILABLE:
            return refuse(
                503, allowance.message or MSG_BILLING_DOWN, "service_error", "ledger_unavailable"
            )
        return refuse(402, allowance.message or "no credit", "insufficient_credit")
    pay_tier: PayTier = allowance.pay_tier
    readings = getattr(allowance, "readings", None)
    rec["pay_tier"] = pay_tier.value
    kind = account_kind(pay_tier, readings)
    per_min = answers_per_min(gw.config, pay_tier, readings)
    gw.user_limiter.remember(user_key, per_min)
    if gw.user_limiter.blocked(user_key, per_min):
        return refuse_rate(per_min)
    try:
        # The running-requests cap (lower for a paid request from an account that has
        # never bought credit: ``never_purchased``). A request it refuses does not use up
        # the account's answers this minute: it is counted below, once it has a slot.
        hold = exposure.confirm(hold, pay_tier, readings=readings)
    except ExposureRefused as e:
        return refuse_exposure(e)
    if gw.user_limiter.hit(user_key, per_min):  # not reached: nothing awaited since the check
        return refuse_rate(per_min)

    # 3. What they asked for.
    # Bounded in time (408 body_timeout, review 7) and in size (FUGAL_GATEWAY_MAX_BODY_BYTES,
    # 16 MiB since 2026-12-13).
    raw, err = await read_json(
        request, max_bytes=int(getattr(gw.config, "max_body_bytes", 16 * 1024 * 1024))
    )
    if err is not None or raw is None:
        status = err.status_code if err is not None else 400
        rec.update(
            status=status,
            outcome=CODE_BODY_TIMEOUT if status == 408 else "invalid_request_error",
        )
        gw.finish_record(rec)
        return err if err is not None else json_response(400, error_body("bad request"))
    try:
        check_body_shape(raw)  # before anything walks the body (security review)
        if responses:
            # POST /v1/responses (launch gate 10c): the body becomes the chat body, so
            # everything from here on is the chat path's; what it left out is listed.
            converted = wire_r.responses_request(raw)
            ask = read_ask(converted.body, anthropic=False)
            ask = dataclasses.replace(
                ask,
                raw_keys=converted.raw_keys,
                dropped_fields=(*ask.dropped_fields, *converted.dropped),
            )
        else:
            ask = read_ask(raw, anthropic=anthropic)
        supply = read_supply(request.headers, gw.suppliers.keys())
    except wire_r.ResponsesRefused as e:
        return refuse(e.status, e.message, "invalid_request_error", e.code, e.code)
    except AskError as e:
        return refuse(e.status, e.message, e.type or "invalid_request_error", e.code, e.code)
    rec["stream"] = ask.stream
    requested_model: str | None = None
    if ask.model_id in AUTO_ALIASES:
        # The pre-rename router ids, retired before launch (2026-12-04): no client found
        # sending them. Refused whatever FUGAL_GATEWAY_UNKNOWN_MODEL says, so a caller is
        # told the name to use instead of being answered as an unknown id.
        return refuse(
            404,
            MSG_RETIRED_MODEL.format(model=ask.model_id),
            "not_found_error" if anthropic else "invalid_request_error",
            "retired_model",
            CODE_MODEL_NOT_FOUND,
        )
    try:
        product = gw.catalog.product(ask.model_id)
    except UnknownProduct:
        if gw.config.unknown_model != UNKNOWN_MODEL_AUTO:
            # Refused before anything is picked, reserved, called or billed (the default
            # since 2026-12-05). The id, and any suggestion, are echoed with identifier
            # characters only, bounded (``safe_id``).
            suggestion = suggest_model(ask.model_id, listed_model_ids(gw.catalog))
            shown = safe_id(ask.model_id)
            if suggestion is not None:
                message = MSG_UNKNOWN_MODEL_SUGGEST.format(model=shown, suggestion=suggestion)
            else:
                message = MSG_UNKNOWN_MODEL_NAMED.format(model=shown)
            return refuse(
                404,
                message,
                "not_found_error" if anthropic else "invalid_request_error",
                "unknown_model",
                CODE_MODEL_NOT_FOUND,
                suggestion=suggestion,
            )
        # Not a model this gateway sells by name: the router picks, as the old server did
        # for every request. The response says so, in case the buyer mistyped a real one.
        product = gw.catalog.auto
        requested_model = ask.model_id
        extra_headers[H_MODEL_FALLBACK] = MODEL_FALLBACK_ROUTER
        rec.update(requested_model=safe_id(ask.model_id), model_fallback=MODEL_FALLBACK_ROUTER)
    auto = product.kind is ProductKind.AUTO
    rec["product"] = product.id
    if auto and ask.has_media:
        # The router reads text only and its pick is sent the text it read: an image,
        # audio, file or document part would be dropped or sent to a model the router did
        # not choose for it. Refused before the pick, any reservation or any call (owner
        # decision 2026-12-05; it was dropped silently, or forwarded with tools).
        return refuse(
            400,
            MSG_ROUTER_TEXT_ONLY,
            "invalid_request_error",
            CODE_ROUTER_NEEDS_NAMED,
            CODE_ROUTER_NEEDS_NAMED,
        )
    if auto and ask.router_source is not None:
        # Non-text parts in history or tool results became placeholders in the router's
        # view (``ask.scrub_for_router``): the pick is sent that view, and the answer lists
        # what was replaced. The routing query (the latest user text) is read from the
        # buyer's own turns, so a placeholder never reaches the head.
        source = [dict(m) for m in ask.router_source]
        ask = dataclasses.replace(
            ask,
            messages=source,
            history=wire_o.clean_history({"messages": source}),
            dropped_fields=(*ask.dropped_fields, *ask.router_dropped),
        )
    if not auto and ask.unsupported:
        # Only text, images (each counted at the model's maximum), tool calls and tool
        # results, and thinking history reach a named model; any other part's input cannot
        # be bounded before the call (a PDF, audio, video), so it is refused here, before
        # anything is reserved or called, on both endpoints and every route (review of
        # ce72337: a file part was sent unbounded).
        return refuse(
            400,
            MSG_UNSUPPORTED_CONTENT.format(model=product.id, kinds=", ".join(ask.unsupported)),
            "invalid_request_error",
            CODE_UNSUPPORTED_CONTENT,
            CODE_UNSUPPORTED_CONTENT,
        )
    if parity_call:
        pinned = raw.get("fugal_pinned")
        if auto or not isinstance(pinned, dict):
            return refuse(
                400,
                "the parity path takes a named model and fugal_pinned (the entry's pinned "
                "fields besides model and max_tokens)",
                "invalid_request_error",
            )
        ask = dataclasses.replace(ask, pinned=dict(pinned), reasoning=None)
    elif not auto:
        # A buyer's reasoning setting counts on a named model only; a router request
        # ignores it, as before (the router's entry decides).
        try:
            ask = dataclasses.replace(ask, reasoning=named_reasoning(ask.raw_reasoning))
        except AskError as e:
            return refuse(e.status, e.message, e.type or "invalid_request_error")
        # What the model accepts at its maker (catalog ``capabilities``): a request it
        # cannot do is refused here, before any call, naming the constraint; where tools
        # need one particular setting and the buyer set none, it is applied and reported.
        try:
            ask = dataclasses.replace(ask, params=read_params(ask.raw_params))
        except AskError as e:
            return refuse(e.status, e.message, e.type or "invalid_request_error")
        refused = refused_params(product.capabilities, ask.params, ask.temperature)
        if refused:
            return refuse(
                400,
                f"{product.id}: this model does not accept {', '.join(refused)}",
                "invalid_request_error",
                "model_constraint",
            )
        resolved = resolve_reasoning(
            product.capabilities,
            ask.reasoning,
            has_tools=bool(ask.tools),
            may_apply=ask.raw_reasoning is None,
        )
        if resolved.problem is not None:
            return refuse(
                400,
                f"{product.id}: {resolved.problem}",
                "invalid_request_error",
                "model_constraint",
            )
        ask = dataclasses.replace(
            ask,
            reasoning=resolved.setting,
            notes=ask.notes + ((resolved.applied,) if resolved.applied else ()),
        )
    if not auto:
        # What the catalog says the model cannot take (2026-12-15): refused here, before
        # anything is reserved or called, with a code a client can act on.
        why = tools_refusal(product, ask)
        if why is not None:
            return refuse(
                400,
                MSG_TOOLS_NOT_SUPPORTED.format(model=product.id, why=why),
                "invalid_request_error",
                CODE_TOOLS_NOT_SUPPORTED,
                CODE_TOOLS_NOT_SUPPORTED,
            )
        media = e2ee_media(product, ask)
        if media:
            return refuse(
                400,
                MSG_E2EE_TEXT_ONLY.format(model=product.id, kinds=", ".join(media)),
                "invalid_request_error",
                CODE_UNSUPPORTED_CONTENT,
                CODE_UNSUPPORTED_CONTENT,
            )
    # The free tier is the router (and products the catalog opens to it); anything else
    # is paid from credit, or refused when there is none.
    try:
        pay_tier = exposure.product_tier(
            hold, free_allowed=gw.catalog.free_tier_allows(product.id), readings=readings
        )
    except ExposureRefused as e:
        return refuse_exposure(e)
    rec["pay_tier"] = pay_tier.value
    if pay_tier is PayTier.STAKE and principal.kind is PrincipalKind.HOTKEY:
        # Cannot happen: a hotkey's wallet billing answers the paid tier only, with no stake
        # allowance in its reading (``billing.wallet``: "no free or stake tier"), and its
        # settlement refuses any other tier. Held here so nothing below (the stake rail, the
        # fee-free order of the stake tier) ever sees a hotkey on it.
        log.error("a hotkey request reached the stake tier; served at the paid tier")
        pay_tier = hold.pay_tier = PayTier.PAID
        rec["pay_tier"] = pay_tier.value
    if pay_tier is PayTier.STAKE and principal.kind is not PrincipalKind.HOTKEY:
        # The midnight window (``billing.stake_window``): the allowance is debited on the
        # UTC day its settlement starts, so no request is admitted on it in the last minutes
        # before 00:00 UTC. It goes on as it would with no allowance: paid from credit, or
        # refused when the account has none.
        now = float(getattr(gw, "wall_clock", time.time)())
        if in_stake_cutoff(now, stake_cutoff_for(gw)):
            hold.stake_ok = False
            rec["stake_skipped"] = "midnight"
            if not _has_credit(readings):
                return refuse(
                    402,
                    MSG_ALLOWANCE_MIDNIGHT,
                    "insufficient_credit",
                    CODE_ALLOWANCE_MIDNIGHT,
                    CODE_ALLOWANCE_MIDNIGHT,
                    retry_after_s=seconds_to_midnight(now),
                )
            pay_tier = hold.pay_tier = PayTier.PAID
            rec["pay_tier"] = pay_tier.value
    free = pay_tier is PayTier.FREE
    # The output budget sent. A router pick is the scored call: without a caller value it
    # is sent with the entry's own pinned budget (worker_request(entry, None)), and a
    # caller's smaller value lowers it, on the free tier too. A named model gets the
    # caller's value or the gateway's default (4096), capped on the free tier. What is
    # RESERVED for a router pick is sized separately (step 6).
    cap = caller_cap(ask.max_tokens)

    # Who may serve it: the API key's supplier list (2026-12-14, launch gate 11; None: every
    # supplier, also for a site session or a hotkey). Presets are gone: every request is
    # selected under the ``all`` tier and narrowed only by the key's list (and, per request,
    # by X-Fugal-Providers, which can never widen it). When the list can serve no router pick
    # at all, the refusal comes BEFORE the router's pass (review finding F, 2026-12-05): such
    # a key must not cost a pass on every request.
    allowed: frozenset[str] | None = getattr(principal, "allowed_suppliers", None)
    tier = TrustTier.ALL
    if auto and principal.kind is PrincipalKind.HOTKEY:
        # Tokenomics v8: a hotkey is served by miners only, and a router pick reaches a
        # miner only with a parity record for it (none exists today). Refused here, before
        # the router's pass, so a hotkey's fugal/auto costs no router time.
        rec["rail"] = RAIL_HOTKEY
        return refuse(
            400,
            MSG_ROUTER_NOT_FOR_HOTKEY,
            "invalid_request_error",
            CODE_ROUTER_NOT_FOR_HOTKEY,
            CODE_ROUTER_NOT_FOR_HOTKEY,
        )
    could_serve = getattr(gw.selector, "router_could_serve", None)
    if auto and allowed is not None and callable(could_serve):
        unservable = not could_serve(
            SelectionInput(
                product=product,
                pick=None,
                tier=tier,
                need_caps=frozenset({"tools"}) if ask.tools else frozenset(),
                allow_classes=supply.selector_classes,
                free_tier=free,
                allow_suppliers=allowed,
            )
        )
        if unservable:
            return refuse(
                400,
                MSG_NO_ALLOWED_SUPPLIER,
                "invalid_request_error",
                code=CODE_NO_ALLOWED_SUPPLIER,
            )

    # 4. The pick: one blocking forward pass, off the loop, bounded, with a deadline, and
    # raced against the buyer hanging up. Nothing has been opened in the journal and no
    # supplier has been called yet, so a buyer who leaves here costs nothing and is charged
    # nothing (the exposure hold is released on the way out, as for any refusal).
    pick = None
    # The conversation's key (2026-12-13): orders routes by its warm cache (step 5) and,
    # for fugal/auto, keeps its first pick for the later turns (handlers/sticky.py).
    conv = conversation_key(principal.user_id, product.id, ask)
    reused = (
        gw.sticky_pick(
            conv,
            max_tokens=cap,
            client_system=ask.client_system or None,
            temperature=ask.temperature,
        )
        if auto and hasattr(gw, "sticky_pick")
        else None
    )
    if reused is not None:
        # Pick once per conversation: no pass, no router time charged.
        pick = reused
        rec.update(entry=pick.entry_id, pick_ms=0, pick_reused=True)
    elif auto:
        # The router's time is shared fairly (handlers/limits.RouterShare): the pick's
        # estimated pass is charged to the account (and, for a free-tier or never-bought
        # account, to its address) BEFORE it queues, and given back if it never starts.
        # An account may have only a few picks waiting at once. Named models skip this.
        # Once the pass has run, its charge is re-sized to the measured time (``settle``),
        # so the budgets count real router seconds, not the estimate.
        size = prompt_bytes(ask.routing_query)
        cost = gw.picks.estimate(size)
        new = kind != PAID_ACCOUNT
        address = gw.address_key(request) if new else None
        share = gw.router_share
        charged = share.take(principal.user_id, address, cost, new=new)
        if isinstance(charged, int):
            late = charged
            budget = share.budget(new=new)
            return refuse(
                429,
                MSG_ROUTER_SECONDS.format(budget=f"{budget:g}"),
                "rate_limit_error",
                code=CODE_ROUTER_SECONDS,
                limit=int(budget),
                retry_after_s=late,
            )
        ran = []
        started = time.monotonic()
        try:
            pick = await unless_gone(
                request.receive,
                gw.picks.run(
                    gw.pick,
                    ask.routing_query,
                    max_tokens=cap,
                    client_system=ask.client_system or None,
                    temperature=ask.temperature,
                    size=size,
                    owner=principal.user_id,
                    max_queued=gw.config.pick_queued_new if new else gw.config.pick_queued,
                    on_start=lambda: ran.append(True),
                    on_done=lambda took: share.settle(charged, took),
                ),
            )
        except ClientGone:
            if not ran:
                share.give_back(charged)
            return refuse(499, MSG_CLIENT_GONE, "invalid_request_error", "client_gone_before_call")
        except TooManyQueued as e:
            share.give_back(charged)
            return refuse(
                429,
                MSG_TOO_MANY_QUEUED.format(limit=e.limit),
                "rate_limit_error",
                code=CODE_TOO_MANY_QUEUED,
                limit=e.limit,
                retry_after_s=gw.picks.retry_after_s(),
            )
        except RouterBusy as e:
            if not e.started:
                share.give_back(charged)
            return refuse(
                503,
                MSG_ROUTER_BUSY,
                "service_error",
                CODE_ROUTER_BUSY,
                CODE_ROUTER_BUSY,
                retry_after_s=gw.picks.retry_after_s(),
            )
        except Exception as e:
            log.error("router pick failed (%s)", type(e).__name__)
            return refuse(503, MSG_ROUTER_DOWN, "service_error", "router_error")
        rec.update(entry=pick.entry_id, pick_ms=int((time.monotonic() - started) * 1000))
        if hasattr(gw, "remember_pick"):
            gw.remember_pick(conv, pick)
        # The gateway's rule on whether the scores are odds, whatever router answered (the
        # production adapter applies it already; this makes it hold for any picker).
        from .info import scores_are_odds

        odds = bool(pick.scores_are_odds) and scores_are_odds(gw.picker)
        if odds != pick.scores_are_odds:
            pick = dataclasses.replace(pick, scores_are_odds=odds)

    # 5. Which routes may serve it: the key's supplier list (decided before the pick).
    # The conversation's key and this request's expected usage (2026-12-13): routes are
    # ordered by what this request is expected to cost, its own conversation's route with
    # its warm prompt cache counted.
    expected = expected_usage(ask, getattr(product, "max_output_tokens", None))
    # Rule 2 (tokenomics v8): the demand fee's u is frozen on the request HERE, before any
    # route is chosen, and the same value orders the routes (a paying request is ordered by
    # the buyer's price, fee included: ``DefaultSelector.with_demand``), sizes the
    # reservation and bills every attempt, and is recorded on the journal row. None while
    # the fee switch is off.
    demand_u = admitted_u_ppb(gw)
    card_funded = principal.kind is not PrincipalKind.HOTKEY
    # The free tier is ordered by what routes cost us (no bill); the stake tier by the
    # fee-free bill it is charged (one price per request); the paid tier by the buyer price.
    paid_selector = fee_selector(gw.selector, demand_u, card_funded)

    def eligible(
        allow: frozenset[str] | None, selector: Any = None
    ) -> tuple[list[SupplierRoute], dict[str, str]]:
        stake = pay_tier is PayTier.STAKE and principal.kind is not PrincipalKind.HOTKEY
        default = gw.selector if free or stake else paid_selector
        found = (selector or default).select(
            SelectionInput(
                product=product,
                pick=pick,
                tier=tier,
                need_caps=frozenset({"tools"}) if ask.tools else frozenset(),
                allow_classes=supply.selector_classes,
                free_tier=free,
                affinity_key=conv,
                expected_usage=expected,
                # A named request whose markers a route would drop goes after the routes
                # that carry them (docs/WEB_CONTRACT.md "Prompt caching").
                cache_markers=(
                    pick is None
                    and ask.cache_markers
                    and getattr(product, "prompt_caching", None) == "explicit"
                ),
                allow_suppliers=allow,
            )
        )
        # Twice over (the selector applies the same list): a selector that did not know the
        # field must still never return a supplier the key does not allow.
        found = [r for r in found if supply.allows(r) and (allow is None or r.supplier_id in allow)]
        records: dict[str, str] = {}
        if pick is not None:
            # The pinned-call rule, checked again where the call is made: a router pick
            # goes to the pinned route, to a route holding a passing parity record, or
            # (FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY) to a vetted supplier's route.
            kept = []
            for r in found:
                if r.pinned:
                    kept.append(r)
                    continue
                record = gw.parity_record_for(pick, r)
                if record is not None:
                    records[r.route_id] = record.record_id
                    kept.append(r)
                elif gw.vetted_pick_ok(pick, r):
                    kept.append(r)
            found = kept
        return found, records

    # Only the key's list is ever blamed for a refusal (400 no_allowed_supplier), and only
    # when it is the reason: with every circuit closed, every supplier allowed would serve
    # and the key's list still could not. Otherwise no route is an outage (503), as before.
    try:
        routes, parity = eligible(allowed)
        narrowed = (
            not routes and allowed is not None and _allow_list_leaves_nothing(gw, eligible, allowed)
        )
    except Exception as e:
        log.error("selection failed (%s)", type(e).__name__)
        return refuse(503, MSG_ROUTER_DOWN, "service_error", "selection_error")
    if narrowed:
        return refuse(
            400,
            MSG_NO_ALLOWED_SUPPLIER,
            "invalid_request_error",
            code=CODE_NO_ALLOWED_SUPPLIER,
        )
    if not routes and paused_by_subsidy(gw, product):
        return refuse_paused()
    if not routes:
        message = MSG_NO_ROUTE_RESTRICTED if supply.restricted else MSG_NO_ROUTE
        return refuse(503, message, "service_error", "no_route")
    # Tokenomics v8, the miners-only rails: a request paid from a stake allowance, or from
    # gamma (a hotkey), is served by subnet miners only (``miners_only_rail``). Before the
    # plan is built, so every later step (reservation, miner drops, failover) sees only the
    # routes the rail allows. With the credit features off neither rail can apply.
    # The lockers' set-aside (tokenomics v8, rule 3): a miner relay offers its routes while
    # either of its pool switches is open; a buyer (card credit, a hotkey) keeps them only
    # while the buyers' switch is, an allowance only while the lockers' is. An allowance
    # also keeps only miners priced below Fugal's own cheapest route for the model (the
    # cheapest-route guard, from the catalog).
    buyer_routes = drop_closed_miners(gw, routes, PAYER_BUYERS)
    stake_routes = guard = None
    if (
        pay_tier is PayTier.STAKE
        and principal.kind is not PrincipalKind.HOTKEY
        and paid_selector is not gw.selector
    ):
        # A stake request selected fee-free (the order its allowance is billed in); if it
        # falls back to credit it is paid at the buyer price, so the routes it may fall back
        # to are ordered by that price (the same frozen u).
        try:
            paid_routes, paid_parity = eligible(allowed, paid_selector)
        except Exception as e:
            log.error("selection failed (%s)", type(e).__name__)
            return refuse(503, MSG_ROUTER_DOWN, "service_error", "selection_error")
        stake_selected, routes, parity = routes, paid_routes, {**parity, **paid_parity}
        buyer_routes = drop_closed_miners(gw, routes, PAYER_BUYERS)
    else:
        stake_selected = routes
    if pay_tier is PayTier.STAKE and principal.kind is not PrincipalKind.HOTKEY and not auto:
        stake_routes = drop_closed_miners(gw, stake_selected, PAYER_LOCKERS)
        guard = cheapest_route_guard(gw, product)
        if not guard.has_fugal_route:
            # Check A failed: no Fugal route with a listed price for this model (its only
            # routes report their cost after the call), or none at all. The allowance is
            # not used on it; the request falls back as when no miner passes.
            rec["stake_guard"] = (
                CODE_ALLOWANCE_NO_PRICED_ROUTE
                if guard.unpriced_routes
                else CODE_ALLOWANCE_NO_FUGAL_ROUTE
            )
    if len(buyer_routes) != len(routes):
        rec["miners_dropped"] = "pool_buyers"
    selected = list(buyer_routes)  # the stake tier may still fall back to them
    rail = miners_only_rail(
        buyer_routes,
        pay_tier=pay_tier,
        principal_kind=principal.kind,
        auto=auto,
        readings=readings,
        guard=guard,
        stake_routes=stake_routes,
    )
    # The allowance pays only what the rail approved: a free request that ``admit`` turns
    # into a paid one is paid from credit (its routes were chosen for the free tier).
    hold.stake_ok = rail.pay_tier is PayTier.STAKE
    # An account that never bought credit spends its allowance at miners on the allowance
    # alone (never its starter credit): admitted against the allowance only, never split
    # onto credit at settlement (``Exposure._paid_room``, ``SupabaseBilling._settle_stake``).
    hold.allowance_only = hold.stake_ok and never_purchased(readings)
    if rail.skipped is not None:
        rec["stake_skipped"] = rail.skipped
    if rail.rail is not None:
        rec["rail"] = rail.rail
    if rail.refusal == CODE_HOTKEY_NEEDS_MINER:
        if not miners_offer(gw, product.id):
            # No miner offers the model at all: retrying does not help (400, not 503).
            return refuse(
                400,
                MSG_HOTKEY_NO_MINER_MODEL.format(model=product.id),
                "invalid_request_error",
                CODE_HOTKEY_NO_MINER_MODEL,
                CODE_HOTKEY_NO_MINER_MODEL,
            )
        return refuse(
            503,
            MSG_HOTKEY_NEEDS_MINER.format(model=product.id),
            "service_error",
            CODE_HOTKEY_NEEDS_MINER,
            CODE_HOTKEY_NEEDS_MINER,
        )
    if rail.refusal == CODE_ALLOWANCE_NOT_FOR_ROUTER:
        return refuse(
            402,
            MSG_ALLOWANCE_NOT_FOR_ROUTER,
            "insufficient_credit",
            CODE_ALLOWANCE_NOT_FOR_ROUTER,
            CODE_ALLOWANCE_NOT_FOR_ROUTER,
        )
    if rail.refusal is not None:
        return refuse(
            402,
            MSG_ALLOWANCE_NEEDS_MINER.format(model=product.id),
            "insufficient_credit",
            CODE_ALLOWANCE_NEEDS_MINER,
            CODE_ALLOWANCE_NEEDS_MINER,
        )
    if not rail.routes:
        # A buyer whose only routes were miners, and the buyers' switch is closed: as when
        # no supplier serves the model (503, retryable; the next epoch reopens it).
        message = MSG_NO_ROUTE_RESTRICTED if supply.restricted else MSG_NO_ROUTE
        return refuse(503, message, "service_error", "no_route")
    # Always the rail's result (review of PR 88): a rail that reorders or substitutes routes
    # must never be silently ignored.
    routes = list(rail.routes)
    parity = {k: v for k, v in parity.items() if any(r.route_id == k for r in routes)}
    if rail.pay_tier is not pay_tier:
        # The stake tier skipped (a router pick, or no miner): paid from credit.
        pay_tier = rail.pay_tier
        hold.pay_tier = pay_tier
        rec["pay_tier"] = pay_tier.value
    rec["tier"] = tier.value

    # The journal records the tier the request was actually served under.
    served_as = dataclasses.replace(principal, tier=tier) if principal.tier != tier else principal
    plan = _plan(rec["request_id"], gw, ask, served_as, pay_tier, product, pick, routes, parity)
    plan = dataclasses.replace(
        plan,
        purchased_ever=_purchased(readings),
        affinity_key=conv,
        # Rule 2: the u frozen before selection (above), used for its reservation (below)
        # and every attempt's bill, whatever control publishes meanwhile.
        demand_u_ppb=demand_u,
        card_funded=card_funded,
    )
    if free:
        # The free tier's output cap, for named models and router picks alike (release
        # 17b): a free request is admitted on an estimate of its cost, so what it is sent
        # must stay within the budget that estimate was taken on.
        plan = dataclasses.replace(plan, max_tokens=exposure.free_max_tokens(plan.max_tokens))
    if requested_model is not None:
        plan = dataclasses.replace(plan, requested_model=requested_model)
    if pick is not None:
        plan = dataclasses.replace(
            plan, route_ms=rec.get("pick_ms"), pick_reused=bool(rec.get("pick_reused"))
        )
    if pick is None and plan.max_tokens != cap:
        # A named model's budget the buyer did not set (the default) or set higher than
        # the gateway sends: the answer says what was sent (meta max_tokens_applied).
        plan = dataclasses.replace(plan, max_tokens_applied=plan.max_tokens)

    # 6. Exposure: the reserved charge must fit before any supplier is called. The prompt
    # estimate is deliberately high (one token per two bytes, plus 256). A miner's
    # reported input is billed up to the input BOUND (``exposure.input_bound``: what the
    # request could possibly tokenize to, plus the provider's allowance), so a plan with a
    # miner route reserves at the bound, and the bill never exceeds the reservation.
    answering = _answering_model(gw, product, pick)
    estimate = prompt_tokens(_sent_bytes(plan)) + _image_tokens(plan, answering, pick)
    allowance = _input_allowance(answering) + (_tools_allowance(answering) if plan.tools else 0)
    # Long context (2026-12-05): a maker's dearer rates apply to the whole request above a
    # prompt size. The estimate above (two bytes a token) can be half the truth for dense
    # text (about one byte a token), so the reservation takes the long-context rates
    # whenever the request COULD be above the threshold: at one token per byte.
    upper = _sent_bytes(plan) + PROMPT_OVERHEAD_TOKENS + _image_tokens(plan, answering, pick)
    upper += allowance
    crosses = False
    if plan.retail is not None and plan.retail.long_context is not None:
        plan = dataclasses.replace(plan, reserve_retail=plan.retail.for_input(upper))
        crosses = upper > plan.retail.long_context.above_input_tokens
    # A named model's list price may hold only up to a prompt size (catalog
    # ``max_input_tokens``: Claude Haiku 5.5 costs five times more above 100,000 tokens).
    # Since 2026-12-13 (owner plan B2) such a prompt is no longer refused: the catalog
    # requires the product's long-context rates at or below that size, the reservation
    # above takes them whenever the prompt COULD cross it (``crosses``, one token per
    # byte), and the bill takes them when it did (``PriceRow.for_input``), as OpenRouter
    # and the makers charge. Recorded for the request log only.
    limit = gw.catalog.max_input_tokens.get(product.id) if pick is None else None
    if limit is not None and estimate + allowance > limit:
        rec["long_context_estimate"] = True
    # An account that has never bought credit is reserved at the prompt's UPPER bound (one
    # token per byte, below), never clamped at the limit, at the rates that bound would
    # incur; it is served when its balance covers that, else 402 with max_tokens_fit (review
    # of ce72337: refusing 400 whenever the BYTES exceeded the limit turned away prompts a
    # dollar easily covers).
    strict = never_purchased(readings)
    # The input a miner's report is billed up to and judged against (2026-12-13, owner plan
    # M8): never below the prompt's one-token-per-byte upper bound (``upper``: no byte-level
    # tokenizer counts more), so a buyer cannot push a miner's honest report over its bound
    # with dense text and get the miner suspended; paid requests are reserved at ``upper``
    # already, so nothing billed can exceed what is held.
    bound = max(
        input_bound(estimate, margin_bp=gw.config.input_bound_margin_bp, allowance=allowance),
        upper,
    )
    plan = dataclasses.replace(
        plan, prompt_tokens_bound=bound, input_estimate=estimate, input_allowance=allowance
    )
    # The input the reservation counts (2026-12-05, reviews of 571799e and 92660d3): the
    # estimate (two bytes a token); for an account that has never bought credit, and for a
    # prompt that could cross a long-context threshold, the UPPER bound instead (one token
    # per byte plus the template allowance, NOT clamped at the model's prompt limit: the
    # limit is checked against the estimate, and a supplier bills the tokens it counted):
    # text near one byte a token can be twice the estimate, and such an account must never
    # go below zero, nor a long-context answer settle above its reservation.
    upper_in = upper
    reserve_in = estimate
    # Since the review of b6625cb, for EVERY paid request (purchasers too), so nobody goes
    # below zero from the estimate; the prompt-limit check above keeps the estimate.
    if crosses or plan.pay_tier is not PayTier.FREE:
        reserve_in = max(estimate, upper_in)
    usage = Usage(
        input_tokens=max(reserve_in, bound) if _has_miner(plan.routes) else reserve_in,
        # A free request is counted at the full budget it is sent (the free cap above), a
        # router pick's too: never at the statistical bound (release 17b).
        output_tokens=reserved_output_tokens(plan, caller_set=cap is not None or free),
    )
    # An account that has never bought credit (its credit is only the starter credit) is
    # reserved at the TRUE worst case when it pays: the full output budget sent, a router
    # pick's included (the pick is known here, before any supplier call), and the input at
    # one token per byte (above). Its free-tier requests keep the free rules; one the free
    # tier cannot take is reserved in full by ``admit`` (``full_bill_pico`` below).
    # Every paid request is admitted on its FULL worst case (2026-12-05, review of ba2fb42,
    # the lead's decision): the output at the full budget that can be billed (a router
    # pick's entry budget too), not the statistical bound, for every account; a purchaser is
    # still billed what it used, within this reservation's tokens (``Run._bound_billed_usage``).
    if plan.pay_tier is not PayTier.FREE:
        usage = dataclasses.replace(usage, output_tokens=max(usage.output_tokens, plan.max_tokens))
    if _has_miner(plan.routes) and not _miners_coverable(gw, plan, hold, readings, read_at, usage):
        # A miner route needs a reservation at its retail bill, and this request cannot
        # hold one (free tier, unpriceable, or the balance does not cover it). The other
        # routes may still serve it; with none left, the admit below refuses it.
        others = drop_unreserved_miners(plan.routes, reserved=False)
        if not others and rail.rail == RAIL_STAKE and _has_credit(readings):
            # The rail kept only miners for the allowance, and they cannot be held: as when
            # no miner serves the model, the request goes on at the paid tier over the
            # other routes the selector found (the allowance pays nothing).
            others = drop_unreserved_miners(selected, reserved=False)
            if others:
                plan = dataclasses.replace(plan, pay_tier=PayTier.PAID)
                hold.pay_tier, hold.stake_ok, hold.allowance_only = PayTier.PAID, False, False
                rec.update(pay_tier=PayTier.PAID.value, stake_skipped="no_reservation")
                rec.pop("rail", None)
        if others:
            plan = dataclasses.replace(plan, routes=tuple(others))
            rec["miners_dropped"] = "no_reservation"
            # No miner left: the reservation's input is as for any plan without one (the
            # bound is for miner routes only).
            usage = dataclasses.replace(usage, input_tokens=reserve_in)
    if _has_miner(plan.routes) and never_purchased(readings) and not hold.allowance_only:
        # Starter credit (or an unknown purchase state) never reaches a miner (2026-12-13,
        # owner decision; MINERS_OPERATIONS.md section 11): free credit must not turn into
        # miner emission. The account's first purchase opens miner routes to it. A request
        # paid from a lock allowance alone (``Hold.allowance_only``, tokenomics v8: the
        # lock is enough) keeps its miners: no starter credit can reach them.
        others = [r for r in plan.routes if r.cls is not SupplierClass.MINER]
        if not others:
            return refuse(
                402,
                f"{product.id} is served only by subnet miners, who serve accounts that have "
                "bought credit; add credit at https://fugalai.com/credits",
                "insufficient_credit",
                "miners_need_purchase",
                "miners_need_purchase",
            )
        plan = dataclasses.replace(plan, routes=tuple(others))
        rec["miners_dropped"] = "never_purchased"
        usage = dataclasses.replace(usage, input_tokens=reserve_in)
    try:
        worst_cost, worst_bill = plan_worst_case(gw, plan, usage)
        # The full worst case, for every account (a free request ``admit`` turns into a
        # paid one is held to it too): the output at the full budget; the input at the
        # account class's bound (one token per byte for an account that has never bought
        # credit, else what ``usage`` counts).
        full = dataclasses.replace(
            usage,
            input_tokens=max(usage.input_tokens, upper_in),
            output_tokens=max(usage.output_tokens, plan.max_tokens),
        )
        full_bill = plan_worst_case(gw, plan, full)[1]
    except Unpriceable as e:
        log.error("request %s: route %s has no price; refused", rec["request_id"], safe_id(e))
        return refuse(503, MSG_UNPRICEABLE, "service_error", "unpriceable")
    limit = gw.config.unpurchased_absorb_limit_pico
    # Not for a request paid from a lock allowance alone (``Hold.allowance_only``): the brake
    # guards the starter credit, which such a request never touches; it is held to its
    # allowance by its reservation instead (tokenomics v8, 2026-12-19).
    braked = strict and limit > 0 and not hold.allowance_only
    # The brake (2026-12-05, review of ba2fb42): the house absorbs what a supplier bills above
    # a never-bought account's reservation; past a small total, that account's paid requests
    # stop until it buys credit (the total is read from the journal, so a restart does not
    # reset it). Read BEFORE admission for every request of such an account, free ones too:
    # ``admit`` can turn a free request into a paid one, and the check after it (below) must
    # not wait on anything (final review of 8834e32).
    absorbed = await gw.absorbed_total(hold.account) if braked else 0
    if braked and plan.pay_tier is not PayTier.FREE:
        if absorbed is None:
            # Fails closed (review of b6625cb): the journal could not be read, so whether
            # the brake applies is unknown. A transient failure of ours, not the account's
            # state: 503, retryable, rather than telling the buyer to buy credit.
            return refuse(
                503,
                MSG_ABSORBED_UNREADABLE,
                "service_error",
                "absorbed_unreadable",
                "absorbed_unreadable",
            )
        if absorbed >= limit:
            return refuse(
                402,
                MSG_STARTER_ALLOWANCE_USED,
                "insufficient_credit",
                CODE_STARTER_ALLOWANCE_USED,
                CODE_STARTER_ALLOWANCE_USED,
            )
        if absorbed > 0 and exposure.paid_running(hold.account) >= 1:
            # Once the house has absorbed anything for this account, it runs one paid
            # request at a time for the rest of its never-bought life, so parallel calls
            # cannot outrun the brake (review of b6625cb).
            return refuse_exposure(one_at_a_time())
    entry_budget = plan.max_tokens

    def fitted_to_share() -> bool:
        """A router request without max_tokens: the gateway chooses its output budget
        (2026-12-05, reviews of 2dae554 and 394b210), ``router_share_budget``. When that is
        below the entry's budget, the plan, the usage and the bills are refitted to it
        (what is sent and what is held). True when it changed anything."""
        nonlocal plan, usage, worst_cost, worst_bill, full_bill
        budget = router_share_budget(
            gw, plan, hold, readings, read_at, usage.input_tokens, budget=entry_budget
        )
        if budget >= plan.max_tokens:
            return False
        plan = dataclasses.replace(plan, max_tokens=budget, max_tokens_applied=budget)
        usage = dataclasses.replace(usage, output_tokens=budget)
        worst_cost, worst_bill = plan_worst_case(gw, plan, usage)
        full_bill = worst_bill
        rec["max_tokens_fitted"] = budget
        return True

    # A request without max_tokens, router pick or named model alike (2026-12-13): its
    # budget is fitted to the account's share of its balance, never below the floor.
    router_fits = cap is None
    try:
        if router_fits and plan.pay_tier is not PayTier.FREE:
            fitted_to_share()
        try:
            final_tier = exposure.admit(
                hold,
                readings=readings,
                read_at=read_at,
                worst_cost_pico=worst_cost,
                worst_bill_pico=worst_bill,
                full_bill_pico=full_bill,
            )
        except ExposureRefused as first:
            # A free request ``admit`` would turn into a paid one: fitted the same way,
            # then admitted once more. Below the floor, the 402 below stands.
            if not (first.outcome == "worst_case" and router_fits and fitted_to_share()):
                raise
            final_tier = exposure.admit(
                hold,
                readings=readings,
                read_at=read_at,
                worst_cost_pico=worst_cost,
                worst_bill_pico=worst_bill,
                full_bill_pico=full_bill,
            )
    except ExposureRefused as e:
        if e.status == 429:
            return refuse_exposure(e)
        message = e.message
        if e.outcome == "worst_case" and cap is None:
            # A request without max_tokens that does not fit even at the floor.
            template = (
                MSG_WORST_CASE_FULL_BUDGET_ALLOWANCE
                if hold.allowance_only
                else MSG_WORST_CASE_FULL_BUDGET
            )
            message = template.format(
                budget=entry_budget,
                floor=router_fit_floor(dataclasses.replace(plan, max_tokens=entry_budget)),
            )
        if e.outcome == "worst_case":
            # Additive (2026-12-04): the reason and the largest max_tokens that would fit,
            # so a client (the site's Playground) can act on it without reading the text.
            room = exposure.room_pico(hold, readings=readings, read_at=read_at)
            # Additive (2026-12-06): what this request would have held (it did not fit).
            extra_headers[H_HELD] = cost_header(whole_micro(max(worst_bill, full_bill or 0)))
            return refuse(
                e.status,
                message,
                e.type,
                e.outcome,
                CODE_WORST_CASE,
                max_tokens_fit=max_tokens_that_fit(gw, plan, usage.input_tokens, room),
            )
        return refuse(e.status, message, e.type, e.outcome)
    if hold.reserved_pico:
        # What this request holds from the balance (2026-12-06, additive): the site shows
        # the gateway's own figure. Whole micro-dollars, so the header is exact. Set at
        # admission, so every refusal after it says so too (review 3).
        extra_headers[H_HELD] = cost_header(hold.reserved_pico)
    if braked and final_tier is not PayTier.FREE:
        # The same brake on a request ``admit`` just turned from free into paid, straight
        # after it (nothing awaited in between): refused, nothing sent to a supplier; the
        # hold is given back on the way out (the run never starts).
        if absorbed is None:
            return refuse(
                503,
                MSG_ABSORBED_UNREADABLE,
                "service_error",
                "absorbed_unreadable",
                "absorbed_unreadable",
            )
        if absorbed >= limit:
            return refuse(
                402,
                MSG_STARTER_ALLOWANCE_USED,
                "insufficient_credit",
                CODE_STARTER_ALLOWANCE_USED,
                CODE_STARTER_ALLOWANCE_USED,
            )
        if absorbed > 0 and exposure.paid_running(hold.account) > 1:  # this one counted
            return refuse_exposure(one_at_a_time())
    plan = dataclasses.replace(
        plan,
        pay_tier=final_tier,
        hold=hold,
        # What the reservation held for the input (review 2, F2): a request admitted on the
        # free estimate and turned paid by ``admit`` was held at the full worst case.
        reserved_input_tokens=usage.input_tokens
        if final_tier is PayTier.FREE
        else max(usage.input_tokens, full.input_tokens),
    )
    # Second check, on the plan itself: miner routes stay only while it holds the
    # reservation (taken above at the miners' retail bill when they were kept).
    plan = dataclasses.replace(
        plan,
        routes=tuple(drop_unreserved_miners(plan.routes, reserved=plan.holds_reservation)),
    )
    if not plan.routes:
        return refuse(503, MSG_NO_ROUTE, "service_error", "no_route")
    # Subsidized routes (2026-12-15, billing.subsidy): the request first holds its worst-case
    # subsidy (every input token the reservation counts, the full output budget) against
    # what is left of the day's allowance. When it does not fit they are dropped; a product
    # served only by them is paused until 00:00 UTC. Last step before the run: nothing below
    # refuses, so the hold is always given back by the run (``Run._release_subsidy...``).
    subsidized = [r for r in plan.routes if getattr(r, "subsidized", False)]
    if subsidized:
        worst = Usage(
            input_tokens=max(usage.input_tokens, full.input_tokens),
            output_tokens=max(usage.output_tokens, plan.max_tokens),
        )
        retail = plan.retail
        bound = (
            max(subsidy_bound(r.price, retail, worst) for r in subsidized if r.price is not None)
            if retail is not None
            else None
        )
        held = bound is not None and await gw.subsidy_reserve(rec["request_id"], bound)
        if held:
            plan = dataclasses.replace(plan, subsidy_held_pico=max(1, int(bound or 0)))
            rec["subsidy_held_pico"] = bound
        else:
            others = [r for r in plan.routes if not getattr(r, "subsidized", False)]
            if not others:
                return refuse_paused()
            plan = dataclasses.replace(plan, routes=tuple(others))
            rec["subsidized_dropped"] = True
    if final_tier is PayTier.STAKE:
        # The midnight rule, part (b) (``billing.stake_window``): an allowance-funded request
        # ends, and settles, on the UTC day it was admitted.
        from fugal_gateway.ledger.settle import DEFAULT_BILLING_TIMEOUT_S

        from .run import WATCHDOG_MARGIN_S

        margin = settle_margin_s(
            grace_s=float(gw.config.grace_s),
            settle_timeout_s=float(getattr(gw, "settle_timeout_s", DEFAULT_BILLING_TIMEOUT_S)),
            watchdog_s=WATCHDOG_MARGIN_S,
        )
        now = float(getattr(gw, "wall_clock", time.time)())
        plan = dataclasses.replace(plan, ends_by=stake_ends_by(now, margin))
    rec.update(pay_tier=final_tier.value, reserved_pico=hold.reserved_pico or None)
    if principal.kind is PrincipalKind.API_KEY and hasattr(billing, "touch_key"):
        gw.spawn(billing.touch_key(principal))  # display bookkeeping; never blocks an answer

    run = Run(gw, plan, rec)
    ticket = ticket_of(request.scope)
    if ticket is not None:  # the run counts toward the admission cap until it ends
        run.admission_release = ticket.extend()
    run.start()
    state["started"] = True
    frames: Frames
    if responses:
        frames = ResponsesFrames(plan)
    elif anthropic:
        frames = MessagesFrames(plan)
    else:
        frames = ChatFrames(plan)
    if ask.stream:
        return EventStream(run, frames, extra_headers)
    return await _collect(request, run, frames, extra_headers)


def admitted_u_ppb(gw: Any) -> int | None:
    """The demand fee's ``u`` to freeze on a request being admitted (``Gateway.
    demand_u_ppb``): None while the fee switch is off (or a gateway that has no such
    source), else the value serve holds now (0 when it holds none)."""
    read = getattr(gw, "demand_u_ppb", None)
    if not callable(read):
        return None
    value = read()
    return None if value is None else int(value)


def fee_selector(selector: Any, demand_u: int | None, card_funded: bool) -> Any:
    """``selector`` ordering a paying request by the buyer's price at the frozen ``u``
    (``DefaultSelector.with_demand``); the selector itself when the fee is off, ``u`` is 0
    and no card share is in force, or it cannot (a test double)."""
    view = getattr(selector, "with_demand", None)
    if not callable(view):
        return selector
    out = view(int(demand_u or 0), card_funded)
    # Nothing to change (``with_demand`` answered its own selector): keep the one given,
    # which may be a wrapper around it (the buyers' view, a test's spy).
    return selector if out is getattr(view, "__self__", None) else out


def plan_worst_case(gw: Any, plan: Plan, usage: Usage) -> tuple[int, int]:
    """``exposure.worst_case`` over the plan's routes, at its reserve rates and cache-write
    worst case, with the demand fee at the ``u`` frozen on the plan (rule 2: the reservation
    covers the bill the request will be charged, fee included). Raises ``Unpriceable``."""
    return worst_case(
        plan.routes,
        plan.reserve_rates,
        usage,
        gw.pricing,
        cache_writes=plan.cache_write_worst,
        demand_u_ppb=plan.demand_u_ppb or 0,
        card_funded=plan.card_funded,
    )


def router_share_budget(
    gw: Any,
    plan: Plan,
    hold: Any,
    readings: Any,
    read_at: float,
    input_tokens: int,
    *,
    budget: int,
) -> int:
    """The output budget the gateway gives a router request that sent no max_tokens
    (2026-12-05, review of 394b210): ``min(budget, max(floor, share))``.

    ``floor`` is ``router_fit_floor``. ``share`` is the largest output budget whose worst
    case fits in this request's own input reservation plus an even share of what the free
    room leaves for output: with ``room`` the account's free room (its balance less the
    holds of its other running requests, ``exposure.room_pico``), ``inp`` this request's
    worst case at no output (its input, as reserved today), and ``k`` the answers the
    account may still start at once (its paid running cap less its paid requests running
    now, this one counted as one of them: 8 alone, 5 with 3 running; 4 at most for an
    account that has never bought credit), the request's share of the room is
    ``inp + (room - inp) // k``. So the input is taken first, in full, and only what is
    left is divided. When even the floor does not fit in the whole room, ``admit``
    refuses it (402 with ``max_tokens_fit``)."""
    floor = min(budget, router_fit_floor(dataclasses.replace(plan, max_tokens=budget)))
    exposure = gw.exposure
    room = exposure.room_pico(hold, readings=readings, read_at=read_at)
    if room is None:
        return budget
    try:
        inp = plan_worst_case(gw, plan, Usage(input_tokens=input_tokens, output_tokens=0))[1]
    except Unpriceable:
        return budget
    whole = dataclasses.replace(plan, max_tokens=budget)
    running = exposure.paid_running(hold.account)
    if running == 0 and max_tokens_that_fit(gw, whole, input_tokens, room) >= budget:
        # Alone, and the entry's full budget fits (review of b6625cb): the call the entry
        # was scored on, unchanged. The share applies only when it does not fit, or when
        # other paid requests are running.
        return budget
    k = max(1, exposure.running_cap(PayTier.PAID, readings) - running)
    share_room = inp + max(0, room - inp) // k
    share = max_tokens_that_fit(gw, whole, input_tokens, share_room)
    return min(budget, max(floor, share))


def router_fit_floor(plan: Plan) -> int:
    """The least output budget a request without ``max_tokens`` is fitted down to
    (2026-12-05, review of 2dae554; named models too since 2026-12-13): for a router pick
    the entry's former statistical bound, ``min(budget, max(4096, 4 x its measured mean
    output))``, which keeps ordinary answers whole; for a named model ``min(budget,
    4096)``, the former default; with reasoning on at least the model family's reasoning
    output floor."""
    if plan.pick is None:
        stat = min(int(plan.max_tokens), DEFAULT_MAX_TOKENS)
    else:
        stat = router_reserve_output(
            plan.max_tokens,
            caller_set=False,
            mean_output_tokens=getattr(plan.pick, "mean_output_tokens", None),
        )
    return max(stat, reasoning_output_floor(plan.final_model, plan.extra.get("reasoning")))


def max_tokens_that_fit(gw: Any, plan: Plan, input_tokens: int, room_pico: int | None) -> int:
    """The largest ``max_tokens`` this request could send and still be reserved within
    ``room_pico``, from 0 (none fits: credit is needed) up to the budget it would have been
    sent. A request that sets ``max_tokens`` is reserved at exactly that output (a named
    model, a router pick, an account that has never bought credit alike), so this is the
    same worst case ``admit`` compares, over the same routes and input."""
    if room_pico is None or room_pico <= 0:
        return 0

    def fits(n: int) -> bool:
        usage = Usage(input_tokens=input_tokens, output_tokens=n)
        try:
            return plan_worst_case(gw, plan, usage)[1] <= room_pico
        except Unpriceable:
            return False

    low, high = 0, int(plan.max_tokens)
    if high >= 1 and fits(high):
        return high
    while low < high - 1:  # fits(low) or low == 0; not fits(high)
        mid = (low + high) // 2
        if fits(mid):
            low = mid
        else:
            high = mid
    return low if low >= 1 and fits(low) else 0


FREE_ONLY_ACCOUNT = "free"
NEW_ACCOUNT = "new"
PAID_ACCOUNT = "paid"


def account_kind(pay_tier: PayTier, readings: Any) -> str:
    """Which limits an account gets: ``free`` (this answer is free and it has neither
    credit nor a stake allowance left), ``new`` (it has never bought credit, or its
    purchase is unknown: ``never_purchased``), or ``paid`` (it has bought credit; a hotkey
    account)."""
    account = getattr(readings, "account", None)
    funded = readings is not None and (
        int(getattr(readings, "stake_remaining_micro", 0) or 0) > 0
        or int(getattr(account, "credit_micro", 0) or 0) > 0
    )
    if pay_tier is PayTier.FREE and not funded:
        return FREE_ONLY_ACCOUNT
    if never_purchased(readings):
        return NEW_ACCOUNT
    return PAID_ACCOUNT


def answers_per_min(cfg: Any, pay_tier: PayTier, readings: Any) -> int:
    """The account's answer limit per minute (0: none). An account the free tier alone
    serves (this answer is free, and it has neither credit nor a stake allowance left):
    ``FUGAL_GATEWAY_RATE_LIMIT`` (6, the old free chat's). An account that has never bought
    credit, or whose purchase is unknown (``never_purchased``, as the reservation rule
    treats it since 2026-12-05): ``FUGAL_GATEWAY_RATE_LIMIT_NEW`` (60). An account that
    has bought credit, and a hotkey account: ``FUGAL_GATEWAY_RATE_LIMIT_PAID`` (600)."""
    kind = account_kind(pay_tier, readings)
    if kind == FREE_ONLY_ACCOUNT:
        return int(cfg.rate_limit_per_min)
    if kind == NEW_ACCOUNT:
        return int(cfg.rate_limit_new_per_min)
    return int(cfg.rate_limit_paid_per_min)


def _purchased(readings) -> bool | None:
    """``purchased_ever`` from the allowance's reading (``AccountState``), or None when the
    billing reported no reading: then the request counts as no paying customer's."""
    account = getattr(readings, "account", None)
    value = getattr(account, "purchased_ever", None)
    return value if isinstance(value, bool) else None


def _plan(
    request_id: str, gw, ask: Ask, principal, pay_tier, product, pick, routes, parity
) -> Plan:
    if pick is not None:
        fields = pick.request_fields
        sent = ask.auto_messages(pick.system_prompt)
        return Plan(
            request_id=request_id,
            stream=ask.stream,
            principal=principal,
            pay_tier=pay_tier,
            product=product,
            pick=pick,
            routes=tuple(routes),
            # The official-price cap per token class (catalog retail in force, and the
            # menu price, the lower winning): gw.router_cap.
            retail=_router_cap(gw, pick),
            final_model=pick.entry_id,
            messages=sent,
            max_tokens=int(fields["max_tokens"]),
            temperature=pick.temperature,
            tools=ask.tools,
            tool_choice=ask.tool_choice,
            # Everything else in the pinned request (reasoning, provider order) goes
            # through as it is: those fields ARE the pinned call.
            extra=pick_extra(fields),
            timeout_s=float(pick.timeout_s),
            parity=parity,
            include_usage=ask.include_usage,
            # A router pick is the entry's own pinned call: the buyer's generation
            # parameters are not sent (as before), and the answer says so.
            ignored_params=tuple(router_ignored(ask, sent)),
        )
    caching = named_caching(ask, product, principal)
    return Plan(
        request_id=request_id,
        stream=ask.stream,
        principal=principal,
        pay_tier=pay_tier,
        product=product,
        pick=None,
        routes=tuple(routes),
        # The official rates in force when the request runs (a maker's time windows).
        retail=None if product.retail is None else product.retail.in_force(_utcnow()),
        final_model=product.id,
        messages=ask.named_messages(),
        max_tokens=clamp_max_tokens(ask.max_tokens, product.max_output_tokens),
        temperature=ask.temperature,
        tools=ask.tools,
        tool_choice=ask.named_tool_choice,
        # A named model carries one optional extra: the buyer's reasoning setting, in the
        # menu's spelling. Each adapter decides what reaches its upstream (an OpenAI-shaped
        # supplier keeps only its allowlist; a miner relay translates it to the provider's
        # own field or refuses the route, the same builder a router pick goes through).
        # The parity tool's operator path instead sends the entry's whole pinned extra,
        # exactly what a router pick on the route sends (``carry.pick_extra``).
        extra=(
            dict(ask.pinned)
            if ask.pinned is not None
            else {
                **({"reasoning": dict(ask.reasoning)} if ask.reasoning else {}),
                # The buyer's generation parameters: every adapter carries what its wire
                # can, or declines the route (carry.WIRE_PARAMS); never dropped silently.
                **dict(ask.params),
                # Prompt-caching fields (named_caching): not generation parameters; an
                # adapter whose wire does not take them leaves them out.
                **caching["extra_cache"],
            }
        ),
        timeout_s=gw.config.named_timeout_s,
        # Message fields dropped before the call (``ask.clean_messages``): listed.
        ignored_params=tuple(ask.dropped_fields),
        include_usage=ask.include_usage,
        notes=tuple(ask.notes),
        cache_control=caching["cache_control"],
        cache_requested=caching["cache_requested"],
        cache_1h_only=caching["cache_1h_only"],
        cache_write_worst=caching["cache_write_worst"],
    )


def conversation_key(account: str, product_id: str, ask: Ask) -> str | None:
    """The conversation a request belongs to (2026-12-13; never content, a hash kept in
    memory only): the buyer's own ``prompt_cache_key`` when it sent one, else what stays the
    same on every turn of one conversation, the system prompt, the tools and the first user
    message, for this account and model. None for a request with no user message (nothing
    stable to key on). Used to keep a conversation on the route, and on the upstream
    account, where its prompt cache is (``Health`` affinity, a miner relay's key slot)."""
    if ask.prompt_cache_key:
        seed: Any = {"a": account, "p": product_id, "k": ask.prompt_cache_key}
    else:
        first = next((m for m in ask.messages if m.get("role") == "user"), None)
        if first is None:
            return None
        seed = {
            "a": account,
            "p": product_id,
            "s": ask.client_system,
            "ns": ask.named_system,
            "t": ask.tools,
            "u": first,
        }
    raw = json.dumps(seed, sort_keys=True, ensure_ascii=False, default=str)
    return "conv-" + hashlib.sha256(raw.encode()).hexdigest()[:40]


# The output an order estimate assumes when ranking routes for one request (2026-12-13):
# the request's own budget when smaller. Ranking only; nothing is reserved or billed at it.
ORDER_OUTPUT_TOKENS = 1024


def expected_usage(ask: Ask, max_output: int | None) -> Usage:
    """This request's usage as route ordering assumes it (2026-12-13): its input by the
    gateway's estimate (``prompt_tokens``, one token per two bytes, plus the overhead) and
    ``ORDER_OUTPUT_TOKENS`` of output (or less when the request's budget is smaller). The
    conversation's own route adds its warm cache (``DefaultSelector.order_amount``)."""
    try:
        size = len(json.dumps(list(ask.messages), ensure_ascii=False, default=str).encode())
    except (TypeError, ValueError):
        size = 0
    budget = caller_cap(ask.max_tokens) or max_output or ORDER_OUTPUT_TOKENS
    return Usage(input_tokens=prompt_tokens(size), output_tokens=min(budget, ORDER_OUTPUT_TOKENS))


def cache_key_for(account: str, buyer_key: str | None, product_id: str) -> str:
    """The ``prompt_cache_key`` sent upstream: derived from the account and the buyer's own
    key (else the model), never the buyer's text, so no buyer identity is passed on and
    one buyer's key never names another's routing. It does NOT separate caches: upstream
    caches are keyed on the prompt's content within the gateway's own upstream account, so
    two customers sending the same long prefix can hit each other's cache (seen only as
    cached-token counts and speed; docs/WEB_CONTRACT.md "Prompt caching"). Upstreams use the
    key to keep a buyer's requests on one cache (OpenRouter: "falls back to the OpenAI-style
    prompt_cache_key request field as the sticky routing key",
    https://openrouter.ai/docs/features/prompt-caching, read 2026-12-04)."""
    seed = f"{account}\x00{buyer_key if buyer_key is not None else product_id}"
    return "fgl-" + hashlib.sha256(seed.encode()).hexdigest()[:40]


def named_caching(ask: Ask, product: Any, principal: Any) -> dict[str, Any]:
    """A named model's prompt-caching settings for its ``Plan`` (2026-12-05;
    docs/WEB_CONTRACT.md "Prompt caching"): markers kept for a model whose maker caches by
    marker and removed for any other; the extra fields its call carries (Anthropic's
    top-level ``cache_control``; a derived ``prompt_cache_key`` when the buyer sent a key
    or markers); whether a cache write may be billed at the official write rate."""
    mode = getattr(product, "prompt_caching", None)
    explicit = mode == "explicit"
    extra: dict[str, Any] = {}
    if explicit and ask.cache_control_top:
        extra["cache_control"] = dict(ask.cache_control_top)
    if mode in ("explicit", "automatic") and (ask.prompt_cache_key or ask.cache_markers):
        extra["prompt_cache_key"] = cache_key_for(
            principal.user_id, ask.prompt_cache_key, product.id
        )
    requested = mode == "automatic" or (explicit and ask.cache_markers)
    worst = None
    if requested:
        worst = "1h" if explicit and (ask.cache_any_1h or ask.cache_1h_only) else "5m"
    return {
        "cache_control": "keep" if explicit else "strip",
        "cache_requested": requested,
        "cache_1h_only": explicit and ask.cache_1h_only,
        "cache_write_worst": worst,
        "extra_cache": extra,
    }


def _utcnow() -> Any:
    import datetime as dt

    return dt.datetime.now(dt.UTC)


def _router_cap(gw: Any, pick: Any) -> Any:
    cap = getattr(gw, "router_cap", None)
    if callable(cap):
        return cap(pick)
    return gw.entry_retail(pick)


def reserved_output_tokens(plan: Plan, *, caller_set: bool) -> int:
    """The output tokens a request is reserved at. A named model: the budget sent (a true
    worst case). A router pick: ``billing.exposure.router_reserve_output`` over the budget
    sent, whether the caller set one, and the entry's measured mean output; without a
    caller value that is a statistical bound, not a worst case."""
    floor = reasoning_output_floor(plan.final_model, plan.extra.get("reasoning"))
    if plan.pick is None:
        return max(plan.max_tokens, floor)
    return max(
        floor,
        router_reserve_output(
            plan.max_tokens,
            caller_set=caller_set,
            mean_output_tokens=getattr(plan.pick, "mean_output_tokens", None),
        ),
    )


# The least output a request with reasoning on can be BILLED, per model family, whatever
# its max_tokens (2026-12-05, review of ba2fb42). Anthropic: OpenRouter's reasoning docs
# (https://openrouter.ai/docs/use-cases/reasoning-tokens, read 2026-12-05) give the
# thinking budget a "minimum of 1024 tokens" and require the output limit to be "strictly
# higher than the budget", so a request with reasoning on can be billed above 1024 output
# tokens even at max_tokens 1: reserved at 2048 (the 1024 floor plus as much again for the
# answer, our margin until the paid release check reads the real figure, the operator runbook).
# Every other family: the same page says the output limit covers reasoning and visible
# output together, and publishes no floor, so none is reserved beyond max_tokens.
REASONING_OUTPUT_FLOOR = {"anthropic": 2048}


def reasoning_on(reasoning: Any) -> bool:
    """Whether a request's reasoning setting (the menu's spelling) turns reasoning on."""
    if not isinstance(reasoning, Mapping):
        return False
    if reasoning.get("enabled") is False:
        return False
    effort = reasoning.get("effort")
    if effort is not None:
        return effort != "none"
    return bool(reasoning.get("enabled") or reasoning.get("max_tokens"))


def reasoning_output_floor(model_id: str | None, reasoning: Any) -> int:
    """The output a request on ``model_id`` with ``reasoning`` can be billed at least."""
    if not reasoning_on(reasoning):
        return 0
    family = str(model_id or "").partition("/")[0]
    return REASONING_OUTPUT_FLOOR.get(family, 0)


def _miners_coverable(
    gw: Any, plan: Plan, hold: Any, readings: Any, read_at: float, usage: Usage
) -> bool:
    """Whether this request can hold a reservation covering every route in the plan, its
    miner routes priced at retail for the usage. Free-tier requests never can."""
    if plan.pay_tier is PayTier.FREE:
        return False
    try:
        _, bill = plan_worst_case(gw, plan, usage)
    except Unpriceable:
        return False
    return gw.exposure.covers(hold, readings=readings, read_at=read_at, worst_bill_pico=bill)


def _answering_model(gw: Any, product: Any, pick: Any) -> Any:
    """The catalog product of the model that will answer: the named product, or a router
    pick's pinned model when the catalog has it; else None (the defaults apply)."""
    if pick is None:
        return product
    model = str(pick.request_fields.get("model") or "")
    try:
        return gw.catalog.product(model)
    except Exception:  # an entry whose model is not a named product: the default
        # unless the catalog records its measured provider preamble (``official_rows``,
        # 2026-12-06, review 2 F5): then that allowance, as for a named product.
        allowance = (getattr(gw.catalog, "official_allowances", None) or {}).get(model)
        if allowance:
            import types

            return types.SimpleNamespace(id=model, input_allowance_tokens=int(allowance))
        return None


def _input_allowance(model: Any) -> int:
    """The provider-side input allowance for the model that will answer: the catalog
    product's ``input_allowance_tokens``, else 0."""
    value = getattr(model, "input_allowance_tokens", None)
    return int(value) if value is not None else 0


def _tools_allowance(model: Any) -> int:
    """What the model's maker adds to the input when tools are present (the catalog
    product's ``tools_allowance_tokens``: Anthropic's tool-use system prompt), else 0."""
    value = getattr(model, "tools_allowance_tokens", None)
    return int(value) if value is not None else 0


# What reaches a supplier, field by field of the request it is sent (``UpstreamRequest``,
# built by ``Plan.upstream_request``): each field is either COUNTED (its JSON bytes are in
# the prompt estimate and the upper bound) or named as not buyer content (a scalar the
# gateway sets). A field added to ``UpstreamRequest`` later must be put in one of the two
# (``tests/app/test_sent_bytes.py`` fails otherwise); every key of ``extra`` (the buyer's
# generation parameters, ``response_format``, ``stop``, any allow-listed field, a router
# pick's pinned fields) is counted whatever it is (2026-12-05, review of a5e4f28: a 1 MB
# ``response_format`` schema was reserved as 296 tokens).
SENT_COUNTED = ("messages", "tools", "tool_choice", "extra")
SENT_NOT_CONTENT = (
    "cache_control",  # the gateway's marker mode ("strip", "keep", ...), not the buyer's
    "model",
    "max_tokens",
    "stream",
    "temperature",
    "timeout_s",
    "need_attested",
    "need_zdr",
    "affinity_key",  # the conversation's hash, chooses an upstream account; never sent
)


def _sent_bytes(plan: Plan) -> int:
    """The size of what the supplier will be sent: every counted field of the request
    (``SENT_COUNTED``) as JSON, an image part counted as a placeholder (its tokens are added
    per image: ``_image_tokens``), never by the size of a URL or of its base64 bytes."""
    size = 0
    for name in SENT_COUNTED:
        # ``Plan.upstream_request`` sends each of these as the plan's own field of the
        # same name (``tests/app/test_sent_bytes.py`` holds it to that).
        value = getattr(plan, name, None)
        if value is None or value == {} or value == ():
            continue
        if name == "messages":
            value = [_without_images(m) for m in value]
        elif name == "tools":
            value = [dict(t) for t in value]
        size += len(json.dumps(value, ensure_ascii=False, default=str).encode())
    return size


def _without_images(m: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(m)
    content = out.get("content")
    if isinstance(content, list):
        out["content"] = [
            {"type": "image"}
            if isinstance(p, Mapping) and p.get("type") in ("image_url", "image", "input_image")
            else p
            for p in content
        ]
    return out


def _image_tokens(plan: Plan, model: Any, pick: Any) -> int:
    """Input tokens the request's images can cost at most: each at the answering model's
    catalog ``image_tokens``, else its maker's documented maximum, else the largest
    (``carry.image_tokens_per``), for URL and inline images alike."""
    images, _files = media_counts(plan.messages)
    if not images:
        return 0
    model_id = str(pick.request_fields.get("model") or "") if pick is not None else ""
    model_id = getattr(model, "id", None) or model_id
    return images * image_tokens_per(model_id, getattr(model, "capabilities", None))


def shown_p_solve(pick: Any) -> float | None:
    """The pick's ``p_solve`` as an answer shows it (``meta`` and the ``route`` event): the
    score when it is a chance (``scores_are_odds``, the gateway's rule), else null, as
    ``POST /v1/route`` already does (2026-12-05). None for a named model."""
    if pick is None or not getattr(pick, "scores_are_odds", False):
        return None
    return pick.p_solve


def served_meta(plan: Plan, served: Served) -> dict[str, Any]:
    pick = plan.pick
    meta = build_meta(
        cost_pico=served.cost_pico,
        steps=[Step("worker", plan.final_model, served.cost_pico)],
        input_tokens=served.usage.input_tokens,
        output_tokens=served.usage.output_tokens,
        cached_read_tokens=served.usage.cached_tokens,
        cached_write_tokens=served.usage.cache_write_tokens,
        worker_model=served.route.upstream_model,
        p_solve=shown_p_solve(pick),
        ranked=None if pick is None else list(pick.ranked),
        final_model=plan.final_model,
        request_id=served.journal_id,
        supplier=served.route.supplier_id,
        # The public name buyers see ("SayGM", "OpenRouter", "Independent operator (TEE)
        # via OpenAI"): the same label the settlement detail carries, never a hotkey.
        served_by=labels.served_by(
            served.route.supplier_id, served.route.cls, served.route.route_id
        ),
        upstream_class=(
            effective_class(served.route).value if served.route.cls is SupplierClass.MINER else None
        ),
        charge_pico=served.bill_pico,
        charge_cap_pico=served.charge_cap_pico,
        route_id=served.route.route_id,
        parity_record=served.parity_record,
        tool_calls=[dict(c) for c in served.tool_calls] or None,
    )
    if plan.route_ms is not None:
        # How long the router's pick took (its wait for the router included), so the site
        # can show it beside the answer's own time.
        meta["route_ms"] = int(plan.route_ms)
    if plan.pick_reused:
        # This turn reused its conversation's first pick (no router pass): final_model is
        # that pick (handlers/sticky.py).
        meta["pick_reused"] = True
    if plan.requested_model is not None:
        # The buyer named a model the catalog does not list; the router picked.
        meta["requested_model"] = plan.requested_model
    if plan.notes:
        meta["reasoning_applied"] = list(plan.notes)  # what was changed to fit the model
    if plan.ignored_params:
        # Not sent: on a router pick the buyer's parameters; on either, message fields the
        # gateway does not forward (``ask.clean_messages``).
        meta["ignored_params"] = list(plan.ignored_params)
    if plan.max_tokens_applied is not None:
        # The max_tokens a named model was sent when the gateway chose or lowered it: an
        # answer that ends with finish_reason "length" (stop_reason "max_tokens") hit it.
        meta["max_tokens_applied"] = plan.max_tokens_applied
    return meta


# --------------------------------------------------------------------------- frames


def answered_model(plan: Plan) -> str:
    """The ``model`` an answer reports, as OpenAI- and Anthropic-compatible clients expect:
    the id of the model that answers. A named model: its id. A router pick: the model of
    the entry's pinned call (``openai/gpt-6.1-sol`` for the entry
    ``openai/gpt-6.1-sol@high``; ``fugal.final_model`` keeps the entry). Known before the
    first supplier call, so a stream's chunks carry it from the first one; a fallback to
    another route serves the same model."""
    pick = plan.pick
    if pick is None:
        return plan.final_model
    model = pick.request_fields.get("model") if hasattr(pick, "request_fields") else None
    return str(model) if isinstance(model, str) and model else plan.final_model


class ChatFrames:
    """OpenAI Chat Completions: stream frames and the non-streaming body."""

    def __init__(self, plan: Plan) -> None:
        self.plan = plan
        self.rid = plan.request_id
        self.model = answered_model(plan)

    def head(self) -> list[bytes]:
        out = [data_frame(wire_o.chat_role_chunk(self.rid, model=self.model))]
        pick = self.plan.pick
        if pick is not None:  # a named-model request has no route event
            ev = route_event(
                pick.entry_id, shown_p_solve(pick), pick.alternatives, pick.scores_are_odds
            )
            out.append(data_frame(wire_o.chat_stage_chunk(self.rid, ev, model=self.model)))
        return out

    def text(self, text: str) -> list[bytes]:
        return [data_frame(wire_o.chat_text_chunk(self.rid, text, model=self.model))]

    def served(self, served: Served) -> list[bytes]:
        meta = served_meta(self.plan, served)
        m = self.model
        out = []
        if meta.get("tool_calls"):
            calls = meta["tool_calls"]
            out.append(data_frame(wire_o.chat_tool_calls_chunk(self.rid, calls, model=m)))
        worker = worker_event(self.plan.final_model, served.cost_pico, served.cost_pico)
        out.append(data_frame(wire_o.chat_stage_chunk(self.rid, worker, model=m)))
        out.append(
            data_frame(
                wire_o.chat_final_chunk(self.rid, meta, finish_reason=served.finish_reason, model=m)
            )
        )
        if self.plan.include_usage:
            out.append(data_frame(wire_o.chat_usage_chunk(self.rid, served.usage, model=m)))
        out.append(wire_o.chat_done())
        return out

    def failed(self, failed: Failed) -> list[bytes]:
        return [
            data_frame(error_body(failed.message, failed.type, code=failed.code)),
            wire_o.chat_done(),
        ]

    def body(self, served: Served, text: str) -> dict[str, Any]:
        return wire_o.chat_completion(
            served.journal_id,
            text,
            served_meta(self.plan, served),
            finish_reason=served.finish_reason,
            usage=served.usage,
            model=self.model,
        )


class MessagesFrames:
    """Anthropic Messages: stream events and the non-streaming body."""

    def __init__(self, plan: Plan) -> None:
        self.plan = plan
        self.rid = plan.request_id

    @staticmethod
    def _frame(ev: dict[str, Any]) -> bytes:
        return event_frame(ev["type"], ev)

    def head(self) -> list[bytes]:
        pick = self.plan.pick
        out = [
            self._frame(wire_a.message_start(self.rid, answered_model(self.plan))),
            self._frame(wire_a.content_block_start(0)),
        ]
        if pick is not None:
            ev = route_event(
                pick.entry_id, shown_p_solve(pick), pick.alternatives, pick.scores_are_odds
            )
            out.append(self._frame(wire_a.ping(ev)))
        return out

    def text(self, text: str) -> list[bytes]:
        return [self._frame(wire_a.text_delta(0, text))]

    def served(self, served: Served) -> list[bytes]:
        meta = served_meta(self.plan, served)
        calls = meta.get("tool_calls")
        events = [wire_a.content_block_stop(0)]
        events += wire_a.tool_use_events(calls)
        events.append(
            wire_a.ping(worker_event(self.plan.final_model, served.cost_pico, served.cost_pico))
        )
        matched = _stop_sequence(self.plan, served)
        events.append(
            wire_a.message_delta(
                wire_a.stop_reason(calls, served.finish_reason, matched),
                served.usage.output_tokens,
                meta,
                usage=served.usage,
                stop_sequence=matched,
            )
        )
        events.append(wire_a.message_stop())
        return [self._frame(e) for e in events]

    def failed(self, failed: Failed) -> list[bytes]:
        ev = {"type": "error", **error_body(failed.message, failed.type, code=failed.code)}
        return [self._frame(ev)]

    def body(self, served: Served, text: str) -> dict[str, Any]:
        return wire_a.anthropic_message(
            served.journal_id,
            text,
            served_meta(self.plan, served),
            finish_reason=served.finish_reason,
            usage=served.usage,
            stop_sequence=_stop_sequence(self.plan, served),
            model=answered_model(self.plan),
        )


def _stop_sequence(plan: Plan, served: Served) -> str | None:
    """The matched stop sequence for /v1/messages: the provider's, or, when it said it
    stopped at one without naming it (""), the buyer's own when they sent exactly one."""
    matched = served.stop_sequence
    if matched == "":
        stops = (plan.extra or {}).get("stop")
        if isinstance(stops, list) and len(stops) == 1 and isinstance(stops[0], str):
            return stops[0]
    return matched


class ResponsesFrames:
    """OpenAI Responses: stream events and the non-streaming body (``wire.responses``).

    A stream opens with ``response.created`` and ``response.in_progress`` (the router's
    ``route`` stage event rides on the latter as ``fugal: {"stage": <event>}``, so no
    client meets an event type it does not know); the message item opens with the first
    text (``output_item.added``, ``content_part.added``, then one ``output_text.delta`` per
    supplier delta); once served, the message closes (``output_text.done``,
    ``content_part.done``, ``output_item.done``), each tool call follows as its own item
    (``output_item.added``, one ``function_call_arguments.delta`` carrying the whole
    arguments text, ``.done``, ``output_item.done``), and the stream ends with
    ``response.completed`` (``response.incomplete`` when the answer was cut at the output
    budget) whose response carries the usage and ``fugal``. A failure after the stream
    opened is ``response.failed``. The response id is fixed when the stream opens (the
    first attempt's, as chat chunk ids are); ``fugal.request_id`` is the settled one."""

    def __init__(self, plan: Plan) -> None:
        self.plan = plan
        self.rid = plan.request_id
        self.model = answered_model(plan)
        self.created_at = int(time.time())
        self.seq = 0
        self.parts: list[str] = []
        self.opened = False

    def _frame(self, ev: dict[str, Any]) -> bytes:
        ev = {"type": ev["type"], "sequence_number": self.seq, **ev}
        self.seq += 1
        return event_frame(ev["type"], ev)

    def _response(self, status: str, **kw: Any) -> dict[str, Any]:
        return wire_r.response_object(
            self.rid, model=self.model, created_at=self.created_at, status=status, **kw
        )

    def head(self) -> list[bytes]:
        started = self._response("in_progress")
        in_progress = wire_r.ev_response("response.in_progress", started)
        pick = self.plan.pick
        if pick is not None:  # a named-model request has no route event
            ev = route_event(
                pick.entry_id, shown_p_solve(pick), pick.alternatives, pick.scores_are_odds
            )
            in_progress["fugal"] = {"stage": ev}
        return [
            self._frame(wire_r.ev_response("response.created", started)),
            self._frame(in_progress),
        ]

    def _open(self) -> list[bytes]:
        if self.opened:
            return []
        self.opened = True
        item = wire_r.message_item(self.rid, "", "in_progress")
        return [
            self._frame(wire_r.ev_item_added(0, item)),
            self._frame(wire_r.ev_part_added(item["id"], 0)),
        ]

    def text(self, text: str) -> list[bytes]:
        if not text:  # an empty delta would open a message item the output may not hold
            return []
        out = self._open()
        self.parts.append(text)
        out.append(self._frame(wire_r.ev_text_delta(wire_r.message_item_id(self.rid), 0, text)))
        return out

    def served(self, served: Served) -> list[bytes]:
        meta = served_meta(self.plan, served)
        calls = list(meta.get("tool_calls") or [])
        text = "".join(self.parts)
        status, incomplete = wire_r.status_of(served.finish_reason)
        items = wire_r.output_items(self.rid, text, calls, status)
        out: list[bytes] = []
        index = 0
        if items and items[0]["type"] == "message":
            item = items[0]
            out += self._open()
            out.append(self._frame(wire_r.ev_text_done(item["id"], 0, text)))
            out.append(self._frame(wire_r.ev_part_done(item["id"], 0, text)))
            out.append(self._frame(wire_r.ev_item_done(0, item)))
            index = 1
        for i, call in enumerate(calls):
            item = items[index + i]
            pos = index + i
            started = wire_r.function_call_item(self.rid, i, call, "in_progress")
            out.append(self._frame(wire_r.ev_item_added(pos, started)))
            out.append(self._frame(wire_r.ev_args_delta(item["id"], pos, item["arguments"])))
            out.append(self._frame(wire_r.ev_args_done(item["id"], pos, item["arguments"])))
            out.append(self._frame(wire_r.ev_item_done(pos, item)))
        final = self._response(
            status,
            output=items,
            usage=wire_r.responses_usage(served.usage),
            meta=meta,
            incomplete_details=incomplete,
        )
        kind = "response.completed" if status == "completed" else "response.incomplete"
        out.append(self._frame(wire_r.ev_response(kind, final)))
        return out

    def failed(self, failed: Failed) -> list[bytes]:
        error = {
            "code": failed.code or failed.type,
            "message": failed.message,
            "type": failed.type,
        }
        response = self._response("failed", error=error)
        return [self._frame(wire_r.ev_response("response.failed", response))]

    def body(self, served: Served, text: str) -> dict[str, Any]:
        meta = served_meta(self.plan, served)
        status, incomplete = wire_r.status_of(served.finish_reason)
        return wire_r.response_object(
            served.journal_id,
            model=self.model,
            created_at=self.created_at,
            status=status,
            output=wire_r.output_items(served.journal_id, text, meta.get("tool_calls"), status),
            usage=wire_r.responses_usage(served.usage),
            meta=meta,
            incomplete_details=incomplete,
        )


Frames = ChatFrames | MessagesFrames | ResponsesFrames


# --------------------------------------------------------------------------- responses


async def _collect(
    request: Request, run: Run, frames: Frames, extra_headers: Mapping[str, str]
) -> Response:
    """The non-streaming answer: the same run, its text collected."""
    watcher = asyncio.create_task(watch_disconnect(request.receive, run))
    parts: list[str] = []

    async def delivered() -> None:
        run.delivered()

    def final(response: Response) -> Response:
        # Once the body has been sent, the request is over for the buyer: the running slot
        # goes back then (the reservation when the accounts are written; 2026-12-06).
        response.background = BackgroundTask(delivered)
        return RunResponse(response, run)

    try:
        while True:
            ev = await run.events.get()
            if isinstance(ev, Text):
                parts.append(ev.text)
            elif isinstance(ev, Served):
                return final(
                    json_response(
                        200,
                        frames.body(ev, "".join(parts)),
                        headers={
                            H_COST: cost_header(ev.cost_pico),
                            H_CHARGE: charge_header(ev.bill_pico, ev.charge_cap_pico),
                            H_REQUEST_ID: ev.journal_id,
                            **extra_headers,
                        },
                    )
                )
            elif isinstance(ev, Failed):
                return final(
                    json_response(
                        ev.status,
                        error_body(ev.message, ev.type, code=ev.code),
                        headers={
                            H_REQUEST_ID: ev.journal_id or run.plan.request_id,
                            **extra_headers,
                            **({H_ERROR_CODE: ev.code} if ev.code else {}),
                        },
                    )
                )
            elif ev is GONE:
                # Nobody is listening; the run carries on and settles by itself.
                return json_response(499, error_body(MSG_CLIENT_GONE, "invalid_request_error"))
    except asyncio.CancelledError:
        run.client_gone()
        raise
    finally:
        watcher.cancel()


class RunResponse(Response):
    """A finished non-streaming answer (or error) for a ``Run``'s buyer. A write to the buyer
    that fails (an ``OSError``: the client went away mid-write, or stopped reading for
    ``FUGAL_GATEWAY_SEND_STALL_S``, ``admission.BuyerStalled``) is the buyer leaving: the run
    is told, as on a disconnect, and the error goes on (the gate ends the request)."""

    def __init__(self, response: Response, run: Run) -> None:
        self.__dict__.update(response.__dict__)  # status, headers, body, background as built
        self.run = run

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except OSError:
            self.run.client_gone()
            raise


class EventStream(Response):
    """A server-sent-event answer fed by a ``Run``.

    Written as its own ASGI response so that a disconnect is noticed at once, whichever
    way the server reports it: an ``http.disconnect`` message (watched for here, also
    while the upstream is silent), a failing ``send``, or the task being cancelled. In
    every case the run is told, and it finishes the accounts without the buyer."""

    media_type = SSE_MEDIA_TYPE

    def __init__(
        self, run: Run, frames: Frames, extra_headers: Mapping[str, str] | None = None
    ) -> None:
        super().__init__(
            content=None, status_code=200, headers={**SSE_HEADERS, **(extra_headers or {})}
        )
        self.run = run
        self.frames = frames
        self.raw_headers = [(k, v) for k, v in self.raw_headers if k != b"content-length"]

    async def __call__(self, scope, receive, send) -> None:
        run = self.run
        watcher = asyncio.create_task(watch_disconnect(receive, run))
        finished = False

        async def write(chunks: Sequence[bytes]) -> None:
            for chunk in chunks:
                await send({"type": "http.response.body", "body": chunk, "more_body": True})

        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
            await write(self.frames.head())
            while True:
                ev = await run.events.get()
                if isinstance(ev, Text):
                    await write(self.frames.text(ev.text))
                elif isinstance(ev, Served):
                    await write(self.frames.served(ev))
                    break
                elif isinstance(ev, Failed):
                    await write(self.frames.failed(ev))
                    break
                elif ev is GONE:
                    return
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            finished = True
            # The last frame is sent: the running slot goes back now, the reservation when
            # the accounts are written (2026-12-06).
            run.delivered()
        except OSError:
            pass  # the client went away mid-write
        finally:
            watcher.cancel()
            if not finished:
                run.client_gone()
