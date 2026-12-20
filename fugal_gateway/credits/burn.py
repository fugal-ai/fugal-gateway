"""The weekly burn of dollars collected on miner routes (tokenomics v8, rule 3; design spec
section 4.4 C): the arithmetic, the printed command and the parsing of the chain's answer.
Pure: no network, no clock, no key. The readers are ``credits/burn_sources.py``; the
operator's command is ``tools/burn_miner_revenue.py``.

    1. gross   = sum of bill_micro over gateway_settlements rows with supplier_class
                 'miner', tier 'paid' or 'stake', created_at in [from, to)
                 (on a stake row bill_micro is only the part charged to paid credit; gamma
                 settles in wallet_settlements and is never read)
    2. base    = what was collected of it (below), less Stripe refunds and disputes in
                 the window
    3. r       = min(1, sum(fee) / sum(amount)) over Stripe's card charges in the window,
                 or the trailing 30 days when the window has none (``--assume-fee-bps``
                 only when neither has a charge; it never replaces realized fees)
    4. burn    = floor(base x (1 - r))                      microdollars
    5. TAO     = floor(burn x 10^9 / tao_usd_micro)         rao (never more than burn buys)
    6. limit   = ceil(spot x (10000 + slippage_bps) / 10000) rao per alpha

**What was collected.** The gateway's journal knows each row's collected amount (it saw the
balance after the charge: ``ledger.journal.collected_micro``, docs/CONTRACTS.md section 5);
the web database does not keep that balance, so it cannot tell a charge that drove an
account below zero from one that did not. A charge is short only by what the account still
owes, so the uncollected part of the window's miner charges is at most the sum of the
current negative balances of the accounts that made them (a top-up repays a debt first).
The base is therefore ``max(0, gross - that debt)`` by default: it can under-burn by at most
that debt. ``--collected-micro`` replaces it with a figure the operator took from the
gateway's journal (refused above ``gross``). Refunds and disputes Stripe booked in the window
are then taken off as well (all of them, whatever they were for: the safe side).

**What can still over-burn (not deducted; the owner's check).** Credit the site granted by
hand (goodwill or admin credit) that cancels a debt makes a charge look collected though no
dollar came in; leftover starter credit a purchaser spends at miners is counted as paid
(the web database does not tell starter dollars from bought ones once an account has
bought); refunds and disputes booked after the window ends; and Stripe fees that are not on a
charge (dispute fees, Radar, monthly or payout fees) are not in the fee ratio.

**Run it in two steps.** The plan step prints the amounts and one ``PLAN-JSON`` line (or
writes it with ``--plan-out``). ``--record`` reads that plan back (``--plan``) and never
recomputes: the row holds the planned dollars, and a burn whose TAO is above the planned TAO
is refused.

**The call.** ``SubtensorModule.add_stake_burn(hotkey, netuid, amount, limit)``
(subtensor ``origin/mainnet``, ``pallets/subtensor/src/macros/dispatches.rs`` call index
132; ``staking/recycle_alpha.rs`` ``do_add_stake_burn``): it stakes ``amount`` rao of TAO
from the signer to ``hotkey`` on ``netuid`` and burns the alpha bought, in one transaction,
and emits ``AddStakeBurn {netuid, hotkey, amount, alpha}``. With ``limit = Some(p)`` it goes
through ``do_add_stake_limit`` with ``allow_partial = false``: ``p`` is the highest pool
price, in rao per alpha, the swap may reach (``staking/add_stake.rs``: "The limit price
expressed in units of RAO per one Alpha"); if the whole amount cannot be bought at or under
it the call fails and nothing is spent (fill or kill). The script never signs: it prints the
call for the owner.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fugal_gateway.chain.keys import KeyError_, ss58_decode, ss58_encode
from fugal_gateway.contracts.money import ceil_div

NETUID = 70
MICRO_PER_USD = 10**6
RAO_PER_TAO = 10**9
MICRO_PER_CENT = 10**4
BPS = 10_000
TRAILING_FEE_DAYS = 30
DEFAULT_MAX_SLIPPAGE_BPS = 200
MINER_CLASS = "miner"
COUNTED_TIERS = ("paid", "stake")
# Stripe balance transaction types that are a customer paying (a card charge; ``payment``
# for the payment methods Stripe books that way). Refunds, payouts and fees are not.
STRIPE_PAYMENT_TYPES = ("charge", "payment")
PALLET = "SubtensorModule"
CALL = "add_stake_burn"
EVENT = "AddStakeBurn"

FEE_SOURCE_WINDOW = "window"
FEE_SOURCE_TRAILING = "trailing_30_days"
FEE_SOURCE_ASSUMED = "assumed"
BASE_DEBT_BOUND = "gross_less_debt"
BASE_OVERRIDE = "collected_micro_override"


class BurnError(ValueError):
    """An input the burn refuses: the message says what to fix."""


# --------------------------------------------------------------------------- numbers


def _int(v: Any, what: str, *, minimum: int = 0) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        if isinstance(v, str) and re.fullmatch(r"-?\d+", v):
            v = int(v)
        else:
            raise BurnError(f"{what}: expected an integer, got {type(v).__name__}")
    if v < minimum:
        raise BurnError(f"{what}: {v} is below {minimum}")
    return v


def usd_text(micro: int) -> str:
    """Microdollars as exact dollar text: 12345678 -> '12.345678'."""
    sign = "-" if micro < 0 else ""
    micro = abs(micro)
    return f"{sign}{micro // MICRO_PER_USD}.{micro % MICRO_PER_USD:06d}"


def tao_text(rao: int) -> str:
    """Rao as exact TAO text: 1234567890 -> '1.234567890'."""
    return f"{rao // RAO_PER_TAO}.{rao % RAO_PER_TAO:09d}"


def parse_usd_micro(text: str, what: str = "amount", *, round_up: bool = False) -> int:
    """A plain decimal dollar amount ('412.5', '412.50') as microdollars, from the text,
    never through a float. More than six decimals are rounded (up with ``round_up``)."""
    m = re.fullmatch(r"(\d+)(?:\.(\d+))?", (text or "").strip())
    if not m:
        raise BurnError(f"{what}: not a plain positive decimal: {text!r}")
    whole, frac = m.group(1), m.group(2) or ""
    digits, scale = int(whole + frac), 6 - len(frac)
    if scale >= 0:
        return digits * 10**scale
    div = 10 ** (-scale)
    return ceil_div(digits, div) if round_up else digits // div


# --------------------------------------------------------------------------- window


def parse_utc(text: str, what: str) -> dt.datetime:
    """An ISO 8601 timestamp WITH a zone ('2026-12-12T00:00:00Z', '...+00:00'), in UTC. A
    timestamp without a zone is refused: it would be read in the machine's own zone."""
    raw = (text or "").strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        t = dt.datetime.fromisoformat(raw)
    except ValueError as e:
        raise BurnError(f"{what}: not an ISO 8601 timestamp: {text!r}") from e
    if t.tzinfo is None or t.utcoffset() is None:
        raise BurnError(f"{what}: give the zone, e.g. {text}Z (UTC)")
    return t.astimezone(dt.UTC)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Window:
    """``[start, end)`` in UTC: a row created exactly at ``end`` belongs to the next window,
    so back-to-back windows never count a dollar twice (as the table's overlap rule)."""

    start: dt.datetime
    end: dt.datetime

    def contains(self, t: dt.datetime) -> bool:
        return self.start <= t < self.end

    def overlaps(self, start: dt.datetime, end: dt.datetime) -> bool:
        return self.start < end and start < self.end

    def text(self) -> str:
        return f"[{iso(self.start)}, {iso(self.end)})"


