"""Stake credits and gamma payments, wired into the application.

The credit packages (``auth.btauth``, ``billing.wallet``, ``credits.*``) were built and
tested on their own, before the application existed. This module is the glue, and the
only place that knows how they fit together:

- **Billing.** ``wire_billing`` extends the application's ``BillingByKind`` seam: hotkey
  principals get ``WalletBilling``; with the stake allowance on, Supabase sessions and API
  keys get ``SupabaseBilling`` with ``stake=True`` (through ``StakeAccountView``, which
  also adds the stake fields to ``GET /v1/me``). The serve process and the control process
  both call it, so the reconciler settles a replayed hotkey or stake-tier row with the
  same billing the request was opened under.
- **Serve.** ``build_serve_credits`` returns the billing plus a ``CreditsRuntime`` (the
  btauth verifier, the gamma refresher, the wallet linker, the service document) that the
  app keeps as ``Gateway.credits`` and the handlers in ``handlers/wallet.py`` use.
- **Control.** ``credit_jobs`` is registered with ``register_job_factory``: the gamma
  reader on a timer and the daily stake snapshot and grant job, each only when switched
  on. A chain outage skips the run and is reported (a warning, and the job's failure
  count in the runner's status); nothing is granted or credited from a failed read. The
  grant job needs miner supply on: the allowance is a share of the day's miner pool, read
  through the miner side's reader, and its day records live in the miner state directory.

Everything is off by default: with every switch off, ``build_serve_credits`` returns the
billing it was given and no runtime, ``credit_jobs`` returns no job, and the application
is the stage 1 application.

The chain reader is the gateway's one reader (``control.connect_chain``, configured by
``FUGAL_GATEWAY_CHAIN`` and ``FUGAL_GATEWAY_CHAIN_NETWORK``). In the control process the
credit jobs take the reader the control context carries (``ctx.chain``): with miner supply
on that is the miner side's reader, the same instance its jobs use. With miner supply off,
and in the serving process (the on-demand gamma read), ``load_chain`` builds one through
that same function on first use (``LazyChain``), so a start-up check connects to nothing
and a chain that is down at start does not stop the process. Tests pass a fake in
(``build_serve_credits(chain=...)``, ``control.Seams(chain=...)``); there is no other way
to name a reader.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx

from fugal_gateway.app import BillingByKind
from fugal_gateway.billing.supabase import (
    LedgerError,
    SupabaseBilling,
    SupabaseConfig,
    SupabaseRest,
    micro_display,
)
from fugal_gateway.billing.wallet import WalletBilling
from fugal_gateway.config import (
    PROCESS_CONTROL,
    PROCESS_SERVE,
    ConfigError,
    CreditsConfig,
    MinerConfig,
)
from fugal_gateway.contracts.types import Principal, PrincipalKind
from fugal_gateway.credits import rpc as stake_rpc
from fugal_gateway.credits.gamma import CreditStatus, GammaReader, GammaRunReport, KnownHotkeys
from fugal_gateway.credits.grants import epochs_per_day, midnight
from fugal_gateway.credits.lockstore import LockStore
from fugal_gateway.credits.service_doc import build_service_doc
from fugal_gateway.credits.stake import GrantJobResult, WalletLinker, run_grant_job, utc_today
from fugal_gateway.handlers.jobs import PeriodicJob, register_job_factory
from fugal_gateway.handlers.limits import RateLimiter
from fugal_gateway.httpclient import wait_without_cancelling

log = logging.getLogger("fugal_gateway.credits")

REFRESH_TIMEOUT_S = 5.0  # an on-demand gamma read holds a request; never for long
LINK_RATE_PER_MIN = 20  # wallet-link calls per signed-in user per minute
JOB_GAMMA = "gamma-credit"
JOB_GRANTS = "stake-grants"
# A day's lock snapshot later than this after 00:00 UTC (or still missing) is a problem
# in /health: the job keeps retrying, but a mid-day snapshot must be visible.
LATE_SNAPSHOT_S = 15 * 60


class CreditJobSkipped(RuntimeError):
    """A credit job run that did nothing because a read failed (chain or ledger). Raised
    so the job runner counts it as a failure; the message is our own short reason."""


# --------------------------------------------------------------------------- chain


CHAIN_RETRY_S = 5.0  # after a failed connection, how long reads fail without trying again


class ChainNotConnected(RuntimeError):
    """The chain reader could not be built a moment ago; this read did not try again."""


class LazyChain:
    """A ``ChainReader`` that builds the real one on first use. Thread-safe: the credit
    packages call the reader from worker threads.

    A build that fails is tried again by a later read, but not for ``retry_after_s``:
    connecting can take seconds, each read runs in a worker thread, and a chain that is
    down must not fill the thread pool the request path shares with it."""

    def __init__(
        self,
        build: Callable[[], Any],
        *,
        retry_after_s: float = CHAIN_RETRY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._build = build
        self._retry_after_s = retry_after_s
        self._clock = clock
        self._reader: Any = None
        self._failed_at: float | None = None
        self._lock = threading.Lock()

    @property
    def connected(self) -> bool:
        return self._reader is not None

    def _get(self) -> Any:
        with self._lock:
            if self._reader is None:
                failed = self._failed_at
                if failed is not None and self._clock() - failed < self._retry_after_s:
                    raise ChainNotConnected("the chain reader could not be built a moment ago")
                try:
                    self._reader = self._build()
                except Exception:
                    self._failed_at = self._clock()
                    raise
            return self._reader

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._get(), name)


def load_chain(env: Mapping[str, str]) -> LazyChain:
    """The gateway's chain reader for a process that has none yet, built on first use by
    ``control.connect_chain``: the function the miner side connects with, so there is one
    way to reach the chain. No epoch clock here, so the reader refuses ``pool_inputs``.
    The miner block's settings are parsed now (a bad one stops the start); nothing
    connects until a read."""
    miners = MinerConfig.from_env(env)

    def connect() -> Any:
        from fugal_gateway import control  # late: control imports the miner packages

        return control.connect_chain(miners, None)

    return LazyChain(connect)


# --------------------------------------------------------------------------- billing


class StakeAccountView:
    """``SupabaseBilling`` with the stake tier on, plus the stake fields in ``/v1/me``.

    Everything but ``account`` is the wrapped billing's own (allowance, settle, the
    ``/health`` views). ``account`` adds ``stake_allowance``: today's grant, what is spent
    and what is left, or null when the allowance cannot be read (the rest of the body
    is still served: it is a display, and the ledger row it comes from is separate)."""

    def __init__(self, inner: SupabaseBilling) -> None:
        inner.stake = True
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    async def account(self, principal: Principal) -> dict[str, Any]:
        body = await self._inner.account(principal)
        try:
            st = await stake_rpc.stake_allowance_state(self._inner.rest, principal.user_id)
        except LedgerError as e:
            log.warning("stake allowance unreadable for /v1/me (%s)", type(e).__name__)
            body["stake_allowance"] = None
            return body
        body["stake_allowance"] = {
            "day": None if st.day is None else st.day.isoformat(),
            "granted_usd": micro_display(st.granted_micro),
            "spent_usd": micro_display(st.spent_micro),
            "remaining_usd": micro_display(st.remaining_micro),
            "resets": "00:00 UTC",
        }
        return body


def wire_billing(
    base: BillingByKind,
    cfg: CreditsConfig,
    client: httpx.AsyncClient,
    sb: SupabaseConfig,
    *,
    refresh: Callable[[str], Any] | None = None,
) -> tuple[BillingByKind, WalletBilling | None]:
    """``base`` extended with the enabled credit features. Returns ``base`` itself when
    none applies, so a gateway with every feature off bills exactly as before."""
    wallet = WalletBilling(client, sb, refresh=refresh) if cfg.hotkey.enabled else None
    stake_view = None
    if cfg.stake.enabled:
        inner = base.for_kind(PrincipalKind.SUPABASE)
        if not isinstance(inner, SupabaseBilling):
            raise ConfigError("the stake allowance needs the Supabase billing")
        stake_view = StakeAccountView(inner)
    if wallet is None and stake_view is None:
        return base, None

    def billing_for(kind: PrincipalKind) -> Any:
        if kind is PrincipalKind.HOTKEY and wallet is not None:
            return wallet
        if stake_view is not None and kind in (PrincipalKind.SUPABASE, PrincipalKind.API_KEY):
            return stake_view
        return base.for_kind(kind)

    return BillingByKind(billing_for), wallet


# --------------------------------------------------------------------------- serve


class GammaRefresher:
    """``WalletBilling``'s refresh hook: one on-demand gamma read for a hotkey that has no
    credit, so a customer who just spent gamma is served without waiting for the timer.

    Rate limited twice: ``GammaReader.refresh_hotkey`` reads a hotkey at most once per
    ``FUGAL_GAMMA_REFRESH_COOLDOWN_S``, and this allows ``per_min`` reads a minute for all
    hotkeys together (signing keys cost nothing to make, so the per-hotkey limit alone
    would not bound the chain reads). A read takes at most ``timeout_s``; whatever it did
    not finish, the periodic reader does."""

    def __init__(
        self,
        reader: GammaReader,
        *,
        per_min: int = 60,
        timeout_s: float = REFRESH_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.reader = reader
        self.timeout_s = timeout_s
        self._limiter = RateLimiter(per_min, clock=clock)
        self.calls = 0
        self.limited = 0

    async def __call__(self, hotkey: str) -> GammaRunReport | None:
        if self._limiter.hit("all"):
            self.limited += 1
            log.warning("on-demand gamma read skipped: global limit reached")
            return None
        self.calls += 1
        try:
            # Never cancelled from outside (it writes credit over HTTP): past the timeout the
            # read finishes on its own and the request goes on without it (httpclient.py).
            return await wait_without_cancelling(self.reader.refresh_hotkey(hotkey), self.timeout_s)
        except TimeoutError:
            log.warning("on-demand gamma read timed out after %.1fs", self.timeout_s)
            return None


@dataclass
class CreditsRuntime:
    """What the serve process keeps for the credit features (``Gateway.credits``). A part
    is None when its feature is off; the handlers check before using it."""

    config: CreditsConfig
    verifier: Any = None  # auth.btauth.BtauthVerifier, with hotkey requests on
    known: KnownHotkeys | None = None
    wallet: WalletBilling | None = None
    refresher: GammaRefresher | None = None
    linker: WalletLinker | None = None
    service_doc: dict[str, Any] | None = None
    link_limiter: RateLimiter = field(default_factory=lambda: RateLimiter(LINK_RATE_PER_MIN))

    def route(self, method: str, path: str) -> Any:
        """The credit handler for a request, or None (the app answers 404 as before)."""
        from fugal_gateway.handlers import wallet as wallet_handlers

        if method in ("GET", "HEAD"):
            if self.verifier is not None and path == wallet_handlers.PATH_SERVICES:
                return wallet_handlers.services_json
            if self.verifier is not None and path == wallet_handlers.PATH_BALANCE:
                return wallet_handlers.wallet_balance
        elif method == "POST" and self.linker is not None:
            if path == wallet_handlers.PATH_LINK_CHALLENGE:
                return wallet_handlers.link_challenge
            if path == wallet_handlers.PATH_LINK_VERIFY:
                return wallet_handlers.link_verify
        return None

    def describe(self) -> list[str]:
        """One line per feature for ``serve`` start-up output. No secret."""
        c = self.config
        lines = []
        if c.hotkey.enabled:
            lines.append(
                f"hotkey requests: on; receiver {c.hotkey.gamma.service_hotkey}; "
                f"service document {c.hotkey.public_url}/services.json; on-demand gamma "
                f"read {'on' if self.refresher is not None else 'off'}"
            )
            if c.chain.configured:
                lines.append(
                    f"hotkey requests: gamma is read on netuid {c.hotkey.gamma.netuid} of "
                    f"chain network {c.chain.network}, connected at the first read"
                )
                if not sdk_installed():
                    lines.append(SDK_MISSING)
        else:
            lines.append("hotkey requests: off")
        if c.stake.enabled:
            secret = "set" if c.stake.rules.link_secret else "NOT SET (random per process)"
            lines.append(f"stake allowance: on; wallet-link secret {secret}")
        else:
            lines.append("stake allowance: off")
        return lines


def build_serve_credits(
    env: Mapping[str, str],
    client: httpx.AsyncClient,
    sb: SupabaseConfig,
    base: BillingByKind,
    *,
    chain: Any = None,
    refresh_clock: Callable[[], float] = time.monotonic,
    nonce_store: Any = None,
    clock_ns: Callable[[], int] = time.time_ns,
) -> tuple[BillingByKind, CreditsRuntime | None]:
    """The serve process's billing and credit runtime. ``(base, None)`` when every
    feature is off. Raises ``ConfigError`` for a configuration that cannot serve.
    ``chain`` replaces the gateway's chain reader (tests pass a fake)."""
    cfg = CreditsConfig.from_env(env).check(PROCESS_SERVE, shared_chain=chain is not None)
    if not (cfg.hotkey.enabled or cfg.stake.enabled):
        return base, None
    rt = CreditsRuntime(config=cfg)
    refresh = None
    if cfg.hotkey.enabled:
        gamma = cfg.hotkey.gamma
        rt.known = KnownHotkeys()
        rt.verifier = gamma.verifier(
            nonce_store=nonce_store, on_verified=rt.known.add, clock_ns=clock_ns
        )
        # The on-demand gamma read: through the reader a test passed in, else through the
        # gateway's one chain reader, connected at the first read.
        reader_chain = chain if chain is not None else load_chain(env)
        reader = GammaReader(
            reader_chain, SupabaseRest(client, sb), gamma, known=rt.known, clock=refresh_clock
        )
        rt.refresher = GammaRefresher(
            reader, per_min=cfg.hotkey.refresh_per_min, clock=refresh_clock
        )
        refresh = rt.refresher
        rt.service_doc = build_service_doc(
            base_url=cfg.hotkey.public_url,
            publishers=[(gamma.netuid, hk) for hk in gamma.publisher_hotkeys],
        )
    billing, rt.wallet = wire_billing(base, cfg, client, sb, refresh=refresh)
    if cfg.stake.enabled:
        rt.linker = WalletLinker(SupabaseRest(client, sb), cfg.stake.rules)
    return billing, rt


