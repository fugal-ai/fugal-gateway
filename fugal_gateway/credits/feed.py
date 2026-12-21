"""The public tokenomics feed, ``GET /v1/tokenomics/live`` (tokenomics v8, G3): COUNTS
ONLY. No token price, no dollar figure, no market value (owner decision, 2026-12-19). From
the feed alone a reader cannot derive an alpha price or a dollar amount.

Control builds the document and writes it, whole or not at all, to
``<FUGAL_GATEWAY_MINERS_DIR>/tokenomics_live.json`` every ``INTERVAL_S`` (job
``tokenomics-feed``). The serving process only reads that file
(``handlers/tokenomics.py``): it never reads the chain or a database for this route, and it
hides a file older than ``STALE_AFTER_S`` (control is down: stale numbers are not shown as
live).

Where each number comes from
----------------------------
- The per-day lock numbers come from the lock allowance's DAY RECORD
  (``credits.grants.DayRecord``, kept in control's ``LockStore``): exactly the values the
  day's grants were computed from, read at one finalized block. ``day`` is that record's UTC
  date and ``as_of_block`` / ``as_of_utc`` its block and when the block was read. Today's
  record when there is one, else the newest usable one: then ``day_is_current`` is false
  (the figures are that older day's, labelled by ``day``, never presented as today's). No
  usable record at all: nothing is written, and the route 404s.

  ``total_alpha_staked``         ``TotalAlphaStaked[netuid]`` (everyone, owner included)
  ``public_alpha``               H_pub: that, less the excluded wallets' stake (so
                                 ``total_alpha_staked - public_alpha`` is the combined stake
                                 of Fugal Labs' own wallets and the subnet owner)
  ``public_alpha_locked``        l_pub: alpha locked to the owner hotkey, less theirs
  ``public_locked_share``        L = l_pub / H_pub
  ``daily_pool_alpha``           the day's miner pool (the epoch pool x epochs per day)
  ``daily_lockers_share_alpha``  pool x L x (1 - L): ``DayRecord.reserve``, the very
                                 function control's pool switches use for the lockers'
                                 reserve (``MinerControl._todays_reserve``)

- The TAO side is read from the chain on each build at the finalized head, so it is
  usually newer than the day record (``tao_as_of_block``): ``pool_tao`` is
  ``SubnetTAO[netuid]``; ``tao_in_last_block`` is ``SubnetTaoInEmission[netuid]`` (the TAO
  injected into the pool on that block at the pool's price); ``tao_buying_alpha_last_block``
  is ``SubnetExcessTao[netuid]`` (the TAO the chain swapped for alpha on that block);
  ``tao_in_per_day_projection`` is (their sum) x 7200: a projection from ONE block, which
  can be lumpy, NOT TAO received. ``RecycleOrBurn[netuid]`` is read with them
  (``unearned_alpha_fate``). A failed read keeps the last good reading with its own block;
  with none yet, nothing is written.

- ``alpha_burned_unearned_total``: the alpha of the inference pool (mechanism 1) that
  miners did not earn, summed over the epochs this gateway PUBLISHED whose weights the
  validators have had time to set. Per epoch, from its own artifact (checked by
  ``finalizer.artifact.check_artifact``), with the validator's weight rule
  (``fugal_subnet/inference/ledger_scorer.py`` ``weights``; docs/CONTRACTS.md section 8)::

      D           = max(pool_ndollars, total_earnings_ndollars)
      parts_h     = max(1, 65535 x e_h // D)       for each hotkey h with e_h > 0
                                                  (its rows' earnings summed)
      burn_parts  = max(0, 65535 - sum of parts_h)  (65535 when nobody earned)
      unearned    = pool_alpha_rao x burn_parts // 65535

  This is what the validator burns when every earning hotkey holds a UID; an earner
  without one only makes the true burn larger. Rounded down. So the figure is a lower bound
  of the burn the artifacts imply; it is computed from the artifacts, not read from the
  chain. Epoch E is counted only once epoch E + 2 has started: validators score E's
  ledger during E + 1 (``LEDGER_EPOCH_LAG``). The coverage fields say exactly what the
  sum is: ``burned_since_epoch`` / ``burned_through_epoch`` (the first and last such
  published epoch), ``burned_epochs_counted`` (in the sum), ``burned_epochs_unreadable``
  (published but its artifact could not be read now: left out, retried next time) and
  ``burned_epochs_uncounted`` (epochs in the range with no published artifact: late,
  carried, dropped, in conflict, or with no record here; the validator burns all of such an
  epoch, but its pool was never read). The sum never covers anything before
  ``burned_since_epoch``. When ``RecycleOrBurn`` is ``Recycle`` (``unearned_alpha_fate``
  "recycle", read now and applied to the whole range) the total is null: nothing is called
  burned that was recycled.

``top_locks`` and ``lockers_count`` (2026-12-21, optional): the day record's public locks
(``DayRecord.public_locks``: every coldkey locked to the owner hotkey at the snapshot block,
from the chain read alone, less Fugal Labs' own wallets and the subnet owner, the same set
``public_alpha_locked`` leaves out). ``top_locks`` is the largest 50, largest first then by
address, each ``{"coldkey", "locked_alpha"}``; ``lockers_count`` how many there are in all.
A wallet linked to a Fugal account and one that is not are listed alike: the links are never
read for this. Absent (both) for a day record made before they were kept.

``allowance_min_locked_alpha`` (2026-12-21, optional; only with the grant job on): the
smallest total a user's linked wallets must have locked to the owner hotkey for the day's
grant: the day record's ``min_stake_rao`` (``FUGAL_STAKE_MIN_ALPHA`` as recorded at the
snapshot, so the page and the day's grant never disagree), at least 1 rao.

Every amount is a decimal string in WHOLE units (alpha or TAO) with exactly 9 decimals,
converted from rao by integer arithmetic (``whole``); the share fields are fractions from 0
to 1 in the same form (``fraction``, rounded down).

``buyers_pool_usage_u`` and ``demand_fee_share`` (rule 2, tokenomics v8): with the demand fee
on (``FUGAL_GATEWAY_DEMAND_FEE``), ``u`` (``credits.demand``: buyers' use of the miner
pool's room over the last week, the value control last wrote for serve; 0 before the first)
and ``ceiling x u`` (the share of the gap between a route's cost and the official price
that buyers pay now; ``FUGAL_FEE_CEILING_BPS``). Both are fractions, never prices. Null with
the fee off. The serving process REPLACES both with what it charges now
(``handlers.tokenomics.demand_fields``: null while its own switch is off or its ``u`` file
is missing or stale; else its ``u`` and its own ceiling), so the public figures are always
what buyers are being charged, not merely what control computed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fugal_gateway.billing.demand_fee import DEFAULT_FEE_CEILING_BPS, share_text
from fugal_gateway.chain.reader import SubnetTao
from fugal_gateway.handlers.jobs import PeriodicJob, register_job_factory

from .grants import DayRecord, midnight

log = logging.getLogger("fugal_gateway.credits.feed")

SCHEMA = "fugal.tokenomics.live/1"
FILENAME = "tokenomics_live.json"
JOB_FEED = "tokenomics-feed"
INTERVAL_S = 30.0  # control writes at most this often; serve caches this long
STALE_AFTER_S = 15 * 60  # serve hides a file control wrote longer ago than this
BLOCKS_PER_DAY = 7200  # 12 s blocks: the projection's multiplier
DECIMALS = 9
_ONE = 10**DECIMALS  # rao per alpha, rao per TAO, and the share fields' scale
MAX_BYTES = 64 * 1024  # serve refuses a larger file
WEIGHT_TOTAL = 65535  # the validator's parts of weight
LEDGER_EPOCH_LAG = 1  # validator epoch E scores the ledger of epoch E - 1
FATE_BURN, FATE_RECYCLE = "burn", "recycle"

# The fields the site parses (fugal-web PR #108), in order.
FIELDS = (
    "as_of_block",
    "as_of_utc",
    "owner_hotkey",
    "total_alpha_staked",
    "public_alpha",
    "public_alpha_locked",
    "public_locked_share",
    "daily_pool_alpha",
    "daily_lockers_share_alpha",
    "alpha_burned_unearned_total",
    "pool_tao",
    "tao_in_last_block",
    "tao_in_per_day_projection",
    "buyers_pool_usage_u",
    "demand_fee_share",
)
AMOUNT_FIELDS = (
    "total_alpha_staked",
    "public_alpha",
    "public_alpha_locked",
    "daily_pool_alpha",
    "daily_lockers_share_alpha",
    "pool_tao",
    "tao_in_last_block",
    "tao_in_per_day_projection",
    "tao_buying_alpha_last_block",
)
SHARE_FIELDS = ("public_locked_share",)
LATER_SHARE_FIELDS = ("buyers_pool_usage_u", "demand_fee_share")  # null with the fee off
# The documented extra fields: what the numbers cover and how fresh they are.
EXTRA_FIELDS = (
    "schema",
    "netuid",
    "day",
    "day_is_current",
    "written_at_utc",
    "tao_as_of_block",
    "tao_buying_alpha_last_block",
    "unearned_alpha_fate",
    "burned_since_epoch",
    "burned_through_epoch",
    "burned_epochs_counted",
    "burned_epochs_unreadable",
    "burned_epochs_uncounted",
)
REQUIRED_FIELDS = (*FIELDS, *EXTRA_FIELDS)
# OPTIONAL (2026-12-21, additive): the largest public locks of the day record, and how many
# public wallets lock at all. Both present or both absent: absent for a day record made
# before they were kept (``DayRecord.public_locks`` None). A reader that does not know them
# drops them (``known_fields``), so an older serving process still answers.
OPTIONAL_FIELDS = ("top_locks", "lockers_count")
# OPTIONAL (2026-12-21, additive): the smallest total a user's linked wallets must have
# locked that day to be granted an allowance: the day record's ``min_stake_rao`` (the
# grant job's ``FUGAL_STAKE_MIN_ALPHA`` as recorded at the snapshot, so the page and the
# grant agree), at least 1 rao (a grant needs a lock above zero). Absent with the grant job
# off.
ALLOWANCE_MIN_FIELD = "allowance_min_locked_alpha"
KNOWN_FIELDS = (
    *REQUIRED_FIELDS,
    *OPTIONAL_FIELDS,
    ALLOWANCE_MIN_FIELD,
)  # all the feed may hold; serve drops the rest
TOP_LOCKS_MAX = 50
_INT_FIELDS = (
    "as_of_block",
    "netuid",
    "tao_as_of_block",
    "burned_epochs_counted",
    "burned_epochs_unreadable",
    "burned_epochs_uncounted",
)
_OPTIONAL_INT_FIELDS = ("burned_since_epoch", "burned_through_epoch")
# No key anywhere in the document may contain one of these (no price, no dollar figure).
FORBIDDEN_KEY_PARTS = ("usd", "price", "dollar", "micro")

_DECIMAL = re.compile(r"^(0|[1-9][0-9]*)\.[0-9]{9}$")
_UTC = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


class FeedNotWritten(RuntimeError):
    """Nothing was written this time; the last good file (if any) stays. The class name
    is what the control ``/health`` shows for the job."""


class NoDayRecord(FeedNotWritten):
    """No usable day record yet (the grant job has not run, or every day was refused)."""


class SubnetTaoUnavailable(FeedNotWritten):
    """The subnet's TAO could not be read and there is no earlier reading."""