def parse_window(start: str, end: str, *, now: dt.datetime) -> Window:
    w = Window(parse_utc(start, "--from"), parse_utc(end, "--to"))
    if w.end <= w.start:
        raise BurnError("--to must be after --from")
    if w.end > now:
        raise BurnError(
            f"--to {iso(w.end)} is in the future: settlements are still arriving for it; burn "
            "a window that has ended"
        )
    return w


# --------------------------------------------------------------------------- step 1


@dataclass(frozen=True)
class MinerRevenue:
    """What miner routes billed to paid credit in the window."""

    gross_bill_micro: int
    rows: int
    paid_rows: int
    stake_rows: int
    users: tuple[str, ...]
    # Paid or stake rows with a bill and no supplier_class (settled while
    # FUGAL_GATEWAY_SETTLE_DETAIL was off): their class is unknown, so they are NOT counted.
    unclassified_rows: int
    unclassified_bill_micro: int


def sum_miner_revenue(rows: Iterable[Mapping[str, Any]], window: Window) -> MinerRevenue:
    """Step 1, over ``gateway_settlements`` rows (``ref``, ``user_id``, ``bill_micro``,
    ``tier``, ``supplier_class``, ``created_at``). A row outside the window is refused (the
    query asked for the window: anything else is a reader bug, not a row to count)."""
    gross = paid = stake = count = unclassified = unclassified_bill = 0
    users: set[str] = set()
    for row in rows:
        created = parse_utc(str(row.get("created_at") or ""), "created_at")
        if not window.contains(created):
            raise BurnError(f"settlement {row.get('ref')!r} is outside the window")
        tier = row.get("tier")
        if tier not in COUNTED_TIERS:
            continue
        bill = _int(row.get("bill_micro"), "bill_micro")
        if bill == 0:
            continue
        cls = row.get("supplier_class")
        if cls is None:
            unclassified += 1
            unclassified_bill += bill
            continue
        if cls != MINER_CLASS:
            continue
        gross += bill
        count += 1
        paid += tier == "paid"
        stake += tier == "stake"
        users.add(str(row.get("user_id")))
    return MinerRevenue(
        gross_bill_micro=gross,
        rows=count,
        paid_rows=paid,
        stake_rows=stake,
        users=tuple(sorted(users)),
        unclassified_rows=unclassified,
        unclassified_bill_micro=unclassified_bill,
    )