def control_billing(
    env: Mapping[str, str],
    client: httpx.AsyncClient,
    sb: SupabaseConfig,
    base: BillingByKind,
    *,
    shared_chain: bool = False,
) -> BillingByKind:
    """The control process's billing: what the reconciler settles replayed rows with.
    No refresh hook (control never answers a request). ``shared_chain``: the process
    already has a chain reader for the credit jobs (miner supply is on, or a test's)."""
    cfg = CreditsConfig.from_env(env).check(PROCESS_CONTROL, shared_chain=shared_chain)
    billing, _ = wire_billing(base, cfg, client, sb)
    return billing


def sdk_installed() -> bool:
    """Whether the bittensor SDK, which the real chain reader connects with, can be
    imported here. Looked up, not imported."""
    import importlib.util

    try:
        return importlib.util.find_spec("bittensor") is not None
    except (ImportError, ValueError):
        return False


SDK_MISSING = (
    "note: the bittensor SDK is NOT installed in this environment: every chain read of "
    "the credit features will fail until it is (bittensor==10.5.0)"
)


def describe_control(env: Mapping[str, str], *, shared_chain: bool = False) -> list[str]:
    """Lines for ``control`` start-up output. No secret."""
    cfg = CreditsConfig.from_env(env)
    on = [
        name
        for name, enabled in (
            ("hotkey settlement", cfg.hotkey.enabled),
            ("stake settlement", cfg.stake.enabled),
            ("gamma reader", cfg.gamma_reader.enabled),
            ("stake grants", cfg.grants.enabled),
        )
        if enabled
    ]
    lines = ["credits: " + (", ".join(on) if on else "off")]
    if cfg.needs_chain(PROCESS_CONTROL):
        if shared_chain:
            lines.append("credits: the credit jobs read the chain through the miner side's reader")
        else:
            lines.append(
                f"credits: the credit jobs read chain network {cfg.chain.network}, connected "
                "at the first read"
            )
            if not sdk_installed():
                lines.append(SDK_MISSING)
    return lines


