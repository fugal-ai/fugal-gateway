"""The gateway application: every package assembled behind the HTTP surface in
``docs/WEB_CONTRACT.md``.

``Gateway`` holds the parts (auth, billing, the router pick, the catalog, suppliers, the
selector, the journal, settlement, the reconciler) and the little state the process keeps
itself (rate limits, counters for ``/health``, the tasks still running). ``build_app``
turns one into an ASGI app. Tests build a ``Gateway`` from fakes; ``cli.serve`` builds one
from the environment.

Endpoints (both spellings where the contract lists two; a trailing slash is ignored):

    GET  /health                                   GET  /v1/models, /v1/prices
    GET  /v1/me, /v1/key                           GET  /v1/auth/me
    GET  /v1/tokenomics/live                       (public counts; 404 unless switched on)
    POST /v1/route, /route                         (free, no credential, rate limited)
    POST /v1/chat/completions, /chat/completions
    POST /v1/messages, /messages
    POST /v1/responses, /responses                 (OpenAI Responses; stateless; Codex)
    POST /v1/auth/google, /v1/auth/logout          (503 not_configured)

Every error, at every status, is ``{"error": {"message", "type"}}``.

Miner supply. With ``FUGAL_GATEWAY_MINERS=1`` the assembly (``cli.build_gateway``) adds one
more supplier, ``suppliers.miner_relay.MinerRelaySupplier``, to ``Gateway.suppliers`` and to
the selector, marking faults on the same ``HealthRegistry`` the selector reads, and names
it in ``Gateway.miners``. Nothing else changes: a miner route is a ``SupplierRoute`` like
any other, its journal row carries the miner hotkey and the worker id, ``/health`` gains
a ``miners`` block (the snapshot's state), and the supplier is closed with the rest on
shutdown. With miner supply off, the default, ``Gateway.miners`` is None and no registry
or snapshot file is ever opened.

Logging: one line per answer request on the ``fugal_gateway.request`` logger, a JSON
object of ids, the model, the route, token counts, picodollars, timings and the outcome.
Never a body, a prompt, an answer, a key or an Authorization value.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from ulid import ULID

from fugal_gateway.billing.allowance import SettleOutcome
from fugal_gateway.billing.exposure import Exposure, ExposureLimits
from fugal_gateway.billing.input_ratio import InputRatios
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog import Catalog, PriceRowError, menu_entry_row
from fugal_gateway.config import GatewayConfig
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    Allowance,
    Billing,
    JournalOpen,
    JournalState,
    ParityRecord,
    PayTier,
    Picker,
    Principal,
    PrincipalKind,
    RouterPick,
    Selector,
    Supplier,
    SupplierRoute,
)
from fugal_gateway.handlers import answer as answer_handlers
from fugal_gateway.handlers import info
from fugal_gateway.handlers import tokenomics as tokenomics_handlers
from fugal_gateway.handlers import wallet as wallet_handlers
from fugal_gateway.handlers.admission import Admission, admission_gate
from fugal_gateway.handlers.jobs import JobRunner
from fugal_gateway.handlers.limits import (
    CostLimiter,
    RateLimiter,
    RouterShare,
    TrustedProxies,
    address_key,
    client_ip,
)
from fugal_gateway.handlers.picks import PickRunner
from fugal_gateway.selection.scores import ScoreSpread
from fugal_gateway.wire.errors import error_response
from fugal_gateway.wire.middleware import LOOPBACK, browser_defences

log = logging.getLogger("fugal_gateway.app")
request_log = logging.getLogger("fugal_gateway.request")

LIFETIME_MARGIN_S = 30.0  # room to write the accounts before a journal row's deadline
MSG_NOT_FOUND = "not found"
MSG_UNKNOWN_POST = (
    "unknown route; use POST /v1/chat/completions, POST /v1/messages, POST /v1/responses, "
    "or POST /v1/route"
)


# --------------------------------------------------------------------------- billing seam


class NoBilling(RuntimeError):
    """No billing is configured for this kind of principal."""


BillingFor = Callable[[PrincipalKind], Billing | None]


class BillingByKind:
    """``Billing`` for every principal, chosen by the principal's kind.

    This is the one seam for adding a kind of buyer: ``billing_for`` maps a
    ``PrincipalKind`` to the ``Billing`` that knows its money, or to None when that kind
    is not enabled. Today Supabase sessions and API keys share ``SupabaseBilling``; a later
    package adds hotkey-signed principals with their own billing by returning it here for
    ``PrincipalKind.HOTKEY``. The settler and the reconciler bill through this object, so
    a replayed row reaches the billing of the principal it was opened for.
    """

    def __init__(self, billing_for: BillingFor) -> None:
        self._billing_for = billing_for

    def for_kind(self, kind: PrincipalKind) -> Any:
        """The billing for a kind of principal, or None. The app also reads its optional
        views from here (``account``, ``budget_health``, ``touch_key``, ``config``)."""
        return self._billing_for(kind)

    def _require(self, principal: Principal) -> Billing:
        billing = self._billing_for(principal.kind)
        if billing is None:
            raise NoBilling(f"no billing for principal kind {principal.kind.value}")
        return billing

    async def allowance(self, principal: Principal) -> Allowance:
        return await self._require(principal).allowance(principal)

    # The settler may pass ``info`` (``billing.supabase.SettleInfo``): it is forwarded to
    # a billing that takes it (``takes_settle_info``) and dropped for any other.
    takes_settle_info = True
    # The settler may pass ``stake`` (``billing.allowance.StakeSettle``) on the stake tier:
    # forwarded to a billing that takes it (``takes_stake_settle``), dropped otherwise.
    takes_stake_settle = True

    async def settle_detail(
        self,
        *,
        ref: str,
        principal: Principal,
        cost_micro: int,
        bill_micro: int,
        pay_tier: PayTier,
        info: Any = None,
        stake: Any = None,
    ) -> SettleOutcome:
        """``settle`` plus the stake part of the bill (``billing.allowance.SettleOutcome``),
        from the principal's billing when it reports one; 0 otherwise."""
        billing = self._require(principal)
        kw: dict[str, Any] = dict(
            ref=ref,
            principal=principal,
            cost_micro=cost_micro,
            bill_micro=bill_micro,
            pay_tier=pay_tier,
        )
        if info is not None and getattr(billing, "takes_settle_info", False) is True:
            kw["info"] = info
        if stake is not None and getattr(billing, "takes_stake_settle", False) is True:
            kw["stake"] = stake
        detail = getattr(billing, "settle_detail", None)
        if detail is not None:
            return await detail(**kw)
        return SettleOutcome(await billing.settle(**kw), 0)

    async def record_settlement_detail(
        self, *, ref: str, principal: Principal, detail: Mapping[str, Any]
    ) -> bool | None:
        """The Usage page's per-request detail (``ledger.settle.settlement_detail``) to the
        principal's billing when it takes it (``takes_usage_detail``); None otherwise. A
        non-money call: the settler makes it after a settlement is confirmed, in the
        background, and nothing it does can change the settlement."""
        billing = self._billing_for(principal.kind)
        if billing is None or getattr(billing, "takes_usage_detail", False) is not True:
            return None
        return await billing.record_settlement_detail(
            ref=ref, user_id=principal.user_id, detail=detail
        )

    async def settle(
        self, *, ref: str, principal: Principal, cost_micro: int, bill_micro: int, pay_tier: PayTier
    ) -> int:
        # NoBilling is not SettleRejected: a kind that is switched off may be switched on
        # again, so the row stays USAGE_KNOWN and is retried.
        return await self._require(principal).settle(
            ref=ref,
            principal=principal,
            cost_micro=cost_micro,
            bill_micro=bill_micro,
            pay_tier=pay_tier,
        )


