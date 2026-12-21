# The `/health`, `/v1/models`, `/v1/me` and `/v1/route` bodies follow the Fugal production
# server (openfugu-core `openfugu/fugu2.py`, Apache-2.0, see NOTICE): `do_GET` and
# `_route_only`.
"""The endpoints that answer without calling a supplier: ``/health``, ``/v1/models``,
``/v1/me``, ``/v1/auth/*`` and the free ``POST /v1/route``."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from fugal_gateway import httpclient
from fugal_gateway.billing import cost_bounds
from fugal_gateway.billing.allowance import free_tier_configured
from fugal_gateway.contracts.money import micro_to_pico
from fugal_gateway.contracts.types import AUTO_PRODUCT_ID, PrincipalKind, ProductKind
from fugal_gateway.httpclient import wait_without_cancelling
from fugal_gateway.ledger.reconcile import DEFAULT_BACKOFF_MAX_S
from fugal_gateway.selection import scores as score_kind
from fugal_gateway.wire.common import display_usd
from fugal_gateway.wire.errors import error_body, error_response, json_response, rate_limited
from fugal_gateway.wire.middleware import read_json

from .ask import DEFAULT_MAX_TOKENS, AskError, read_route_query
from .caller import CallerRefused, authenticate
from .picks import ROUTE, ClientGone, RouterBusy, prompt_bytes, unless_gone

log = logging.getLogger("fugal_gateway.info")

AUTO_DESCRIPTION = (
    "Routes each request to the model with the best odds-vs-price trade for that question."
)
MSG_RATE = "rate limit exceeded; try again in a minute"
MSG_PER_ADDRESS = (
    "rate limit exceeded: at most {limit} of these requests a minute from one address; retry "
    "after the number of seconds in Retry-After"
)
CODE_PER_ADDRESS = "address_per_min"
# The longest /health waits for any one reading (the journal's counts; the operator view's
# budget reads); a reading not in by then is left to finish on its own.
HEALTH_READ_S = 0.5
# The public /health's journal reading is taken at most once in this many seconds, and one
# reading at a time (``JournalHealth``): however many callers ask at once, the journal is
# read once and every caller gets that reading.
HEALTH_CACHE_S = 1.5
# Public /health answers a minute from one address (``Gateway.health_limiter``): generous,
# since browsers behind one shared address each read it once per page.
HEALTH_PER_ADDRESS_PER_MIN = 300
MSG_ROUTER_SECONDS = (
    "rate limit exceeded: previews from one address may use at most {budget} seconds of "
    "router time a minute (a long prompt costs more); retry after the number of seconds in "
    "Retry-After"
)
CODE_ROUTER_SECONDS = "router_seconds_per_min"


def per_address_refusal(gw: Any, key: str, limiter: Any = None) -> Response:
    """``/v1/route``, ``/v1/prices`` or the public ``/health`` over its per-address limit:
    429 naming it. ``limiter``: the one that refused (default ``gw.route_limiter``)."""
    limiter = gw.route_limiter if limiter is None else limiter
    return rate_limited(
        MSG_PER_ADDRESS.format(limit=limiter.limit),
        code=CODE_PER_ADDRESS,
        limit=limiter.limit,
        retry_after_s=limiter.retry_after(key),
    )


MSG_GOOGLE = "google sign-in is not configured on this server"


def scores_are_odds(picker: Any) -> bool:
    """Whether the router's numbers may be shown as chances. The router's word (false when
    it does not say) is a ceiling; the head's identity must also be of a kind judged on
    its odds: a research head or a subnet head of protocol 3 or 4 (``selection.scores``).
    A protocol 5 head's scores only order the models."""
    identity = getattr(picker, "identity", None) or {}
    value = getattr(picker, "scores_are_odds", None)
    if value is None:
        value = identity.get("scores_are_odds")
    return score_kind.scores_are_odds(identity, bool(value or False))


def router_scores(gw: Any) -> dict[str, Any]:
    """The operator's note on the served head's scores: its protocol, whether the gateway
    shows them as odds, what the router itself says, why, and the spread of the top
    pick's score over the recent previews of distinct questions."""
    picker = gw.picker
    identity = getattr(picker, "identity", None) or {}
    says = getattr(picker, "router_says_odds", None)
    if says is None:
        says = getattr(picker, "scores_are_odds", None)
    if says is None:
        says = identity.get("scores_are_odds")
    says = bool(says or False)
    out: dict[str, Any] = {
        "protocol": score_kind.head_protocol(identity),
        "scores_are_odds": scores_are_odds(picker),
        "router_says_odds": says,
        "why": score_kind.why(identity, says),
    }
    spread = getattr(gw, "score_spread", None)
    if spread is not None:
        out["recent_previews"] = spread.snapshot()
    return out


def score_problems(gw: Any) -> list[str]:
    """A head whose scores are shown as odds but whose recent preview scores are flat."""
    spread = getattr(gw, "score_spread", None)
    try:
        if spread is None or not scores_are_odds(gw.picker) or not spread.flat():
            return []
    except Exception as e:  # never str(e)
        log.error("score spread unavailable (%s)", type(e).__name__)
        return []
    return [
        "The router's scores are shown as odds, but the top pick scored nearly the same on "
        "every recent preview: check the head before the site prints them as chances."
    ]


ROUTE_OBJECT = "fugal.route"


def route_body(rows: Sequence[Any], odds: bool, protocol: int | None) -> dict[str, Any]:
    """The ``POST /v1/route`` body. Ranking and estimated costs are the router's, in its
    order, whatever the head. When the head's scores are odds, every field is as the old
    server sent it. When they are not (a protocol 5 head), nothing is presented as a
    chance: the top-level ``p_solve`` is null and each row drops ``p_solve``, keeping
    ``model``, ``est_cost_usd`` and ``utility`` (the value the pick maximizes, an order and
    not a chance; the deployed site reads it to find the pick)."""
    top = rows[0]
    if odds:
        ranked = [dict(r) for r in rows]
    else:
        ranked = [
            {
                "model": r["model"],
                "est_cost_usd": r.get("est_cost_usd"),
                "utility": r.get("utility"),
            }
            for r in rows
        ]
    # 2026-12-04 (pre-launch cleanup, authorised by the lead): ``object`` was
    # "fugu2.route", and three constants of the retired cascade (``cascade``,
    # ``verify_threshold``, ``would_verify``) are gone.
    return {
        "object": ROUTE_OBJECT,
        "worker": top["model"],
        "p_solve": top.get("p_solve") if odds else None,
        "scores_are_odds": odds,
        "protocol": protocol,
        "ranked": ranked,
    }


def memory_status() -> dict[str, Any]:
    """The serving process's memory and the machine's, in MiB, for the operator view
    (2026-12-17: the router's backbone is most of it). Linux /proc only; null elsewhere."""
    out: dict[str, Any] = {"rss_mib": None, "peak_rss_mib": None}
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as f:
            for line in f:
                key, _, rest = line.partition(":")
                if key in ("VmRSS", "VmHWM"):
                    mib = round(int(rest.split()[0]) / 1024)
                    out["rss_mib" if key == "VmRSS" else "peak_rss_mib"] = mib
        with open("/proc/meminfo", encoding="ascii", errors="replace") as f:
            for line in f:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    name = "machine_total_mib" if key == "MemTotal" else "machine_available_mib"
                    out[name] = round(int(rest.split()[0]) / 1024)
    except (OSError, ValueError, IndexError):
        pass
    return out


