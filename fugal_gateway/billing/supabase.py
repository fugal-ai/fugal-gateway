# Ported from the Fugal production server (openfugu-core `openfugu/fugu2.py`, Apache-2.0):
# `_sb_rest`, `ledger_account`, `ledger_platform`, `ledger_touch_key`, `openrouter_balance`,
# `allowance()` and `budget_health()`, rewritten as async httpx code with integer money.
"""The Supabase side of billing: config, the PostgREST client, and ``SupabaseBilling``,
which implements the frozen ``Billing`` protocol.

Everything here talks to PostgREST with the SERVICE ROLE key, which bypasses row-level
security and can move every user's money. It is read from the environment, held in a
``repr=False`` field, never logged and never put in an exception message.

Differences from the old server, on purpose:

- money is integer pico/microdollars end to end; dollar config is parsed from text;
- ``settle`` raises on any failure so the caller's journal can retry (the old
  ``ledger_spend`` failure was logged and dropped);
- a failed read of the platform-wide spend closes the FREE tier for that call instead of
  leaving it open (fail closed); paid credit is unaffected;
- no in-memory meter and no Google cookie sessions.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from fugal_gateway.contracts.money import (
    json_number_to_pico,
    micro_to_pico,
    pico_to_usd_text,
    usd_text_to_pico,
)
from fugal_gateway.contracts.types import (
    SETTLE_REF_PREFIX,
    Allowance,
    PayTier,
    Principal,
    SettleRejected,
)

from .allowance import (
    AccountState,
    FreeTierLimits,
    LedgerReadings,
    PlatformSpend,
    SettleOutcome,
    StakeSettle,
    decide,
    monthly_ceiling_reached,
    with_readings,
    within_free_daily,
)

log = logging.getLogger(__name__)

OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/auth/key"


# --------------------------------------------------------------------------- errors


PERMANENT_SETTLE_STATUSES = frozenset({400, 409, 422})


class StakeDisabled(NotImplementedError):
    """A stake-tier settlement reached a ``SupabaseBilling`` built without the stake
    pilot (``stake=False``). A configuration error, not a refusal: it is NOT
    ``SettleRejected``, so the journal keeps the row and retries once the pilot is on."""


class LedgerError(RuntimeError):
    """Supabase could not be read or written. The message names the method, the path
    (never the query string) and the HTTP status or exception class; it never carries a
    header, a key, a token or a body."""

    def __init__(
        self, message: str, *, status: int | None = None, detail: str | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        # A short machine code the database put in the error's DETAIL field, such as
        # ``insufficient_allowance``. Only a lower-case token is ever kept (see
        # ``_error_detail``), so free text from a response can never ride along.
        self.detail = detail

    @property
    def not_applied(self) -> bool:
        """True when the call certainly changed nothing in the ledger: PostgREST refused it
        with a 4xx (a raised function rolls its transaction back; 408 excepted, a proxy
        may send it after forwarding), or the connection was never made. A 5xx, a timeout
        or a lost answer may have been applied (the settler then records the collection
        conservatively)."""
        if isinstance(self.status, int):
            return 400 <= self.status < 500 and self.status != 408
        return isinstance(
            self.__cause__, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout
        )


_DETAIL_TOKEN = re.compile(r"^[a-z][a-z_]{0,39}$")


def _error_detail(content: bytes) -> str | None:
    """The ``details`` field of a PostgREST error body, if it is a plain code token."""
    try:
        body = json.loads(content)
    except ValueError:
        return None
    d = body.get("details") if isinstance(body, Mapping) else None
    return d if isinstance(d, str) and _DETAIL_TOKEN.match(d) else None


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class SupabaseConfig:
    """Billing and auth settings, read from the same environment variables the old server
    used. Dollar amounts are held as integer picodollars."""

    url: str = ""
    anon_key: str = field(default="", repr=False)
    service_key: str = field(default="", repr=False)
    free_daily_reqs: int = 20
    free_daily_pico: int = usd_text_to_pico("0.05")
    free_monthly_pico: int = usd_text_to_pico("50")  # 0 disables the monthly ceiling
    platform_cache_s: float = 60.0  # a duration, not money
    timeout_s: float = 10.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SupabaseConfig:
        e = os.environ if env is None else env

        def text(name: str, default: str) -> str:
            v = (e.get(name) or "").strip()
            return v if v else default

        return cls(
            url=text("FUGAL_SUPABASE_URL", "").rstrip("/"),
            anon_key=text("FUGAL_SUPABASE_ANON_KEY", ""),
            service_key=text("FUGAL_SUPABASE_SERVICE_KEY", ""),
            free_daily_reqs=int(text("FUGAL_FREE_DAILY_REQS", "20")),
            free_daily_pico=usd_text_to_pico(text("FUGAL_FREE_DAILY_USD", "0.05")),
            free_monthly_pico=usd_text_to_pico(text("FUGAL_FREE_MONTHLY_USD", "50")),
            platform_cache_s=float(text("FUGAL_PLATFORM_CACHE_S", "60")),
        )

    @property
    def auth_enabled(self) -> bool:
        """Supabase access tokens can be verified (URL and anon key set)."""
        return bool(self.url and self.anon_key)

    @property
    def ledger_enabled(self) -> bool:
        """The ledger and API keys are available (URL and service key set)."""
        return bool(self.url and self.service_key)

    @property
    def limits(self) -> FreeTierLimits:
        return FreeTierLimits(
            daily_reqs=self.free_daily_reqs,
            daily_pico=self.free_daily_pico,
            monthly_pico=self.free_monthly_pico,
        )


# --------------------------------------------------------------------------- PostgREST


class SupabaseRest:
    """One PostgREST call as service_role (the old ``_sb_rest``). Returns parsed JSON, or
    None for an empty body. Raises ``LedgerError`` on a transport error, a timeout, a
    non-2xx status or a body that is not JSON."""

    def __init__(self, client: httpx.AsyncClient, config: SupabaseConfig) -> None:
        if not config.ledger_enabled:
            raise ValueError("Supabase ledger needs FUGAL_SUPABASE_URL and the service key")
        self._client = client
        self._base = config.url.rstrip("/") + "/rest/v1"
        self._key = config.service_key
        self._timeout = config.timeout_s
        # Whether account_state's last row carried ``purchased_ever`` (None: no row read
        # yet). False is a /health problem (``SupabaseBilling.problems``).
        self.purchased_column: bool | None = None

    async def call(
        self,
        path: str,
        method: str = "GET",
        payload: Any = None,
        params: Mapping[str, str] | None = None,
    ) -> Any:
        headers = {
            "apikey": self._key,
            "Authorization": "Bearer " + self._key,
            "Accept": "application/json",
        }
        try:
            r = await self._client.request(
                method,
                self._base + path,
                params=params,
                json=payload,
                headers=headers,
                timeout=self._timeout,
            )
        except httpx.HTTPError as e:
            raise LedgerError(f"supabase {method} {path}: {type(e).__name__}") from e
        if not 200 <= r.status_code < 300:
            raise LedgerError(
                f"supabase {method} {path}: HTTP {r.status_code}",
                status=r.status_code,
                detail=_error_detail(r.content),
            )
        if not r.content:
            return None
        try:
            return json.loads(r.content)
        except ValueError as e:
            raise LedgerError(f"supabase {method} {path}: body is not JSON") from e


def _int(v: Any, what: str) -> int:
    """A bigint from PostgREST: a JSON integer, or digit text. Never a float or a bool."""
    if isinstance(v, bool):
        raise LedgerError(f"{what}: expected an integer")
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.lstrip("-").isdigit():
        return int(v)
    raise LedgerError(f"{what}: expected an integer")


def _first_row(rows: Any) -> Mapping[str, Any] | None:
    if not rows:
        return None
    row = rows[0] if isinstance(rows, list) else rows
    if not isinstance(row, Mapping):
        raise LedgerError("unexpected row shape from supabase")
    return row


_purchased_column_missing_logged = False

# The /health problem while account_state returns no purchased_ever (operator view only).
PROBLEM_NO_PURCHASED_COLUMN = (
    "The web database's account_state returns no purchased_ever column: every account is "
    "treated as one that has never bought credit (4 answers running, reserved at the worst "
    "case, 60 answers a minute). Apply the web schema that adds the column (the operator runbook "
    "8.8: schema first, then this gateway build)."
)


def _purchased_ever(row: Mapping[str, Any]) -> bool | None:
    """``account_state.purchased_ever`` (fugal-web 2026-12-04, starter credit). True only
    for a JSON ``true``; any other value present (false, null, a string) reads False.
    Absent (a database older than the column) is None, unknown: since 2026-12-05 it takes
    the side that is safe for money everywhere (never purchased: the strict reservation
    and running cap; no paying customer in the measured prices or the rejection holds). A
    missing column is logged once as an error and is a /health problem while it lasts."""
    global _purchased_column_missing_logged
    if "purchased_ever" not in row:
        if not _purchased_column_missing_logged:
            _purchased_column_missing_logged = True
            log.error(
                "account_state returns no purchased_ever (a web database before the starter "
                "credit): every account is held to the never-bought limits until it does"
            )
        return None
    return row.get("purchased_ever") is True


async def ledger_account(rest: SupabaseRest, user_id: str) -> AccountState:
    """Balance and today's usage for one user (RPC ``account_state``), and whether the
    account ever bought credit (``purchased_ever``). A user with no profile row reads as
    all zeros (no credit, so it never pays), as in the old server."""
    row = _first_row(await rest.call("/rpc/account_state", "POST", {"p_user": user_id}))
    if row is None:
        return AccountState(credit_micro=0, requests_today=0, cost_micro_today=0)
    if hasattr(rest, "purchased_column"):
        rest.purchased_column = "purchased_ever" in row
    return AccountState(
        credit_micro=_int(row.get("credit_micro"), "credit_micro"),
        requests_today=_int(row.get("requests_today"), "requests_today"),
        cost_micro_today=_int(row.get("cost_micro_today"), "cost_micro_today"),
        purchased_ever=_purchased_ever(row),
    )


async def ledger_platform(rest: SupabaseRest) -> PlatformSpend:
    """Metered spend across ALL users (RPC ``platform_spend``)."""
    row = _first_row(await rest.call("/rpc/platform_spend", "POST", {}))
    if row is None:
        return PlatformSpend(cost_micro_today=0, cost_micro_month=0, requests_today=0)
    return PlatformSpend(
        cost_micro_today=_int(row.get("cost_micro_today"), "cost_micro_today"),
        cost_micro_month=_int(row.get("cost_micro_month"), "cost_micro_month"),
        requests_today=_int(row.get("requests_today"), "requests_today"),
    )


async def ledger_bill_today(rest: SupabaseRest, user_id: str) -> int:
    """What the user was CHARGED today, in microdollars (RPC ``account_bill_today``, from the
    site redesign's schema: ``usage_daily.bill_micro``). Raises ``LedgerError``."""
    out = await rest.call("/rpc/account_bill_today", "POST", {"p_user": user_id})
    if isinstance(out, list) and len(out) == 1:
        out = out[0]
    if isinstance(out, Mapping) and len(out) == 1:
        out = next(iter(out.values()))
    return _int(out, "account_bill_today")


async def ledger_touch_key(rest: SupabaseRest, key_id: str) -> bool:
    """Stamp ``api_keys.last_used_at``. Display bookkeeping, not money: a failure is logged
    as a warning and reported as False, and must not fail the user's request."""
    try:
        await rest.call(
            "/api_keys",
            "PATCH",
            {"last_used_at": datetime.now(UTC).isoformat()},
            params={"id": "eq." + key_id},
        )
    except LedgerError as e:
        log.warning("api key last_used_at stamp failed: %s", e)
        return False
    return True


@dataclass(frozen=True)
class SettleInfo:
    """What a settlement was for, for the buyer's usage records (``FUGAL_GATEWAY_SETTLE_DETAIL``):
    sent to ``settle_request`` as ``p_key_id``, ``p_model``, ``p_supplier``,
    ``p_supplier_class``, ``p_input_tokens``, ``p_output_tokens``. Built from the journal
    row (``ledger.settle.settle_info``), so a replay sends the same values. ``supplier`` is
    the public label (``labels.served_by``), never a supplier id or a hotkey. No amount:
    the money arguments are the settlement's own."""

    key_id: str | None
    model: str
    supplier: str | None
    supplier_class: str
    input_tokens: int
    output_tokens: int

    def params(self) -> dict[str, Any]:
        return {
            "p_key_id": self.key_id,
            "p_model": self.model,
            "p_supplier": self.supplier,
            "p_supplier_class": self.supplier_class,
            "p_input_tokens": self.input_tokens,
            "p_output_tokens": self.output_tokens,
        }


BAD_KEY = "bad_key"  # settle_request's DETAIL when p_key_id is not one of the user's keys


def _bad_key(e: LedgerError, info: SettleInfo | None) -> bool:
    return e.detail == BAD_KEY and info is not None and info.key_id is not None


async def settle_request(
    rest: SupabaseRest,
    *,
    ref: str,
    user_id: str,
    cost_micro: int,
    bill_micro: int,
    tier: str,
    info: SettleInfo | None = None,
) -> int:
    """RPC ``settle_request``: idempotent on ``p_ref``. Returns the balance in micro-USD
    (it can be slightly negative: see the accepted race in schema.sql). Raises on failure.
    ``info`` adds the detail parameters (the function must take them: lane A's optional
    parameters, all defaulting to null); None sends the five original ones only."""
    payload: dict[str, Any] = {
        "p_ref": ref,
        "p_user": user_id,
        "p_cost_micro": cost_micro,
        "p_bill_micro": bill_micro,
        "p_tier": tier,
    }
    if info is not None:
        payload.update(info.params())
    out = await rest.call("/rpc/settle_request", "POST", payload)
    if isinstance(out, list) and len(out) == 1:  # tolerate a one-row wrapping
        out = out[0]
    if isinstance(out, Mapping) and len(out) == 1:
        out = next(iter(out.values()))
    return _int(out, "settle_request balance")


async def openrouter_balance(client: httpx.AsyncClient, api_key: str | None) -> int | None:
    """Remaining OpenRouter credit in picodollars, or None if it cannot be determined.

    A supplier balance probe for /health: when OpenRouter's own key limit is hit, every
    paid answer fails. It is a free read (no inference). Never raises: None means unknown
    and is reported as null, never as a number. ``limit`` and ``usage`` are read from the
    response bytes, not through a float."""
    if not api_key:
        return None
    try:
        r = await client.get(
            OPENROUTER_KEY_URL, headers={"Authorization": "Bearer " + api_key}, timeout=10.0
        )
        if r.status_code != 200:
            return None
        limit = json_number_to_pico(r.content, "limit")
        if limit is None:  # unlimited key, or field absent: not knowable
            return None
        usage = json_number_to_pico(r.content, "usage") or 0
        return max(0, limit - usage)
    except Exception as e:  # noqa: BLE001 - a probe; any failure means "unknown"
        log.warning("openrouter balance probe failed: %s", type(e).__name__)
        return None


# --------------------------------------------------------------------------- display


def micro_display(micro: int) -> float:
    """A microdollar amount as a JSON number for display (6 places, exact). Nothing is
    computed from the result."""
    sign = -1 if micro < 0 else 1
    return sign * float(pico_to_usd_text(micro_to_pico(abs(micro)), 6))


def pico_display(pico: int) -> float:
    """A picodollar amount as a display number, truncated to 6 places."""
    return float(pico_to_usd_text(pico, 6))


# --------------------------------------------------------------------------- Billing


BalanceProbe = Callable[[], Awaitable[int | None]]


# How long the Usage detail waits before asking a database that did not have the function
# again (an older web schema answers 404).
DETAIL_PAUSE_S = 600.0


class SupabaseBilling:
    """``Billing`` over Supabase. ``allowance`` fails closed; ``settle`` raises on failure.

    ``clock`` is a monotonic seconds source (tests replace it). ``balance_probe`` is an
    optional coroutine returning the supplier balance in picodollars, for ``budget_health``;
    see ``openrouter_balance``."""

    OR_BALANCE_CACHE_S = 300.0

    def __init__(
        self,
        client: httpx.AsyncClient,
        config: SupabaseConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        balance_probe: BalanceProbe | None = None,
        stake: bool = False,
        settle_detail: bool = False,
        usage_detail: bool = False,
    ) -> None:
        self.config = config
        self.rest = SupabaseRest(client, config)
        self._clock = clock
        self._balance_probe = balance_probe
        self._platform: tuple[float, PlatformSpend, float] | None = None  # expiry, value, read
        self._balance: tuple[float, int | None] | None = None
        # The stake allowance pilot (``fugal_gateway.credits``). Off by default.
        self.stake = stake
        # FUGAL_GATEWAY_SETTLE_DETAIL: send ``SettleInfo`` with paid and free settlements.
        self.settle_detail_on = settle_detail
        # FUGAL_GATEWAY_USAGE_DETAIL: after a confirmed settlement, the request's detail for
        # the Usage page (``record_settlement_detail``). Off by default.
        self.usage_detail_on = usage_detail
        self._detail_off_until = 0.0  # an older web database: paused after its 404
        self._detail_warned = False
        # In-doubt stake settlements whose stored split could not be read back.
        self.stake_split_unread = 0

    def problems(self) -> list[str]:
        """Sentences for the operator's ``/health`` ``problems``: the web schema is older
        than this build (account_state returns no ``purchased_ever``)."""
        return [PROBLEM_NO_PURCHASED_COLUMN] if self.rest.purchased_column is False else []

    @property
    def takes_usage_detail(self) -> bool:
        """The settler sends the Usage page's detail only when this is true."""
        return self.usage_detail_on

    async def record_settlement_detail(
        self, *, ref: str, user_id: str, detail: Mapping[str, Any]
    ) -> bool | None:
        """RPC ``record_settlement_detail(p_ref, p_user, p_detail jsonb)``: the request's
        detail beside its settlement (``gateway_settlements.detail``, written once: the
        function updates only where it is null). True when written, False when it was there
        already (or the row is not the user's), None when not sent. A NON-money call: never
        raises. A database without the function (PostgREST 404: an older web schema) is
        logged once and not asked again for ``DETAIL_PAUSE_S``; any other failure is logged
        by class and dropped (the detail is best effort: the Usage page shows the row
        without it)."""
        if not self.usage_detail_on or self._clock() < self._detail_off_until:
            return None
        payload = {"p_ref": SETTLE_REF_PREFIX + ref, "p_user": user_id, "p_detail": dict(detail)}
        try:
            out = await self.rest.call("/rpc/record_settlement_detail", "POST", payload)
        except LedgerError as e:
            if e.status == 404:
                self._detail_off_until = self._clock() + DETAIL_PAUSE_S
                if not self._detail_warned:
                    self._detail_warned = True
                    log.warning(
                        "usage detail: the web database has no record_settlement_detail "
                        "(an older schema); not sent for %d s at a time",
                        int(DETAIL_PAUSE_S),
                    )
                return None
            log.warning("usage detail not recorded (%s)", e)
            return None
        except Exception as e:  # never in the way of anything
            log.warning("usage detail not recorded (%s)", type(e).__name__)
            return None
        if isinstance(out, list) and len(out) == 1:
            out = out[0]
        if isinstance(out, Mapping) and len(out) == 1:
            out = next(iter(out.values()))
        return out is True

    @property
    def takes_settle_info(self) -> bool:
        """The settler passes ``info`` to ``settle_detail`` only when this is true."""
        return self.settle_detail_on

    # ---------------------------------------------------------------- reads

    async def platform_state(self) -> PlatformSpend | None:
        """Aggregate spend, cached ``platform_cache_s``. None if unreachable. Only a
        successful read is cached, so an outage is retried on the next call."""
        now = self._clock()
        if self._platform is not None and self._platform[0] > now:
            return self._platform[1]
        try:
            ps = await ledger_platform(self.rest)
        except LedgerError as e:
            log.warning("platform spend unreadable: %s", e)
            return None
        if self.config.platform_cache_s > 0:
            self._platform = (now + self.config.platform_cache_s, ps, now)
        return ps

    def platform_age_s(self) -> float:
        """How old the cached platform reading is (0 when it is not cached). The exposure
        check counts free-tier spend that finished after the reading was taken."""
        if self._platform is None:
            return 0.0
        return max(0.0, self._clock() - self._platform[2])

    async def supplier_balance(self) -> int | None:
        if self._balance_probe is None:
            return None
        now = self._clock()
        if self._balance is not None and self._balance[0] > now:
            return self._balance[1]
        v = await self._balance_probe()
        self._balance = (now + self.OR_BALANCE_CACHE_S, v)
        return v

    # ---------------------------------------------------------------- Billing protocol

    async def allowance(self, principal: Principal) -> Allowance:
        """Free allotment first, then the stake allowance (when the pilot is on and any of
        today's grant remains), then paid credit. Denies if the user's ledger row cannot
        be read."""
        try:
            state = await ledger_account(self.rest, principal.user_id)
        except LedgerError as e:
            log.warning("allowance: ledger unreadable, denying: %s", e)
            return decide(None, None, self.config.limits)

        limits = self.config.limits
        platform: PlatformSpend | None = None
        if limits.monthly_pico > 0 and within_free_daily(state, limits):
            platform = await self.platform_state()
            if monthly_ceiling_reached(platform, limits):
                log.warning("free tier closed: monthly ceiling reached or platform spend unknown")

        # The stake allowance is spent after the free allotment and before paid credit. It
        # is only read when the free tier does not apply. An unreadable stake ledger means
        # "no stake allowance" for this call (paid credit still works): fail closed.
        # It is read whenever the pilot is on, also while the free tier applies: the
        # exposure check needs it to cover a stake-funded request, and a free-tier caller
        # asking for a named model is then served from the allowance before paid credit.
        stake_ok = False
        stake_remaining = 0
        free_open = within_free_daily(state, limits) and not monthly_ceiling_reached(
            platform, limits
        )
        if self.stake:
            from fugal_gateway.credits import rpc as stake_rpc

            try:
                st = await stake_rpc.stake_allowance_state(self.rest, principal.user_id)
                stake_remaining = st.remaining_micro
                stake_ok = not free_open and stake_remaining > 0
            except LedgerError as e:
                log.warning("allowance: stake allowance unreadable, skipping it: %s", e)

        readings = LedgerReadings(
            account=state,
            platform=platform,
            limits=limits,
            platform_age_s=self.platform_age_s() if platform is not None else 0.0,
            stake_remaining_micro=stake_remaining,
        )
        return with_readings(decide(state, platform, limits, stake_ok=stake_ok), readings)

    async def settle(
        self,
        *,
        ref: str,
        principal: Principal,
        cost_micro: int,
        bill_micro: int,
        pay_tier: PayTier,
    ) -> int:
        """Record the spend once (``settle_request``, idempotent on ``ref``) and return the
        balance in microdollars. Raises ``SettleRejected`` when a retry cannot help and
        ``LedgerError`` otherwise; never swallows."""
        out = await self.settle_detail(
            ref=ref,
            principal=principal,
            cost_micro=cost_micro,
            bill_micro=bill_micro,
            pay_tier=pay_tier,
        )
        return out.balance_micro

    async def settle_detail(
        self,
        *,
        ref: str,
        principal: Principal,
        cost_micro: int,
        bill_micro: int,
        pay_tier: PayTier,
        info: SettleInfo | None = None,
        stake: StakeSettle | None = None,
    ) -> SettleOutcome:
        """``settle``, also reporting the part of the bill drawn from the stake allowance
        (the settler records it: the stake part is always collected) and the part charged
        to credit. ``info`` is sent only with settle detail on, on every tier (a stake-tier
        settlement calls the same ``settle_request`` through ``settle_stake``). ``stake``:
        the stake tier's flags (``_settle_stake``); ignored on other tiers."""
        for name, v in (("cost_micro", cost_micro), ("bill_micro", bill_micro)):
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if not ref:
            raise ValueError("settle needs a request ref")
        if pay_tier is PayTier.STAKE:
            if not self.stake:
                raise StakeDisabled("stake-tier settlement needs SupabaseBilling(stake=True)")
            return await self._settle_stake(
                ref=ref,
                principal=principal,
                cost_micro=cost_micro,
                bill_micro=bill_micro,
                info=info if self.settle_detail_on else None,
                flags=stake,
            )
        if pay_tier is PayTier.FREE and bill_micro != 0:
            raise ValueError("a free-tier request is never billed")
        sent = info if self.settle_detail_on else None
        try:
            try:
                balance = await settle_request(
                    self.rest,
                    ref=SETTLE_REF_PREFIX + ref,
                    user_id=principal.user_id,
                    cost_micro=cost_micro,
                    bill_micro=bill_micro,
                    tier=pay_tier.value,
                    info=sent,
                )
            except LedgerError as e:
                if not _bad_key(e, sent):
                    raise
                # The key is no longer the user's (deleted since the request was served).
                # The request was served and is billed all the same, without the key.
                log.warning("settle: key not found for the user; settling without it")
                balance = await settle_request(
                    self.rest,
                    ref=SETTLE_REF_PREFIX + ref,
                    user_id=principal.user_id,
                    cost_micro=cost_micro,
                    bill_micro=bill_micro,
                    tier=pay_tier.value,
                    info=dataclasses.replace(sent, key_id=None),  # type: ignore[arg-type]
                )
            return SettleOutcome(balance, 0)
        except LedgerError as e:
            # PostgREST answers 400 when the function raises (a replay that does not match
            # the settled request, a bad argument) and 409 on a foreign-key failure (the
            # account was deleted). Neither can succeed on a retry.
            if e.status in PERMANENT_SETTLE_STATUSES:
                raise SettleRejected(str(e)) from e
            raise

    @property
    def takes_stake_settle(self) -> bool:
        """The settler passes ``stake`` (``StakeSettle``) to ``settle_detail`` on the stake
        tier only when this is true."""
        return bool(self.stake)

    async def _settle_stake(
        self,
        *,
        ref: str,
        principal: Principal,
        cost_micro: int,
        bill_micro: int,
        info: SettleInfo | None = None,
        flags: StakeSettle | None = None,
    ) -> SettleOutcome:
        """Settle a stake-tier request: ``bill_micro`` (the whole charge) is drawn from
        today's remaining stake allowance first, and any remainder from paid credit. The
        tier sent is always ``stake``; only the split varies. Returns the balance, the
        stake part and the part actually charged to credit (``SettleOutcome``).

        The split is computed from ``stake_allowance_state`` read now, not at the
        allowance check, so an allowance partly spent meanwhile by a concurrent request
        just moves more of the charge to paid credit.

        ``flags`` (``StakeSettle``, from the settler, never guessed here; required: without
        them this raises ``ValueError`` before anything is sent):

        - ``allowance_only`` (an account that never bought credit, paid from its lock
          alone, tokenomics v8): NOTHING is ever charged to credit. The stake part is
          ``min(allowance left, bill)`` and the credit part 0; when the allowance is short,
          the settlement takes what it covers (the journal then records only that as
          collected and the miner is paid for that part alone).
        - ``in_doubt`` (an earlier call for the row may have been applied): after the
          settlement the split the database STORED (``gateway_settlements``: ``stake_micro``
          and ``bill_micro``, the credit part) is read back and reported, since the database
          accepts a stake replay with any split and returns only the balance. Unreadable:
          the split computed here is reported, as before, and counted
          (``stake_split_unread``); the journal records nothing as collected on an
          in-doubt row either way (docs/CONTRACTS.md section 5).

        Refusals (``LedgerError.detail``, the database's machine code):

        - ``insufficient_allowance``: the allowance shrank between our read and the
          settlement. Retry once with the WHOLE charge on paid credit (stake part 0); for
          an allowance-only request, read the allowance again and settle what it covers
          (down to 0), never on credit.
        - ``bad_key``: the key is no longer the user's (deleted since the request was
          served): settled again without it, as on the paid path.
        - any other 400/409/422: permanent, ``SettleRejected``; the journal records the
          request as REJECTED (served, never billed, kept for audit). ``settle_request``
          never raises ``insufficient_credit``: the paid part is applied even when the
          credit does not cover it, and the balance can go negative (the journal then
          records what was collected).
        - anything else is transient and raised as is; the journal retries.

        Replays: the database (fugal-web PR #107) treats a stake-tier replay as the same
        settlement when user, cost, tier and key match, whatever the amounts or their
        split. So a retry after a lost reply, even from a restarted process that computes
        a different split, is accepted and charged once.
        """
        from fugal_gateway.credits import rpc as stake_rpc

        if not isinstance(flags, StakeSettle):
            # Never a default: a caller that forgot the flags could otherwise move a
            # never-purchased account's charge onto its starter credit for a miner. A
            # ValueError is "certainly not applied" (``ledger.settle.not_applied``): the
            # row stays unsettled and is retried, never charged wrongly.
            raise ValueError("a stake-tier settlement needs explicit StakeSettle flags")
        only = flags.allowance_only
        uid = principal.user_id
        st = await stake_rpc.stake_allowance_state(self.rest, uid)  # LedgerError: retried
        stake_part = min(st.remaining_micro, bill_micro)

        async def attempt(stake_micro: int) -> int:
            paid = 0 if only else bill_micro - stake_micro
            kw: dict[str, Any] = dict(
                ref=ref,
                user_id=uid,
                cost_micro=cost_micro,
                stake_micro=stake_micro,
                bill_micro=paid,
            )
            try:
                return await stake_rpc.settle_stake(self.rest, info=info, **kw)
            except LedgerError as e:
                if not _bad_key(e, info):
                    raise
                # As on the paid path: the key is no longer the user's; the request was
                # served and is settled all the same, without the key.
                log.warning("settle: key not found for the user; settling without it")
                return await stake_rpc.settle_stake(
                    self.rest,
                    info=dataclasses.replace(info, key_id=None),  # type: ignore[arg-type]
                    **kw,
                )

        try:
            try:
                balance = await attempt(stake_part)
            except LedgerError as e:
                if e.detail != stake_rpc.INSUFFICIENT_ALLOWANCE or stake_part == 0:
                    raise
                if not only:
                    log.warning("stake allowance short at settlement; charging paid credit")
                    stake_part = 0
                    balance = await attempt(0)
                else:
                    # Never on credit: what the allowance covers now, else nothing.
                    log.warning("stake allowance short at settlement; settling what it covers")
                    st = await stake_rpc.stake_allowance_state(self.rest, uid)
                    stake_part = min(st.remaining_micro, stake_part)
                    try:
                        balance = await attempt(stake_part)
                    except LedgerError as e2:
                        if e2.detail != stake_rpc.INSUFFICIENT_ALLOWANCE or stake_part == 0:
                            raise
                        stake_part = 0
                        balance = await attempt(0)
        except LedgerError as e:
            if e.status in PERMANENT_SETTLE_STATUSES:
                raise SettleRejected(str(e)) from e
            raise
        paid = 0 if only else bill_micro - stake_part
        if flags.in_doubt:
            stored = await self._stored_split(ref, bill_micro)
            if stored is not None:
                stake_part, paid = stored
        return SettleOutcome(balance, stake_part, paid)

    async def _stored_split(self, ref: str, bill_micro: int) -> tuple[int, int] | None:
        """The (stake part, credit part) ``gateway_settlements`` holds for ``ref``, or None
        (logged and counted in ``stake_split_unread``) when it cannot be read or does not
        fit the bill. A service-role read of two integers; never raises."""
        try:
            rows = await self.rest.call(
                "/gateway_settlements",
                "GET",
                params={
                    "select": "stake_micro,bill_micro",
                    "ref": "eq." + SETTLE_REF_PREFIX + ref,
                    "limit": "1",
                },
            )
            row = _first_row(rows)
            if row is None:
                raise LedgerError("no settlement row")
            stake = _int(row.get("stake_micro"), "stake_micro")
            paid = _int(row.get("bill_micro"), "bill_micro")
            if stake < 0 or paid < 0 or stake + paid > bill_micro:
                raise LedgerError("the stored split does not fit the bill")
        except Exception as e:  # noqa: BLE001 - the split computed here stands
            self.stake_split_unread += 1
            log.warning(
                "stake settlement: the stored split could not be read back (%s); "
                "stake_split_unread=%d",
                type(e).__name__,
                self.stake_split_unread,
            )
            return None
        return stake, paid

    # ---------------------------------------------------------------- views

    async def account(self, principal: Principal) -> dict[str, Any]:
        """The body of ``GET /v1/me`` (fixture ``tests/fixtures/web/me.json``; with settle
        detail on, ``me_billed.json``: ``usage_today`` reports the amount billed, as
        ``bill_usd`` and as ``cost_usd``). Raises ``LedgerError`` if the ledger cannot be
        read; the app answers 503."""
        st = await ledger_account(self.rest, principal.user_id)
        lim = self.config.limits
        usage: dict[str, Any] = {
            "requests": st.requests_today,
            "cost_usd": micro_display(st.cost_micro_today),
        }
        if self.settle_detail_on:
            # The redesign's schema is applied (settle detail implies it): show what the
            # user was charged. ``cost_usd`` carries the same figure, so no client, old or
            # new, is ever shown the supplier's cost (our margin).
            billed = micro_display(await ledger_bill_today(self.rest, principal.user_id))
            usage = {"requests": st.requests_today, "cost_usd": billed, "bill_usd": billed}
        return {
            "user_id": principal.user_id,
            "ledger": True,
            "credit_usd": micro_display(st.credit_micro),
            "usage_today": usage,
            "free_tier": {
                "requests_per_day": lim.daily_reqs,
                "usd_per_day": pico_display(lim.daily_pico),
                "requests_remaining": max(0, lim.daily_reqs - st.requests_today),
            },
            "resets": "00:00 UTC",
        }

    async def key_usage(self, principal: Principal) -> tuple[int, Any] | None:
        """For ``GET /v1/key``: the account's credit (microdollars, as ``/v1/me`` reads it)
        and the calling key's own row (``auth.principal.KeyUsage``), or None when the key
        is gone. Raises ``LedgerError`` if either read fails; the app answers 503."""
        from fugal_gateway.auth.principal import read_key_usage

        if principal.key_id is None:
            return None
        st = await ledger_account(self.rest, principal.user_id)
        key = await read_key_usage(self.rest, user_id=principal.user_id, key_id=principal.key_id)
        return None if key is None else (st.credit_micro, key)

    async def touch_key(self, principal: Principal) -> bool:
        """Best-effort ``last_used_at`` stamp for an API-key principal."""
        if principal.key_id is None:
            return False
        return await ledger_touch_key(self.rest, principal.key_id)

    async def budget_health(self) -> dict[str, Any]:
        """Operator telemetry for ``/health`` (the ``budget`` object). A null balance means
        unknown, never fine."""
        ps = await self.platform_state()
        bal = await self.supplier_balance()
        out: dict[str, Any] = {
            "free_monthly_usd": pico_display(self.config.free_monthly_pico),
            "openrouter_balance_usd": None if bal is None else pico_display(bal),
        }
        if ps is not None:
            out["free_spent_month_usd"] = micro_display(ps.cost_micro_month)
            out["free_spent_today_usd"] = micro_display(ps.cost_micro_today)
            out["metered_requests_today"] = ps.requests_today
        return out


__all__ = [
    "LedgerError",
    "StakeDisabled",
    "SupabaseBilling",
    "SupabaseConfig",
    "SupabaseRest",
    "SettleInfo",
    "ledger_account",
    "ledger_bill_today",
    "ledger_platform",
    "ledger_touch_key",
    "micro_display",
    "openrouter_balance",
    "pico_display",
    "settle_request",
]