def one_billing(billing: Billing, kinds: tuple[PrincipalKind, ...] | None = None) -> BillingByKind:
    """``BillingByKind`` with one billing for the given kinds (default: Supabase sessions
    and API keys)."""
    served = kinds or (PrincipalKind.SUPABASE, PrincipalKind.API_KEY)
    return BillingByKind(lambda kind: billing if kind in served else None)


# --------------------------------------------------------------------------- process state


@dataclass
class Stats:
    """Counters for ``/health``. Integers; display only; reset on restart."""

    queries: int = 0
    spend_pico: int = 0
    _day: str = ""
    _free_today_pico: int = 0
    # Things an operator must see: model echo mismatches, answers sold below cost (count and
    # picodollars short). Name -> integer; `<name>_pico` holds an amount.
    anomalies: dict[str, int] = field(default_factory=dict)

    def note(self, name: str, amount_pico: int | None = None) -> None:
        self.anomalies[name] = self.anomalies.get(name, 0) + 1
        if amount_pico is not None:
            key = name + "_pico"
            self.anomalies[key] = self.anomalies.get(key, 0) + int(amount_pico)

    @staticmethod
    def _today() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%d")

    def add(self, cost_pico: int, pay_tier: PayTier) -> None:
        self.queries += 1
        self.spend_pico += cost_pico
        day = self._today()
        if day != self._day:
            self._day, self._free_today_pico = day, 0
        if pay_tier is PayTier.FREE:
            self._free_today_pico += cost_pico

    def free_spent_today_pico(self) -> int:
        return self._free_today_pico if self._day == self._today() else 0