def debt_micro(balances: Iterable[Mapping[str, Any]]) -> int:
    """The sum of the negative balances (``profiles.credit_micro``) given: what those
    accounts owe."""
    return sum(
        max(0, -_int(b.get("credit_micro"), "credit_micro", minimum=-(2**63))) for b in balances
    )


@dataclass(frozen=True)
class Collected:
    gross_bill_micro: int
    debt_bound_micro: int | None  # None with an override
    collected_micro: int  # the base the burn is computed on: after the debt and refunds
    source: str
    refunds_micro: int = 0  # Stripe refunds and disputes in the window, taken off


def collected_base(
    revenue: MinerRevenue,
    *,
    debt_bound: int | None,
    override: int | None,
    refunds_micro: int = 0,
) -> Collected:
    """Step 2: the dollars the burn is computed on (module docstring)."""
    gross = revenue.gross_bill_micro
    refunds = _int(refunds_micro, "refunds")
    if override is not None:
        override = _int(override, "--collected-micro")
        if override > gross:
            raise BurnError(
                f"--collected-micro {override} is above what miner routes billed in the window "
                f"({gross}): nothing can be collected beyond the bill"
            )
        return Collected(gross, None, max(0, override - refunds), BASE_OVERRIDE, refunds)
    if debt_bound is None:
        raise BurnError("the accounts' balances were not read: no bound on what was collected")
    debt = _int(debt_bound, "debt")
    return Collected(gross, debt, max(0, gross - debt - refunds), BASE_DEBT_BOUND, refunds)


# Balance transaction types that return a customer's money: refunds, and disputes (booked as
# ``adjustment`` with reporting category ``dispute``; a won dispute's reversal is not
# counted back: the safe side).
STRIPE_REFUND_TYPES = ("refund", "payment_refund", "adjustment")


def stripe_refunds_micro(txns: Iterable[Mapping[str, Any]]) -> tuple[int, int]:
    """(microdollars, count) of USD refunds and dispute withdrawals among ``txns``."""
    total = count = 0
    for t in txns:
        kind = t.get("type")
        if kind not in STRIPE_REFUND_TYPES:
            continue
        if kind == "adjustment" and t.get("reporting_category") != "dispute":
            continue
        if str(t.get("currency") or "").lower() != "usd":
            continue
        amount = _int(t.get("amount"), "stripe amount", minimum=-(2**63))
        if amount < 0:
            total += -amount * MICRO_PER_CENT
            count += 1
    return total, count


# --------------------------------------------------------------------------- step 2


