"""The new-miner ramp (owner decision 2026-12-16): a hotkey that has served little gets a
capped share of miner traffic, which grows with its successful answers.

Off unless ``FUGAL_GATEWAY_MINER_RAMP=1`` (control). Then each snapshot names, for every
worker, its HOTKEY's tier (a hotkey running eight workers is one new miner, not eight):

    tier       the highest tier whose ``min_successes`` the hotkey has reached
    successes  the hotkey's CREDITED answers so far (``credited_answers``): settled miner
               rows in the journal that served the buyer (the reliability tally's "served"
               rule, never a health or capability check) and that a paying customer paid
               for (``CREDITED_ANSWER_SQL``: the paid tier, an account that has bought
               credit, the bill fully collected and at least ``RAMP_MIN_COLLECTED_MICRO``,
               priced at no more than ``DEEP_DISCOUNT_BP`` below the catalogue's retail
               rates), over the journal's whole history, with each buying account
               credited at most ``RAMP_PER_BUYER`` answers and each ledger epoch at most
               ``RAMP_PER_EPOCH``. So the default top tier (250) needs at least 13
               distinct paying accounts and 7 epochs (about 8.5 hours) of service.
    max_concurrent  how many of the hotkey's requests may be in flight at once in the
               serving process; null: no cap
    open       false once the buyer dollars collected on the hotkey's answers since the
               last ledger epoch closed reach the tier's cap; the hotkey's routes then
               leave selection until the next epoch (as the pool gate does for all miners)

The serving process obeys it (``suppliers/miner_relay.py``): a route of a hotkey that is
closed, or whose requests in flight already reach ``max_concurrent``, is not offered. It is
on top of the selector's own order (price, then the reliability charge and the flaky/slow
rule): the ramp only takes a capped hotkey's routes out while it is at its cap.

The cap is applied when routes are offered, so requests selected at the same instant can
pass it by the few that were already being selected; the next selection sees them in flight.
The collected-dollar cap is read every snapshot (30 s), so a hotkey can pass it by what it
collects in that time, bounded by its concurrency cap.

TIERS (``FUGAL_GATEWAY_MINER_RAMP_TIERS``), comma-separated ``successes:concurrent:dollars``
with ``-`` for "no cap"; the first tier starts at 0 successes; successes strictly increase,
and no cap may shrink from one tier to the next. Default ``DEFAULT_TIERS``:

    0 credited     2 requests at a time, $5 collected per epoch
    20             4 at a time, $20      (at least 1 paying account)
    80             8 at a time, $80      (at least 4 paying accounts, 2 epochs)
    250            no cap                (at least 13 paying accounts, 7 epochs)

A mainnet epoch is 360 blocks (about 72 minutes, 20 a day), so a new miner can take up to
about $100 of buyer spend a day from its first answer; one that serves 13 or more paying
customers reaches the top tier within a day or two of real traffic.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

DEFAULT_TIERS = "0:2:5,20:4:20,80:8:80,250:-:-"
MAX_TIERS = 16
# What an answer must be to count toward the ramp.
RAMP_MIN_COLLECTED_MICRO = 500  # $0.0005 collected from the buyer on that answer
RAMP_PER_BUYER = 20  # answers one buying account can credit to one hotkey, ever
RAMP_PER_EPOCH = 40  # answers one ledger epoch can credit to one hotkey
# A row billed more than this far below the catalogue's retail rates for its tokens is a
# deep discount: it earns no ramp credit and no reliability credit (control.ServedFeedback).
DEEP_DISCOUNT_BP = 5_000  # 50%

# SQL (over ``requests``) for "billed at most DEEP_DISCOUNT_BP below retail": the retail
# value of the row's tokens at the rates recorded on it (cache reads at the cached rate, or
# the input rate when the row has none). A row without retail rates is not judged a
# discount here; CREDITED_ANSWER_SQL requires them.
_RETAIL_PICO_SQL = (
    "((COALESCE(input_tokens, 0) - COALESCE(cached_tokens, 0)) * retail_in_pico"
    " + COALESCE(cached_tokens, 0) * COALESCE(retail_cached_in_pico, retail_in_pico)"
    " + COALESCE(output_tokens, 0) * retail_out_pico)"
)
NOT_DEEP_DISCOUNT_SQL = (
    f"(retail_in_pico IS NULL OR retail_out_pico IS NULL OR "
    f"COALESCE(bill_pico, 0) * 10000 >= {_RETAIL_PICO_SQL} * {10_000 - DEEP_DISCOUNT_BP})"
)
# A row a paying customer paid for: the paid tier (not the free tier or a stake
# allowance), an account that had bought credit when it was admitted (not only the
# starter credit), the whole bill collected and at least the minimum, and not a deep
# discount. One parameter: RAMP_MIN_COLLECTED_MICRO.
CREDITED_ANSWER_SQL = (
    "pay_tier = 'paid' AND purchased_ever = 1 "
    "AND collected_micro IS NOT NULL AND collected_micro = bill_micro AND collected_micro >= ? "
    "AND retail_in_pico IS NOT NULL AND retail_out_pico IS NOT NULL "
    f"AND {NOT_DEEP_DISCOUNT_SQL}"
)


def deep_discount(row: Mapping[str, Any]) -> bool:
    """Whether a journal row was billed more than ``DEEP_DISCOUNT_BP`` below the retail
    value of its tokens (the Python form of ``NOT_DEEP_DISCOUNT_SQL``). Integer arithmetic
    only; a row without retail rates or a bill is not judged one."""
    rin, rout, bill = row.get("retail_in_pico"), row.get("retail_out_pico"), row.get("bill_pico")
    if rin is None or rout is None or bill is None:
        return False
    tin, tout = int(row.get("input_tokens") or 0), int(row.get("output_tokens") or 0)
    cached = int(row.get("cached_tokens") or 0)
    rcached = row.get("retail_cached_in_pico")
    retail = (
        (tin - cached) * int(rin)
        + cached * int(rin if rcached is None else rcached)
        + tout * int(rout)
    )
    return int(bill) * 10_000 < retail * (10_000 - DEEP_DISCOUNT_BP)


def credited_answers(
    cells: Sequence[Mapping[str, Any]],
    per_buyer: int = RAMP_PER_BUYER,
    per_epoch: int = RAMP_PER_EPOCH,
) -> dict[str, int]:
    """Credited answers per hotkey from rows of ``(miner_hotkey, principal_id, epoch_index,
    n)`` (answers that already qualify): the smaller of the answers counted with each buyer
    capped at ``per_buyer`` and the answers counted with each epoch capped at ``per_epoch``
    (rows not yet in an epoch are one epoch). Both caps hold at once only approximately;
    taking the smaller is never more generous than either."""
    by_buyer: dict[str, dict[str, int]] = {}
    by_epoch: dict[str, dict[Any, int]] = {}
    for c in cells:
        h, n = c.get("miner_hotkey"), int(c.get("n") or 0)
        if not h or n <= 0:
            continue
        b = str(c.get("principal_id") or "")
        e = c.get("epoch_index")
        by_buyer.setdefault(h, {})[b] = by_buyer.get(h, {}).get(b, 0) + n
        by_epoch.setdefault(h, {})[e] = by_epoch.get(h, {}).get(e, 0) + n
    return {
        h: min(
            sum(min(n, per_buyer) for n in by_buyer[h].values()),
            sum(min(n, per_epoch) for n in by_epoch[h].values()),
        )
        for h in by_buyer
    }


class RampConfigError(ValueError):
    """A tier list that cannot be used."""


@dataclass(frozen=True)
class RampTier:
    min_successes: int
    max_concurrent: int | None  # None: no cap
    max_collected_micro: int | None  # buyer micro-dollars per epoch; None: no cap

    def as_json(self) -> dict[str, Any]:
        return {
            "min_successes": self.min_successes,
            "max_concurrent": self.max_concurrent,
            "max_collected_usd": None
            if self.max_collected_micro is None
            else str(Decimal(self.max_collected_micro) / 1_000_000),
        }


def _cap(text: str, what: str, *, dollars: bool) -> int | None:
    text = text.strip()
    if text == "-":
        return None
    if dollars:
        try:
            d = Decimal(text)
        except InvalidOperation:
            raise RampConfigError(f"{what}: {text!r} is not a dollar amount or -") from None
        if not d.is_finite() or d <= 0 or d * 1_000_000 != int(d * 1_000_000):
            raise RampConfigError(f"{what}: a positive dollar amount (at most 6 decimals) or -")
        return int(d * 1_000_000)
    if not text.isdigit() or int(text) < 1:
        raise RampConfigError(f"{what}: a whole number of at least 1, or -")
    return int(text)


def _looser(a: int | None, b: int | None) -> bool:
    """Whether cap ``b`` is at least cap ``a`` (None = no cap)."""
    if b is None:
        return True
    return a is not None and b >= a


def parse_tiers(text: str) -> tuple[RampTier, ...]:
    parts = [p for p in (text or "").split(",") if p.strip()]
    if not parts:
        raise RampConfigError("the tier list is empty")
    if len(parts) > MAX_TIERS:
        raise RampConfigError(f"at most {MAX_TIERS} tiers")
    tiers: list[RampTier] = []
    for n, part in enumerate(parts, 1):
        fields = part.split(":")
        if len(fields) != 3:
            raise RampConfigError(f"tier {n}: successes:concurrent:dollars")
        s = fields[0].strip()
        if not s.isdigit():
            raise RampConfigError(f"tier {n}: successes is a whole number")
        tier = RampTier(
            int(s),
            _cap(fields[1], f"tier {n} concurrent", dollars=False),
            _cap(fields[2], f"tier {n} dollars", dollars=True),
        )
        if tiers:
            prev = tiers[-1]
            if tier.min_successes <= prev.min_successes:
                raise RampConfigError(f"tier {n}: successes must increase")
            if not _looser(prev.max_concurrent, tier.max_concurrent) or not _looser(
                prev.max_collected_micro, tier.max_collected_micro
            ):
                raise RampConfigError(f"tier {n}: a cap may not shrink as successes grow")
        elif tier.min_successes != 0:
            raise RampConfigError("the first tier starts at 0 successes")
        tiers.append(tier)
    return tuple(tiers)


@dataclass(frozen=True)
class Ramp:
    enabled: bool = False
    tiers: tuple[RampTier, ...] = ()

    @classmethod
    def from_settings(cls, enabled: bool, tiers_text: str) -> Ramp:
        return cls(enabled, parse_tiers(tiers_text or DEFAULT_TIERS)) if enabled else cls()

    def tier_for(self, successes: int) -> tuple[int, RampTier]:
        index = 0
        for i, t in enumerate(self.tiers):
            if successes >= t.min_successes:
                index = i
        return index, self.tiers[index]

    def entry(self, successes: int, collected_micro: int) -> dict[str, Any]:
        """The snapshot's ``ramp`` object for a hotkey."""
        index, tier = self.tier_for(max(int(successes), 0))
        cap = tier.max_collected_micro
        return {
            "tier": index,
            "successes": max(int(successes), 0),
            "max_concurrent": tier.max_concurrent,
            "open": cap is None or int(collected_micro) < cap,
        }

    def apply(
        self,
        doc: Mapping[str, Any],
        successes: Mapping[str, int],
        collected_micro: Mapping[str, int],
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        """``doc`` (a snapshot document) with each worker's ``ramp``, and the entry per
        hotkey (for the miner's status and the operator ``/health``). Off: unchanged."""
        if not self.enabled:
            return dict(doc), {}
        by_hotkey: dict[str, dict[str, Any]] = {}
        workers = []
        for w in doc.get("workers", ()):
            h = w["hotkey"]
            if h not in by_hotkey:
                by_hotkey[h] = self.entry(successes.get(h, 0), collected_micro.get(h, 0))
            workers.append({**w, "ramp": dict(by_hotkey[h])})
        return {**doc, "workers": workers}, by_hotkey

    def view(self, by_hotkey: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
        """Counts for the operator ``/health``: no hotkey."""
        if not self.enabled:
            return {"enabled": False}
        tiers: dict[str, int] = {}
        for e in by_hotkey.values():
            tiers[str(e["tier"])] = tiers.get(str(e["tier"]), 0) + 1
        return {
            "enabled": True,
            "tiers": [t.as_json() for t in self.tiers],
            "hotkeys_by_tier": tiers,
            "closed_for_epoch": sum(1 for e in by_hotkey.values() if not e["open"]),
        }


def collected_by_hotkey(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Buyer micro-dollars collected per hotkey over journal rows (settled only; the part
    of each bill that was collected)."""
    out: dict[str, int] = {}
    for r in rows:
        h = r.get("miner_hotkey")
        if not h or r.get("state") != "settled":
            continue
        bill, got = r.get("bill_micro"), r.get("collected_micro")
        if bill is None or got is None:
            continue
        out[h] = out.get(h, 0) + max(min(int(got), int(bill)), 0)
    return out


__all__ = [
    "CREDITED_ANSWER_SQL",
    "DEEP_DISCOUNT_BP",
    "DEFAULT_TIERS",
    "Ramp",
    "RampConfigError",
    "RampTier",
    "collected_by_hotkey",
    "credited_answers",
    "deep_discount",
    "parse_tiers",
]