class JournalHealth:
    """The journal's ``/health`` counts for the public view, read once for many callers
    (release 17b): a reading younger than ``ttl_s`` is reused, and while one is being taken
    every caller waits for that same one (single flight). A failed reading is remembered
    as long as a good one, so a failing journal is not read once per caller either."""

    def __init__(
        self, ttl_s: float = HEALTH_CACHE_S, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.ttl_s = float(ttl_s)
        self._clock = clock
        self._at: float | None = None
        self._value: Any = None
        self._error: BaseException | None = None
        self._task: asyncio.Future[Any] | None = None
        self.reads = 0  # readings taken (for tests and diagnosis)

    async def _fill(self, reconciler: Any) -> Any:
        self.reads += 1
        try:
            value = await reconciler.health()
        except Exception as e:
            self._value, self._error = None, e
            raise
        else:
            self._value, self._error = value, None
            return value
        finally:
            self._at = self._clock()
            self._task = None

    async def read(self, reconciler: Any, timeout_s: float) -> Any:
        """The reading, or raises as ``reconciler.health()`` did (``TimeoutError`` when the
        reading in flight is not in within ``timeout_s``; it is left to finish)."""
        if self._task is None and self._at is not None and self._clock() - self._at < self.ttl_s:
            if self._error is not None:
                raise self._error
            return self._value
        if self._task is None:
            self._task = asyncio.ensure_future(self._fill(reconciler))
        return await wait_without_cancelling(self._task, timeout_s)


def journal_health_cache(gw: Any) -> JournalHealth:
    """The gateway's ``JournalHealth`` (made on first use for a gateway built without one)."""
    cache = getattr(gw, "journal_health", None)
    if not isinstance(cache, JournalHealth):
        cache = JournalHealth()
        gw.journal_health = cache
    return cache


async def health(gw: Any, request: Request, *, operator: bool | None = None) -> Response:
    """Operator telemetry. Public, and holds no secret: the router identity, the budget
    block, and what the journal still owes (``journal``: open, unsettled, rejected, stuck).

    ``operator``: the operator view (opsview.py, behind the operator token) asks for it
    explicitly; left None it is decided by ``operator_view`` (loopback, no proxy header),
    which the sealed gateway turns off: there, only the token opens it.
    """
    sealed = getattr(gw, "sealed", None)
    if operator is None:
        operator = operator_view(request) and not getattr(sealed, "sealed_mode", False)
    limiter = getattr(gw, "health_limiter", None)
    if not operator and limiter is not None:
        key = "h|" + address_of(gw, request)
        if limiter.hit(key):
            return per_address_refusal(gw, key, limiter)
    view = gw.billing.for_kind(PrincipalKind.SUPABASE)
    cfg = getattr(view, "config", None)
    budget: dict[str, Any] = {"free_monthly_usd": None, "openrouter_balance_usd": None}
    # /health answers in well under a second whatever the HTTP pools are doing (load test
    # 2026-12-07: it took 10 s during the lock-up): the public view reads nothing over the
    # network, the operator view waits at most HEALTH_READ_S for the budget reads and never
    # cancels them (they finish on their own; httpclient.wait_without_cancelling).
    if operator and view is not None and hasattr(view, "budget_health"):
        try:
            budget = await wait_without_cancelling(view.budget_health(), HEALTH_READ_S)
        except Exception as e:
            log.warning("budget health unavailable (%s)", type(e).__name__)
    if not operator:
        # A supplier's balance is ours to know, not the public's (2026-12-05: the old
        # server's public /health showed it). The key stays, null, so readers keep working;
        # the operator view (from the box itself) has the figure.
        budget = {**budget, "openrouter_balance_usd": None}
    # The gateway's own exposure (billing.exposure) and anomalies, beside the ledger's.
    budget = {
        **budget,
        "exposure": _display_pico(gw.exposure.snapshot()),
        "anomalies": _display_pico(dict(sorted(gw.stats.anomalies.items()))),
    }
    subsidy = getattr(gw, "subsidy", None)
    if operator and subsidy is not None and callable(getattr(subsidy, "health", None)):
        # The day's subsidy allowance (2026-12-15, billing.subsidy): spent, held, open.
        budget["subsidy"] = _display_pico(subsidy.health())
    # Degraded while an HTTP pool is failing for want of connections or was just rebuilt
    # (httpclient.py), while the gateway has been held at its admission cap for over
    # AT_CAP_ALARM_S (handlers/admission.py; review 7), or the journal cannot be read.
    admission = getattr(gw, "admission", None)
    at_cap = admission is not None and admission.stuck_at_cap()
    status = "degraded" if httpclient.degraded() or at_cap else "ok"
    try:
        if operator:
            journal = await wait_without_cancelling(gw.reconciler.health(), HEALTH_READ_S)
        else:
            # The public view needs only whether the journal reads; a shared, recent
            # reading (``JournalHealth``) answers a flood of callers with one read.
            journal = await journal_health_cache(gw).read(gw.reconciler, HEALTH_READ_S)
    except Exception as e:
        log.error("journal health unavailable (%s)", type(e).__name__)
        journal, status = None, "degraded"
    stats = gw.stats
    limits = getattr(cfg, "limits", None)
    extra: dict[str, Any] = {}
    miners = getattr(gw, "miners", None)
    if operator and miners is not None:  # the key exists only while miner supply is on
        extra["miners"] = miners_health(gw, miners)
    demand = getattr(gw, "demand", None)
    if operator and demand is not None:  # only while the demand fee is on (rule 2)
        extra["demand_fee"] = demand_fee_health(gw)
    if operator:
        # Asked from the box itself (loopback, no proxy in between): what an operator and
        # the external check need. Never shown through the public proxy, because it
        # names suppliers and routes.
        suppliers = suppliers_health(gw)
        watch = getattr(gw, "watch", None)
        if watch is not None:
            for sid in suppliers:
                state = watch.snapshot(sid)
                if state is not None:
                    suppliers[sid]["watch"] = state
        extra.update(
            admission=None if admission is None else admission.snapshot(),
            http_clients=httpclient.status(),
            router_queue=gw.picks.status(),
            sticky_picks=gw.sticky.status() if getattr(gw, "sticky", None) else None,
            memory=memory_status(),
            suppliers=suppliers,
            routes_out=routes_out(gw),
            input_ratios=_input_ratios(gw, "snapshot"),
            router_scores=router_scores(gw),
            problems=problems(
                journal,
                suppliers,
                [
                    *(
                        []
                        if price_cap_holds(gw)
                        else [
                            "Some routes bill above the official price "
                            "(FUGAL_GATEWAY_ALLOW_UNCAPPED=1): the public /health says "
                            "price_cap false and the site must not print the price promise."
                        ]
                    ),
                    *httpclient.problems(),
                    *([] if admission is None else admission.problems()),
                    *gw.picks.problems(),
                    *watch_problems(gw),
                    *measured_problems(gw),
                    *typical_problems(gw),
                    *uptime_problems(gw),
                    *served_problems(gw),
                    *zdr_problems(gw),
                    *cancel_problems(gw),
                    *price_problems(gw),
                    *billing_problems(view),
                    *pricing_problems(gw),
                    *_input_ratios(gw, "problems"),
                    *score_problems(gw),
                    *demand_fee_problems(gw),
                    *([] if sealed is None else sealed.problems()),
                ],
            ),
        )
    if not operator:
        # The PUBLIC answer (2026-12-05, the lead's decision on review finding G): no money
        # or traffic counter (spend, queries, free-tier spend, reservations, running and
        # refusal counts, the journal's backlog, miners), only what the public site reads
        # (docs/WEB_CONTRACT.md "Public /health"): the status, the router's identity, the
        # configured limits, and the opt-in, coarse ``served`` totals.
        return json_response(
            200,
            {
                "status": status,
                "router": router_identity(gw.picker),
                "limits": public_limits(gw),
                # Whether every answer is billed at most the official price of what it used
                # (false only when the operator set FUGAL_GATEWAY_ALLOW_UNCAPPED=1): the
                # site prints "never more than the official price" only when true.
                "price_cap": price_cap_holds(gw),
                **served_block(gw),
            },
        )
    return json_response(
        200,
        {
            "status": status,
            "queries": stats.queries,
            "spend_usd": display_usd(stats.spend_pico),
            "spend_cap_usd": None,  # the lifetime cap is gone: the ledger bounds spend
            "public_tier": False,  # no anonymous answers
            "signin_required": True,
            "ledger": bool(getattr(cfg, "ledger_enabled", False)),
            "free_daily_reqs": None if limits is None else limits.daily_reqs,
            "free_daily_usd": None if limits is None else display_usd(limits.daily_pico),
            "budget": budget,
            "daily_cap_usd": None,
            "day_spent_usd": display_usd(stats.free_spent_today_pico()),
            "router": router_identity(gw.picker),
            "journal": journal,
            "limits": public_limits(gw),
            **served_block(gw),
            **extra,
        },
    )


def demand_fee_health(gw: Any) -> dict[str, Any] | None:
    """The demand fee's ``u`` in use and where it comes from (``credits.demand.DemandFile``
    ``status``), with the fee's ceiling and the card share; None with the switch off."""
    demand = getattr(gw, "demand", None)
    if demand is None:
        return None
    try:
        out = dict(demand.status())
    except Exception as e:  # noqa: BLE001 - /health never fails on it
        out = {"u_ppb": 0, "source": f"error ({type(e).__name__})"}
    pricing = getattr(gw, "pricing", None)
    out["fee_ceiling_bps"] = getattr(pricing, "fee_ceiling_bps", None)
    out["card_fee_bps"] = getattr(pricing, "card_fee_bps", None)
    return out


def demand_fee_problems(gw: Any) -> list[str]:
    """With the demand fee on and no usable u (no file from control, a stale or broken
    one): the sentence that requests are admitted with u = 0 (no fee)."""
    view = demand_fee_health(gw)
    if view is None or view.get("source") == "file":
        return []
    return [
        f"The demand fee is on but serve holds no usable u ({view.get('source')}): requests "
        "are admitted with u = 0, so no fee is charged. Control writes demand_u.json into "
        "FUGAL_GATEWAY_MINERS_DIR after each finalizer tick (its /health demand_fee says why "
        "not)."
    ]


def zdr_problems(gw: Any) -> list[str]:
    """The zero-retention watch's problems; with the watch off while the catalog has
    zero-retention routes, the sentence that Zero retention is not served."""
    watch = getattr(gw, "zdr_watch", None)
    if watch is not None:
        return list(watch.problems())
    has_zdr = False
    for sup in (getattr(gw, "suppliers", None) or {}).values():
        candidates = getattr(sup, "zdr_candidates", None)
        if callable(candidates) and candidates():
            has_zdr = True
    if has_zdr:
        return [
            "Zero retention is not served: FUGAL_GATEWAY_ZDR_WATCH_S is 0, and the "
            "zero-retention routes serve only while the watch holds a fresh reading."
        ]
    return []


def cancel_problems(gw: Any) -> list[str]:
    """Supplier ids in ``FUGAL_GATEWAY_CANCEL_ON_DISCONNECT`` that switch nothing on (review
    6): an id no supplier has, or a supplier whose adapter declares it cannot be cancelled.
    Their answers are read to the end as before; the sentence says the list is wrong.
    Operator view only (it names suppliers); also logged at start."""
    from fugal_gateway.suppliers.base import cancel_capability

    suppliers = getattr(gw, "suppliers", None) or {}
    out: list[str] = []
    for sid in sorted(getattr(gw.config, "cancel_on_disconnect", ()) or ()):
        sup = suppliers.get(sid)
        if sup is None:
            out.append(
                f"FUGAL_GATEWAY_CANCEL_ON_DISCONNECT names {sid!r}, which is not a configured "
                "supplier: nothing is cancelled for it."
            )
        elif not cancel_capability(sup).can:
            out.append(
                f"FUGAL_GATEWAY_CANCEL_ON_DISCONNECT names supplier {sid!r}, whose adapter "
                "declares it cannot be cancelled: its answers are still read to the end."
            )
    return out


def price_cap_holds(gw: Any) -> bool:
    """``price_cap`` for /health: the serving process's own reading when it made one, else
    whether no route bills above the official price (``billing.pricing.uncapped_routes``)."""
    known = getattr(gw, "price_cap", None)
    if isinstance(known, bool):
        return known
    from fugal_gateway.billing.pricing import uncapped_routes

    catalog = getattr(gw, "catalog", None)
    pricing = getattr(gw, "pricing", None)
    if catalog is None or pricing is None:
        return False
    return not uncapped_routes(catalog.routes, catalog.products, pricing)


def address_of(gw: Any, request: Request) -> str:
    """The key a caller's address is limited under (``gw.address_key``: an IPv6 address by
    its /64), from a gateway that has it, else its ``client_ip``."""
    key = getattr(gw, "address_key", None)
    if callable(key):
        return key(request)
    from .limits import address_key

    return address_key(gw.client_ip(request))


def public_limits(gw: Any) -> dict[str, Any]:
    """The limits in force, for the site's docs (public ``/health``): answers a minute and
    answers running at once for an account that has bought credit (``answers_per_min``,
    ``running``) and for one that has not (``..._new_account``), answers a minute for an
    account only the free tier serves (``answers_per_min_free``; null when the free tier is
    off), the router time ``fugal/auto`` picks may use a minute and the picks that may wait
    for it at once (``router_seconds_per_min``, ``queued_picks``, each with its
    ``..._new_account`` figure, which also applies per address), the ``max_tokens`` a
    named model is sent when the request sets none, and ``max_in_flight``, the requests the
    whole gateway serves at once (2026-12-07). A limit that is off is null."""
    cfg = gw.config
    caps = gw.exposure.limits

    def per_min(n: int) -> int | None:
        return int(n) if n > 0 else None

    def seconds(s: float) -> float | int | None:
        return None if s <= 0 else (int(s) if float(s).is_integer() else round(s, 3))

    view = gw.billing.for_kind(PrincipalKind.SUPABASE)
    free = getattr(getattr(view, "config", None), "limits", None)
    free_on = free is not None and free_tier_configured(free)
    return {
        "answers_per_min": per_min(cfg.rate_limit_paid_per_min),
        "answers_per_min_new_account": per_min(cfg.rate_limit_new_per_min),
        "answers_per_min_free": per_min(cfg.rate_limit_per_min) if free_on else None,
        # fugal/auto picks in estimated router seconds a minute (handlers.limits.RouterShare)
        # and picks waiting for the router at once, per account; the new-account figures
        # also apply per address.
        "router_seconds_per_min": seconds(cfg.router_s_per_min),
        "router_seconds_per_min_new_account": seconds(cfg.router_s_per_min_new),
        "queued_picks": per_min(cfg.pick_queued),
        "queued_picks_new_account": per_min(cfg.pick_queued_new),
        "running": caps.paid_max_running,
        "running_new_account": min(caps.paid_max_running, caps.unpurchased_max_running),
        "default_max_tokens": DEFAULT_MAX_TOKENS,
        # Requests the whole gateway serves at once; past it 503 at_capacity with
        # Retry-After (2026-12-07, handlers/admission.py). Not per account.
        "max_in_flight": int(getattr(cfg, "max_in_flight", 0)) or None,
    }


def router_identity(picker: Any) -> dict[str, Any]:
    """The router's identity for ``/health``, with ``scores_are_odds`` as the gateway
    decides it (``scores_are_odds``), never the router's word alone."""
    out = dict(getattr(picker, "identity", None) or {})
    if "scores_are_odds" in out:
        out["scores_are_odds"] = scores_are_odds(picker)
    return out


_PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")
_LOOPBACK_PEERS = ("127.", "::1")


def operator_view(request: Request) -> bool:
    """Whether ``/health`` was asked from the box itself: the peer is a loopback address
    and no proxy header is present. Caddy (and any standard reverse proxy) adds
    ``X-Forwarded-For`` to what it forwards, so a request from the internet never
    qualifies. The operator view adds ``router_queue``, ``suppliers``, ``routes_out`` and
    ``problems``; the public body is exactly the old server's keys plus ``journal``."""
    peer = request.client.host if request.client else ""
    if not peer.startswith(_LOOPBACK_PEERS):
        return False
    return not any(h in request.headers for h in _PROXY_HEADERS)


def routes_out(gw: Any) -> dict[str, list[str]]:
    """Route ids this process has taken out of selection (open circuit) or sorted last
    (saturated) right now, suppliers whose own circuit is open, and (with the supplier
    watch on) suppliers out for their balance, for ``fugal-gateway routes``."""
    marks = getattr(gw.health, "marks", None)
    empty: dict[str, list[str]] = {"open": [], "saturated": [], "suppliers_open": []}
    if not callable(marks):
        return empty
    try:
        out = {**empty, **marks()}
    except Exception as e:
        log.error("route marks unavailable (%s)", type(e).__name__)
        return empty
    watch = getattr(gw, "watch", None)
    if watch is not None:  # out of selection for their balance: a meaning of its own
        out["suppliers_balance_out"] = watch.out_suppliers()
    return out


# Billing that has not confirmed an answer's charge for this long is "settlement failing".
SETTLE_ALARM_S = 300


def suppliers_health(gw: Any) -> dict[str, Any]:
    """The ``suppliers`` block: ``SupplierStatus.snapshot()`` of each HTTP supplier (the
    miner relay has its own ``miners`` block). Times, classes and counts; never a key.

    A supplier the gateway attests itself (an attestation gate installed on it:
    ``supplier.attestation_health``, e.g. SayGM's TDX check) also gets ``attestation``
    (attested, pinned, verified_at, checked_at, last_reason, compose_hash) and, while it
    is not attested, ``attestation_problem``: Verified requests are then not served by it."""
    out: dict[str, Any] = {}
    for sid in sorted(gw.suppliers):
        supplier = gw.suppliers[sid]
        status = getattr(supplier, "supplier_status", None)
        if status is None:
            continue
        try:
            out[sid] = status.snapshot()
        except Exception as e:
            log.error("supplier %s status unavailable (%s)", sid, type(e).__name__)
            continue
        attestation = getattr(supplier, "attestation_health", None)
        if callable(attestation):
            try:
                state = dict(attestation())
            except Exception as e:
                log.error("supplier %s attestation state unavailable (%s)", sid, type(e).__name__)
                state = {"attested": False, "last_reason": "state_unavailable"}
            out[sid]["attestation"] = state
            if not state.get("attested") and state.get("kind") == "venice-e2ee":
                out[sid]["attestation_problem"] = (
                    f"The gateway's E2EE attestation of {sid} is not fresh for "
                    f"{', '.join(state.get('off') or []) or 'its e2ee models'}: those routes "
                    "are OFF until a check passes (never sent plaintext); its other routes "
                    "serve."
                )
            elif not state.get("attested"):
                out[sid]["attestation_problem"] = (
                    f"The gateway's attestation check of {sid} is not fresh: its routes are not "
                    "attested until it passes again (they still serve)."
                )
    return out


def _input_ratios(gw: Any, what: str) -> list[Any]:
    """The miner input-ratio control (``billing.input_ratio``): its rows or its problems."""
    ratios = getattr(gw, "input_ratios", None)
    if ratios is None:
        return []
    try:
        return list(getattr(ratios, what)())
    except Exception as e:
        log.error("input ratios unavailable (%s)", type(e).__name__)
        return []


def menu_coverage_problems(gw: Any) -> list[str]:
    """A model on the LIVE router menu with neither a catalog product, an official row nor
    a documented exception (2026-12-06): its router answers are capped at the menu's own
    rates with cache reads at 0 until the catalog decides. Empty when the picker cannot say
    which models its menu has."""
    read = getattr(getattr(gw, "picker", None), "menu_models", None)
    if not callable(read):
        return []
    try:
        models = read()
    except Exception as e:
        log.error("menu models unavailable (%s)", type(e).__name__)
        return []
    covered = getattr(gw.catalog, "menu_model_covered", None)
    if not models or not callable(covered):
        return []
    missing = sorted(m for m in models if not covered(m))
    if not missing:
        return []
    return [
        "Router-menu models with no official price row and no documented exception in the "
        f"catalog (capped at menu rates, cache reads at 0): {', '.join(missing[:10])}"
        + (f" and {len(missing) - 10} more" if len(missing) > 10 else "")
        + ". Add a cited official_rows entry or an official_exceptions reason."
    ]


def pricing_problems(gw: Any) -> list[str]:
    """Answers settled under a pricing inconsistency found after the fact."""
    stats = getattr(gw, "stats", None)
    counts = getattr(stats, "anomalies", None) or {}
    out: list[str] = list(menu_coverage_problems(gw))
    if counts.get("miner_row_above_list"):
        out.append(
            "A miner answer was priced above the list price it was billed against (a menu "
            "price below the catalog's); it was billed at most the list price and the miner "
            "paid at most the bill. Check the catalog and the menu."
        )
    from fugal_gateway.handlers.run import (
        RESOLD_OVER_BOUND,
        RESOLD_OVER_BOUND_PROBLEM_AT,
        SUPPLIER_OVER_BOUND,
    )

    if int(counts.get(RESOLD_OVER_BOUND) or 0) >= RESOLD_OVER_BOUND_PROBLEM_AT:
        out.append(
            "A marketplace or reseller keeps reporting more tokens than the requests could "
            "have used (a hidden prompt or an inflated count); buyers were billed at the "
            "bound and the supplier's cost was kept. Check the route (supplier-test --all)."
        )
    if counts.get("completed_without_usage"):
        out.append(
            "A supplier completed answers without a usage frame (billed on the gateway's own "
            "estimate of what it produced). Check which route (request log "
            "cost_estimate_billed) and whether it sends usage (stream_options) before "
            "serving more from it."
        )
    if counts.get("supplier_cost_absurd"):
        out.append(
            "A supplier reported a cost over 10 times what its request held (the house pays "
            "it; the buyer was billed within the hold). Check the request log's "
            "absurd_cost_pico by route and the supplier's balance."
        )
    if counts.get("run_watchdog"):
        out.append(
            "A request did not end by its attempt's deadline and was abandoned by the run's "
            "watchdog (its slot and reservation given back, its journal row closed): a relay "
            "or supplier adapter that never ended. Check the request log for 'watchdog'."
        )
    if int(counts.get(SUPPLIER_OVER_BOUND) or 0) >= RESOLD_OVER_BOUND_PROBLEM_AT:
        out.append(
            "A supplier keeps reporting more tokens than the requests could have used "
            "(output beyond max_tokens and its allowance, or input beyond what was held); "
            "buyers were billed at the bound and the supplier's cost was kept. Check the "
            "request log's usage_capped by route (supplier-test --all)."
        )
    window = getattr(getattr(gw, "config", None), "absorbed_window_s", 3600.0)
    limit = getattr(getattr(gw, "config", None), "absorbed_problem_pico", None)
    absorbed = getattr(gw, "absorbed_in_window", None)
    if limit is not None and callable(absorbed) and absorbed(window) > limit:
        out.append(
            f"The house absorbed ${absorbed(window) / 1e12:.2f} in the last {int(window)} s "
            "for accounts that have never bought credit (a supplier's cost above what they "
            "were billed: above the reservation, above the official price, or not billed). "
            "Check the request log's absorbed_pico and over_reservation_pico by route and "
            "supplier."
        )
    if counts.get(cost_bounds.HIGH):
        out.append(
            "A supplier reported a cost over 100 times its price row (probably another "
            "unit); those answers were costed on the row. Check the supplier's cost field "
            "(supplier-test) before it settles more."
        )
    return out


def _shown_for(gw: Any) -> Any:
    """A route's SHOWN row for the public feed and when it was confirmed: the price
    refresh's (``<route>#shown``), else the catalog's ``shown_price``; None for a route whose
    feed figure is its ordering row (pricefeed.SHOWN)."""
    from fugal_gateway.pricefeed import SHOWN

    book = getattr(gw, "prices", None)
    refreshed = getattr(book, "shown_for", None)
    checked_at = getattr(book, "checked_at", None)
    catalog_rows = getattr(gw.catalog, "shown_prices", {}) or {}

    def shown_for(route_id: str) -> Any:
        hit = refreshed(route_id) if callable(refreshed) else None
        if hit is not None:
            return hit
        row = catalog_rows.get(route_id)
        if row is None:
            return None
        return row, (checked_at(route_id + SHOWN) if callable(checked_at) else None)

    return shown_for


def _router_supplier(gw: Any) -> tuple[str, str] | None:
    """The supplier of the router's pinned call (id, public label), when the gateway has it
    configured; None otherwise (then no ``fugal/auto`` pick is served on a pinned call)."""
    from fugal_gateway import labels
    from fugal_gateway.selection.router_pick import PINNED_SUPPLIER_ID

    sid = getattr(gw.selector, "_pinned_supplier_id", PINNED_SUPPLIER_ID)
    supplier = (getattr(gw, "suppliers", None) or {}).get(sid)
    if supplier is None:
        return None
    try:
        return sid, labels.supplier_label(sid, supplier.cls)
    except (ValueError, AttributeError):
        return None


def _with_measured(model: dict[str, Any], measured: Any) -> dict[str, Any]:
    figure = measured.get(model.get("id"))
    return model if figure is None else {**model, "measured": figure}


def _with_uptime(model: dict[str, Any], uptime: Any) -> dict[str, Any]:
    figure = uptime.get(model.get("id"))
    return model if figure is None else {**model, "uptime": figure}


def uptime_problems(gw: Any) -> list[str]:
    """A failed uptime pass (uptime.py)."""
    uptime = getattr(gw, "uptime", None)
    if uptime is None:
        return []
    try:
        return list(uptime.problems())
    except Exception as e:
        log.error("uptime problems unavailable (%s)", type(e).__name__)
        return ["The uptime per model cannot be read."]


def served_problems(gw: Any) -> list[str]:
    served = getattr(gw, "served", None)
    if served is None:
        return []
    try:
        return list(served.problems())
    except Exception as e:
        log.error("served totals problems unavailable (%s)", type(e).__name__)
        return ["The served totals cannot be read."]


def served_block(gw: Any) -> dict[str, Any]:
    """``{"served": {...}}`` for the public ``/health``, or ``{}`` (absent) when the totals
    are off or unknown (served.py)."""
    served = getattr(gw, "served", None)
    if served is None:
        return {}
    try:
        figures = served.public()
    except Exception as e:
        log.error("served totals unavailable (%s)", type(e).__name__)
        return {}
    return {} if figures is None else {"served": figures}


def typical_problems(gw: Any) -> list[str]:
    """A failed typical-prices pass, or charges above the official price (typical.py)."""
    typical = getattr(gw, "typical", None)
    if typical is None:
        return []
    try:
        return list(typical.problems())
    except Exception as e:
        log.error("typical prices problems unavailable (%s)", type(e).__name__)
        return ["The typical prices cannot be read."]


def _typical_for(gw: Any) -> Any:
    """``(product id, supplier id) -> typical.Typical | None`` for the board, or None while
    the typical prices are off (every typical price is then the supplier's estimate)."""
    typical = getattr(gw, "typical", None)
    return None if typical is None else typical.get


def measured_problems(gw: Any) -> list[str]:
    """A failed measured-prices pass, or a figure outside (0, 1] (measured.py)."""
    measured = getattr(gw, "measured", None)
    if measured is None:
        return []
    try:
        return list(measured.problems())
    except Exception as e:
        log.error("measured prices problems unavailable (%s)", type(e).__name__)
        return ["The measured prices cannot be read."]


def watch_problems(gw: Any) -> list[str]:
    """Suppliers the supplier watch has out or low on balance (suppliers/watch.py)."""
    watch = getattr(gw, "watch", None)
    if watch is None:
        return []
    try:
        return list(watch.problems())
    except Exception as e:
        log.error("supplier watch problems unavailable (%s)", type(e).__name__)
        return ["The supplier watch cannot be read."]


def billing_problems(view: Any) -> list[str]:
    """Problems the billing reports about the web database (a column this build needs that
    it does not return)."""
    get = getattr(view, "problems", None)
    if not callable(get):
        return []
    try:
        return list(get())
    except Exception as e:
        log.error("billing problems unavailable (%s)", type(e).__name__)
        return []


def price_problems(gw: Any) -> list[str]:
    """Problems the price refresh reported (a price held, a source unreadable)."""
    book = getattr(gw, "prices", None)
    if book is None:
        return []
    try:
        return list(book.problems())
    except Exception as e:
        log.error("price problems unavailable (%s)", type(e).__name__)
        return ["The refreshed price file cannot be read."]


def problems(journal: Any, suppliers: dict[str, Any], router: Sequence[str] = ()) -> list[str]:
    """Plain sentences an operator must act on: the journal unreadable, settlement
    failing, a supplier not serving, the router stuck or its queue refusing requests.
    Empty when all is well."""
    out: list[str] = list(router)
    if journal is None:
        out.append("The request journal cannot be read.")
    else:
        stuck = int(journal.get("unsettled_stuck") or 0)
        oldest = int(journal.get("oldest_unsettled_age_s") or 0)
        rec = journal.get("reconciler") or {}
        # Sentences carry no counts, so the external check alerts on a change of state,
        # not on every number that moves; the counts are in the journal block.
        if stuck:
            out.append(
                "Settlement is failing: charges were retried many times without reaching billing."
            )
        elif oldest >= SETTLE_ALARM_S:
            out.append(
                "Settlement is failing: billing has not confirmed a charge for over "
                f"{SETTLE_ALARM_S // 60} minutes."
            )
        rid = journal.get("oldest_unsettled_request_id")
        if rid and oldest > DEFAULT_BACKOFF_MAX_S:
            # Review 7, finding 5: a charge billing has not confirmed counts against its
            # account until it settles (twice, if billing applied it and the answer was
            # lost). Past the replay's longest wait, name the row. The age is coarse, so the
            # sentence (and the alert) changes only when it crosses a step.
            out.append(
                f"Request {rid} has waited {_age_words(oldest)} for billing to confirm its "
                f"charge (longer than the replay's longest wait, "
                f"{int(DEFAULT_BACKOFF_MAX_S) // 60} minutes); until it settles it counts "
                "against its account (the operator runbook 6.2)."
            )
        if rec.get("last_error"):
            out.append(f"The reconciler's last pass failed ({rec['last_error']}).")
        open_late = int(journal.get("open_past_deadline") or 0)
        if open_late:  # nobody is reconciling: neither serve nor the control process
            out.append("Journal rows are open past their deadline: nothing is reconciling.")
    for sid in sorted(suppliers):
        for key in ("problem", "price_problem", "attestation_problem", "receipt_problem"):
            sentence = suppliers[sid].get(key)
            if sentence:
                out.append(sentence)
    return out


_AGE_STEPS = ((86_400, "1 day"), (21_600, "6 hours"), (3_600, "1 hour"))


def _age_words(age_s: int) -> str:
    """A coarse age for a problem sentence: "over 15 minutes", "over 1 hour", "over 6 hours",
    "over 1 day", then whole days."""
    if age_s >= 2 * 86_400:
        return f"over {age_s // 86_400} days"
    for floor, words in _AGE_STEPS:
        if age_s >= floor:
            return f"over {words}"
    return f"over {int(DEFAULT_BACKOFF_MAX_S) // 60} minutes"


def miners_health(gw: Any, miners: Any) -> dict[str, Any]:
    """The ``miners`` block of ``/health``: the registry snapshot as the serving process
    sees it now (``MinerRelaySupplier.status``: state, age, worker and route counts) and
    the catalog this process prices with, to compare with the control process's. No
    endpoint, key or secret."""
    try:
        view = dict(miners.status())
    except Exception as e:
        log.error("miner supply status unavailable (%s)", type(e).__name__)
        view = {"snapshot": "unreadable", "detail": type(e).__name__, "workers": 0, "routes": 0}
    view["catalog_sha256"] = gw.catalog.sha256
    return view


def _display_pico(counts: dict[str, Any]) -> dict[str, Any]:
    """``<name>_pico`` amounts shown as ``<name>_usd`` display dollars; counts as they are."""
    out: dict[str, Any] = {}
    for k, v in counts.items():
        if k.endswith("_pico") and isinstance(v, int):
            out[k[: -len("_pico")] + "_usd"] = display_usd(v)
        else:
            out[k] = v
    return out


async def models(gw: Any, request: Request) -> Response:
    """``fugal/auto`` first, then one row per named-model product. The pre-rename router
    ids (``AUTO_ALIASES``: ``openfugu/auto``, ``fugu2``) are no longer listed (2026-12-04)
    and no longer accepted (``handlers.answer``: 404 ``model_not_found``)."""
    data: list[dict[str, Any]] = [
        {
            "id": AUTO_PRODUCT_ID,
            "object": "model",
            "owned_by": "fugal",
            "description": AUTO_DESCRIPTION,
        },
    ]
    for p in sorted(gw.catalog.products.values(), key=lambda p: p.id):
        if p.kind is ProductKind.MODEL:
            owner = p.id.split("/", 1)[0] if "/" in p.id else "fugal"
            data.append({"id": p.id, "object": "model", "owned_by": owner})
    return json_response(200, {"object": "list", "data": data})


async def me(gw: Any, request: Request) -> Response:
    """Balance and today's usage for the caller."""
    try:
        principal = await authenticate(gw, request, sign_in_message="sign in or pass an API key")
    except CallerRefused as e:
        return e.response()
    view = gw.billing.for_kind(principal.kind)
    if view is None or not hasattr(view, "account"):
        return json_response(200, {"user_id": principal.user_id, "ledger": False})
    try:
        return json_response(200, await view.account(principal))
    except Exception as e:
        log.warning("account read failed (%s)", type(e).__name__)
        return error_response(503, "billing is temporarily unavailable", "service_error")


MSG_KEY_SIGN_IN = "pass an API key (Authorization: Bearer sk-fugal-...) to read its balance"
MSG_KEY_OFF = "key usage is not available on this gateway"


async def key(gw: Any, request: Request) -> Response:
    """``GET /v1/key`` (launch gate 11b, 2026-12-14; OpenRouter's ``GET /api/v1/key``): the
    caller's balance and, for the API key that sent it only, its name and monthly spend.
    Needs an API key (a site session or a hotkey signature is answered the same 401 as no
    key); free: no supplier is called and nothing is billed.

    ``balance_usd``: the account's credit less what its paid requests hold right now (the
    reservations of requests still running, answers whose settlement is not confirmed, and
    spend settled after the reading; ``Exposure.held_pico``), rounded DOWN to the
    microdollar. ``key.spent_this_month_usd`` counts from 00:00 UTC on the 1st;
    ``key.monthly_limit_usd`` and ``key.remaining_usd`` (the limit less that spend, never
    below 0) are null when the key has no limit. Read fresh, not from the 10 s verdict
    cache. Needs ``FUGAL_GATEWAY_KEY_SETTINGS`` (else 503 ``not_configured``)."""
    from fugal_gateway.billing.supabase import micro_display

    def no_key() -> Response:
        return CallerRefused(
            401, MSG_KEY_SIGN_IN, "authentication_error", "authentication_error"
        ).response()

    try:
        principal = await authenticate(gw, request, sign_in_message=MSG_KEY_SIGN_IN)
    except CallerRefused as e:
        return e.response()
    if principal.kind is not PrincipalKind.API_KEY or principal.key_id is None:
        return no_key()
    view = gw.billing.for_kind(principal.kind)
    read = getattr(view, "key_usage", None)
    if not getattr(gw.config, "key_settings", False) or not callable(read):
        return error_response(503, MSG_KEY_OFF, "not_configured")
    read_at = gw.exposure.now()  # the ledger reading below is no older than this
    try:
        got = await read(principal)
    except Exception as e:
        log.warning("key read failed (%s)", type(e).__name__)
        return error_response(503, "billing is temporarily unavailable", "service_error")
    if got is None:  # revoked since its verdict was cached
        return no_key()
    credit_micro, usage = got
    held_pico = gw.exposure.held_pico(principal.user_id, read_at)
    # Floor to the microdollar: a balance is never shown above what is there.
    balance_micro = (micro_to_pico(credit_micro) - held_pico) // micro_to_pico(1)
    limit = usage.spend_limit_micro
    return json_response(
        200,
        {
            "balance_usd": micro_display(balance_micro),
            "key": {
                "name": usage.name,
                "spent_this_month_usd": micro_display(usage.spent_micro),
                "monthly_limit_usd": None if limit is None else micro_display(limit),
                "remaining_usd": (
                    None if limit is None else micro_display(max(0, limit - usage.spent_micro))
                ),
            },
        },
    )


async def auth_me(gw: Any, request: Request) -> Response:
    """Cookie sessions are retired; the site signs in with Supabase."""
    return json_response(200, {"user": None, "google_enabled": False})


async def auth_retired(gw: Any, request: Request) -> Response:
    return error_response(503, MSG_GOOGLE, "not_configured")


PRICES_CACHE_S = 60.0
MSG_PRICES = "prices are not available right now; try again in a minute"


def _paused_until(gw: Any) -> Any:
    """For the feed's ``paused`` (2026-12-15): a product served only by subsidized routes
    is paused until 00:00 UTC while the day's subsidy allowance is closed."""
    from fugal_gateway.handlers.answer import paused_by_subsidy

    def until(pid: str) -> int | None:
        try:
            product = gw.catalog.products[pid]
        except KeyError:
            return None
        if not paused_by_subsidy(gw, product):
            return None
        budget = getattr(gw, "subsidy", None)
        return budget.resets_at() if budget is not None else None

    return until


class _BuyersView:
    """A selector as a buyer sees it: miner routes whose relay's buyers' switch is closed
    are left out of ``candidates`` and ``select`` (``handlers.answer.drop_closed_miners``);
    everything else is the selector's own."""

    def __init__(self, gw: Any, selector: Any) -> None:
        self._gw, self._selector = gw, selector

    def candidates(self, product_id: str) -> Any:
        from fugal_gateway.handlers.answer import PAYER_BUYERS, drop_closed_miners

        return drop_closed_miners(self._gw, self._selector.candidates(product_id), PAYER_BUYERS)

    def select(self, inp: Any) -> Any:
        from fugal_gateway.handlers.answer import PAYER_BUYERS, drop_closed_miners

        return drop_closed_miners(self._gw, self._selector.select(inp), PAYER_BUYERS)

    def with_demand(self, demand_u_ppb: int, card_funded: bool) -> Any:
        """The buyers' view of the fee-aware selector (rule 2), still a buyers' view."""
        inner = getattr(self._selector, "with_demand", None)
        if not callable(inner):
            return self
        return _BuyersView(self._gw, inner(demand_u_ppb, card_funded))

    def with_health(self, health: Any) -> Any:
        return _BuyersView(self._gw, self._selector.with_health(health))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._selector, name)


