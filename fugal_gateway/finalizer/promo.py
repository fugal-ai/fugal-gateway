"""The promo bonus on miner pay (owner decision 2026-12-23; docs/CONTRACTS.md, 8).

For a stated run of epochs a miner's ledger earning on a qualifying request is its
effective earning plus ``bonus_bp`` of it, rounded down. The bonus is paid in alpha from
the epoch's miner pool, like the earning itself; no buyer pays it, so on a bonus row the
ledger pays the miner MORE than was collected from the buyer. That is the one place the
rule "the collected amount covers the earning" does not hold, and it holds again as soon
as the run ends. The journal's own rule (``miner_earn_pico <= bill_pico``) is untouched:
the bonus exists only where an epoch's ledger is built.

One setting, ``FUGAL_GATEWAY_MINER_PROMO_BONUS``: ``<bp>:<first epoch>:<last epoch>``
(both epochs included; epoch indexes as in the ledger's ``epoch_index``). Empty, the
default, is no bonus. A promo run always has an end, and is at most ``MAX_RUN_EPOCHS``
long; the one bonus with no end is the standing bonus below, a setting of its own.

A request qualifies when an account that has bought credit paid its whole bill from its
credit balance (the row conditions of ``registry.ramp.CREDITED_ANSWER_SQL``, less its
price columns; the ramp's other rules, its per-buyer and per-epoch caps, are not used):

- the journal row is SETTLED, on the paid tier, with ``purchased_ever`` 1;
- no part of it came from a lock allowance (``stake_micro`` absent or 0);
- the bill was collected in full, and is at least ``BONUS_MIN_COLLECTED_MICRO``.

So a request paid from a lock allowance, one from an account that has never bought
credit (its starter credit), and one a buyer's credit did not cover earn as before, with
no bonus. ``purchased_ever`` is about the ACCOUNT, not the dollars: once an account has
bought credit, whatever starter credit it still holds cannot be told from what it bought
(``credits/burn.py`` says the same of the burn), so a request paid from it qualifies.

Which epoch decides: the ledger that PAYS a request. A late epoch carried into a later
ledger (receipts off) takes that later ledger's bonus, or lack of one.

The cap needs no budget of its own: the validator pays ``earnings / max(pool, total
earnings)``, so with every earning carrying the bonus at most ``bp / (10000 + bp)`` of
the pool is bonus. While the pool is not full the bonus is alpha that would have burned;
once it is full, it comes out of the share of the earnings that carry no bonus.

The standing bonus (owner decision 2026-12-29)
    A second setting, ``FUGAL_GATEWAY_MINER_STANDING_BONUS``: ``<bp>:<first epoch>``, a
    bonus with no end, paid on the same qualifying rows from its first epoch on. In an
    epoch the promo run covers, the promo's bp is paid INSTEAD (the two never stack);
    outside it, the standing bp. It is still a measured compose line: a later release that
    drops the line ends it, so ``tests/deploy`` pins the production value. At most
    ``MAX_BONUS_BP``, like the promo.

Not in the bonus, on purpose: the lockers'/buyers' split of an epoch's earnings
(``journal.payer_split``, the lock records, the demand measure). Those describe what
buyers and lockers PAID for; the bonus was paid for by nobody.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# The largest bonus a setting may ask for: 20%. A typing slip (10000 for 1000) must not
# double every miner's pay.
MAX_BONUS_BP = 2_000
# The longest run a setting may ask for: 600 epochs, 30 days of 72-minute epochs. A slip in
# the last epoch (a digit too many) must not pay a bonus for years.
MAX_RUN_EPOCHS = 600
# The smallest collected bill that earns a bonus: $0.0005, the ramp's own floor
# (``registry.ramp.RAMP_MIN_COLLECTED_MICRO``; tests pin the two together).
BONUS_MIN_COLLECTED_MICRO = 500

_PAID_TIER = "paid"
_SETTLED = "settled"


class PromoBonusError(ValueError):
    """A bonus setting that cannot be used."""


@dataclass(frozen=True)
class PromoBonus:
    """The bonus and the epochs it is paid in. The default is no bonus.

    ``bp``/``first_epoch``/``last_epoch``: the promo run (both epochs included).
    ``standing_bp``/``standing_first_epoch``: the standing bonus, from its first epoch on,
    with no end; outside the promo run only (no stacking)."""

    bp: int = 0
    first_epoch: int = 0
    last_epoch: int = 0
    standing_bp: int = 0
    standing_first_epoch: int = 0

    def __post_init__(self) -> None:
        for name in ("bp", "first_epoch", "last_epoch", "standing_bp", "standing_first_epoch"):
            v = getattr(self, name)
            if type(v) is not int or v < 0:
                raise PromoBonusError(f"{name} must be a non-negative integer")
        if self.bp > MAX_BONUS_BP:
            raise PromoBonusError(f"a bonus above {MAX_BONUS_BP} bp is refused")
        if self.standing_bp > MAX_BONUS_BP:
            raise PromoBonusError(f"a standing bonus above {MAX_BONUS_BP} bp is refused")
        if self.bp and self.last_epoch < self.first_epoch:
            raise PromoBonusError("the last epoch is before the first")
        if self.bp and self.last_epoch - self.first_epoch + 1 > MAX_RUN_EPOCHS:
            raise PromoBonusError(f"a run longer than {MAX_RUN_EPOCHS} epochs is refused")

    @property
    def any(self) -> bool:
        """Whether any bonus (the promo run or the standing bonus) is set."""
        return bool(self.bp or self.standing_bp)

    def bp_for(self, epoch_index: int | None) -> int:
        """The bonus, in basis points, for the ledger of epoch ``epoch_index``: ``bp``
        inside the promo run; outside it, ``standing_bp`` from its first epoch on; else 0.
        An unknown epoch (None) is taken as the largest bonus set: the one caller that
        cannot know (the pool gate, when the chain is unreadable) must count the bonus
        rather than let the pool overfill."""
        if epoch_index is None:
            return max(self.bp, self.standing_bp)
        if self.bp and self.first_epoch <= epoch_index <= self.last_epoch:
            return self.bp
        if self.standing_bp and epoch_index >= self.standing_first_epoch:
            return self.standing_bp
        return 0

    def bp_for_open_rows(self, head_epoch: int | None) -> int:
        """The bonus the pool gate counts on the rows not yet in a ledger, with the chain's
        head in epoch ``head_epoch``. Those rows are the head epoch's, and, until the
        finalizer closes it, the epoch before's: so the bonus of either. Just after a run's
        last epoch the gate therefore still counts the bonus that epoch's ledger will pay;
        it can only close the pool sooner, never later."""
        if head_epoch is None:
            return self.bp_for(None)
        return max(self.bp_for(head_epoch), self.bp_for(head_epoch - 1))


def parse_bonus(text: str | None, standing: str | None = None) -> PromoBonus:
    """``<bp>:<first epoch>:<last epoch>`` (the promo run) and, optionally, ``standing``
    ``<bp>:<first epoch>`` (the standing bonus) to a ``PromoBonus``; empty is none. Whole
    non-negative decimal numbers only; ``0:...`` is refused (leave the setting empty)."""
    out = PromoBonus()
    text = (text or "").strip()
    if text:
        parts = text.split(":")
        if len(parts) != 3 or any(not p.isascii() or not p.isdigit() for p in parts):
            raise PromoBonusError("expected <bp>:<first epoch>:<last epoch>, whole numbers")
        bp, first, last = (int(p) for p in parts)
        if bp == 0:
            raise PromoBonusError("a bonus of 0 bp: leave the setting empty for no bonus")
        out = PromoBonus(bp=bp, first_epoch=first, last_epoch=last)
    standing = (standing or "").strip()
    if standing:
        parts = standing.split(":")
        if len(parts) != 2 or any(not p.isascii() or not p.isdigit() for p in parts):
            raise PromoBonusError("expected <bp>:<first epoch> for the standing bonus")
        sbp, sfirst = (int(p) for p in parts)
        if sbp == 0:
            raise PromoBonusError("a standing bonus of 0 bp: leave the setting empty for no bonus")
        out = PromoBonus(
            bp=out.bp,
            first_epoch=out.first_epoch,
            last_epoch=out.last_epoch,
            standing_bp=sbp,
            standing_first_epoch=sfirst,
        )
    return out


def qualifies(row: Mapping[str, Any]) -> bool:
    """Whether a journal row can carry a bonus (module docstring)."""
    if row.get("state") != _SETTLED or row.get("pay_tier") != _PAID_TIER:
        return False
    if row.get("purchased_ever") != 1 or row.get("stake_micro"):
        return False
    bill, collected = row.get("bill_micro"), row.get("collected_micro")
    if type(bill) is not int or type(collected) is not int:
        return False
    return collected == bill and collected >= BONUS_MIN_COLLECTED_MICRO


def bonus_pico(row: Mapping[str, Any], effective_pico: int, bonus_bp: int) -> int:
    """The bonus on one journal row whose effective earning is ``effective_pico``, in
    picodollars, rounded down; 0 when there is no bonus or the row does not qualify. A
    ``bonus_bp`` outside 0..``MAX_BONUS_BP`` is refused whoever asks."""
    if type(bonus_bp) is not int or not 0 <= bonus_bp <= MAX_BONUS_BP:
        raise PromoBonusError(f"a bonus must be 0 to {MAX_BONUS_BP} bp")
    if bonus_bp == 0 or effective_pico <= 0 or not qualifies(row):
        return 0
    return effective_pico * bonus_bp // 10_000