@dataclass(frozen=True)
class FeeRatio:
    """``min(1, fee / amount)`` as integers (cents), with what it was read from."""

    fee: int
    amount: int
    charges: int
    source: str
    skipped_other_currency: int = 0

    @property
    def numerator(self) -> int:
        return min(self.fee, self.amount)

    def text(self) -> str:
        bps = self.numerator * BPS // self.amount if self.amount else 0
        return f"{self.numerator}/{self.amount} (about {bps / 100:.2f}%)"


def stripe_fee_ratio(txns: Iterable[Mapping[str, Any]], source: str) -> FeeRatio:
    """Sum ``fee`` and ``amount`` (cents) over Stripe balance transactions that are a
    customer paying, in US dollars. Other types are ignored; another currency is counted
    and left out (the credit is sold in dollars)."""
    fee = amount = charges = other = 0
    for t in txns:
        if t.get("type") not in STRIPE_PAYMENT_TYPES:
            continue
        if str(t.get("currency") or "").lower() != "usd":
            other += 1
            continue
        a = _int(t.get("amount"), "stripe amount")
        if a == 0:
            continue
        amount += a
        fee += _int(t.get("fee"), "stripe fee")
        charges += 1
    return FeeRatio(fee, amount, charges, source, other)


def pick_fee_ratio(window: FeeRatio, trailing: FeeRatio | None) -> FeeRatio:
    """The window's realized ratio; with no charge in the window, the trailing 30 days'."""
    if window.charges:
        return window
    if trailing is not None and trailing.charges:
        return trailing
    raise BurnError(
        "no card charge in the window or the 30 days before its end: the fee ratio is "
        "unknown; pass --assume-fee-bps to state one"
    )


def assumed_fee_ratio(bps: int) -> FeeRatio:
    bps = _int(bps, "--assume-fee-bps")
    if bps > BPS:
        raise BurnError("--assume-fee-bps is at most 10000")
    return FeeRatio(bps, BPS, 0, FEE_SOURCE_ASSUMED)


# --------------------------------------------------------------------------- steps 3-4


def net_burn_micro(collected_micro: int, ratio: FeeRatio) -> int:
    """Step 3: ``floor(collected x (1 - r))``, integers only."""
    if ratio.amount <= 0:
        raise BurnError("a fee ratio needs a positive amount")
    return collected_micro * (ratio.amount - ratio.numerator) // ratio.amount


def tao_rao_for(usd_micro: int, tao_usd_micro: int) -> int:
    """The TAO the dollars buy at ``tao_usd_micro`` per TAO, in rao, rounded DOWN."""
    if tao_usd_micro <= 0:
        raise BurnError("the TAO/USD price must be above zero")
    return usd_micro * RAO_PER_TAO // tao_usd_micro


def limit_price(spot_rao_per_alpha: int, max_slippage_bps: int) -> int:
    """The ``limit`` argument: the highest pool price (rao per alpha) the swap may reach,
    the spot price plus ``max_slippage_bps``, rounded UP."""
    spot = _int(spot_rao_per_alpha, "spot price", minimum=1)
    bps = _int(max_slippage_bps, "--max-slippage-bps")
    return ceil_div(spot * (BPS + bps), BPS)


def check_hotkey(address: str) -> str:
    try:
        ss58_decode(address)
    except KeyError_ as e:
        raise BurnError(f"not an SS58 address: {address!r}") from e
    return address


@dataclass(frozen=True)
class BurnPlan:
    window: Window
    revenue: MinerRevenue
    collected: Collected
    fees: FeeRatio
    burn_micro: int
    tao_usd_micro: int
    tao_usd_source: str
    tao_rao: int
    limit_rao_per_alpha: int
    limit_source: str
    hotkey: str
    hotkey_source: str
    netuid: int = NETUID
    network: str = "finney"

    @property
    def fee_deducted_micro(self) -> int:
        return self.collected.collected_micro - self.burn_micro


def btcli_command(plan: BurnPlan) -> str:
    """``btcli stake burn`` (present in btcli 11.1.0, ``~/.local/bin``, and 11.3.8,
    ``~/.venvs/btcli-pq``: ``--netuid``, ``--amount-tao``, ``--limit-price`` in rao per
    alpha, ``--hotkey``, ``--wallet``; all-or-nothing). YOUR_WALLET is the owner's."""
    return (
        f"btcli stake burn --network {plan.network} --netuid {plan.netuid} "
        f"--amount-tao {tao_text(plan.tao_rao)} --limit-price {plan.limit_rao_per_alpha} "
        f"--hotkey {plan.hotkey} --wallet YOUR_WALLET"
    )