def buyers_view(gw: Any, selector: Any) -> Any:
    """``selector`` itself while every miner relay's buyers' switch is open (the default,
    and always with no stake feature on), else ``_BuyersView``."""
    from fugal_gateway.contracts.types import SupplierClass
    from fugal_gateway.handlers.answer import PAYER_BUYERS, miner_switch_open

    for supplier in (getattr(gw, "suppliers", {}) or {}).values():
        if getattr(supplier, "cls", None) is SupplierClass.MINER and not miner_switch_open(
            supplier, PAYER_BUYERS
        ):
            return _BuyersView(gw, selector)
    return selector


def _demand_u_now(gw: Any) -> int:
    """The demand fee's ``u`` serve holds now (``Gateway.demand_u_ppb``), 0 when the
    switch is off or the gateway has no such source."""
    read = getattr(gw, "demand_u_ppb", None)
    if not callable(read):
        return 0
    return int(read() or 0)


async def prices(gw: Any, request: Request) -> Response:
    """``GET /v1/prices``: the public price feed for the website (docs/WEB_CONTRACT.md).
    Unauthenticated, rate limited per address like ``/v1/route``, cached for 60 s. Built
    from the price board (``board.build_board``: the selector's own choice and order for a
    key that allows every supplier, charged by the billing code, and the suppliers by id
    and public name); no route id or miner hotkey is in it."""
    key = "p|" + address_of(gw, request)
    if gw.route_limiter.hit(key):
        return per_address_refusal(gw, key)
    now = time.monotonic()
    cached = getattr(gw, "_prices_cache", None)
    if cached is not None and now - cached[0] < PRICES_CACHE_S:
        body = cached[1]
    else:
        from fugal_gateway import board as price_board

        try:
            checked_at = getattr(getattr(gw, "prices", None), "checked_at", None)
            shown_for = _shown_for(gw)
            typical_for = _typical_for(gw)
            watch = getattr(gw, "watch", None)
            # gw.selector already skips the suppliers the watch has out for their balance.
            # What a BUYER can get (tokenomics v8): miner routes only while the buyers'
            # pool switch is open (a relay keeps offering them while the lockers' is).
            selector = buyers_view(gw, gw.selector)
            # Rule 2 (tokenomics v8): the buyer prices shown include the demand fee at the
            # u serve holds now (what a request admitted now is billed); 0 with the switch
            # off.
            demand_u = _demand_u_now(gw)
            boards = price_board.build_board(
                gw.catalog,
                selector,
                gw.pricing,
                input_ratios=getattr(gw, "input_ratios", None),
                checked_at=checked_at,
                shown_for=shown_for,
                typical_for=typical_for,
                demand_u_ppb=demand_u,
            )
            paused_until = _paused_until(gw)
            live = price_board.price_feed(boards, gw.catalog, paused_until=paused_until)
            models = live
            with_health = getattr(gw.selector, "with_health", None)
            if callable(with_health):
                # The same selector with every circuit closed: a route only cooling down
                # does not change the public figure for up to FEED_OUTAGE_GRACE_S.
                from fugal_gateway.selection import HealthRegistry

                # Every circuit closed, but a supplier out for its balance stays out: an
                # empty balance is not a short outage, so it is shown at once.
                closed: Any = HealthRegistry()
                if watch is not None:
                    closed = watch.view(closed)
                healthy = price_board.price_feed(
                    price_board.build_board(
                        gw.catalog,
                        # The buyers' view here too (review of PR 88): the outage grace
                        # must not bring back a miner the buyers' switch took out.
                        buyers_view(gw, with_health(closed)),
                        gw.pricing,
                        checked_at=checked_at,
                        shown_for=shown_for,
                        typical_for=typical_for,
                        demand_u_ppb=demand_u,
                    ),
                    gw.catalog,
                    paused_until=paused_until,
                )
                outages = getattr(gw, "_prices_outages", None)
                if outages is None:
                    outages = {}
                    gw._prices_outages = outages
                models = price_board.smooth_feed(live, healthy, outages, now)
            body = {
                "updated_at": int(time.time()),
                "currency": "USD",
                "unit": "per_million_tokens",
                "models": models,
                # Every supplier an API key's list can name, with what the API keys page
                # shows for it (2026-12-14, launch gate 11; board.key_suppliers).
                "key_suppliers": price_board.key_suppliers(
                    models, router_supplier=_router_supplier(gw)
                ),
                # The site's switch for "Open models: end-to-end encrypted" (2026-12-15;
                # since its third entry: E2EE products on sale and attested;
                # board.e2ee_open_models), from the rows as shown.
                "e2ee": {"open_models": price_board.e2ee_open_models(models)},
                # The site's switch for "zero retention is available for every closed model
                # on sale" (2026-12-15, additive; opt-in by a key's supplier list;
                # board.zdr_closed_models_available), from the rows as shown.
                "zero_retention": {
                    "closed_models_available": price_board.zdr_closed_models_available(models)
                },
            }
            measured = getattr(gw, "measured", None)
            if measured is not None:
                # What customers actually paid against list, per model (aggregates above
                # the privacy thresholds only; absent below them).
                models = [_with_measured(m, measured) for m in models]
                body["models"] = models
            uptime = getattr(gw, "uptime", None)
            if uptime is not None:
                # Answered over admitted requests per model, last 7 days (uptime.py; only
                # above its sample threshold, absent otherwise).
                models = [_with_uptime(m, uptime) for m in models]
                body["models"] = models
            # Per model, whether the lock allowance covers it now (2026-12-21, additive):
            # only while the stake allowance is on, else the feed is exactly as before.
            from fugal_gateway.handlers.answer import allowance_coverage

            try:
                allowance = allowance_coverage(gw)
            except Exception as e:  # never the whole feed for this one field; never str(e)
                # Left out of EVERY row, which the site reads as the allowance off: say so.
                log.error(
                    "price feed: the allowance flag failed (%s); left out of every row",
                    type(e).__name__,
                )
                allowance = None
            if allowance is not None:
                models = price_board.with_allowance(models, allowance)
                body["models"] = models
            if watch is not None:
                # Each gateway-side supplier's public state (label, ok/degraded/out, last
                # check), from its balance and from the feed as shown.
                body["suppliers"] = watch.public(models)
        except Exception as e:  # never str(e)
            log.error("price feed failed (%s)", type(e).__name__)
            return error_response(503, MSG_PRICES, "service_error")
        gw._prices_cache = (now, body)
    return json_response(200, body, headers={"cache-control": "public, max-age=60"})


