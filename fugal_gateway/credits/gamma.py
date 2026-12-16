"""Gamma: crediting what customers spent at this gateway's service hotkey.

On chain (subtensor v493, ``docs/guides/gamma.mdx`` and ``services.mdx``) a customer burns
alpha to mint gamma into a deposit keyed by an API-key hotkey, then spends it at a service
hotkey. Nothing is paid to the service: the chain keeps a running total,
``GammaSpent[netuid, service_hotkey, customer_hotkey]``, which "only grows, until the subnet
is dissolved". The service reads it "at a finalized block ... and credits what each total
has grown by since its last read". This module is that reader, run by the control process.

Units: "Amounts are in gamma, with 10^9 units per gamma", and gamma is "valued in US
dollars" (one gamma is minted per dollar of burned alpha). So one chain unit is exactly one
nanodollar. ``credit_gamma`` takes the total in those integer units and credits
``floor(new/1000) - floor(old/1000)`` microdollars: rounded down in the platform's favour,
with sub-microdollar remainders carried over, so nothing is lost across credits. It returns
what it credited, so every report states the exact amount.

Which hotkeys are read: the ``ChainReader`` has no way to list who spent at a service, so
only KNOWN hotkeys are read: every hotkey with a ``wallet_accounts`` row, plus hotkeys that
recently authenticated with btauth/1 in this process (``KnownHotkeys``). A new customer is
picked up by ``refresh_hotkey`` right after their first insufficient-credit refusal, which
creates their account row; from then on the periodic run covers them.

Safety:

- every value in one run is read at ONE finalized block (``finalized_head``), never a
  newer one; a run whose finalized head is lower than the last run's does nothing;
- all reads happen before any credit: a chain failure credits nothing;
- ``credit_gamma`` is a compare-and-set on the total, so a rerun after a crash between the
  read and the credit (or after a credit whose reply was lost) credits once;
- a total lower than the last one confirmed here is reported and not sent.

Not handled (``ChainReader`` does not expose it): ``services.mdx`` says a service should
store the subnet's ``RegisteredSubnetCounter`` with each total and restart from zero when
it grows (the subnet was dissolved and re-registered), and take a dissolved subnet's final
totals from the block before plus that block's ``GammaSpent`` events. Until the reader
offers those, a dissolved subnet's reset totals show here as "lower" and are not credited.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from fugal_gateway.auth.btauth import (
    DEFAULT_ALLOWED_SKEW_S,
    DEFAULT_MAX_AGE_S,
    BtauthVerifier,
    NonceStore,
)
from fugal_gateway.billing.supabase import LedgerError, SupabaseRest
from fugal_gateway.chain import keys
from fugal_gateway.chain.reader import ChainReader
from fugal_gateway.contracts.money import PICO_PER_MICRO, PICO_PER_NANO

from . import wallet_rpc

log = logging.getLogger(__name__)

UNITS_PER_GAMMA = 10**9  # gamma.mdx: "10^9 units per gamma"
MICRO_PER_GAMMA = 10**6  # one gamma is one US dollar
PICO_PER_UNIT = PICO_PER_NANO  # one unit is one nanodollar
UNITS_PER_MICRO = PICO_PER_MICRO // PICO_PER_UNIT  # 1000

DEFAULT_NETUID = 70


# --------------------------------------------------------------------------- units


def _units(v: object, what: str = "gamma total") -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ValueError(f"{what} must be a non-negative integer of chain units")
    return v


def units_to_micro_floor(units: int) -> int:
    """Microdollars a total is worth, rounded down (credit to a customer)."""
    return _units(units) // UNITS_PER_MICRO


def credited_micro(old_units: int, new_units: int) -> int:
    """What growing from ``old`` to ``new`` credits: the database's rule, mirrored here
    for tests and estimates (the database's ``credited_micro`` is what counts)."""
    if new_units <= old_units:
        return 0
    return units_to_micro_floor(new_units) - units_to_micro_floor(old_units)


def units_to_pico(units: int) -> int:
    return _units(units) * PICO_PER_UNIT


# --------------------------------------------------------------------------- config


def _env_int(e: Mapping[str, str], name: str, default: int) -> int:
    v = (e.get(name) or "").strip()
    if not v:
        return default
    if not v.isdigit():
        raise ValueError(f"{name} must be a non-negative integer")
    return int(v)


@dataclass(frozen=True)
class GammaConfig:
    """Hotkey payments: the subnet, this gateway's service hotkey, btauth freshness.

    ``previous_service_hotkeys`` are hotkeys the service was published under before a
    hotkey swap: what was spent there "stays under the old hotkey", so it is still read
    and credited, but requests must name ``service_hotkey`` as their receiver."""

    netuid: int = DEFAULT_NETUID
    service_hotkey: str = ""
    previous_service_hotkeys: tuple[str, ...] = ()
    max_age_s: int = DEFAULT_MAX_AGE_S
    allowed_skew_s: int = DEFAULT_ALLOWED_SKEW_S
    refresh_cooldown_s: float = 10.0

    def __post_init__(self) -> None:
        for hk in (self.service_hotkey, *self.previous_service_hotkeys):
            if hk:
                keys.ss58_decode(hk)  # raises KeyError_ (a ValueError) on a bad address
        if self.max_age_s <= 0 or self.allowed_skew_s < 0:
            raise ValueError("btauth max age must be positive and skew non-negative")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GammaConfig:
        e = os.environ if env is None else env
        prev = tuple(
            p.strip() for p in (e.get("FUGAL_GAMMA_PREVIOUS_HOTKEYS") or "").split(",") if p.strip()
        )
        return cls(
            netuid=_env_int(e, "FUGAL_NETUID", DEFAULT_NETUID),
            service_hotkey=(e.get("FUGAL_SERVICE_HOTKEY") or "").strip(),
            previous_service_hotkeys=prev,
            max_age_s=_env_int(e, "FUGAL_BTAUTH_MAX_AGE_S", DEFAULT_MAX_AGE_S),
            allowed_skew_s=_env_int(e, "FUGAL_BTAUTH_SKEW_S", DEFAULT_ALLOWED_SKEW_S),
            refresh_cooldown_s=float(_env_int(e, "FUGAL_GAMMA_REFRESH_COOLDOWN_S", 10)),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.service_hotkey)

    @property
    def publisher_hotkeys(self) -> tuple[str, ...]:
        """Every hotkey whose GammaSpent totals are ours: current first, no duplicates."""
        out: list[str] = []
        for hk in (self.service_hotkey, *self.previous_service_hotkeys):
            if hk and hk not in out:
                out.append(hk)
        return tuple(out)

    def verifier(
        self,
        *,
        nonce_store: NonceStore | None = None,
        on_verified: Callable[[str], None] | None = None,
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> BtauthVerifier:
        if not self.enabled:
            raise ValueError("FUGAL_SERVICE_HOTKEY is not set")
        return BtauthVerifier(
            self.service_hotkey,
            max_age_s=self.max_age_s,
            allowed_skew_s=self.allowed_skew_s,
            nonce_store=nonce_store,
            on_verified=on_verified,
            clock_ns=clock_ns,
        )


# --------------------------------------------------------------------------- stores


class KnownHotkeys:
    """Hotkeys that recently authenticated, most recent last, bounded (oldest dropped).
    Pass ``add`` as the verifier's ``on_verified``. Not thread-safe: call it from the
    event loop that verifies requests."""

    def __init__(self, max_entries: int = 10_000) -> None:
        self._max = max_entries
        self._d: OrderedDict[str, None] = OrderedDict()

    def add(self, hotkey: str) -> None:
        self._d[hotkey] = None
        self._d.move_to_end(hotkey)
        while len(self._d) > self._max:
            self._d.popitem(last=False)

    def snapshot(self) -> list[str]:
        return list(self._d)

    def __contains__(self, hotkey: object) -> bool:
        return hotkey in self._d


class ConfirmedTotals:
    """The last total this process saw ``credit_gamma`` accept, per (service, customer).
    Only for reporting and for skipping unchanged totals: the database's compare-and-set
    is the authority, so losing this on restart is safe."""

    def __init__(self) -> None:
        self._d: dict[tuple[str, str], int] = {}

    def get(self, service: str, customer: str) -> int | None:
        return self._d.get((service, customer))

    def confirm(self, service: str, customer: str, total: int) -> None:
        k = (service, customer)
        self._d[k] = max(total, self._d.get(k, 0))


# --------------------------------------------------------------------------- report


class CreditStatus(StrEnum):
    CREDITED = "credited"  # credit_gamma accepted a higher total
    UNCHANGED = "unchanged"  # same as the last confirmed total (or zero): not sent
    LOWER = "lower"  # below the last confirmed total: not sent, reported
    ERROR = "error"  # credit_gamma failed; the next run retries
    COOLDOWN = "cooldown"  # refresh_hotkey called again too soon: nothing read


@dataclass(frozen=True)
class CustomerCredit:
    """One (service hotkey, customer hotkey) pair in one run.

    ``credited_micro`` is what ``credit_gamma`` reported crediting in this call (0 when
    the database already had this total, e.g. on a rerun after a lost reply); None when
    nothing was sent. ``status`` CREDITED means the call was accepted, even if it credited
    0 (growth under one microdollar is carried over by the database)."""

    service_hotkey: str
    customer_hotkey: str
    status: CreditStatus
    total_units: int | None = None
    previous_units: int | None = None
    credited_micro: int | None = None
    balance_micro: int | None = None
    error: str = ""


@dataclass(frozen=True)
class GammaRunReport:
    """What one run read and credited. ``error`` set means the run stopped before any
    credit (finalized head unreadable or behind, a gamma read failed, or the account list
    could not be read)."""

    block: int | None
    block_hash: str | None
    results: tuple[CustomerCredit, ...] = ()
    error: str = ""
    customers_read: int = 0

    @property
    def ok(self) -> bool:
        return not self.error and all(r.status is not CreditStatus.ERROR for r in self.results)

    @property
    def credited_micro_total(self) -> int:
        return sum(r.credited_micro or 0 for r in self.results)

    def by_status(self, status: CreditStatus) -> list[CustomerCredit]:
        return [r for r in self.results if r.status is status]


# --------------------------------------------------------------------------- reader


@dataclass
class GammaReader:
    """Reads GammaSpent at one finalized block and credits the growth.

    ``chain`` is a ``ChainReader`` (sync; called in a worker thread). ``rest`` is the
    service-role PostgREST client. ``clock`` is monotonic seconds, for the refresh
    cooldown only."""

    chain: ChainReader
    rest: SupabaseRest
    config: GammaConfig
    known: KnownHotkeys = field(default_factory=KnownHotkeys)
    totals: ConfirmedTotals = field(default_factory=ConfirmedTotals)
    clock: Callable[[], float] = time.monotonic
    _last_block: int | None = field(default=None, init=False)
    _last_refresh: dict[str, float] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        if not self.config.enabled:
            raise ValueError("gamma crediting needs FUGAL_SERVICE_HOTKEY")

    # ---------------------------------------------------------------- public

    async def run_once(self) -> GammaRunReport:
        """One pass over every known customer. Never raises for chain or ledger trouble:
        the report says what happened."""
        try:
            listed = await wallet_rpc.list_wallet_hotkeys(self.rest)
        except LedgerError as e:
            log.warning("gamma run: account list unreadable, nothing credited: %s", e)
            return GammaRunReport(block=None, block_hash=None, error="ledger unavailable")
        customers = _dedupe([*listed, *self.known.snapshot()])
        return await self._run(customers)

    async def refresh_hotkey(self, hotkey: str) -> GammaRunReport:
        """Read and credit one customer now (after an insufficient-credit refusal). At
        most once per ``refresh_cooldown_s`` per hotkey."""
        keys.ss58_decode(hotkey)
        now = self.clock()
        last = self._last_refresh.get(hotkey)
        if last is not None and now - last < self.config.refresh_cooldown_s:
            return GammaRunReport(
                block=None,
                block_hash=None,
                results=tuple(
                    CustomerCredit(svc, hotkey, CreditStatus.COOLDOWN)
                    for svc in self.config.publisher_hotkeys
                ),
            )
        self._last_refresh[hotkey] = now
        if len(self._last_refresh) > 10_000:  # bounded: forget the oldest half
            for k in list(self._last_refresh)[:5_000]:
                del self._last_refresh[k]
        self.known.add(hotkey)
        return await self._run([hotkey])

    # ---------------------------------------------------------------- internals

    async def _run(self, customers: list[str]) -> GammaRunReport:
        try:
            head = await asyncio.to_thread(self.chain.finalized_head)
        except Exception as e:  # noqa: BLE001 - any chain failure: credit nothing
            log.warning("gamma run: finalized head unreadable: %s", type(e).__name__)
            return GammaRunReport(block=None, block_hash=None, error="chain unavailable")
        if self._last_block is not None and head.block < self._last_block:
            log.warning(
                "gamma run: finalized head %d behind last run %d", head.block, self._last_block
            )
            return GammaRunReport(
                block=head.block, block_hash=head.block_hash, error="finalized head went backwards"
            )

        netuid = self.config.netuid
        pairs = [(svc, c) for c in customers for svc in self.config.publisher_hotkeys]
        totals: dict[tuple[str, str], int] = {}
        try:  # phase 1: every read at the one block, before any credit
            for svc, c in pairs:
                v = await asyncio.to_thread(self.chain.gamma_spent, netuid, svc, c, head.block)
                totals[(svc, c)] = _units(v)
        except Exception as e:  # noqa: BLE001
            log.warning(
                "gamma run at block %d: read failed, nothing credited: %s",
                head.block,
                type(e).__name__,
            )
            return GammaRunReport(
                block=head.block, block_hash=head.block_hash, error="chain unavailable"
            )
        self._last_block = max(head.block, self._last_block or 0)

        results = [await self._credit(svc, c, totals[(svc, c)], head.block) for svc, c in pairs]
        report = GammaRunReport(
            block=head.block,
            block_hash=head.block_hash,
            results=tuple(results),
            customers_read=len(customers),
        )
        n_cred = len(report.by_status(CreditStatus.CREDITED))
        n_err = len(report.by_status(CreditStatus.ERROR))
        n_low = len(report.by_status(CreditStatus.LOWER))
        log.info(
            "gamma run at block %d: %d customers, %d credited (%d micro), %d lower, %d errors",
            head.block,
            len(customers),
            n_cred,
            report.credited_micro_total,
            n_low,
            n_err,
        )
        return report

    async def _credit(self, svc: str, customer: str, total: int, block: int) -> CustomerCredit:
        prev = self.totals.get(svc, customer)
        base = {
            "service_hotkey": svc,
            "customer_hotkey": customer,
            "total_units": total,
            "previous_units": prev,
        }
        if prev is not None and total < prev:
            log.warning("gamma total went down for a customer at block %d; not credited", block)
            return CustomerCredit(status=CreditStatus.LOWER, **base)
        if (prev is not None and total == prev) or (prev is None and total == 0):
            return CustomerCredit(status=CreditStatus.UNCHANGED, **base)
        try:
            out = await wallet_rpc.credit_gamma(
                self.rest,
                netuid=self.config.netuid,
                service_hotkey=svc,
                customer_hotkey=customer,
                new_total_units=total,
                block=block,
            )
        except LedgerError as e:
            log.warning("credit_gamma failed at block %d: %s", block, e)
            # ``detail`` is a database code such as a higher total at an older block; it is
            # a lower-case token only, never response text.
            err = e.detail or "ledger unavailable"
            return CustomerCredit(status=CreditStatus.ERROR, error=err, **base)
        self.totals.confirm(svc, customer, total)
        return CustomerCredit(
            status=CreditStatus.CREDITED,
            credited_micro=out.credited_micro,
            balance_micro=out.balance_micro,
            **base,
        )


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: dict[str, None] = {}
    for x in items:
        seen.setdefault(x, None)
    return list(seen)


__all__ = [
    "MICRO_PER_GAMMA",
    "UNITS_PER_GAMMA",
    "ConfirmedTotals",
    "CreditStatus",
    "CustomerCredit",
    "GammaConfig",
    "GammaReader",
    "GammaRunReport",
    "KnownHotkeys",
    "credited_micro",
    "units_to_micro_floor",
    "units_to_pico",
]
