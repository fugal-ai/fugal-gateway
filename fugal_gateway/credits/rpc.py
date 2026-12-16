"""Every Supabase call the stake allowance makes, in one place.

The database side (functions and tables) is written by another lane in parallel. The
names below are agreed; the exact argument lists are likely but not final, so each call
builds its payload in exactly one function here. If the database lane changes an
argument, this is the only file to edit.

Agreed surface:

- ``link_wallet(p_user uuid, p_coldkey text, p_msg text, p_sig text)``
- ``grant_stake_allowance(p_user uuid, p_day date, p_micro bigint, p_basis jsonb)``,
  idempotent on (user, day)
- ``stake_allowance_state(p_user uuid)``: today's granted and remaining microdollars
- ``settle_request(..., p_tier 'stake', p_stake_micro)``: ``p_stake_micro`` is the part
  drawn from the allowance and ``p_bill_micro`` the part drawn from paid credit
- tables ``wallet_links(user_id, coldkey, ...)`` and
  ``stake_snapshots(coldkey, day, alpha_rao, block, stake_kind)``. ``stake_kind``
  ('total' | 'locked') is the column this lane needs ADDED to the database lane's table:
  it records which kind of stake ``alpha_rao`` holds, so a window never mixes them.

All money is integer microdollars; stake is integer rao. Errors are the billing
package's ``LedgerError`` (status set for an HTTP refusal), never a body or a key.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from fugal_gateway.billing.supabase import LedgerError, SupabaseRest
from fugal_gateway.contracts.types import SETTLE_REF_PREFIX

from .grants import KIND_LOCKED, KIND_TOTAL, SnapRow

RPC_LINK_WALLET = "/rpc/link_wallet"
RPC_GRANT = "/rpc/grant_stake_allowance"
RPC_STATE = "/rpc/stake_allowance_state"
RPC_SETTLE = "/rpc/settle_request"
INSUFFICIENT_ALLOWANCE = "insufficient_allowance"
INSUFFICIENT_CREDIT = "insufficient_credit"
TABLE_LINKS = "/wallet_links"
TABLE_SNAPSHOTS = "/stake_snapshots"

PAGE = 1000  # PostgREST's usual max-rows; we page explicitly so a cap never truncates


def _int(v: Any, what: str) -> int:
    """A bigint from PostgREST: a JSON integer or digit text, never a float or a bool."""
    if isinstance(v, bool):
        raise LedgerError(f"{what}: expected an integer")
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.lstrip("-").isdigit():
        return int(v)
    raise LedgerError(f"{what}: expected an integer")


def _unwrap_scalar(out: Any) -> Any:
    if isinstance(out, list) and len(out) == 1:
        out = out[0]
    if isinstance(out, Mapping) and len(out) == 1:
        out = next(iter(out.values()))
    return out


def _rows(out: Any, what: str) -> list[Mapping[str, Any]]:
    if out is None:
        return []
    if isinstance(out, Mapping):
        out = [out]
    if not isinstance(out, list) or not all(isinstance(r, Mapping) for r in out):
        raise LedgerError(f"{what}: unexpected row shape from supabase")
    return out


# --------------------------------------------------------------------------- wallet link


async def link_wallet(
    rest: SupabaseRest, *, user_id: str, coldkey: str, message: str, signature_hex: str
) -> None:
    """Record that ``user_id`` proved control of ``coldkey``. The signed message and the
    signature are stored with the link so anyone can re-verify it later."""
    await rest.call(
        RPC_LINK_WALLET,
        "POST",
        {"p_user": user_id, "p_coldkey": coldkey, "p_msg": message, "p_sig": signature_hex},
    )


async def list_wallet_links(rest: SupabaseRest) -> list[tuple[str, str]]:
    """Every (user_id, coldkey) link, paged in a stable order."""
    out: list[tuple[str, str]] = []
    offset = 0
    while True:
        rows = _rows(
            await rest.call(
                TABLE_LINKS,
                "GET",
                params={
                    "select": "user_id,coldkey",
                    "order": "coldkey.asc,user_id.asc",
                    "limit": str(PAGE),
                    "offset": str(offset),
                },
            ),
            "wallet_links",
        )
        for r in rows:
            uid, ck = r.get("user_id"), r.get("coldkey")
            if not isinstance(uid, str) or not isinstance(ck, str):
                raise LedgerError("wallet_links: user_id and coldkey must be text")
            out.append((uid, ck))
        if len(rows) < PAGE:
            return out
        offset += PAGE


# --------------------------------------------------------------------------- snapshots


KIND_COLUMN = "stake_kind"
Snapshot = SnapRow  # one stored row


async def read_snapshots(rest: SupabaseRest, first: date, last: date) -> list[Snapshot]:
    """Every snapshot row with ``first <= day <= last``."""
    out: list[Snapshot] = []
    offset = 0
    while True:
        rows = _rows(
            await rest.call(
                TABLE_SNAPSHOTS,
                "GET",
                params={
                    "select": f"coldkey,day,alpha_rao,block,{KIND_COLUMN}",
                    "and": f"(day.gte.{first.isoformat()},day.lte.{last.isoformat()})",
                    "order": "day.asc,coldkey.asc",
                    "limit": str(PAGE),
                    "offset": str(offset),
                },
            ),
            "stake_snapshots",
        )
        for r in rows:
            ck, day = r.get("coldkey"), r.get("day")
            if not isinstance(ck, str) or not isinstance(day, str):
                raise LedgerError("stake_snapshots: coldkey and day must be text")
            try:
                d = date.fromisoformat(day[:10])
            except ValueError as e:
                raise LedgerError("stake_snapshots: day is not a date") from e
            kind = r.get(KIND_COLUMN)
            if kind not in (KIND_TOTAL, KIND_LOCKED):
                raise LedgerError("stake_snapshots: stake_kind must be 'total' or 'locked'")
            out.append(
                Snapshot(
                    coldkey=ck,
                    day=d,
                    alpha_rao=_int(r.get("alpha_rao"), "alpha_rao"),
                    block=_int(r.get("block"), "block"),
                    kind=kind,
                )
            )
        if len(rows) < PAGE:
            return out
        offset += PAGE


async def insert_snapshots(rest: SupabaseRest, rows: Sequence[Snapshot]) -> None:
    """Insert new snapshot rows in one statement. The table is unique on (coldkey, day),
    so a concurrent job that got there first makes this raise ``LedgerError`` with status
    409; the caller re-reads and uses what is stored (first write wins)."""
    if not rows:
        return
    await rest.call(
        TABLE_SNAPSHOTS,
        "POST",
        [
            {
                "coldkey": s.coldkey,
                "day": s.day.isoformat(),
                "alpha_rao": s.alpha_rao,
                "block": s.block,
                KIND_COLUMN: s.kind,
            }
            for s in rows
        ],
    )


# --------------------------------------------------------------------------- grants


async def grant_stake_allowance(
    rest: SupabaseRest, *, user_id: str, day: date, micro: int, basis: Mapping[str, Any]
) -> int:
    """Grant ``micro`` for ``day`` and return the day's ``granted_micro`` as stored. The
    first grant for a (user, day) stands: a later call with another amount returns the
    first amount and changes nothing."""
    if isinstance(micro, bool) or not isinstance(micro, int) or micro <= 0:
        raise ValueError("a grant is a positive integer of microdollars")
    out = await rest.call(
        RPC_GRANT,
        "POST",
        {"p_user": user_id, "p_day": day.isoformat(), "p_micro": micro, "p_basis": dict(basis)},
    )
    return _int(_unwrap_scalar(out), "grant_stake_allowance granted_micro")


@dataclass(frozen=True)
class AllowanceState:
    """Today's stake allowance for one user, in microdollars."""

    granted_micro: int
    remaining_micro: int
    spent_micro: int = 0
    day: date | None = None