# ``/v1/route`` takes no credential, so what one address can hold is bounded (2026-12-16,
# security review): its body is small (a query of at most ``route_query_max_chars``
# characters, JSON-escaped, fits well inside) and must arrive in full within a few
# seconds, and one address runs at most a few at once, so free previews leave the
# admission slots to answers.
ROUTE_MAX_BODY_BYTES = 128 * 1024
ROUTE_BODY_TOTAL_S = 10.0
ROUTE_MAX_RUNNING_PER_ADDRESS = 2
MSG_ROUTE_RUNNING = (
    "too many free route previews running from this address at once ({limit}); wait for "
    "one to finish"
)
CODE_ROUTE_RUNNING = "route_running"


def _route_running(gw: Any) -> dict[str, int]:
    running = getattr(gw, "_route_running", None)
    if running is None:
        running = {}
        gw._route_running = running
    return running


async def route(gw: Any, request: Request) -> Response:
    """The free tier: one local forward pass, never a supplier call. No credential;
    rate limited per address, and at most ``ROUTE_MAX_RUNNING_PER_ADDRESS`` at once."""
    key = "r|" + address_of(gw, request)
    if gw.route_limiter.hit(key):
        return per_address_refusal(gw, key)
    running = _route_running(gw)
    if running.get(key, 0) >= ROUTE_MAX_RUNNING_PER_ADDRESS:
        return rate_limited(
            MSG_ROUTE_RUNNING.format(limit=ROUTE_MAX_RUNNING_PER_ADDRESS),
            code=CODE_ROUTE_RUNNING,
            limit=ROUTE_MAX_RUNNING_PER_ADDRESS,
            retry_after_s=1,
        )
    running[key] = running.get(key, 0) + 1
    try:
        return await _route(gw, request, key)
    finally:
        left = running.get(key, 1) - 1
        if left > 0:
            running[key] = left
        else:
            running.pop(key, None)


