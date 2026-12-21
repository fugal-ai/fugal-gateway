"""Lock allowance maths (tokenomics v8, rule 1): config, the day record, the daily
grant. Pure and integer.

Rule 1 of the v8 design (spec sections 3.4 and 4.2 A): a holder who locks alpha to the
subnet owner's hotkey is granted, each UTC day, a share of the day's miner pool:

    E        = FUGAL_OWNER_COLDKEYS, plus the chain's SubnetOwner (Fugal Labs' wallets)
    H_pub    = max(0, TotalAlphaStaked[netuid] - sum over c in E of stake(c))
    l_pub    = min(H_pub, max(0, locked_to_owner_hotkey - sum over c in E of owner_lock(c)))
    l_u      = sum over the user's linked coldkeys NOT in E of owner_lock(c)
    grant_u  = floor(pool_day_micro * l_u * (H_pub - l_pub) / H_pub**2)
               (0 when H_pub is 0 or l_u is below the minimum)

    pool_day_rao   = epochs_per_day * pool_alpha_rao(emission, miner_share, mech_split)
                     (the finalizer's one-epoch pool, ``finalizer.artifact.pool_alpha_rao``,
                     times the epochs in a day: 7200 blocks // blocks per epoch, 20 on
                     mainnet)
    pool_day_micro = floor(pool_day_rao * min(spot, moving) * tao_usd_micro / 10**18)

``owner_lock(c)`` is the coldkey's conviction lock on the subnet, rolled forward to the
block, when it points at the owner hotkey, and 0 otherwise. With ``L = l_pub / H_pub`` the
day's grants add up to at most ``pool_day_micro * L * (1 - L) <= pool_day_micro / 4``: every
user's ``l_u`` is part of ``l_pub`` (a wallet in E is not counted for anyone, and the
users' locks are read from the same block as the total), and every product is taken
before the one division, rounded down.

Alpha is priced at the SMALLER of the spot and the moving price (the pool takes the
larger): a trade that pushes the spot price up at the snapshot cannot raise an allowance.

Everything a grant depends on is fixed once a day in a ``DayRecord`` (the values, not
just the block), so a rerun computes the same grants without the chain. Each grant's
``basis`` carries what is needed to recompute it.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from fugal_gateway.chain import keys
from fugal_gateway.chain.reader import PoolInputs, SubnetLockState
from fugal_gateway.contracts.money import PICO_PER_MICRO, ceil_div, usd_text_to_pico

RULE_VERSION = "lock-allowance/1"
WINDOW_DAYS = 1
RAO_PER_ALPHA = 10**9
BLOCKS_PER_DAY = 7200  # 12-second blocks
SECONDS_PER_BLOCK = 12
KIND_TOTAL = "total"
KIND_LOCKED = "locked"
FORMULA = "floor(pool_day_micro * l_u * (h_pub - l_pub) / h_pub**2)"
# The pilot's settings (stake-allowance/2), removed with the v8 rule. Set, they are a
# start-up problem while a stake feature is on (``config.StakeGrantsConfig``), so nobody
# believes a budget or a cap is still applied.
RETIRED_STAKE_ENV = (
    "FUGAL_STAKE_BUDGET_DAY_USD",
    "FUGAL_STAKE_PER_USER_CAP_USD",
    "FUGAL_STAKE_LOCKED_ONLY",
)


def usd_text_to_micro_floor(text: str) -> int:
    """Dollars as text to microdollars, rounded DOWN: these are amounts we give away, so
    rounding favours the platform."""
    return usd_text_to_pico(text, round_up=False) // PICO_PER_MICRO


def alpha_text_to_rao_ceil(text: str) -> int:
    """Alpha as text to rao, rounded UP (a threshold: the stricter side). Parsed exactly
    with the money module's decimal parser (12 places), then scaled to rao's 9."""
    return ceil_div(usd_text_to_pico(text, round_up=True), 10**12 // RAO_PER_ALPHA)


def is_ss58(address: Any) -> bool:
    if not isinstance(address, str):
        return False
    try:
        keys.ss58_decode(address)
    except keys.KeyError_:
        return False
    return True


def parse_owner_coldkeys(text: str) -> tuple[str, ...]:
    """``FUGAL_OWNER_COLDKEYS``: comma-separated SS58 addresses, each checked (checksum
    and prefix), duplicates dropped, sorted."""
    out = []
    for i, part in enumerate(p.strip() for p in text.split(",")):
        if not part:
            continue
        if not is_ss58(part):
            raise ValueError(f"FUGAL_OWNER_COLDKEYS entry {i + 1} is not an SS58 address")
        out.append(part)
    return tuple(sorted(set(out)))


@dataclass(frozen=True)
class StakeConfig:
    """The lock allowance and the wallet link. ``owner_coldkeys`` are Fugal Labs' own
    coldkeys (E): excluded from public alpha and from every user's lock. The job always
    adds the chain's SubnetOwner to them."""

    min_stake_rao: int = 1 * RAO_PER_ALPHA
    netuid: int = 70
    owner_coldkeys: tuple[str, ...] = ()
    # Wallet-link challenges: the HMAC secret that proves a challenge was issued here.
    # Empty means a random per-process secret (challenges then die with the process).
    link_secret: str = field(default="", repr=False)
    challenge_ttl_s: int = 600
    site_host: str = "fugalai.com"

    def __post_init__(self) -> None:
        for name in ("min_stake_rao", "netuid"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if not re.fullmatch(r"[a-z0-9.-]{1,253}", self.site_host):
            raise ValueError("site_host must be a plain lower-case host name")
        if self.challenge_ttl_s <= 0:
            raise ValueError("challenge_ttl_s must be positive")
        if any(not is_ss58(c) for c in self.owner_coldkeys):
            raise ValueError("owner_coldkeys must be SS58 addresses")

    @property
    def enabled(self) -> bool:
        """The grant rule can run: Fugal Labs' wallets are named. (Whether it runs is the
        feature flag, ``FUGAL_GATEWAY_STAKE_GRANTS``.)"""
        return bool(self.owner_coldkeys)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> StakeConfig:
        e = os.environ if env is None else env

        def text(name: str, default: str) -> str:
            v = (e.get(name) or "").strip()
            return v if v else default

        return cls(
            min_stake_rao=alpha_text_to_rao_ceil(text("FUGAL_STAKE_MIN_ALPHA", "1")),
            netuid=int(text("FUGAL_STAKE_NETUID", "70")),
            owner_coldkeys=parse_owner_coldkeys(text("FUGAL_OWNER_COLDKEYS", "")),
            link_secret=text("FUGAL_WALLET_LINK_SECRET", ""),
            challenge_ttl_s=int(text("FUGAL_WALLET_LINK_TTL_S", "600")),
            site_host=text("FUGAL_SITE_HOST", "fugalai.com"),
        )


def retired_stake_settings(env: Mapping[str, str]) -> list[str]:
    """The pilot's removed settings that are still set (names only, never values)."""
    return [n for n in RETIRED_STAKE_ENV if (env.get(n) or "").strip()]


# --------------------------------------------------------------------------- pool


def _nonneg(v: Any, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ValueError(f"{what} must be a non-negative integer")
    return v


def epochs_per_day(blocks_per_epoch: int) -> int:
    """Whole epochs in a day of 7200 blocks (20 at mainnet's 360), rounded down."""
    bpe = _nonneg(blocks_per_epoch, "blocks_per_epoch")
    if not 1 <= bpe <= BLOCKS_PER_DAY:
        raise ValueError("blocks_per_epoch must be between 1 and 7200")
    return BLOCKS_PER_DAY // bpe


def grant_alpha_price_ppb(inputs: PoolInputs) -> int:
    """TAO per alpha x 1e9 for the allowance: min(spot, moving). A reader that does not
    report both prices cannot price an allowance."""
    spot, moving = inputs.alpha_price_spot_ppb, inputs.alpha_price_moving_ppb
    if spot is None or moving is None:
        raise ValueError("the chain reader did not report the spot and moving alpha prices")
    return min(_nonneg(spot, "spot price"), _nonneg(moving, "moving price"))


def pool_day_rao(inputs: PoolInputs, n_epochs: int) -> int:
    from fugal_gateway.finalizer.artifact import pool_alpha_rao

    epoch = pool_alpha_rao(inputs.emission_alpha_rao, inputs.miner_share_ppb, inputs.mech_split_u16)
    return _nonneg(n_epochs, "epochs_per_day") * epoch


def rao_to_micro(rao: int, price_ppb: int, tao_usd_micro: int) -> int:
    """Alpha (rao) in microdollars, rounded down: rao/1e9 alpha x price/1e9 TAO x micro."""
    return (
        _nonneg(rao, "rao") * _nonneg(price_ppb, "price") * _nonneg(tao_usd_micro, "tao_usd")
    ) // 10**18


# --------------------------------------------------------------------------- formula


def public_shares(
    total_staked_rao: int, excluded_stake_rao: int, total_locked_rao: int, excluded_locked_rao: int
) -> tuple[int, int]:
    """(H_pub, l_pub): public alpha and the public part locked to the owner hotkey."""
    h = max(0, _nonneg(total_staked_rao, "total") - _nonneg(excluded_stake_rao, "excluded"))
    locked = max(
        0, _nonneg(total_locked_rao, "locked") - _nonneg(excluded_locked_rao, "excluded lock")
    )
    return h, min(h, locked)


def allowance_micro(
    pool_micro: int, l_u: int, h_pub: int, l_pub: int, *, min_stake_rao: int = 0
) -> int:
    """One user's grant: floor(pool * l_u * (H_pub - l_pub) / H_pub**2)."""
    for v, what in ((pool_micro, "pool"), (l_u, "l_u"), (h_pub, "h_pub"), (l_pub, "l_pub")):
        _nonneg(v, what)
    if l_pub > h_pub:
        raise ValueError("l_pub exceeds h_pub")
    if h_pub == 0 or l_u == 0 or l_u < min_stake_rao:
        return 0
    return pool_micro * l_u * (h_pub - l_pub) // (h_pub * h_pub)


def lockers_reserve(pool: int, h_pub: int, l_pub: int) -> int:
    """What the lockers can take of ``pool`` (any unit): floor(pool * L * (1 - L))."""
    _nonneg(pool, "pool")
    if h_pub <= 0:
        return 0
    return pool * l_pub * (h_pub - l_pub) // (h_pub * h_pub)


# --------------------------------------------------------------------------- the day


@dataclass(frozen=True)
class DayRecord:
    """Everything a day's grants depend on, read at ONE finalized block before anything
    was written, kept in control's local store (``credits.lockstore``). Values, not just
    the block: a rerun reads no chain.

    ``locks`` is what the day's ``stake_snapshots`` rows hold: each coldkey linked at the
    snapshot and its lock pointed at the owner hotkey (0 when it has none). ``owners`` is
    who each coldkey was linked to at the snapshot (a coldkey linked to several users is
    left out): the day's grants go ONLY to these pairs, and only while the link still
    stands, so a coldkey moved to another account after the snapshot is not granted twice.
    ``taken_at`` is when the snapshot block was read (unix seconds; for a record rebuilt
    after the store was lost, estimated from the head at 12 s a block) and ``late_s`` how
    long after 00:00 UTC of ``day`` that was."""

    day: date
    block: int
    netuid: int
    rule: str
    subnet_owner_coldkey: str
    owner_hotkey: str
    excluded_coldkeys: tuple[str, ...]  # E as used: FUGAL_OWNER_COLDKEYS + SubnetOwner
    total_alpha_staked_rao: int
    excluded_stake_rao: int
    total_owner_locked_rao: int
    excluded_locked_rao: int
    h_pub_rao: int
    l_pub_rao: int
    epochs_per_day: int
    pool_day_rao: int
    alpha_price_spot_ppb: int
    alpha_price_moving_ppb: int
    alpha_price_ppb: int  # min(spot, moving)
    tao_usd_micro: int
    pool_day_micro: int
    min_stake_rao: int
    locks: Mapping[str, int] = field(default_factory=dict)
    owners: Mapping[str, str] = field(default_factory=dict)
    taken_at: int = 0
    late_s: int = 0
    # Every PUBLIC wallet's lock pointed at the owner hotkey at the snapshot, above zero
    # (2026-12-21, for the public feed's ``top_locks``): from the chain read alone
    # (``SubnetLockState.owner_locks`` less ``excluded_coldkeys``), never from the wallet
    # links. Kept OUT of ``to_json`` and stored in its own table (``credits.lockstore``), so
    # a build before it still reads every record. None: a record without it (an older one).
    public_locks: Mapping[str, int] | None = field(default=None, compare=False)

    def covers(self, block: int) -> bool:
        """Whether ``block`` falls in this record's UTC day, estimated from the snapshot's
        block and time at 12 s a block: blocks before the snapshot (between 00:00 and
        the snapshot) and blocks of a later day are not covered."""
        if block < self.block:
            return False
        at = self.taken_at + (block - self.block) * SECONDS_PER_BLOCK
        return datetime.fromtimestamp(at, UTC).date() == self.day

    @property
    def l_numerator(self) -> int:
        """L = l_numerator / l_denominator (l_pub / H_pub)."""
        return self.l_pub_rao

    @property
    def l_denominator(self) -> int:
        return self.h_pub_rao

    def reserve(self, pool: int) -> int:
        """The lockers' reserve of ``pool`` under this day's L: floor(pool L (1 - L))."""
        return lockers_reserve(pool, self.h_pub_rao, self.l_pub_rao)

    def to_json(self) -> str:
        d = asdict(self)
        del d["public_locks"]  # its own table: the record's text stays what it was
        d["day"] = self.day.isoformat()
        d["excluded_coldkeys"] = list(self.excluded_coldkeys)
        d["locks"] = dict(sorted(self.locks.items()))
        d["owners"] = dict(sorted(self.owners.items()))
        return json.dumps(d, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> DayRecord:
        d = json.loads(text)
        d.pop("public_locks", None)
        d["day"] = date.fromisoformat(d["day"])
        d["excluded_coldkeys"] = tuple(d["excluded_coldkeys"])
        d["locks"] = {str(k): int(v) for k, v in d["locks"].items()}
        d["owners"] = {str(k): str(v) for k, v in d.get("owners", {}).items()}
        rec = cls(**d)
        for name, v in asdict(rec).items():
            if name.endswith(("_rao", "_ppb", "_micro")) or name in ("block", "epochs_per_day"):
                _nonneg(v, name)
        return rec


def build_day_record(
    *,
    day: date,
    block: int,
    netuid: int,
    inputs: PoolInputs,
    state: SubnetLockState,
    excluded_stakes: Mapping[str, int],
    owner_coldkeys: Iterable[str],
    linked_coldkeys: Iterable[str],
    n_epochs: int,
    min_stake_rao: int,
    owners: Mapping[str, str] | None = None,
    taken_at: int = 0,
) -> DayRecord:
    """The day record from reads made at ``block``. ``excluded_stakes`` must hold the
    stake of every coldkey in E (``excluded_set``). ``owners``: coldkey -> user at the
    snapshot; ``taken_at``: when the block was read (unix seconds)."""
    if state.block != block:
        raise ValueError("the lock state was read at another block")
    excluded = excluded_set(owner_coldkeys, state.subnet_owner_coldkey)
    missing = [c for c in excluded if c not in excluded_stakes]
    if missing:
        raise ValueError("the stake of an excluded wallet was not read")
    ex_stake = sum(_nonneg(excluded_stakes[c], "stake") for c in excluded)
    ex_locked = sum(state.owner_locked(c) for c in excluded)
    h, lp = public_shares(
        state.total_alpha_staked_rao, ex_stake, state.total_owner_hotkey_locked_rao, ex_locked
    )
    price = grant_alpha_price_ppb(inputs)
    pool_rao = pool_day_rao(inputs, n_epochs)
    return DayRecord(
        day=day,
        block=block,
        netuid=netuid,
        rule=RULE_VERSION,
        subnet_owner_coldkey=state.subnet_owner_coldkey,
        owner_hotkey=state.subnet_owner_hotkey,
        excluded_coldkeys=excluded,
        total_alpha_staked_rao=state.total_alpha_staked_rao,
        excluded_stake_rao=ex_stake,
        total_owner_locked_rao=state.total_owner_hotkey_locked_rao,
        excluded_locked_rao=ex_locked,
        h_pub_rao=h,
        l_pub_rao=lp,
        epochs_per_day=n_epochs,
        pool_day_rao=pool_rao,
        alpha_price_spot_ppb=inputs.alpha_price_spot_ppb or 0,
        alpha_price_moving_ppb=inputs.alpha_price_moving_ppb or 0,
        alpha_price_ppb=price,
        tao_usd_micro=inputs.tao_usd_micro,
        pool_day_micro=rao_to_micro(pool_rao, price, inputs.tao_usd_micro),
        min_stake_rao=min_stake_rao,
        locks={ck: state.owner_locked(ck) for ck in sorted(set(linked_coldkeys))},
        owners=dict(sorted((owners or {}).items())),
        taken_at=taken_at,
        late_s=max(0, taken_at - midnight(day)),
        public_locks=public_locks_of(state, excluded),
    )


def public_locks_of(state: SubnetLockState, excluded: Iterable[str]) -> dict[str, int]:
    """Every coldkey whose lock points at the owner hotkey, with its amount above zero, less
    the excluded wallets (Fugal Labs' own and the subnet owner): public chain data, read at
    the snapshot's block. Built from the chain read only; the wallet links play no part."""
    out = set(excluded)
    return {
        ck: _nonneg(v, "lock")
        for ck, v in sorted(state.owner_locks.items())
        if ck not in out and v > 0
    }


def midnight(day: date) -> int:
    """00:00 UTC of ``day``, unix seconds."""
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())


def granted_links(
    record: DayRecord,
    current: Iterable[tuple[str, str]],
    verified_at: Mapping[tuple[str, str], int | None] | None = None,
) -> dict[str, list[str]]:
    """user -> coldkeys that may be granted for the record's day: the snapshot's pairs
    (``record.owners``) whose link still stands now. A coldkey unlinked, or moved to
    another account, after the snapshot is dropped for the day; a coldkey linked after it
    is not added (it earns from the next day).

    ``verified_at`` (each current link's ``wallet_links.verified_at``, unix seconds): a
    link verified AFTER the snapshot was taken (``record.taken_at``), or whose time is not
    known, is never granted for the day (2026-12-19). This matters for a record REBUILT
    after control's store was lost, whose owners are the links standing at the rebuild:
    a coldkey linked between the snapshot and the rebuild would otherwise earn for a day
    it was not linked at the snapshot. (A rebuilt record's ``taken_at`` is estimated at
    12 s a block, so the rule is as exact as that estimate.) None: not applied."""
    now: dict[str, set[str]] = {}
    for uid, ck in current:
        now.setdefault(ck, set()).add(uid)
    out: dict[str, list[str]] = {}
    for ck, uid in sorted(record.owners.items()):
        if now.get(ck) != {uid}:
            continue
        if verified_at is not None:
            at = verified_at.get((uid, ck))
            if at is None or at > record.taken_at:
                continue
        out.setdefault(uid, []).append(ck)
    return out


def excluded_set(owner_coldkeys: Iterable[str], subnet_owner: str) -> tuple[str, ...]:
    """E: the configured Fugal Labs coldkeys and the chain's subnet owner, sorted."""
    return tuple(sorted({*owner_coldkeys, subnet_owner}))


# --------------------------------------------------------------------------- grants


@dataclass(frozen=True)
class SnapRow:
    coldkey: str
    day: date
    alpha_rao: int
    block: int
    kind: str


def user_locks(
    links_by_user: Mapping[str, Iterable[str]],
    per_coldkey: Mapping[str, int],
    excluded: Iterable[str],
) -> dict[str, int]:
    """Each user's l_u: the sum over the coldkeys linked to them of the stored lock, a
    coldkey in E counting zero. Pass each coldkey under at most one user."""
    ex = set(excluded)
    return {
        u: sum(per_coldkey.get(ck, 0) for ck in dict.fromkeys(cks) if ck not in ex)
        for u, cks in links_by_user.items()
    }


def compute_allowances(record: DayRecord, l_by_user: Mapping[str, int]) -> dict[str, int]:
    """Grants for every user with a positive one, in microdollars."""
    for v in l_by_user.values():
        _nonneg(v, "l_u")
    if sum(l_by_user.values()) > record.l_pub_rao and record.l_pub_rao < record.h_pub_rao:
        # Cannot happen when l_u comes from the same block as l_pub; refuse rather than
        # break the bound.
        raise ValueError("users' locks exceed the public lock they are a part of")
    out: dict[str, int] = {}
    for user in sorted(l_by_user):
        n = allowance_micro(
            record.pool_day_micro,
            l_by_user[user],
            record.h_pub_rao,
            record.l_pub_rao,
            min_stake_rao=record.min_stake_rao,
        )
        if n > 0:
            out[user] = n
    return out


def grant_basis(
    *,
    record: DayRecord,
    l_u: int,
    grant_micro: int,
    coldkeys: Iterable[str],
    per_coldkey: Mapping[str, int],
) -> dict[str, Any]:
    """What is stored with a grant: every input of ``FORMULA``. ``locks`` lists the
    user's coldkeys with the lock their snapshot row holds (one in E counts zero toward
    ``l_u``). Amounts are JSON integers (Python's json keeps them exact)."""
    cks = sorted(set(coldkeys))
    return {
        "rule": record.rule,
        "formula": FORMULA,
        "day": record.day.isoformat(),
        "netuid": record.netuid,
        "block": record.block,
        "pool_day_rao": record.pool_day_rao,
        "pool_day_micro": record.pool_day_micro,
        "alpha_price_ppb": record.alpha_price_ppb,
        "alpha_price_spot_ppb": record.alpha_price_spot_ppb,
        "alpha_price_moving_ppb": record.alpha_price_moving_ppb,
        "tao_usd_micro": record.tao_usd_micro,
        "h_pub": record.h_pub_rao,
        "l_pub": record.l_pub_rao,
        "l_u": l_u,
        "min_stake_rao": record.min_stake_rao,
        "owner_hotkey": record.owner_hotkey,
        "excluded_coldkeys": list(record.excluded_coldkeys),
        "coldkeys": cks,
        "locks": [[ck, per_coldkey.get(ck, 0)] for ck in cks],
        "grant_micro": grant_micro,
    }
