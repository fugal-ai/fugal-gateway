"""Stake allowance maths: config, eligible stake, and the daily grant. Pure and integer.

The pilot shares a fixed daily dollar budget between holders in proportion to stake:

    grant_i = min(per_user_cap_micro, budget_day_micro * stake_i // total_stake)

Everything is computed from the stored ``stake_snapshots`` rows of the window (the grant
day and the ``WINDOW_DAYS - 1`` days before it), so a rerun for the same day computes
the same numbers whatever happened to the links in between.

- A day with NO snapshot rows at all is a snapshot outage (the job did not run). It is
  skipped, not counted as zero. Fewer than ``MIN_VALID_DAYS`` valid days in the window
  grants nothing. The grant day itself must be valid.
- A coldkey's eligible stake is the minimum of its value over the valid days. A coldkey
  with no row on a valid day counts as zero for that day (it was not linked, or held
  nothing), so stake borrowed for one day, or a coldkey linked yesterday, earns nothing.
- ``stake_i`` is the sum of the eligible stake of the coldkeys the user has linked now.
  (Minimum per coldkey, then summed: moving stake between two of your own coldkeys
  inside the window lowers what counts. That is the price of a denominator that does not
  depend on the links.)
- ``total_stake`` is the eligible stake of EVERY coldkey in the window's rows, linked now
  or not. A coldkey that has been unlinked, or linked to two users, earns nothing but
  stays in the denominator, and users below ``min_stake_rao`` get nothing but stay in it
  too. So ``sum(stake_i) <= total_stake`` and, with floor division, the grants never add
  up to more than the budget (the property test pins this). A zero total grants nothing.
- Each row records whether it holds total or conviction-locked stake. A window that
  mixes the two kinds, or whose kind is not the configured one, grants nothing.

Every grant carries a ``basis`` holding each input, so anyone can recompute it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from fugal_gateway.contracts.money import PICO_PER_MICRO, ceil_div, usd_text_to_pico

RULE_VERSION = "stake-allowance/2"
WINDOW_DAYS = 7
RAO_PER_ALPHA = 10**9
_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE = frozenset({"", "0", "false", "no", "off"})


def usd_text_to_micro_floor(text: str) -> int:
    """Dollars as text to microdollars, rounded DOWN: these are amounts we give away, so
    rounding favours the platform."""
    return usd_text_to_pico(text, round_up=False) // PICO_PER_MICRO


def alpha_text_to_rao_ceil(text: str) -> int:
    """Alpha as text to rao, rounded UP (a threshold: the stricter side). Parsed exactly
    with the money module's decimal parser (12 places), then scaled to rao's 9."""
    return ceil_div(usd_text_to_pico(text, round_up=True), 10**12 // RAO_PER_ALPHA)


def _bool(text: str, name: str) -> bool:
    v = text.strip().lower()
    if v in _BOOL_TRUE:
        return True
    if v in _BOOL_FALSE:
        return False
    raise ValueError(f"{name} must be true or false")


@dataclass(frozen=True)
class StakeConfig:
    """The stake allowance pilot. A budget of 0 disables it (the default)."""

    budget_day_micro: int = 0
    per_user_cap_micro: int = 1_000_000
    min_stake_rao: int = 1 * RAO_PER_ALPHA
    locked_only: bool = False
    netuid: int = 70
    # Wallet-link challenges: the HMAC secret that proves a challenge was issued here.
    # Empty means a random per-process secret (challenges then die with the process).
    link_secret: str = field(default="", repr=False)
    challenge_ttl_s: int = 600
    site_host: str = "fugalai.com"

    def __post_init__(self) -> None:
        for name in ("budget_day_micro", "per_user_cap_micro", "min_stake_rao", "netuid"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if not re.fullmatch(r"[a-z0-9.-]{1,253}", self.site_host):
            raise ValueError("site_host must be a plain lower-case host name")
        if self.challenge_ttl_s <= 0:
            raise ValueError("challenge_ttl_s must be positive")

    @property
    def enabled(self) -> bool:
        return self.budget_day_micro > 0 and self.per_user_cap_micro > 0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> StakeConfig:
        e = os.environ if env is None else env

        def text(name: str, default: str) -> str:
            v = (e.get(name) or "").strip()
            return v if v else default

        return cls(
            budget_day_micro=usd_text_to_micro_floor(text("FUGAL_STAKE_BUDGET_DAY_USD", "0")),
            per_user_cap_micro=usd_text_to_micro_floor(text("FUGAL_STAKE_PER_USER_CAP_USD", "1")),
            min_stake_rao=alpha_text_to_rao_ceil(text("FUGAL_STAKE_MIN_ALPHA", "1")),
            locked_only=_bool(text("FUGAL_STAKE_LOCKED_ONLY", "false"), "FUGAL_STAKE_LOCKED_ONLY"),
            netuid=int(text("FUGAL_STAKE_NETUID", "70")),
            link_secret=text("FUGAL_WALLET_LINK_SECRET", ""),
            challenge_ttl_s=int(text("FUGAL_WALLET_LINK_TTL_S", "600")),
            site_host=text("FUGAL_SITE_HOST", "fugalai.com"),
        )


# --------------------------------------------------------------------------- eligibility

MIN_VALID_DAYS = 4
KIND_TOTAL = "total"
KIND_LOCKED = "locked"


def stake_kind(locked_only: bool) -> str:
    return KIND_LOCKED if locked_only else KIND_TOTAL


def window(day: date, days: int = WINDOW_DAYS) -> list[date]:
    """The grant day and the ``days - 1`` days before it, oldest first."""
    return [day - timedelta(days=i) for i in range(days - 1, -1, -1)]


@dataclass(frozen=True)
class SnapRow:
    coldkey: str
    day: date
    alpha_rao: int
    block: int
    kind: str


@dataclass(frozen=True)
class WindowStakes:
    """Eligibility for one grant day. ``reason`` set means grant nothing."""

    day: date
    valid_days: tuple[date, ...]
    skipped_days: tuple[date, ...]
    per_coldkey: Mapping[str, int]  # eligible stake of every coldkey in the window's rows
    total: int
    kind: str | None
    reason: str = ""


def window_stakes(
    rows: Iterable[SnapRow],
    day: date,
    *,
    kind: str,
    days: int = WINDOW_DAYS,
    min_valid_days: int = MIN_VALID_DAYS,
) -> WindowStakes:
    """Per-coldkey eligible stake for ``day`` from the stored snapshot rows."""
    w = window(day, days)
    inside = [r for r in rows if w[0] <= r.day <= w[-1]]
    present = {r.day for r in inside}
    valid = tuple(d for d in w if d in present)
    skipped = tuple(d for d in w if d not in present)
    kinds = sorted({r.kind for r in inside})

    def refuse(reason: str) -> WindowStakes:
        return WindowStakes(day, valid, skipped, {}, 0, kinds[0] if kinds else None, reason)

    if day not in present:
        return refuse("no snapshot stored for the grant day")
    if len(valid) < min_valid_days:
        return refuse(f"only {len(valid)} of {days} days have snapshots (need {min_valid_days})")
    if len(kinds) > 1:
        return refuse("the window mixes total and locked-only snapshots")
    if kinds[0] != kind:
        return refuse(f"the window's snapshots are {kinds[0]} stake but the rule counts {kind}")
    values = {(r.coldkey, r.day): r.alpha_rao for r in inside}
    per = {
        ck: min(values.get((ck, d), 0) for d in valid) for ck in sorted({r.coldkey for r in inside})
    }
    return WindowStakes(day, valid, skipped, per, sum(per.values()), kinds[0])


def user_stakes(
    links_by_user: Mapping[str, Iterable[str]], per_coldkey: Mapping[str, int]
) -> dict[str, int]:
    """Each user's stake: the sum over the coldkeys linked to them NOW. Pass each
    coldkey under at most one user (a shared coldkey counts for nobody)."""
    return {
        u: sum(per_coldkey.get(ck, 0) for ck in dict.fromkeys(cks))
        for u, cks in links_by_user.items()
    }


# --------------------------------------------------------------------------- grants


@dataclass(frozen=True)
class GrantInputs:
    budget_day_micro: int
    per_user_cap_micro: int
    min_stake_rao: int


def grant_for(stake: int, total: int, g: GrantInputs) -> int:
    """One user's grant, in microdollars."""
    if total <= 0 or stake <= 0 or stake < g.min_stake_rao:
        return 0
    return min(g.per_user_cap_micro, g.budget_day_micro * stake // total)


def compute_grants(stakes: Mapping[str, int], total: int, g: GrantInputs) -> dict[str, int]:
    """Grants for every user with a positive one. Needs ``sum(stakes) <= total`` (each
    user's stake is part of the total), which makes ``sum(result) <= budget``."""
    for v in (total, g.budget_day_micro, g.per_user_cap_micro, g.min_stake_rao, *stakes.values()):
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError("grant inputs must be non-negative integers")
    if sum(stakes.values()) > total:
        raise ValueError("users' stake exceeds the total it is a part of")
    out: dict[str, int] = {}
    for user in sorted(stakes):
        n = grant_for(stakes[user], total, g)
        if n > 0:
            out[user] = n
    return out


def grant_basis(
    *,
    ws: WindowStakes,
    stake_rao: int,
    g: GrantInputs,
    grant_micro: int,
    coldkeys: Iterable[str],
    rows: Iterable[SnapRow],
    netuid: int,
) -> dict[str, Any]:
    """What is stored with a grant. ``stake_rao`` is recomputed from ``snapshots`` (the
    user's rows) by the window rule over ``valid_days``; ``total_stake_rao`` the same way
    over every row of ``stake_snapshots`` for the window. Then
    ``min(per_user_cap_micro, budget_day_micro * stake_rao // total_stake_rao)``.
    Amounts are JSON integers (Python's json keeps them exact)."""
    cks = sorted(set(coldkeys))
    mine = sorted((r for r in rows if r.coldkey in cks), key=lambda r: (r.day, r.coldkey))
    day_blocks = [r.block for r in mine if r.day == ws.day]
    return {
        "rule": RULE_VERSION,
        "formula": "min(per_user_cap_micro, budget_day_micro * stake_rao // total_stake_rao)",
        "day": ws.day.isoformat(),
        "stake_rao": stake_rao,
        "total_stake_rao": ws.total,
        "budget_day_micro": g.budget_day_micro,
        "per_user_cap_micro": g.per_user_cap_micro,
        "min_stake_rao": g.min_stake_rao,
        "grant_micro": grant_micro,
        "window_days": WINDOW_DAYS,
        "min_valid_days": MIN_VALID_DAYS,
        "valid_days": [d.isoformat() for d in ws.valid_days],
        "skipped_days": [d.isoformat() for d in ws.skipped_days],
        "stake_kind": ws.kind,
        "netuid": netuid,
        "coldkeys": cks,
        "block": max(day_blocks) if day_blocks else None,
        "snapshots": [[r.coldkey, r.day.isoformat(), r.alpha_rao, r.block] for r in mine],
    }