async def _route(gw: Any, request: Request, key: str) -> Response:
    # Room for the configured query cap at six bytes a character (``\uXXXX``) and the rest.
    chars = int(getattr(gw.config, "route_query_max_chars", 8000) or 8000)
    max_bytes = max(ROUTE_MAX_BODY_BYTES, 6 * chars + 16 * 1024)
    raw, err = await read_json(request, max_bytes=max_bytes, total_s=ROUTE_BODY_TOTAL_S)
    if err is not None or raw is None:
        return err if err is not None else error_response(400, "bad request")
    try:
        query = read_route_query(raw, gw.config.route_query_max_chars)
    except AskError as e:
        return error_response(e.status, e.message, e.type)
    size = prompt_bytes(query)
    cost = gw.picks.estimate(size)
    charge = gw.route_budget.charge(key, cost)
    if charge is None:
        budget = gw.route_budget.budget
        return rate_limited(
            MSG_ROUTER_SECONDS.format(budget=f"{budget:g}"),
            code=CODE_ROUTER_SECONDS,
            limit=int(budget),
            retry_after_s=gw.route_budget.retry_after(key, cost),
        )
    try:
        rows = list(
            await unless_gone(
                request.receive,
                gw.picks.run(
                    gw.picker.ranking,
                    query,
                    size=size,
                    kind=ROUTE,
                    # Re-sized to the measured pass: the budget is real router seconds.
                    on_done=lambda took: gw.route_budget.resize(key, charge, took),
                ),
            )
        )
    except ClientGone:
        return error_response(499, "the client closed the connection", "invalid_request_error")
    except RouterBusy:
        return json_response(
            503,
            error_body(
                "the router is busy; try again after the number of seconds in Retry-After",
                "service_error",
                code="router_busy",
            ),
            headers={
                "retry-after": str(gw.picks.retry_after_s()),
                "x-fugal-error-code": "router_busy",
            },
        )
    except Exception as e:
        log.error("router ranking failed (%s)", type(e).__name__)
        return error_response(503, "the router is unavailable; try again shortly", "service_error")
    if not rows:
        return error_response(503, "the router is unavailable; try again shortly", "service_error")
    spread = getattr(gw, "score_spread", None)
    if spread is not None:
        spread.note(query, rows[0].get("p_solve"))
    identity = getattr(gw.picker, "identity", None) or {}
    return json_response(
        200, route_body(rows, scores_are_odds(gw.picker), score_kind.head_protocol(identity))
    )