# --------------------------------------------------------------------------- control jobs


class GammaJob:
    """One gamma reader pass per run. ``last`` is the last run's report."""

    def __init__(self, reader: GammaReader) -> None:
        self.reader = reader
        self.last: GammaRunReport | None = None

    async def run(self) -> None:
        report = await self.reader.run_once()
        self.last = report
        if report.error:
            # The reader read nothing it could credit from (all reads come before any
            # credit), so nothing was credited.
            log.warning("gamma run skipped: %s; nothing credited", report.error)
            raise CreditJobSkipped(report.error)
        failed = report.by_status(CreditStatus.ERROR)
        if failed:
            raise CreditJobSkipped(f"{len(failed)} credit call(s) failed; the next run retries")


class StakeGrantJob:
    """The daily lock snapshot and grant (``credits.stake.run_grant_job``), run once per
    UTC day.

    The runner calls ``run`` every ``check_interval_s`` (60 s, so the snapshot lands
    within about a minute of 00:00 UTC); the first run of a UTC day does the work and
    later runs that day do nothing. A run that could not finish (a chain read failed, or a
    grant call failed) leaves the day open, so the next check runs it again, with a fresh
    block if nothing was stored: ``run_grant_job`` is safe to repeat (the day record and
    the day's snapshot rows are written once; a day with a record reads no chain; the
    database keeps the first grant per user and day). A restarted control process runs the
    day again for the same reason. ``store`` is control's local store
    (``credits.lockstore.LockStore``); ``n_epochs`` the epochs in a day."""

    def __init__(
        self,
        chain: Any,
        rest: SupabaseRest,
        rules: Any,
        *,
        store: LockStore,
        n_epochs: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.chain = chain
        self.rest = rest
        self.rules = rules
        self.store = store
        self.n_epochs = n_epochs
        self.clock = clock
        self.done_day: date | None = None
        self.last: GrantJobResult | None = None
        self._warned_owner = False

    def problems(self) -> list[str]:
        """What a person should look at, for ``/health`` (no address, no user): a day not
        grantable, today's snapshot missing or taken more than ``LATE_SNAPSHOT_S`` after
        00:00 UTC, and the chain's subnet owner not in ``FUGAL_OWNER_COLDKEYS``."""
        out = []
        res = self.last
        if res is not None and res.not_grantable:
            out.append(f"{res.day.isoformat()}: {res.reason}")
        now = int(self.clock())
        today = utc_today(self.clock)
        try:
            record = self.store.day(today)
        except Exception as e:  # noqa: BLE001 - a health read never fails the answer
            out.append(f"the lock records cannot be read ({type(e).__name__})")
            record = None
        else:
            if record is None and now - midnight(today) > LATE_SNAPSHOT_S:
                out.append(
                    f"{today.isoformat()}: no lock snapshot yet, {now - midnight(today)} s "
                    "after 00:00 UTC"
                )
            elif record is not None and record.late_s > LATE_SNAPSHOT_S:
                out.append(
                    f"{today.isoformat()}: the lock snapshot was taken {record.late_s} s "
                    f"after 00:00 UTC (block {record.block})"
                )
        if res is not None and res.subnet_owner_configured is False:
            out.append(
                "the chain's subnet owner coldkey is not in FUGAL_OWNER_COLDKEYS (it is "
                "excluded anyway); add it"
            )
        return out

    async def run(self) -> None:
        day = utc_today(self.clock)
        if self.done_day == day:
            return
        res = await run_grant_job(
            day=day,
            chain=self.chain,
            rest=self.rest,
            config=self.rules,
            store=self.store,
            n_epochs=self.n_epochs,
            today=day,
            clock=self.clock,
        )
        self.last = res
        if res.subnet_owner_configured is False and not self._warned_owner:
            self._warned_owner = True
            log.warning(
                "lock grants: the chain's subnet owner coldkey is not in FUGAL_OWNER_COLDKEYS; "
                "it is excluded anyway, but add it so the setting says what the rule does"
            )
        if not res.ok and not res.failed:
            log.warning("lock grants for %s skipped: %s", day.isoformat(), res.reason)
            raise CreditJobSkipped(
                "lock snapshot not taken" if not res.not_grantable else "day not grantable"
            )
        if res.failed:
            log.warning("lock grants for %s incomplete: %s", day.isoformat(), res.reason)
            raise CreditJobSkipped("some grant calls failed")
        self.done_day = day
        log.info(
            "lock grants for %s at block %s (%s): %d users linked, %d qualifying, %d granted, "
            "%d micro of a %d micro pool%s",
            day.isoformat(),
            res.block,
            res.source,
            res.users,
            res.qualifying,
            len(res.granted),
            res.granted_micro,
            res.pool_day_micro,
            f" ({res.reason})" if res.reason else "",
        )


@dataclass
class ControlCredits:
    """The credit jobs of one control process and the reader they share, kept on the
    control context (``ctx.credits``) for ``/health``."""

    chain: Any
    shared_chain: bool  # the reader is the control context's (the miner side's, or a test's)
    network: str
    gamma: GammaJob | None = None
    grants: StakeGrantJob | None = None

    def health(self) -> dict[str, Any]:
        """The ``credits`` block of the control ``/health``. Each job's last-run time and
        last error are in ``jobs`` beside every other job's; this adds what the last run
        did, in our own words. Counts, block numbers and dates only: no hotkey, no user."""
        chain: dict[str, Any] = {"shared": self.shared_chain}
        if not self.shared_chain:
            chain["network"] = self.network
            chain["connected"] = bool(getattr(self.chain, "connected", True))
        out: dict[str, Any] = {"chain": chain}
        if self.gamma is not None:
            last = self.gamma.last
            out["gamma_reader"] = (
                None
                if last is None
                else {
                    "block": last.block,
                    "customers_read": last.customers_read,
                    "credited": len(last.by_status(CreditStatus.CREDITED)),
                    "credited_micro": last.credited_micro_total,
                    "failed": len(last.by_status(CreditStatus.ERROR)),
                    "skipped": last.error or None,
                }
            )
        if self.grants is not None:
            res, done = self.grants.last, self.grants.done_day
            out["stake_grants"] = {
                "done_day": None if done is None else done.isoformat(),
                "problems": self.grants.problems(),
                "last": None
                if res is None
                else {
                    "day": res.day.isoformat(),
                    "ok": res.ok,
                    "source": res.source,
                    "block": res.block,
                    "users": res.users,
                    "qualifying": res.qualifying,
                    "granted": len(res.granted),
                    "granted_micro": res.granted_micro,
                    "pool_day_micro": res.pool_day_micro,
                    "late_s": res.late_s,
                    "dropped_links": res.dropped_links,
                    "subnet_owner_configured": res.subnet_owner_configured,
                    "failed": len(res.failed),
                    "reason": res.reason or None,
                },
            }
        return out


def control_health(ctx: Any) -> dict[str, Any]:
    """Blocks for the control ``/health``: ``{"credits": ...}`` while a credit job is on,
    nothing otherwise (the answer is then the one from before credits existed)."""
    credits = getattr(ctx, "credits", None)
    return {} if credits is None else {"credits": credits.health()}


@register_job_factory
def credit_jobs(ctx: Any) -> list[PeriodicJob]:
    """The credit jobs for ``fugal-gateway control``: none unless switched on.

    They read the chain through the control context's reader (``ctx.chain``: with miner
    supply on, the very reader the registry and the finalizer use) and build one through
    the same function, ``control.connect_chain``, when the context has none."""
    cfg = CreditsConfig.from_env(ctx.env)
    if not (cfg.gamma_reader.enabled or cfg.grants.enabled):
        return []
    shared = getattr(ctx, "chain", None)
    cfg.check(PROCESS_CONTROL, shared_chain=shared is not None)
    chain = shared if shared is not None else load_chain(ctx.env)
    rest = SupabaseRest(ctx.http, SupabaseConfig.from_env(ctx.env))
    credits = ControlCredits(
        chain=chain, shared_chain=shared is not None, network=cfg.chain.network
    )
    jobs = []
    if cfg.gamma_reader.enabled:
        credits.gamma = GammaJob(GammaReader(chain, rest, cfg.gamma_reader.gamma))
        jobs.append(PeriodicJob(JOB_GAMMA, cfg.gamma_reader.interval_s, credits.gamma.run, True))
    if cfg.grants.enabled:
        # The check above refused a start without miner supply: the grants read the pool
        # through the miner side's reader and keep their records in its state directory.
        miners = ctx.miners
        if miners is None:
            raise ConfigError("FUGAL_GATEWAY_STAKE_GRANTS needs miner supply on")
        credits.grants = StakeGrantJob(
            chain,
            rest,
            cfg.grants.rules,
            store=miners.lock_store,
            n_epochs=epochs_per_day(miners.blocks_per_epoch),
        )
        jobs.append(PeriodicJob(JOB_GRANTS, cfg.grants.check_interval_s, credits.grants.run, True))
    ctx.credits = credits
    return jobs


__all__ = [
    "JOB_GAMMA",
    "JOB_GRANTS",
    "ChainNotConnected",
    "ControlCredits",
    "CreditJobSkipped",
    "CreditsRuntime",
    "GammaJob",
    "GammaRefresher",
    "LazyChain",
    "StakeAccountView",
    "StakeGrantJob",
    "build_serve_credits",
    "control_billing",
    "control_health",
    "credit_jobs",
    "describe_control",
    "load_chain",
    "wire_billing",
]
