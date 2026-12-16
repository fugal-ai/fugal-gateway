"""``Billing`` for hotkey principals: customers who pay with gamma and sign with btauth/1.

A hotkey account (``wallet_accounts``) holds microdollars credited from gamma spent at the
service hotkey (``credits/gamma.py``). There is no free tier and no stake tier: a request
is allowed when the account has credit, and settled against it with
``settle_wallet_request`` under the ``gw:`` ref.

Conventions follow ``billing/supabase.py``: integer microdollars, ``allowance`` fails
closed (an unreadable ledger answers ``LEDGER_UNAVAILABLE``, which the app turns into 503),
``settle`` raises ``SettleRejected`` when the database refuses for good: its machine code
(``LedgerError.detail``) is ``insufficient_credit`` or ``no_account``, or PostgREST
answers 400/409/422 for another reason (a replay that does not match). Anything else is
a ``LedgerError`` a retry could fix. In ``allowance``, no account and a zero balance both
answer "not ok" with the EXHAUSTED code, after one refresh attempt. Nothing logs a
header or a body.

Insufficient balance at settle time: the database refuses a settlement that would take
the balance below zero, and it lands as ``REJECTED`` (served, not billed, and a miner that
served it earns nothing). So ``allowance`` reports its reading through ``LedgerAllowance``
and the exposure check (``billing.exposure``) reserves the request's worst case against
the wallet balance before any supplier is called: an admitted request's bill fits, unless
the balance is spent elsewhere meanwhile. A wallet settle therefore collects in full or is
refused; it never collects part of a bill.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

import httpx

from fugal_gateway.contracts.types import (
    SETTLE_REF_PREFIX,
    Allowance,
    AllowanceCode,
    PayTier,
    Principal,
    PrincipalKind,
    SettleRejected,
)
from fugal_gateway.credits import wallet_rpc
from fugal_gateway.credits.wallet_rpc import DETAIL_INSUFFICIENT_CREDIT, DETAIL_NO_ACCOUNT

from .allowance import (
    MSG_LEDGER_UNAVAILABLE,
    AccountState,
    FreeTierLimits,
    LedgerReadings,
    with_readings,
)
from .supabase import PERMANENT_SETTLE_STATUSES, LedgerError, SupabaseConfig, SupabaseRest

log = logging.getLogger(__name__)

MSG_NO_CREDIT = (
    "this hotkey has no credit at this service. Spend gamma at the service hotkey "
    "(btcli gamma spend) and retry once the spend is finalized; routing (POST /v1/route) "
    "stays free"
)

# A hotkey account has no free tier: nothing fits under these limits.
NO_FREE_TIER = FreeTierLimits(daily_reqs=0, daily_pico=0, monthly_pico=0)

# Codes ``settle_wallet_request`` raises with that no retry can fix.
PERMANENT_SETTLE_DETAILS = frozenset({DETAIL_INSUFFICIENT_CREDIT, DETAIL_NO_ACCOUNT})

# Called with the hotkey after a no-credit answer, e.g. ``GammaReader.refresh_hotkey``.
# Whatever it returns is ignored: the balance is read again afterwards.
Refresh = Callable[[str], Awaitable[object]]


class WalletBilling:
    """``Billing`` over ``wallet_accounts``. Only for ``PrincipalKind.HOTKEY``.

    ``refresh`` (optional) is awaited once when an account has no credit, then the balance
    is read again: a customer whose gamma spend just finalized is served on the first try
    instead of waiting for the next periodic run."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        config: SupabaseConfig,
        *,
        refresh: Refresh | None = None,
    ) -> None:
        self.config = config
        self.rest = SupabaseRest(client, config)
        self._refresh = refresh

    @staticmethod
    def _hotkey(principal: Principal) -> str:
        if principal.kind is not PrincipalKind.HOTKEY:
            raise ValueError("WalletBilling serves hotkey principals only")
        return principal.user_id

    async def balance(self, principal: Principal) -> int | None:
        """Credit in microdollars, None for no account. Raises ``LedgerError``."""
        return await wallet_rpc.wallet_balance(self.rest, self._hotkey(principal))

    async def allowance(self, principal: Principal) -> Allowance:
        hotkey = self._hotkey(principal)
        try:
            credit = await wallet_rpc.wallet_balance(self.rest, hotkey)
        except LedgerError as e:
            log.warning("wallet allowance: ledger unreadable, denying: %s", e)
            return _unavailable()
        if (credit or 0) <= 0 and self._refresh is not None:
            try:
                await self._refresh(hotkey)
                credit = await wallet_rpc.wallet_balance(self.rest, hotkey)
            except LedgerError as e:
                log.warning("wallet allowance: ledger unreadable after refresh, denying: %s", e)
                return _unavailable()
            except Exception as e:  # noqa: BLE001 - a failed refresh is not a verdict
                log.warning("wallet allowance: gamma refresh failed: %s", type(e).__name__)
        if (credit or 0) > 0:
            # The reading goes with the answer: the exposure check reserves the request's
            # worst case against it. No free or stake tier: their limits are zero.
            # ``purchased_ever``: a hotkey account's only credit is gamma the customer
            # minted by burning alpha and spent here (``credits.gamma``, the one writer):
            # bought, never given.
            return with_readings(
                Allowance(ok=True, pay_tier=PayTier.PAID),
                LedgerReadings(
                    account=AccountState(
                        credit_micro=int(credit or 0),
                        requests_today=0,
                        cost_micro_today=0,
                        purchased_ever=True,
                    ),
                    platform=None,
                    limits=NO_FREE_TIER,
                ),
            )
        return Allowance(
            ok=False, pay_tier=None, message=MSG_NO_CREDIT, code=AllowanceCode.EXHAUSTED
        )

    async def settle(
        self,
        *,
        ref: str,
        principal: Principal,
        cost_micro: int,
        bill_micro: int,
        pay_tier: PayTier,
    ) -> int:
        """Record the spend once (idempotent on ``ref``); returns the balance in micro."""
        for name, v in (("cost_micro", cost_micro), ("bill_micro", bill_micro)):
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if not ref:
            raise ValueError("settle needs a request ref")
        if pay_tier is not PayTier.PAID:
            raise ValueError("a hotkey account has no free or stake tier")
        hotkey = self._hotkey(principal)
        try:
            return await wallet_rpc.settle_wallet_request(
                self.rest,
                ref=SETTLE_REF_PREFIX + ref,
                hotkey=hotkey,
                cost_micro=cost_micro,
                bill_micro=bill_micro,
            )
        except LedgerError as e:
            if e.detail in PERMANENT_SETTLE_DETAILS or e.status in PERMANENT_SETTLE_STATUSES:
                raise SettleRejected(e.detail or str(e)) from e
            raise


def _unavailable() -> Allowance:
    return Allowance(
        ok=False,
        pay_tier=None,
        message=MSG_LEDGER_UNAVAILABLE,
        code=AllowanceCode.LEDGER_UNAVAILABLE,
    )


__all__ = ["MSG_NO_CREDIT", "PERMANENT_SETTLE_DETAILS", "WalletBilling"]