async def stake_allowance_state(rest: SupabaseRest, user_id: str) -> AllowanceState:
    """Exactly one row: ``day, granted_micro, spent_micro, remaining_micro`` (zeros for a
    user with no grant today)."""
    rows = _rows(await rest.call(RPC_STATE, "POST", {"p_user": user_id}), "stake_allowance_state")
    if len(rows) != 1:
        raise LedgerError("stake_allowance_state: expected exactly one row")
    r = rows[0]
    day = r.get("day")
    try:
        d = date.fromisoformat(day[:10]) if isinstance(day, str) else None
    except ValueError as e:
        raise LedgerError("stake_allowance_state: day is not a date") from e
    return AllowanceState(
        granted_micro=max(0, _int(r.get("granted_micro"), "granted_micro")),
        remaining_micro=max(0, _int(r.get("remaining_micro"), "remaining_micro")),
        spent_micro=max(0, _int(r.get("spent_micro"), "spent_micro")),
        day=d,
    )


# --------------------------------------------------------------------------- settlement


async def settle_stake(
    rest: SupabaseRest,
    *,
    ref: str,
    user_id: str,
    cost_micro: int,
    stake_micro: int,
    bill_micro: int,
    info: Any = None,
) -> int:
    """``settle_request`` for the stake tier: ``stake_micro`` comes from today's allowance
    and ``bill_micro`` from paid credit. Idempotent on the ref. A short allowance raises
    ``LedgerError`` with ``detail == "insufficient_allowance"``; an empty paid balance
    (when ``bill_micro > 0``) ``"insufficient_credit"``. Returns the credit balance in
    microdollars. ``ref`` is the bare request id; the ``gw:`` prefix is added here. The
    database treats a replay as the same settlement when user, cost, tier and the TOTAL
    ``stake_micro + bill_micro`` match, whatever the split."""
    payload: dict[str, Any] = {
        "p_ref": SETTLE_REF_PREFIX + ref,
        "p_user": user_id,
        "p_cost_micro": cost_micro,
        "p_bill_micro": bill_micro,
        "p_tier": "stake",
        "p_stake_micro": stake_micro,
    }
    if info is not None:
        # The settle detail (``billing.supabase.SettleInfo``, settle detail on): the same
        # function takes it on every tier, so the key's spend counts here too.
        payload.update(info.params())
    out = await rest.call(RPC_SETTLE, "POST", payload)
    return _int(_unwrap_scalar(out), "settle_request balance")