class BurnSourceUnreadable(FeedNotWritten):
    """The finalizer's epoch records could not be listed (twice in a row)."""


# --------------------------------------------------------------------------- units


def _count(v: Any, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ValueError(f"{what} must be a non-negative integer")
    return v


def whole(rao: int) -> str:
    """Rao (1e-9 alpha or TAO) as whole units: a decimal string with exactly 9 decimals.
    Exact: integer division and remainder, no float."""
    _count(rao, "an amount in rao")
    return f"{rao // _ONE}.{rao % _ONE:09d}"


def fraction(numerator: int, denominator: int) -> str:
    """numerator / denominator, from 0 to 1, as a decimal string with 9 decimals, rounded
    down. A zero denominator is 0."""
    _count(numerator, "a numerator")
    _count(denominator, "a denominator")
    if denominator == 0:
        return whole(0)
    if numerator > denominator:
        raise ValueError("a share above 1")
    return whole(numerator * _ONE // denominator)


def utc_text(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_seconds(text: str) -> int:
    """The inverse of ``utc_text``."""
    return int(datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())


def feed_path(state_dir: str) -> str:
    return os.path.join(state_dir, FILENAME)


# --------------------------------------------------------------------------- burned


def burn_parts(earnings_by_hotkey: Mapping[str, int], denominator: int) -> int:
    """The validator's burn weight, in parts of 65535, when every earning hotkey holds a
    UID (``ledger_scorer.weights``): 65535 less ``max(1, 65535 x e // D)`` per earner, at
    least 0; everything when nobody earned."""
    _count(denominator, "the denominator")
    earned = [_count(e, "earnings") for e in earnings_by_hotkey.values() if e]
    if not earned:
        return WEIGHT_TOTAL
    if sum(earned) > denominator:
        raise ValueError("the earnings sum to more than the denominator")
    paid = sum(max(1, WEIGHT_TOTAL * e // denominator) for e in earned)
    return max(0, WEIGHT_TOTAL - paid)


def earnings_by_hotkey(files: Mapping[str, bytes]) -> dict[str, int]:
    """Nanodollars per miner hotkey from a checked artifact's ``aggregated.jsonl`` (over
    its products and providers, as the validator sums them)."""
    from fugal_gateway.finalizer.artifact import AGGREGATED, strict_loads

    out: dict[str, int] = {}
    for n, line in enumerate(files[AGGREGATED].split(b"\n")[:-1], 1):
        row = strict_loads(line, f"{AGGREGATED} line {n}")
        hotkey = row["miner_hotkey"]
        out[hotkey] = out.get(hotkey, 0) + _count(row["earnings_ndollars"], "earnings")
    return out


def unearned_alpha_rao(summary: Mapping[str, Any], by_hotkey: Mapping[str, int]) -> int:
    """The alpha of one epoch's pool the validator burns when every earner holds a UID
    (module docstring): a lower bound of the epoch's burn."""
    pool_alpha = _count(summary["pool_alpha_rao"], "pool_alpha_rao")
    pool_nd = _count(summary["pool_ndollars"], "pool_ndollars")
    total = _count(summary["total_earnings_ndollars"], "total_earnings_ndollars")
    if sum(by_hotkey.values()) != total:
        raise ValueError("the rows do not sum to the summary's total")
    return pool_alpha * burn_parts(by_hotkey, max(pool_nd, total)) // WEIGHT_TOTAL


@dataclass(frozen=True)
class BurnedTotal:
    rao: int
    since_epoch: int | None  # first published epoch in the range
    through_epoch: int | None  # last published epoch in the range
    counted: int  # in ``rao``
    uncounted: int  # epochs in [since, through] without a published artifact
    unreadable: int = 0  # published, but the artifact could not be read now


NO_BURN = BurnedTotal(0, None, None, 0, 0, 0)


class BurnLedger:
    """The burned total over the finalizer's published epochs. Each published epoch's
    artifact is read once (it never changes after publication) and its unearned alpha kept
    in memory; a restart reads them again. One that cannot be read is left out and tried
    again at the next build.

    ``records``: the finalizer's epoch records (``FinalizerState.records``: objects with
    ``epoch_index`` and ``status``). ``artifact_files``: the files built for an epoch
    (``EpochFinalizer.artifact_files``) or None."""

    def __init__(
        self,
        records: Callable[[], Sequence[Any]],
        artifact_files: Callable[[int], Mapping[str, bytes] | None],
    ) -> None:
        self._records = records
        self._files = artifact_files
        self._unearned: dict[int, int] = {}
        self._logged: set[int] = set()

    def _list(self) -> list[Any]:
        for attempt in (1, 2):
            try:
                return list(self._records())
            except Exception as e:  # noqa: BLE001 - e.g. listed while the finalizer writes
                if attempt == 2:
                    raise BurnSourceUnreadable(
                        f"epoch records unreadable ({type(e).__name__})"
                    ) from None
        raise AssertionError("unreachable")

    def _read(self, index: int) -> int:
        from fugal_gateway.finalizer.artifact import check_artifact

        files = self._files(index)
        if files is None:
            raise ValueError("no artifact on disk")
        summary = check_artifact(files, epoch_index=index)
        return unearned_alpha_rao(summary, earnings_by_hotkey(files))

    def total(self, current_epoch: int) -> BurnedTotal:
        """Over the published epochs E with E + 2 <= ``current_epoch`` (the validators
        have set E's weights)."""
        from fugal_gateway.finalizer.epoch import PUBLISHED

        last = int(current_epoch) - LEDGER_EPOCH_LAG - 1
        eligible = sorted(
            r.epoch_index for r in self._list() if r.status == PUBLISHED and r.epoch_index <= last
        )
        unreadable = 0
        for index in eligible:
            if index in self._unearned:
                continue
            try:
                self._unearned[index] = self._read(index)
            except Exception as e:  # noqa: BLE001 - left out and said so, never a silent gap
                unreadable += 1
                if index not in self._logged:
                    self._logged.add(index)
                    log.error(
                        "tokenomics feed: epoch %d's artifact is unreadable (%s); left out of "
                        "the burned total",
                        index,
                        type(e).__name__,
                    )
        if not eligible:
            return NO_BURN
        counted = [i for i in eligible if i in self._unearned]
        first, final = eligible[0], eligible[-1]
        return BurnedTotal(
            rao=sum(self._unearned[i] for i in counted),
            since_epoch=first,
            through_epoch=final,
            counted=len(counted),
            uncounted=(final - first + 1) - len(eligible),
            unreadable=unreadable,
        )


# --------------------------------------------------------------------------- document


def build_document(
    day: DayRecord,
    tao: SubnetTao,
    burned: BurnedTotal,
    *,
    written_at: int,
    demand_u_ppb: int | None = None,
    fee_ceiling_bps: int = DEFAULT_FEE_CEILING_BPS,
    grants_on: bool = False,
) -> dict[str, Any]:
    """The feed document (module docstring). Pure. ``demand_u_ppb``: the demand fee's ``u``
    (None: the fee is off, and its two fields are null). ``grants_on``: the grant job is on
    (``FUGAL_GATEWAY_STAKE_GRANTS``), so ``allowance_min_locked_alpha`` is shown."""
    as_of = day.taken_at if day.taken_at > 0 else midnight(day.day)
    reserve = day.reserve(day.pool_day_rao)  # as control's switches (``_todays_reserve``)
    tao_in = tao.tao_in_emission_rao + tao.tao_excess_rao
    fate = tao.recycle_or_burn
    doc: dict[str, Any] = {
        "schema": SCHEMA,
        "netuid": day.netuid,
        "day": day.day.isoformat(),
        "day_is_current": day.day == datetime.fromtimestamp(written_at, UTC).date(),
        "as_of_block": day.block,
        "as_of_utc": utc_text(as_of),
        "owner_hotkey": day.owner_hotkey,
        "total_alpha_staked": whole(day.total_alpha_staked_rao),
        "public_alpha": whole(day.h_pub_rao),
        "public_alpha_locked": whole(day.l_pub_rao),
        "public_locked_share": fraction(day.l_pub_rao, day.h_pub_rao),
        "daily_pool_alpha": whole(day.pool_day_rao),
        "daily_lockers_share_alpha": whole(reserve),
        "alpha_burned_unearned_total": whole(burned.rao) if fate == FATE_BURN else None,
        "unearned_alpha_fate": fate,
        "burned_since_epoch": burned.since_epoch,
        "burned_through_epoch": burned.through_epoch,
        "burned_epochs_counted": burned.counted,
        "burned_epochs_unreadable": burned.unreadable,
        "burned_epochs_uncounted": burned.uncounted,
        "pool_tao": whole(tao.pool_tao_rao),
        "tao_in_last_block": whole(tao.tao_in_emission_rao),
        "tao_buying_alpha_last_block": whole(tao.tao_excess_rao),
        "tao_in_per_day_projection": whole(tao_in * BLOCKS_PER_DAY),
        "tao_as_of_block": tao.block,
        "buyers_pool_usage_u": None
        if demand_u_ppb is None
        else fraction(*share_text(demand_u_ppb)),
        "demand_fee_share": None
        if demand_u_ppb is None
        else fraction(*share_text(demand_u_ppb, fee_ceiling_bps)),
        "written_at_utc": utc_text(written_at),
    }
    doc.update(top_locks_fields(day))
    if grants_on:
        doc[ALLOWANCE_MIN_FIELD] = whole(allowance_min_rao(day))
    return check_document(doc)


def allowance_min_rao(day: DayRecord) -> int:
    """The smallest total lock a user's linked wallets (not Fugal Labs') need for the day's
    grant: ``grants.allowance_micro`` grants nothing when ``l_u`` is 0 or below
    ``min_stake_rao``, so it is ``min_stake_rao``, and at least 1 rao."""
    return max(1, int(day.min_stake_rao))


def top_locks_fields(day: DayRecord) -> dict[str, Any]:
    """``top_locks`` and ``lockers_count`` from the day record's public locks (module
    docstring), or nothing for a record without them. Largest first, then by address; at
    most ``TOP_LOCKS_MAX``; zero amounts and the excluded wallets left out (the record has
    neither; checked again here). Their sum is at most ``public_alpha_locked``; a record
    whose public locks would sum to more (``l_pub`` is capped at ``H_pub``) shows none."""
    if day.public_locks is None:
        return {}
    excluded = set(day.excluded_coldkeys)
    locks = sorted(
        ((ck, int(v)) for ck, v in day.public_locks.items() if v > 0 and ck not in excluded),
        key=lambda kv: (-kv[1], kv[0]),
    )
    if sum(v for _, v in locks) > day.l_pub_rao:
        log.error("tokenomics feed: the day's public locks exceed l_pub; top_locks left out")
        return {}
    try:
        fields = {
            "top_locks": [
                {"coldkey": ck, "locked_alpha": whole(v)} for ck, v in locks[:TOP_LOCKS_MAX]
            ],
            "lockers_count": len(locks),
        }
        _check_top_locks({**fields, "public_alpha_locked": whole(day.l_pub_rao)})
    except (ValueError, TypeError) as e:
        # Never the whole feed for these two optional fields; never the entry itself.
        log.error("tokenomics feed: top_locks left out (%s)", type(e).__name__)
        return {}
    return fields


def without_bad_optional(doc: dict[str, Any]) -> dict[str, Any]:
    """``doc`` less any optional field that does not check (for the serving side: a bad
    optional field drops only itself, the feed still answers)."""
    if ALLOWANCE_MIN_FIELD in doc:
        v = doc[ALLOWANCE_MIN_FIELD]
        if not isinstance(v, str) or not _DECIMAL.match(v) or _rao(v) == 0:
            log.error("tokenomics feed: %s in the file left out", ALLOWANCE_MIN_FIELD)
            doc = {k: x for k, x in doc.items() if k != ALLOWANCE_MIN_FIELD}
    if not any(f in doc for f in OPTIONAL_FIELDS):
        return doc
    try:
        _check_top_locks(doc)
    except (ValueError, TypeError, KeyError) as e:
        log.error("tokenomics feed: top_locks in the file left out (%s)", type(e).__name__)
        return {k: v for k, v in doc.items() if k not in OPTIONAL_FIELDS}
    return doc


def _rao(text: str) -> int:
    """The inverse of ``whole``."""
    units, _, frac = text.partition(".")
    return int(units) * _ONE + int(frac)


def _check_top_locks(doc: Mapping[str, Any]) -> None:
    from fugal_gateway.chain import keys

    present = [f for f in OPTIONAL_FIELDS if f in doc]
    if not present:
        return
    if len(present) != len(OPTIONAL_FIELDS):
        raise ValueError("top_locks and lockers_count come together")
    top, count = doc["top_locks"], doc["lockers_count"]
    _count(count, "lockers_count")
    if not isinstance(top, list) or len(top) > TOP_LOCKS_MAX or len(top) > count:
        raise ValueError("top_locks is not a list of at most 50 entries")
    if count <= TOP_LOCKS_MAX and len(top) != count:
        raise ValueError("top_locks leaves out a locker")
    seen: set[str] = set()
    order = []
    for e in top:
        if not isinstance(e, dict) or set(e) != {"coldkey", "locked_alpha"}:
            raise ValueError("a top_locks entry is not {coldkey, locked_alpha}")
        try:
            keys.ss58_decode(e["coldkey"])
        except Exception:  # noqa: BLE001 - any failure is "not an address"
            raise ValueError("a top_locks coldkey is not an SS58 address") from None
        _amount(e["locked_alpha"], "locked_alpha")
        rao = _rao(e["locked_alpha"])
        if rao == 0 or e["coldkey"] in seen:
            raise ValueError("a top_locks entry is zero or repeated")
        seen.add(e["coldkey"])
        order.append((-rao, e["coldkey"]))
    if order != sorted(order):
        raise ValueError("top_locks is not largest first, then by address")
    if sum(-r for r, _ in order) > _rao(doc["public_alpha_locked"]):
        raise ValueError("top_locks sums to more than public_alpha_locked")


def _keys(obj: Any) -> list[str]:
    if isinstance(obj, Mapping):
        out = [str(k) for k in obj]
        for v in obj.values():
            out += _keys(v)
        return out
    if isinstance(obj, list | tuple):
        return [k for v in obj for k in _keys(v)]
    return []


def _amount(v: Any, what: str) -> None:
    if not isinstance(v, str) or not _DECIMAL.match(v):
        raise ValueError(f"{what} is not a decimal string")


def _share(v: Any, what: str) -> None:
    _amount(v, what)
    units, _, frac = v.partition(".")
    if int(units) > 1 or (int(units) == 1 and int(frac) != 0):
        raise ValueError(f"{what} is above 1")


def known_fields(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Only the documented fields of ``doc``, in their order; anything else is dropped."""
    return {k: doc[k] for k in KNOWN_FIELDS if k in doc}


def check_document(doc: Any) -> dict[str, Any]:
    """The document if it holds exactly the documented fields with their types, else
    ``ValueError``. Used by the writer (it never writes a file the reader would refuse) and,
    after ``known_fields``, by the serving process."""
    from fugal_gateway.chain import keys

    if not isinstance(doc, dict):
        raise ValueError("the feed is not an object")
    for k in _keys(doc):
        if any(part in k.lower() for part in FORBIDDEN_KEY_PARTS):
            raise ValueError("the feed holds a price or dollar field")
    missing = [f for f in REQUIRED_FIELDS if f not in doc]
    if missing:
        raise ValueError(f"the feed lacks {missing[0]}")
    if any(k not in KNOWN_FIELDS for k in doc):
        raise ValueError("the feed holds an undocumented field")
    if doc["schema"] != SCHEMA:
        raise ValueError("the feed is of another schema")
    for f in _INT_FIELDS:
        _count(doc[f], f)
    for f in _OPTIONAL_INT_FIELDS:
        if doc[f] is not None:
            _count(doc[f], f)
    if not isinstance(doc["day_is_current"], bool):
        raise ValueError("day_is_current is not a boolean")
    for f in ("as_of_utc", "written_at_utc"):
        if not isinstance(doc[f], str) or not _UTC.match(doc[f]):
            raise ValueError(f"{f} is not an ISO-8601 UTC time")
    if not isinstance(doc["day"], str) or not _DAY.match(doc["day"]):
        raise ValueError("day is not a date")
    try:
        keys.ss58_decode(doc["owner_hotkey"])
    except Exception:  # noqa: BLE001 - any failure is "not an address"
        raise ValueError("owner_hotkey is not an SS58 address") from None
    for f in AMOUNT_FIELDS:
        _amount(doc[f], f)
    for f in SHARE_FIELDS:
        _share(doc[f], f)
    for f in LATER_SHARE_FIELDS:
        if doc[f] is not None:
            _share(doc[f], f)
    fate, burned = doc["unearned_alpha_fate"], doc["alpha_burned_unearned_total"]
    if fate == FATE_BURN:
        _amount(burned, "alpha_burned_unearned_total")
    elif fate == FATE_RECYCLE:
        if burned is not None:
            raise ValueError("recycled alpha is not burned: the total must be null")
    else:
        raise ValueError("unearned_alpha_fate is neither burn nor recycle")
    _check_top_locks(doc)
    if ALLOWANCE_MIN_FIELD in doc:
        _amount(doc[ALLOWANCE_MIN_FIELD], ALLOWANCE_MIN_FIELD)
        if _rao(doc[ALLOWANCE_MIN_FIELD]) == 0:
            raise ValueError("allowance_min_locked_alpha is zero")
    return doc


# --------------------------------------------------------------------------- control


def write_document(path: str, doc: Mapping[str, Any]) -> None:
    """Checked, then written atomically (temporary file, fsync, rename, fsync the folder):
    a reader sees the old file or the new one, never a mix."""
    from pathlib import Path

    from fugal_gateway.finalizer.epoch import atomic_write

    check_document(dict(doc))
    data = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    atomic_write(Path(path), data)


class FeedWriter:
    """Control's job: build the document and write it (module docstring).

    ``lock_day``: the newest usable day record or None (``MinerControl.lock_day``).
    ``chain``: the process's chain reader (the miner side's, guarded). ``epoch_of``: the
    epoch that contains a block (the finalizer's epoch clock)."""

    def __init__(
        self,
        *,
        chain: Any,
        lock_day: Callable[[], DayRecord | None],
        burned: BurnLedger,
        epoch_of: Callable[[int], int],
        path: str,
        clock: Callable[[], float] = time.time,
        demand: Callable[[], int | None] | None = None,
        fee_ceiling_bps: int = DEFAULT_FEE_CEILING_BPS,
        grants_on: bool = False,
    ) -> None:
        self.grants_on = grants_on
        self.demand = demand  # None: the demand fee is off (its fields stay null)
        self.fee_ceiling_bps = fee_ceiling_bps
        self.chain = chain
        self.lock_day = lock_day
        self.burned = burned
        self.epoch_of = epoch_of
        self.path = path
        self.clock = clock
        self.last_tao: SubnetTao | None = None

    def _tao(self, netuid: int) -> SubnetTao:
        try:
            head = self.chain.finalized_head()
            tao = self.chain.subnet_tao(netuid, head.block)
        except Exception as e:  # noqa: BLE001 - keep the last good reading
            log.error("tokenomics feed: the subnet's TAO was not read (%s)", type(e).__name__)
            if self.last_tao is None:
                raise SubnetTaoUnavailable(type(e).__name__) from None
            return self.last_tao
        self.last_tao = tao
        return tao

    def run_once(self) -> dict[str, Any]:
        """Build and write once; returns the document. Raises ``FeedNotWritten`` (and
        writes nothing) when there is nothing true to show."""
        day = self.lock_day()
        if day is None:
            raise NoDayRecord("no usable day record")
        tao = self._tao(day.netuid)
        burned = self.burned.total(self.epoch_of(tao.block))
        u = None if self.demand is None else int(self.demand() or 0)
        doc = build_document(
            day,
            tao,
            burned,
            written_at=int(self.clock()),
            demand_u_ppb=u,
            fee_ceiling_bps=self.fee_ceiling_bps,
            grants_on=self.grants_on,
        )
        write_document(self.path, doc)
        return doc

    async def run(self) -> None:
        await asyncio.to_thread(self.run_once)


def writer_for(
    miners: Any, *, fee_ceiling_bps: int = DEFAULT_FEE_CEILING_BPS, grants_on: bool = False
) -> FeedWriter:
    """The writer for a ``control.MinerControl`` (its chain reader, lock store, finalizer
    and epoch clock, and its demand measure when the demand fee is on)."""
    demand = getattr(miners, "demand", None)
    return FeedWriter(
        demand=None if demand is None else demand.u_ppb,
        fee_ceiling_bps=fee_ceiling_bps,
        grants_on=grants_on,
        chain=miners.chain,
        lock_day=miners.lock_day,
        burned=BurnLedger(miners.finalizer_state.records, miners.finalizer.artifact_files),
        epoch_of=miners.finalizer._clock.epoch_index_for_block,
        path=feed_path(miners.miners.state_dir),
    )


@register_job_factory
def feed_jobs(ctx: Any) -> list[PeriodicJob]:
    """``tokenomics-feed`` for ``fugal-gateway control``: none unless
    ``FUGAL_GATEWAY_TOKENOMICS_FEED`` is on (then nothing is ever written)."""
    from fugal_gateway.config import PROCESS_CONTROL, ConfigError, TokenomicsFeedConfig

    cfg = TokenomicsFeedConfig.from_env(ctx.env)
    if not cfg.enabled:
        return []
    problems = cfg.problems(PROCESS_CONTROL)
    miners = getattr(ctx, "miners", None)
    if not problems and (miners is None or miners.lock_store is None):
        problems = ["FUGAL_GATEWAY_TOKENOMICS_FEED needs the lock allowance's records"]
    if problems:
        raise ConfigError("; ".join(problems))
    from fugal_gateway.billing.pricing import PricingConfig

    writer = writer_for(
        miners,
        fee_ceiling_bps=PricingConfig.from_env(ctx.env).fee_ceiling_bps,
        grants_on=cfg.grants,
    )
    return [PeriodicJob(JOB_FEED, INTERVAL_S, writer.run, run_at_start=True)]


__all__ = [
    "ALLOWANCE_MIN_FIELD",
    "EXTRA_FIELDS",
    "FIELDS",
    "FILENAME",
    "INTERVAL_S",
    "JOB_FEED",
    "KNOWN_FIELDS",
    "NO_BURN",
    "OPTIONAL_FIELDS",
    "REQUIRED_FIELDS",
    "TOP_LOCKS_MAX",
    "SCHEMA",
    "STALE_AFTER_S",
    "BurnLedger",
    "BurnSourceUnreadable",
    "BurnedTotal",
    "FeedNotWritten",
    "FeedWriter",
    "NoDayRecord",
    "SubnetTaoUnavailable",
    "build_document",
    "burn_parts",
    "check_document",
    "earnings_by_hotkey",
    "feed_path",
    "feed_jobs",
    "fraction",
    "known_fields",
    "unearned_alpha_rao",
    "utc_seconds",
    "without_bad_optional",
    "whole",
    "write_document",
]
