"""Every database call for hotkey (wallet) accounts, in one place.

The functions and table are written by the database lane; this module codes against the
signatures it was given:

- ``credit_gamma(p_netuid int, p_service_hotkey text, p_customer_hotkey text,
  p_new_total numeric, p_block bigint) returns table(balance_micro bigint,
  credited_micro bigint)``: compare-and-set on the running total. ``p_new_total`` is the
  chain's ``GammaSpent`` total in the chain's smallest unit (10^9 per gamma; one unit is
  one nanodollar), sent as a whole number. The database credits
  ``floor(new/1000) - floor(old/1000)`` microdollars, so sub-microdollar remainders carry
  over; ``credited_micro`` is 0 when the total is not higher. A higher total at an older
  block raises; a zero total creates no cursor.
- ``settle_wallet_request(p_ref text, p_hotkey text, p_cost_micro bigint,
  p_bill_micro bigint)``: idempotent on ``p_ref``; returns the balance. Raises with the
  machine code (``LedgerError.detail``) ``insufficient_credit`` or ``no_account``.
- table ``wallet_accounts(hotkey, credit_micro)``.

Errors and logging follow ``billing/supabase.py``: ``LedgerError`` from ``SupabaseRest``,
no header, key or body in any message.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fugal_gateway.billing.supabase import LedgerError, SupabaseRest, _first_row, _int

RPC_CREDIT_GAMMA = "/rpc/credit_gamma"
RPC_SETTLE_WALLET = "/rpc/settle_wallet_request"
TABLE_WALLET_ACCOUNTS = "/wallet_accounts"
LIST_PAGE = 1000

# Machine codes settle_wallet_request raises with (``LedgerError.detail``). Both permanent.
DETAIL_INSUFFICIENT_CREDIT = "insufficient_credit"
DETAIL_NO_ACCOUNT = "no_account"


@dataclass(frozen=True)
class GammaCredit:
    """What one ``credit_gamma`` call did: the balance after it, and what it credited
    (0 when the total was not higher)."""

    balance_micro: int
    credited_micro: int


def _scalar(out: Any, what: str) -> int:
    """A scalar function result, tolerating PostgREST's one-row wrappings."""
    if isinstance(out, list) and len(out) == 1:
        out = out[0]
    if isinstance(out, Mapping) and len(out) == 1:
        out = next(iter(out.values()))
    return _int(out, what)


async def credit_gamma(
    rest: SupabaseRest,
    *,
    netuid: int,
    service_hotkey: str,
    customer_hotkey: str,
    new_total_units: int,
    block: int,
) -> GammaCredit:
    """Credit what the total has grown by. Raises ``LedgerError``."""
    if isinstance(new_total_units, bool) or not isinstance(new_total_units, int):
        raise ValueError("new_total_units must be an integer")
    out = await rest.call(
        RPC_CREDIT_GAMMA,
        "POST",
        {
            "p_netuid": netuid,
            "p_service_hotkey": service_hotkey,
            "p_customer_hotkey": customer_hotkey,
            "p_new_total": new_total_units,  # a JSON integer: exact, any size
            "p_block": block,
        },
    )
    row = _first_row(out)
    if row is None:
        raise LedgerError("credit_gamma: no row returned")
    return GammaCredit(
        balance_micro=_int(row.get("balance_micro"), "credit_gamma balance_micro"),
        credited_micro=_int(row.get("credited_micro"), "credit_gamma credited_micro"),
    )


async def settle_wallet_request(
    rest: SupabaseRest, *, ref: str, hotkey: str, cost_micro: int, bill_micro: int
) -> int:
    """Record one request's spend once; returns the balance in microdollars. Raises
    ``LedgerError``; when the function raised, ``status`` is 400 and ``detail`` carries
    its code (``insufficient_credit``, ``no_account``)."""
    out = await rest.call(
        RPC_SETTLE_WALLET,
        "POST",
        {
            "p_ref": ref,
            "p_hotkey": hotkey,
            "p_cost_micro": cost_micro,
            "p_bill_micro": bill_micro,
        },
    )
    return _scalar(out, "settle_wallet_request balance")


async def wallet_balance(rest: SupabaseRest, hotkey: str) -> int | None:
    """The hotkey account's credit in microdollars, or None when it has no account."""
    rows = await rest.call(
        TABLE_WALLET_ACCOUNTS,
        params={"hotkey": "eq." + hotkey, "select": "credit_micro"},
    )
    row = _first_row(rows)
    if row is None:
        return None
    return _int(row.get("credit_micro"), "credit_micro")


async def list_wallet_hotkeys(rest: SupabaseRest, *, page: int = LIST_PAGE) -> list[str]:
    """Every hotkey with an account, paged and ordered so a page boundary is stable."""
    out: list[str] = []
    offset = 0
    while True:
        rows = await rest.call(
            TABLE_WALLET_ACCOUNTS,
            params={
                "select": "hotkey",
                "order": "hotkey.asc",
                "limit": str(page),
                "offset": str(offset),
            },
        )
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            raise LedgerError("wallet_accounts: unexpected shape")
        for r in rows:
            hk = r.get("hotkey") if isinstance(r, Mapping) else None
            if not isinstance(hk, str) or not hk:
                raise LedgerError("wallet_accounts: row without a hotkey")
            out.append(hk)
        if len(rows) < page:
            return out
        offset += page


__all__ = [
    "DETAIL_INSUFFICIENT_CREDIT",
    "DETAIL_NO_ACCOUNT",
    "GammaCredit",
    "RPC_CREDIT_GAMMA",
    "RPC_SETTLE_WALLET",
    "TABLE_WALLET_ACCOUNTS",
    "credit_gamma",
    "list_wallet_hotkeys",
    "settle_wallet_request",
    "wallet_balance",
]