def extrinsic_arguments(plan: BurnPlan) -> list[tuple[str, str]]:
    """The call as polkadot.js's Developer > Extrinsics page asks for it."""
    return [
        ("hotkey: AccountId32", plan.hotkey),
        ("netuid: u16", str(plan.netuid)),
        ("amount: u64 (rao)", str(plan.tao_rao)),
        ("limit: Option<u64> (rao per alpha)", f"Some({plan.limit_rao_per_alpha})"),
    ]


def render_plan(plan: BurnPlan) -> list[str]:
    r, c, f = plan.revenue, plan.collected, plan.fees
    lines = [
        f"window              {plan.window.text()}",
        f"miner rows          {r.rows} ({r.paid_rows} paid, {r.stake_rows} stake), "
        f"{len(r.users)} accounts",
        f"gross billed        ${usd_text(r.gross_bill_micro)}  (card credit on miner routes; "
        "allowance parts and gamma left out)",
    ]
    if r.unclassified_rows:
        lines.append(
            f"NOT COUNTED         {r.unclassified_rows} paid/stake rows, "
            f"${usd_text(r.unclassified_bill_micro)}, have no supplier_class (settled with "
            "FUGAL_GATEWAY_SETTLE_DETAIL off): their supplier is unknown"
        )
    if c.refunds_micro:
        lines.append(
            f"refunds, disputes   ${usd_text(c.refunds_micro)}  (Stripe, in the window: taken off)"
        )
    if c.source == BASE_OVERRIDE:
        lines.append(f"collected           ${usd_text(c.collected_micro)}  (--collected-micro)")
    else:
        lines += [
            f"debt bound          ${usd_text(c.debt_bound_micro or 0)}  (what those accounts "
            "owe now: the most of the gross not collected)",
            f"collected (base)    ${usd_text(c.collected_micro)}  (gross less the debt bound; "
            "never more than was collected)",
        ]
    lines += [
        f"card fees           {f.text()} over {f.charges} charges ({f.source})"
        + (f"; {f.skipped_other_currency} non-USD left out" if f.skipped_other_currency else ""),
        f"fee deducted        ${usd_text(plan.fee_deducted_micro)}",
        f"TO BURN (USD)       ${usd_text(plan.burn_micro)}  = floor(base x (1 - fee ratio))",
        f"TAO/USD             ${usd_text(plan.tao_usd_micro)}  ({plan.tao_usd_source})",
        f"TAO to swap         {tao_text(plan.tao_rao)} TAO = {plan.tao_rao} rao (rounded down)",
        f"limit               {plan.limit_rao_per_alpha} rao per alpha ({plan.limit_source})",
        f"hotkey              {plan.hotkey} ({plan.hotkey_source})",
        "",
        "Submit it yourself (this script holds no key and signs nothing). Either:",
        "",
        "  " + btcli_command(plan),
        "",
        f"or polkadot.js > Developer > Extrinsics > {PALLET} > {CALL}:",
    ]
    lines += [f"  {name:<38} {value}" for name, value in extrinsic_arguments(plan)]
    lines += [
        "",
        "The limit is all-or-nothing: if buying the whole amount would push the pool price past",
        "it, the call fails and nothing is spent; raise --max-slippage-bps and run again.",
        "Save the PLAN-JSON line below (or use --plan-out FILE). Once the burn is in a",
        "finalized block, record it from that plan:",
        f"  python -m tools.burn_miner_revenue --live --record --plan FILE --block N --tx 0xHASH "
        f"--from {iso(plan.window.start)} --to {iso(plan.window.end)}",
        "",
        "PLAN-JSON " + plan_json(plan),
    ]
    return lines


PLAN_SCHEMA = "fugal.burn.plan/1"


@dataclass(frozen=True)
class PlannedBurn:
    """What the plan step decided, as ``--record`` reads it back (it never recomputes)."""

    window: Window
    gross_bill_micro: int  # the collected base
    stripe_fee_deducted_micro: int
    usd_burned_micro: int
    tao_rao: int  # the most TAO the burn may have spent
    limit_rao_per_alpha: int
    hotkey: str
    netuid: int = NETUID