@dataclass
class Gateway:
    config: GatewayConfig
    authenticator: Any  # auth.Authenticator: resolve_headers(headers) -> Principal | None
    billing: BillingByKind
    picker: Picker
    catalog: Catalog
    suppliers: Mapping[str, Supplier]
    selector: Selector
    health: Any  # selection.HealthRegistry
    journal: Any  # ledger.LedgerJournal
    settler: Any  # ledger.Settler
    reconciler: Any  # ledger.Reconciler
    pricing: PricingConfig = field(default_factory=PricingConfig)
    jobs: JobRunner | None = None
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    miners: Any = None  # suppliers.miner_relay.MinerRelaySupplier when miner supply is on
    # Whether every route bills under the official-price cap (2026-12-05): ``serve`` refuses
    # to start otherwise unless FUGAL_GATEWAY_ALLOW_UNCAPPED=1, and then sets it False; the
    # public /health says it (``price_cap``). None: not checked (a gateway built in a test):
    # /health computes it from the pricing and the catalog.
    price_cap: bool | None = None
    # Stake credits and gamma payments (handlers/credits.py): None while every credit
    # feature is off, and the application is then exactly the stage 1 one.
    credits: Any = None
    # The refreshed prices (pricefeed.PriceBook) when FUGAL_GATEWAY_PRICES is set; its
    # problems (a held price, a source that cannot be read) are shown in /health.
    prices: Any = None
    # The supplier watch (suppliers/watch.py) when FUGAL_GATEWAY_SUPPLIER_WATCH_S is on:
    # out suppliers leave the price feed, its public states go in /v1/prices, its
    # sentences in /health problems.
    watch: Any = None
    # Measured prices (measured.py) when FUGAL_GATEWAY_MEASURED_S is on: each model's
    # figure goes in /v1/prices as "measured", only above its thresholds.
    measured: Any = None
    # Typical prices (typical.py) when FUGAL_GATEWAY_TYPICAL_S is on: a supplier's measured
    # typical charge per model, the feed's price with price_basis "measured".
    typical: Any = None
    # The public served totals (served.py) when FUGAL_GATEWAY_SERVED_S is on: /health served.
    served: Any = None
    # The public uptime per model (uptime.py) when FUGAL_GATEWAY_UPTIME_S is on: each
    # model's figure goes in /v1/prices as "uptime", only above its sample threshold.
    uptime: Any = None
    # The aggregator's zero-retention routes kept checked (suppliers/zdr_watch.ZdrWatch),
    # None while FUGAL_GATEWAY_ZDR_WATCH_S is 0.
    zdr_watch: Any = None
    # The one exposure component every answer passes through (billing.exposure). Built
    # from the configuration when not given. It also decides miner supply per request: a
    # miner route is used only by a request whose plan holds a worst-case reservation at
    # the miner's retail bill (handlers.answer.drop_unreserved_miners).
    exposure: Exposure | None = None
    # Requests in flight across the gateway, refused past FUGAL_GATEWAY_MAX_IN_FLIGHT
    # (handlers/admission.py). Built from the configuration when not given.
    admission: Admission | None = None
    # The sealed gateway's serving parts (sealed_serving.SealedServing: /live, /ledger,
    # the operator view, the head reload); None unless one of them is configured.
    sealed: Any = None
    # The daily subsidy allowance for subsidized routes (``billing.subsidy``; 2026-12-15).
    # Built from the configuration and the journal when not given; the selector must be
    # given the same object (``cli.make_selector``), or it offers no subsidized route.
    subsidy: Any = None
    # The public tokenomics feed file (handlers/tokenomics.py ``FeedFile``) when
    # FUGAL_GATEWAY_TOKENOMICS_FEED is on; None: GET /v1/tokenomics/live answers 404.
    tokenomics: Any = None
    # The demand fee's ``u`` (tokenomics v8, rule 2; credits/demand.py ``DemandFile``) when
    # FUGAL_GATEWAY_DEMAND_FEE is on; None: the switch is off and every price is the
    # fee-free one (``demand_u_ppb`` answers None, the journal records NULL).
    demand: Any = None

    def __post_init__(self) -> None:
        cfg = self.config
        if cfg.open_deadline_s <= cfg.grace_s + 2 * LIFETIME_MARGIN_S:
            raise ValueError("open_deadline_s must exceed grace_s by more than a minute")
        # A journal row left OPEN past its deadline is abandoned, and usage arriving after
        # that is not billed. So one supplier call may run this long and no longer; it is
        # then cut off as if the buyer had left (drain for grace_s, then the accounts).
        self.attempt_cap_s = cfg.open_deadline_s - cfg.grace_s - LIFETIME_MARGIN_S
        from fugal_gateway.handlers.sticky import StickyPicks

        # fugal/auto: a conversation's later turns reuse its first pick (handlers/sticky.py).
        self.sticky = StickyPicks(
            float(getattr(cfg, "sticky_pick_s", 0.0) or 0.0),
            int(getattr(cfg, "sticky_pick_max", 20_000) or 20_000),
        )
        self.picks = PickRunner(
            workers=cfg.pick_workers,
            timeout_s=cfg.pick_timeout_s,
            wait_s=cfg.pick_wait_s,
            max_waiting=cfg.pick_queue,
            max_route_waiting=cfg.route_queue,
            seconds_per_token=cfg.router_s_per_token,
            fixed_s=cfg.router_pass_fixed_s,
            bytes_per_token=cfg.router_bytes_per_token,
        )
        # Answers per minute per account: its own limit is passed per request (it depends
        # on the account: handlers.answer.answers_per_min); the limiter's own is the
        # largest, checked before the account is read.
        self.user_limiter = RateLimiter(cfg.answers_per_min_ceiling)
        self.route_limiter = RateLimiter(cfg.route_rate_limit_per_min)
        # The public /health: per address, and one journal reading shared by every caller
        # for a second or two (handlers.info.JournalHealth).
        self.health_limiter = RateLimiter(info.HEALTH_PER_ADDRESS_PER_MIN)
        self.journal_health = info.JournalHealth()
        # Per worker and model: reported input against the gateway's estimate (diagnostic).
        self.input_ratios = InputRatios(self.journal)
        # /v1/route in router time: a long query costs its estimated pass, per address.
        # Per address (shared by many people behind one NAT): an oversize charge is
        # remembered for one window at most.
        self.route_budget = CostLimiter(cfg.route_router_s_per_min, cap_hold=True)
        # fugal/auto picks in router time, per account (and per address for free-tier and
        # never-bought accounts): handlers.limits.RouterShare.
        self.router_share = RouterShare(cfg.router_s_per_min, cfg.router_s_per_min_new)
        # Ahead of authentication: an address with this many failed credential checks in a
        # minute is refused without asking Supabase again.
        self.auth_fail_limiter = RateLimiter(cfg.auth_fails_per_min)
        self.trusted_proxies = TrustedProxies(cfg.trusted_proxies)
        if self.exposure is None:
            self.exposure = Exposure(
                ExposureLimits(
                    free_max_running=cfg.max_running_free,
                    paid_max_running=cfg.max_running_paid,
                    unauth_max_running_per_ip=cfg.max_running_unauth,
                    free_max_tokens=cfg.free_max_tokens,
                    unpurchased_max_running=cfg.max_running_unpurchased,
                )
            )
        if self.admission is None:
            self.admission = Admission(
                cfg.max_in_flight, body_read_s=cfg.body_read_s, send_stall_s=cfg.send_stall_s
            )
        self.stats = Stats()
        if self.subsidy is None:
            from fugal_gateway.billing.subsidy import SubsidyBudget

            self.subsidy = SubsidyBudget(
                int(getattr(cfg, "subsidy_daily_pico", 0) or 0), journal=self.journal
            )
        elif getattr(self.subsidy, "journal", None) is None and callable(
            getattr(self.subsidy, "attach", None)
        ):
            self.subsidy.attach(self.journal)
        # What the house absorbed for never-bought accounts (cost above their bills): per account
        # (loaded from the journal on first sight, so the brake survives restarts) and the
        # recent amounts for the operator /health window (review of ba2fb42).
        self._absorbed: dict[str, int] = {}
        self._absorbed_recent: deque[tuple[float, int]] = deque(maxlen=100_000)
        # The top pick's score over recent previews (handlers.info.score_problems).
        self.score_spread = ScoreSpread()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._unsettled_taken_over = False
        self._pick_takes_temperature = _accepts(self.picker.pick, "temperature")
        self._open_takes_deadline = _accepts(self.journal.open, "deadline_s")
        self._open_takes_demand = _accepts(self.journal.open, "demand_u_ppb")

    # ---- thin adapters over the packages

    def pick(
        self,
        query: str,
        *,
        max_tokens: int | None,
        client_system: str | None,
        temperature: float | None = None,
    ) -> RouterPick:
        """``Picker.pick``. Blocking: call it through ``self.picks``. ``CorePicker`` takes
        the caller's temperature as an extension to the frozen protocol (it keeps it for a
        legacy head and drops it for a subnet entry); a picker without it is not given one.
        """
        if self._pick_takes_temperature:
            return self.picker.pick(  # type: ignore[call-arg]
                query, max_tokens=max_tokens, client_system=client_system, temperature=temperature
            )
        return self.picker.pick(query, max_tokens=max_tokens, client_system=client_system)

    def _head_id(self) -> str | None:
        """The served head's sha256 (a sticky pick is never reused across heads)."""
        try:
            ident = getattr(self.picker, "identity", None) or {}
            sha = ident.get("head_sha256") if isinstance(ident, Mapping) else None
        except Exception:
            return None
        return sha if isinstance(sha, str) else None

    def sticky_pick(
        self,
        key: str | None,
        *,
        max_tokens: int | None,
        client_system: str | None,
        temperature: float | None = None,
    ) -> RouterPick | None:
        """This conversation's first pick, rebuilt for this turn with no forward pass
        (``CorePicker.repick``), or None: off, a new conversation, expired, another head,
        or a picker that cannot rebuild a call (handlers/sticky.py)."""
        if not self.sticky.enabled or not key:
            return None
        repick = getattr(self.picker, "repick", None)
        if not callable(repick):
            return None
        first = self.sticky.get(key, self._head_id())
        if first is None:
            return None
        try:
            return repick(
                first, max_tokens=max_tokens, client_system=client_system, temperature=temperature
            )
        except Exception as e:  # the entry is gone or its call cannot be built: pick fresh
            log.warning("sticky pick not reused (%s)", type(e).__name__)
            return None

    def remember_pick(self, key: str | None, pick: RouterPick) -> None:
        """Keep a fresh pick as its conversation's pick (a no-op when off)."""
        self.sticky.put(key, self._head_id(), pick)

    def entry_retail(self, pick: RouterPick) -> PriceRow | None:
        """The picked entry's menu price as a catalog price row (``menu/<entry id>``), or
        None when the router has no integer menu price for it (a pre-menu head)."""
        # By pick when the picker can (CorePicker.pinned_price): after an in-process head
        # reload a pick is capped from the menu that made it (head_reload.py).
        by_pick = getattr(self.picker, "pinned_price", None)
        entry_price = getattr(self.picker, "entry_price", None)
        if not callable(by_pick) and not callable(entry_price):
            return None
        try:
            row = by_pick(pick) if callable(by_pick) else entry_price(pick.entry_id)
            if row is None:
                return None
            return menu_entry_row(pick.entry_id, row.in_pico, row.out_pico)
        except (PriceRowError, ValueError, AttributeError, TypeError):
            return None

    def router_cap(self, pick: RouterPick, when: Any = None) -> PriceRow | None:
        """The official-price cap for a router answer (2026-12-05): the catalog's retail
        row for the picked model, in force at ``when`` (``billing.pricing.router_cap``),
        combined per class with the entry's menu price, the lower rate winning. None only
        when neither exists (such a pick cannot be reserved, so it is never served)."""
        import datetime as dt

        from fugal_gateway.billing.pricing import router_cap

        model = str(pick.request_fields.get("model") or "")
        product = self.catalog.products.get(model) if model else None
        retail = getattr(product, "retail", None)
        if retail is None and model:
            # A menu model that is not a named product: its official row, if the catalog
            # carries one (``official_rows``, 2026-12-06).
            retail = (getattr(self.catalog, "official_rows", None) or {}).get(model)
        when = when or dt.datetime.now(dt.UTC)
        return router_cap(
            self.entry_retail(pick),
            None if retail is None else retail.in_force(when),
            pick.entry_id,
        )

    def vetted_pick_ok(self, pick: RouterPick, route: SupplierRoute) -> bool:
        """Whether a vetted supplier's ``route`` may serve ``pick`` (the selector's
        ``vetted_pick_ok``). A selector that cannot say grants nothing."""
        check = getattr(self.selector, "vetted_pick_ok", None)
        if not callable(check):
            return False
        try:
            return bool(check(pick, route))
        except Exception as e:
            log.error("vetted pick check failed (%s)", type(e).__name__)
            return False

    def parity_record_for(self, pick: RouterPick, route: SupplierRoute) -> ParityRecord | None:
        """The passing, verified parity record that lets ``route`` serve ``pick``, or None.
        A selector that cannot say grants nothing."""
        lookup = getattr(self.selector, "parity_record_for", None)
        if not callable(lookup):
            return None
        try:
            return lookup(pick, route)
        except Exception as e:
            log.error("parity lookup failed (%s)", type(e).__name__)
            return None

    def journal_open(self, row: JournalOpen, *, demand_u_ppb: int | None = None) -> None:
        """``Journal.open`` with this gateway's OPEN deadline. Blocking (one fsync).
        ``demand_u_ppb``: the demand fee's ``u`` the request was admitted with, recorded on
        the row (``SqliteJournal.open``); None (the fee switch off) records nothing."""
        extra: dict[str, Any] = {}
        if self._open_takes_deadline:
            extra["deadline_s"] = self.config.open_deadline_s
        if demand_u_ppb is not None and self._open_takes_demand:
            extra["demand_u_ppb"] = demand_u_ppb
        self.journal.open(row, **extra)

    def demand_u_ppb(self) -> int | None:
        """The demand fee's ``u`` right now, in parts per billion, to freeze on a request
        being admitted (``handlers.answer``) or to show (``/v1/prices``): None while the fee
        switch is off; 0 when it is on but no usable value is held (no file, unreadable, or
        older than its limit: ``DemandFile``, reported in /health). Never raises."""
        source = self.demand
        if source is None:
            return None
        try:
            return int(source.u_ppb())
        except Exception as e:  # noqa: BLE001 - no fee rather than no answer
            log.error("demand fee: u could not be read (%s); 0 is used", type(e).__name__)
            return 0

    @staticmethod
    def new_id() -> str:
        return str(ULID())

    async def sync_unsettled(self) -> int:
        """Keep the exposure's unsettled rows in step with the journal (a periodic job,
        ``exposure-unsettled``). The first pass takes over the journal's USAGE_KNOWN rows
        (after a restart they still count against their accounts until billing confirms
        them); every pass lets go of rows that are no longer USAGE_KNOWN (settled by this
        process's reconciler or the control process's, or refused for good). Returns how
        many it let go."""
        exposure = self.exposure
        assert exposure is not None
        journal: Any = self.journal
        if not self._unsettled_taken_over and callable(getattr(journal, "unsettled", None)):
            self._unsettled_taken_over = True
            for r in await asyncio.to_thread(journal.unsettled, 0.0):
                free = r["pay_tier"] == PayTier.FREE.value
                pico = r["cost_pico"] if free else r["bill_pico"]
                exposure.note_unsettled(
                    r["request_id"], r["principal_id"], int(pico or 0), free=free
                )
        ids = exposure.unsettled_ids()
        if not ids:
            return 0

        def states() -> dict[str, Any]:
            return {rid: (journal.get(rid) or {}).get("state") for rid in ids}

        done = 0
        for rid, state in (await asyncio.to_thread(states)).items():
            if state != JournalState.USAGE_KNOWN.value:
                exposure.settled(rid)
                done += 1
        return done

    # ---- tasks

    def track(self, task: asyncio.Task[Any]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Run something that must not hold up an answer (and must not fail one)."""

        async def quietly() -> None:
            try:
                await coro
            except Exception as e:
                log.warning("background task failed (%s)", type(e).__name__)

        self.track(asyncio.create_task(quietly()))

    @property
    def in_flight(self) -> int:
        return len(self._tasks)

    async def drain(self, timeout_s: float | None = None) -> bool:
        """Wait for requests still being served and for their settlements. True if
        everything finished. Whatever did not is in the journal for the reconciler."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while self._tasks:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return False
            _, pending = await asyncio.wait(set(self._tasks), timeout=left)
            if pending:
                return False
        left = None if deadline is None else max(0.0, deadline - time.monotonic())
        return bool(await self.settler.drain(left))

    async def aclose(self) -> None:
        for close in reversed(self.closers):
            with contextlib.suppress(Exception):
                await close()

    # ---- the request log

    def address_key(self, request: Request) -> str:
        """The key a caller's address is limited under (``limits.address_key``: an IPv6
        address by its /64)."""
        return address_key(client_ip(request, self.trusted_proxies))

    def client_ip(self, request: Request) -> str:
        """The caller's address, believing ``X-Forwarded-For`` only from a trusted proxy
        (``FUGAL_GATEWAY_TRUSTED_PROXIES``)."""
        return client_ip(request, self.trusted_proxies)

    def new_record(self, shape: str, request: Request) -> dict[str, Any]:
        return {
            "request_id": self.new_id(),
            "shape": shape,
            "ip": self.client_ip(request),
            "_started": time.monotonic(),
        }

    def note_spend(self, cost_pico: int, pay_tier: PayTier) -> None:
        self.stats.add(cost_pico, pay_tier)

    async def absorbed_total(self, account: str) -> int | None:
        """What the house has absorbed for this never-bought account, in picodollars: the
        journal's record on first sight (``absorbed``), then kept here. None when the
        journal cannot be read: never taken as zero (review of b6625cb; the caller refuses
        the request, 503, and the next one reads again)."""
        if account not in self._absorbed:
            read = getattr(self.journal, "absorbed_total", None)
            total = 0
            if callable(read):
                try:
                    total = int(await asyncio.to_thread(read, account))
                except Exception as e:
                    log.error("absorbed total unreadable (%s)", type(e).__name__)
                    return None
            self._absorbed.setdefault(account, total)
        return self._absorbed[account]

    async def note_absorbed(
        self, request_id: str, account: str, pico: int, *, full_pico: int | None = None
    ) -> None:
        """Record what the house absorbed for one request. ``pico``: the amount the
        account's brake counts (2026-12-06: above the tolerance, on an outcome the buyer can
        cause), durable in the journal and added to the account's running total.
        ``full_pico`` (default ``pico``): everything absorbed, for the operator /health
        window."""
        full = int(pico if full_pico is None else full_pico)
        if pico > 0:
            write = getattr(self.journal, "note_absorbed", None)
            if callable(write):
                try:
                    await asyncio.to_thread(write, request_id, account, pico)
                except Exception as e:
                    log.error("absorbed amount not recorded (%s)", type(e).__name__)
            if account in self._absorbed:
                self._absorbed[account] += int(pico)
        if full > 0:
            self._absorbed_recent.append((time.monotonic(), full))

    async def subsidy_reserve(self, request_id: str, pico: int) -> bool:
        """Hold ``pico`` of today's subsidy allowance for a request (``billing.subsidy``):
        today's spend is read from the journal first when this process has not read it yet
        (off the loop). False: it does not fit, or the spend is unknown."""
        budget = self.subsidy
        if budget is None:
            return False
        if not budget.loaded:
            await asyncio.to_thread(budget.load)
        return bool(budget.reserve(request_id, pico))

    async def note_subsidy(self, journal_id: str, route_id: str, pico: int) -> None:
        """Record what the house paid above the charge on a subsidized route for one
        attempt: durable in the journal, added to today's spend, counted for /health."""
        if pico <= 0:
            return
        write = getattr(self.journal, "note_subsidy", None)
        if callable(write):
            try:
                await asyncio.to_thread(write, journal_id, route_id, pico)
            except Exception as e:
                log.error("subsidy amount not recorded (%s)", type(e).__name__)
        if self.subsidy is not None:
            self.subsidy.record(pico)

    def absorbed_in_window(self, window_s: float) -> int:
        """Picodollars absorbed in the last ``window_s`` seconds (this process)."""
        since = time.monotonic() - window_s
        return sum(p for t, p in self._absorbed_recent if t >= since)

    def note_anomaly(self, name: str, amount_pico: int | None = None) -> None:
        """Count something an operator must see in ``/health`` (``budget.anomalies``)."""
        self.stats.note(name, amount_pico)

    def finish_record(self, rec: dict[str, Any]) -> None:
        """Emit the request's one log line. A second call for the same record is ignored."""
        if rec.get("_logged"):
            return
        rec["_logged"] = True
        rec["total_ms"] = int((time.monotonic() - rec["_started"]) * 1000)
        line = {k: v for k, v in rec.items() if not k.startswith("_") and v is not None}
        request_log.info("request %s", json.dumps(line, sort_keys=True, default=str))


def _accepts(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is p.VAR_KEYWORD for p in params.values())


# --------------------------------------------------------------------------- the ASGI app

Handler = Callable[[Gateway, Request], Awaitable[Response]]


async def _chat(gw: Gateway, request: Request) -> Response:
    return await answer_handlers.answer(gw, request, anthropic=False)


async def _messages(gw: Gateway, request: Request) -> Response:
    return await answer_handlers.answer(gw, request, anthropic=True)


async def _responses(gw: Gateway, request: Request) -> Response:
    return await answer_handlers.answer(gw, request, anthropic=False, responses=True)


async def _parity_chat(gw: Gateway, request: Request) -> Response:
    # Operator-only (the parity tool's miner arm). Without a parity call token configured
    # the path does not exist: the very answer an unknown POST path gets.
    if not gw.config.parity_call_token_sha256:
        return error_response(404, MSG_UNKNOWN_POST, "not_found_error")
    return await answer_handlers.answer(gw, request, anthropic=False, parity_call=True)


GET_ROUTES: Mapping[str, Handler] = {
    "/health": info.health,
    "/v1/models": info.models,
    "/v1/prices": info.prices,
    "/v1/me": info.me,
    "/v1/key": info.key,
    "/v1/auth/me": info.auth_me,
    "/v1/tokenomics/live": tokenomics_handlers.live,
}
POST_ROUTES: Mapping[str, Handler] = {
    "/v1/route": info.route,
    "/route": info.route,
    "/v1/chat/completions": _chat,
    "/chat/completions": _chat,
    "/v1/messages": _messages,
    "/v1/parity/chat/completions": _parity_chat,
    "/messages": _messages,
    "/v1/responses": _responses,
    "/responses": _responses,
    "/v1/auth/google": info.auth_retired,
    "/v1/auth/logout": info.auth_retired,
}


def _not_found() -> Response:
    return error_response(404, MSG_NOT_FOUND, "not_found_error")


def build_app(gw: Gateway, *, run_jobs: bool = True) -> Callable[..., Awaitable[None]]:
    """The gateway as an ASGI app, wrapped in the Host check and CORS defences.

    On start-up the gateway's periodic jobs (the reconciler, when ``gw.jobs`` has it) are
    started; on shutdown requests in flight are drained, the jobs stopped and the parts
    closed. ``run_jobs=False`` leaves the jobs alone (tests drive the reconciler by hand).
    """

    async def dispatch(request: Request) -> Response:
        path = request.url.path.rstrip("/") or "/"
        table = GET_ROUTES if request.method in ("GET", "HEAD") else POST_ROUTES
        handler = table.get(path)
        if handler is None and gw.credits is not None:  # credit routes, only when enabled
            handler = gw.credits.route(request.method, path)
        if (
            handler is None
            and gw.sealed is not None
            and (
                request.method in ("GET", "HEAD")
                or (request.method == "POST" and path.startswith("/ops/v1/"))
            )
        ):
            # /live, /ledger and the operator view, only when configured (sealed_serving.py).
            try:
                served = await gw.sealed.route(gw, request, path, _not_found)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error("%s %s failed (%s)", request.method, path, type(e).__name__)
                return error_response(500, "internal error", "service_error")
            if served is not None:
                return served
        if handler is None:
            message = MSG_UNKNOWN_POST if request.method == "POST" else MSG_NOT_FOUND
            return error_response(404, message, "not_found_error")
        try:
            return await handler(gw, request)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never str(e): it can quote a header or a body
            log.error("%s %s failed (%s)", request.method, path, type(e).__name__)
            return error_response(500, "internal error", "service_error")

    async def http_error(request: Request, exc: Exception) -> Response:
        status = exc.status_code if isinstance(exc, HTTPException) else 500
        message = "method not allowed" if status == 405 else MSG_NOT_FOUND
        if status >= 500:
            message = "internal error"
        return error_response(status, message, "not_found_error" if status == 404 else None)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        for sentence in info.cancel_problems(gw):  # a mistyped or ineffective cancel list
            log.warning("%s", sentence)
        if run_jobs and gw.jobs is not None:
            gw.jobs.start()
        try:
            yield
        finally:
            drained = await gw.drain(gw.config.drain_timeout_s)
            if not drained:
                log.warning(
                    "shutdown: %d task(s) still running; the journal has them", gw.in_flight
                )
            if run_jobs and gw.jobs is not None:
                await gw.jobs.stop()
            await gw.aclose()

    inner = Starlette(
        routes=[
            Route("/", dispatch, methods=["GET", "POST"]),
            Route("/{path:path}", dispatch, methods=["GET", "POST"]),
        ],
        exception_handlers={HTTPException: http_error},
        lifespan=lifespan,
    )
    inner.state.gateway = gw
    # Inside the browser defences: a request for a Host that is not ours is refused before
    # it counts, and the cap's 503 carries the CORS headers a page needs to read it.
    assert gw.admission is not None
    app = browser_defences(
        admission_gate(inner, gw.admission),
        cors_origins=gw.config.cors_origins,
        allow_hosts=gw.config.allow_hosts,
        loopback_bind=gw.config.host in LOOPBACK,
    )
    if gw.credits is not None:  # credits: the service document is readable from any origin
        app = wallet_handlers.open_cors(app)
    return app