def plan_json(plan: BurnPlan) -> str:
    return json.dumps(
        {
            "schema": PLAN_SCHEMA,
            "window_from": iso(plan.window.start),
            "window_to": iso(plan.window.end),
            "netuid": plan.netuid,
            "gross_bill_micro": plan.collected.collected_micro,
            "stripe_fee_deducted_micro": plan.fee_deducted_micro,
            "usd_burned_micro": plan.burn_micro,
            "tao_rao": plan.tao_rao,
            "limit_rao_per_alpha": plan.limit_rao_per_alpha,
            "hotkey": plan.hotkey,
        },
        sort_keys=True,
    )


def parse_plan(text: str) -> PlannedBurn:
    """A ``PLAN-JSON`` line or the JSON object alone (as ``--plan-out`` writes it)."""
    raw = text.strip()
    if raw.startswith("PLAN-JSON "):
        raw = raw[len("PLAN-JSON ") :]
    try:
        d = json.loads(raw)
    except ValueError as e:
        raise BurnError("--plan: not a plan (a PLAN-JSON line or its JSON)") from e
    if not isinstance(d, Mapping) or d.get("schema") != PLAN_SCHEMA:
        raise BurnError(f"--plan: expected schema {PLAN_SCHEMA}")
    window = Window(
        parse_utc(str(d.get("window_from")), "plan window_from"),
        parse_utc(str(d.get("window_to")), "plan window_to"),
    )
    gross = _int(d.get("gross_bill_micro"), "plan gross_bill_micro")
    fee = _int(d.get("stripe_fee_deducted_micro"), "plan stripe_fee_deducted_micro")
    usd = _int(d.get("usd_burned_micro"), "plan usd_burned_micro")
    if fee > gross or usd > gross - fee:
        raise BurnError("--plan: its amounts do not add up (fee + burn above the base)")
    return PlannedBurn(
        window=window,
        gross_bill_micro=gross,
        stripe_fee_deducted_micro=fee,
        usd_burned_micro=usd,
        tao_rao=_int(d.get("tao_rao"), "plan tao_rao"),
        limit_rao_per_alpha=_int(d.get("limit_rao_per_alpha"), "plan limit", minimum=1),
        hotkey=check_hotkey(str(d.get("hotkey"))),
        netuid=_int(d.get("netuid"), "plan netuid"),
    )


# --------------------------------------------------------------------------- step 5


@dataclass(frozen=True)
class BlockRecord:
    """One block's extrinsic hashes (by index) and events, normalized from the SDK."""

    number: int
    extrinsic_hashes: Sequence[str]
    events: Sequence[Mapping[str, Any]]


@dataclass(frozen=True)
class BurnEvent:
    netuid: int
    hotkey: str
    amount_rao: int
    alpha_rao: int
    extrinsic_index: int


def _norm_hash(h: Any) -> str:
    if isinstance(h, bytes | bytearray):
        return "0x" + bytes(h).hex()
    text = str(h or "").strip().lower()
    return text if text.startswith("0x") else "0x" + text


def _account(v: Any) -> str:
    """An AccountId as SS58: the SDK returns text, or the 32 raw bytes (as bytes, a list
    of ints, or 0x hex), depending on its version."""
    if isinstance(v, str) and not v.startswith("0x"):
        return check_hotkey(v)
    if isinstance(v, str):
        raw = bytes.fromhex(v[2:])
    elif isinstance(v, bytes | bytearray):
        raw = bytes(v)
    elif isinstance(v, list | tuple) and all(isinstance(x, int) for x in v):
        raw = bytes(v)
    elif isinstance(v, list | tuple) and len(v) == 1:  # a one-field tuple struct
        return _account(v[0])
    else:
        raise BurnError(f"AddStakeBurn hotkey: unreadable account {type(v).__name__}")
    return ss58_encode(raw)


def _event_parts(record: Mapping[str, Any]) -> tuple[int | None, str, str, Any]:
    """(extrinsic index, pallet, event name, attributes) of one event record, in the two
    shapes the SDK's decoders give: ``{"extrinsic_idx", "event": {"module_id",
    "event_id", "attributes"}}``, or a ``phase`` of ``{"ApplyExtrinsic": i}``."""
    idx = record.get("extrinsic_idx")
    if idx is None:
        phase = record.get("phase")
        if isinstance(phase, Mapping):
            idx = phase.get("ApplyExtrinsic")
    event = record.get("event") or {}
    module = event.get("module_id") or record.get("module_id") or ""
    name = event.get("event_id") or record.get("event_id") or ""
    attrs = event.get("attributes", record.get("attributes"))
    return (None if idx is None else _int(idx, "extrinsic_idx")), str(module), str(name), attrs


def find_burn_event(block: BlockRecord, tx_hash: str) -> BurnEvent:
    """The ``AddStakeBurn`` event of the extrinsic ``tx_hash`` in ``block``. Refused when the
    hash is not in the block, or the extrinsic emitted no such event (it failed, or it was
    another call)."""
    want = _norm_hash(tx_hash)
    if not re.fullmatch(r"0x[0-9a-f]{64}", want):
        raise BurnError(f"--tx: not a 32-byte 0x hash: {tx_hash!r}")
    hashes = [_norm_hash(h) for h in block.extrinsic_hashes]
    if want not in hashes:
        raise BurnError(f"extrinsic {want} is not in block {block.number}")
    index = hashes.index(want)
    found = []
    for record in block.events:
        idx, module, name, attrs = _event_parts(record)
        if idx == index and module == PALLET and name == EVENT:
            found.append(attrs)
    if len(found) != 1:
        raise BurnError(
            f"extrinsic {want} in block {block.number} has {len(found)} {PALLET}.{EVENT} events "
            "(expected exactly one: did it fail, or was it another call?)"
        )
    attrs = found[0]
    if isinstance(attrs, Mapping):
        netuid, hotkey = attrs.get("netuid"), attrs.get("hotkey")
        amount, alpha = attrs.get("amount"), attrs.get("alpha")
    elif isinstance(attrs, list | tuple) and len(attrs) == 4:  # positional: the field order
        netuid, hotkey, amount, alpha = attrs
    else:
        raise BurnError(f"{EVENT}: unreadable attributes")
    return BurnEvent(
        netuid=_int(netuid, "AddStakeBurn.netuid"),
        hotkey=_account(hotkey),
        amount_rao=_int(amount, "AddStakeBurn.amount"),
        alpha_rao=_int(alpha, "AddStakeBurn.alpha"),
        extrinsic_index=index,
    )


def batch_row(
    planned: PlannedBurn,
    event: BurnEvent,
    *,
    block: int,
    tx_hash: str,
    owner_hotkey: str,
) -> dict[str, Any]:
    """The ``alpha_burn_batches`` row for a burn found on chain: the PLANNED dollars, the
    event's own TAO and alpha. Refused when the burn was on another subnet, through another
    hotkey than ``SubnetOwnerHotkey`` read from chain, or spent more TAO than planned."""
    if event.netuid != planned.netuid:
        raise BurnError(f"the burn was on netuid {event.netuid}, not {planned.netuid}")
    if event.hotkey != owner_hotkey:
        raise BurnError(
            f"the burn went through hotkey {event.hotkey}, not the subnet owner hotkey "
            f"{owner_hotkey}"
        )
    if event.amount_rao > planned.tao_rao:
        raise BurnError(
            f"the burn spent {tao_text(event.amount_rao)} TAO, more than the planned "
            f"{tao_text(planned.tao_rao)}: not recorded as this plan's burn"
        )
    return {
        "window_from": iso(planned.window.start),
        "window_to": iso(planned.window.end),
        "gross_bill_micro": planned.gross_bill_micro,
        "stripe_fee_deducted_micro": planned.stripe_fee_deducted_micro,
        "usd_burned_micro": planned.usd_burned_micro,
        "tao_swapped_rao": event.amount_rao,
        "alpha_burned_rao": event.alpha_rao,
        "block_number": _int(block, "--block"),
        "extrinsic_hash": _norm_hash(tx_hash),
    }


def overlapping(window: Window, batches: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The recorded batches whose window overlaps this one (``[from, to)`` each)."""
    hits = []
    for b in batches:
        start = parse_utc(str(b.get("window_from") or ""), "window_from")
        end = parse_utc(str(b.get("window_to") or ""), "window_to")
        if window.overlaps(start, end):
            hits.append(b)
    return hits
