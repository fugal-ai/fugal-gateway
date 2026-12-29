"""Pricing policy: turn a finished request into a ``Charge`` (docs/CONTRACTS.md section 4).

| Policy          | Buyer charge                                       | Miner earning       |
|-----------------|----------------------------------------------------|---------------------|
| ``free``        | 0                                                  | 0 (never a miner)   |
| ``legacy_margin`` | ``ceil(cost x margin)``                          | 0                   |
| ``market``      | ``min(retail(usage), ceil(cost x (1 + markup)))``  | 0                   |
| ``market`` miner | ``min(retail(usage), ceil(earn x (1 + markup)))`` | ``earn``            |

On a miner route the cost IS the miner's earning: ``price_for_size(route.price, usage)``
(the long-context rates above the row's threshold, 2026-12-15), where ``route.price`` is
retail less the miner's discount (on every rate, the long-context ones too). No dollars
leave the gateway.

Markup per class. ``markup`` above is ``PricingConfig.markup_for(route.cls)``: by default
``FUGAL_BILL_MARKUP_BP`` (500) for every class, and ``FUGAL_BILL_MARKUP_BP_BY_CLASS``
(``maker=0,miner=0,...``) sets it per class, down to zero. Aggregator routes (OpenRouter:
named-model fallbacks and the router's pinned call) are ``legacy_margin`` at
``FUGAL_BILL_MARGIN`` (1.4) by default; ``FUGAL_PRICING_POLICY=aggregator=market`` moves
them to the market rule (cost plus the aggregator's markup, capped at the list price: the
menu entry's price for a router pick, the catalog retail for a named model), which is the
owner's 2026-11-28 pricing. A router pick with no menu price is then cost plus the markup. A
negative markup is refused at start-up: on a miner route it would charge the user less than
the miner earns. A discount to the user is a separate, capped feature (docs/SUPPLIERS.md),
never a negative markup.

The miner invariant, for every request and every markup including zero: the user's bill is
at least the miner's earning (``bill = min(retail, ceil(earn x (1 + markup))) >= earn``,
because ``earn <= retail`` is checked on every miner row), so what is collected always
covers what the miner is paid (the epoch pays ``floor(earn x collected / bill)``).

The demand fee (tokenomics v8, rule 2; ``billing.demand_fee``): for a PAYING request (pay
tier ``paid``: card credit and hotkey wallets) the bill above becomes ``cost + floor(ceiling
x u x (official - cost))``, ``cost`` being the bill above (after the card share,
``FUGAL_CARD_FEE_BPS``, for a card-funded request) and ``u`` the value the request was
admitted with (``demand_u_ppb``, 0 by default: today's bill exactly). Never on the free
tier, never on the stake tier (one price per request, Deviation 8), never negative, never
above the official price; the miner's earning is unchanged (the fee is collected on top).

All amounts are integer picodollars; every rounding favours the platform (``money.py``),
except the demand fee, which rounds DOWN (the rule's own floor: the buyer price never
passes the formula, nor the official price).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from fugal_gateway.contracts.money import (
    MoneyError,
    PriceRow,
    Usage,
    apply_margin,
    apply_markup,
    price,
    price_for_size,
)
from fugal_gateway.contracts.types import (
    Charge,
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)

from .demand_fee import (
    DEFAULT_CARD_FEE_BPS,
    DEFAULT_FEE_CEILING_BPS,
    buyer_pico,
    check_bps,
    check_u_ppb,
)


class PricingError(ValueError):
    """A request that cannot be priced under the configured policy. Never bill on this."""


class Policy(StrEnum):
    FREE = "free"
    LEGACY_MARGIN = "legacy_margin"
    MARKET = "market"


DEFAULT_POLICY_BY_CLASS: Mapping[SupplierClass, Policy] = MappingProxyType(
    {
        SupplierClass.AGGREGATOR: Policy.LEGACY_MARGIN,
        SupplierClass.RESELLER: Policy.MARKET,
        SupplierClass.MAKER: Policy.MARKET,
        SupplierClass.CLOUD: Policy.MARKET,
        SupplierClass.HOST: Policy.MARKET,
        SupplierClass.ATTESTED_HOST: Policy.MARKET,
        SupplierClass.MARKETPLACE: Policy.MARKET,
        SupplierClass.MINER: Policy.MARKET,
    }
)

DEFAULT_MARGIN_MILLI = 1400  # 1.4x
DEFAULT_MARKUP_BP = 500  # 5%

_MARGIN_TEXT = re.compile(r"^\s*(\d+)(?:\.(\d{1,3}))?\s*$")


def parse_margin(text: str) -> int:
    """``"1.4"`` -> 1400 thousandths. Exact; refuses more than three decimal places and any
    margin below 1.0 (that would sell below cost)."""
    m = _MARGIN_TEXT.match(text) if isinstance(text, str) else None
    if not m:
        raise PricingError(f"margin must be a decimal with at most 3 places, got {text!r}")
    milli = int(m.group(1)) * 1000 + int((m.group(2) or "").ljust(3, "0"))
    if milli < 1000:
        raise PricingError(f"margin below 1.0 sells below cost: {text!r}")
    return milli


def parse_markup_bp(text: str) -> int:
    t = text.strip() if isinstance(text, str) else ""
    if not t.isdigit():
        raise PricingError(f"markup must be a non-negative integer of basis points, got {text!r}")
    return int(t)


# The classes whose market markup can be set on its own. The aggregator is the router's
# pinned route, priced by its margin; it is left out on purpose.
MARKUP_CLASSES = (
    SupplierClass.AGGREGATOR,  # used only when FUGAL_PRICING_POLICY=aggregator=market
    SupplierClass.MINER,
    SupplierClass.MAKER,
    SupplierClass.CLOUD,
    SupplierClass.HOST,
    SupplierClass.ATTESTED_HOST,
    SupplierClass.RESELLER,
    SupplierClass.MARKETPLACE,
)

NEGATIVE_MINER_MARKUP = (
    "a negative markup on miner routes would charge the user less than the miner earns; "
    "it is refused (a user discount is a separate feature with its own cap, not a "
    "negative markup)"
)


def parse_markup_map(text: str) -> dict[SupplierClass, int]:
    """``"maker=0,miner=0,reseller=300"`` -> per-class markups in basis points."""
    out: dict[SupplierClass, int] = {}
    for part in (p.strip() for p in text.split(",")):
        if not part:
            continue
        cls_s, sep, bp_s = part.partition("=")
        try:
            cls = SupplierClass(cls_s.strip())
        except ValueError:
            raise PricingError(
                f"bad markup override {part!r} (want <class>=<basis points>)"
            ) from None
        if not sep or cls not in MARKUP_CLASSES:
            raise PricingError(
                f"bad markup override {part!r}: the classes are "
                + ", ".join(c.value for c in MARKUP_CLASSES)
            )
        value = bp_s.strip()
        if value.startswith("-") and value[1:].isdigit():
            if cls is SupplierClass.MINER:
                raise PricingError(NEGATIVE_MINER_MARKUP)
            raise PricingError(
                f"a negative markup on {cls.value} routes would sell below cost; it is refused"
            )
        if cls in out:
            raise PricingError(f"markup for {cls.value} given twice")
        out[cls] = parse_markup_bp(value)
    return out


def parse_policy_map(text: str) -> dict[SupplierClass, Policy]:
    """``"aggregator=market,reseller=market"`` -> overrides on top of the defaults."""
    out: dict[SupplierClass, Policy] = {}
    for part in (p.strip() for p in text.split(",")):
        if not part:
            continue
        cls_s, sep, pol_s = part.partition("=")
        try:
            if not sep:
                raise ValueError(part)
            out[SupplierClass(cls_s.strip())] = Policy(pol_s.strip())
        except ValueError as e:
            raise PricingError(f"bad policy override {part!r} (want <class>=<policy>)") from e
    return out


@dataclass(frozen=True)
class PricingConfig:
    margin_milli: int = DEFAULT_MARGIN_MILLI
    markup_bp: int = DEFAULT_MARKUP_BP
    policy_by_class: Mapping[SupplierClass, Policy] = field(
        default_factory=lambda: DEFAULT_POLICY_BY_CLASS
    )
    # Per-class market markups (basis points); a class not named uses ``markup_bp``.
    markup_bp_by_class: Mapping[SupplierClass, int] = field(default_factory=dict)
    # Tokenomics v8, rule 2 (``billing.demand_fee``): the fee's ceiling (the rule's one
    # half, ``FUGAL_FEE_CEILING_BPS``) and the card share added to a card-funded request's
    # cost (``FUGAL_CARD_FEE_BPS``, 0: the identity). Neither changes a bill while the
    # request's ``u`` is 0 and the card share is 0.
    fee_ceiling_bps: int = DEFAULT_FEE_CEILING_BPS
    card_fee_bps: int = DEFAULT_CARD_FEE_BPS

    def __post_init__(self) -> None:
        for name in ("fee_ceiling_bps", "card_fee_bps"):
            try:
                check_bps(getattr(self, name), name)
            except MoneyError as e:
                raise PricingError(str(e)) from None
        for name in ("margin_milli", "markup_bp"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                if name == "markup_bp" and isinstance(v, int) and not isinstance(v, bool):
                    raise PricingError(NEGATIVE_MINER_MARKUP)
                raise PricingError(f"{name} must be a non-negative integer")
        markups: dict[SupplierClass, int] = {}
        for cls, bp in dict(self.markup_bp_by_class).items():
            cls = SupplierClass(cls)
            if cls not in MARKUP_CLASSES:
                raise PricingError(f"no separate markup for {cls.value} routes")
            if isinstance(bp, bool) or not isinstance(bp, int):
                raise PricingError(f"markup for {cls.value} must be an integer of basis points")
            if bp < 0:
                raise PricingError(
                    NEGATIVE_MINER_MARKUP
                    if cls is SupplierClass.MINER
                    else f"a negative markup on {cls.value} routes would sell below cost"
                )
            markups[cls] = bp
        object.__setattr__(self, "markup_bp_by_class", MappingProxyType(markups))
        if self.margin_milli < 1000:
            raise PricingError("margin_milli below 1000 sells below cost")
        merged = dict(DEFAULT_POLICY_BY_CLASS)
        merged.update(self.policy_by_class)
        for cls, pol in merged.items():
            if pol is Policy.FREE:
                raise PricingError(f"{cls}: 'free' is decided by the pay tier, not the class")
        if merged[SupplierClass.MINER] is not Policy.MARKET:
            raise PricingError("miner routes are priced only by the market policy")
        object.__setattr__(self, "policy_by_class", MappingProxyType(merged))

    def policy_for(self, cls: SupplierClass) -> Policy:
        return self.policy_by_class[cls]

    def markup_for(self, cls: SupplierClass) -> int:
        """The market markup, in basis points, a route of this class is billed at."""
        return self.markup_bp_by_class.get(SupplierClass(cls), self.markup_bp)

    def describe(self, cls: SupplierClass) -> str:
        """The rule in force for a class, for the price board: ``cost x 1.4`` or
        ``cost + 5% (capped at list)``."""
        if self.policy_for(cls) is Policy.LEGACY_MARGIN:
            m = self.margin_milli
            return f"cost x {m // 1000}.{m % 1000:03d}".rstrip("0").rstrip(".")
        bp = self.markup_for(cls)
        pct = f"{bp // 100}.{bp % 100:02d}".rstrip("0").rstrip(".")
        return f"cost + {pct}% (capped at list)"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> PricingConfig:
        """``FUGAL_BILL_MARGIN`` (text, default "1.4"), ``FUGAL_BILL_MARKUP_BP`` (default
        500), ``FUGAL_PRICING_POLICY`` (``<class>=<policy>,...`` overrides)."""
        env = os.environ if env is None else env
        margin = env.get("FUGAL_BILL_MARGIN", "").strip()
        markup = env.get("FUGAL_BILL_MARKUP_BP", "").strip()
        if markup.startswith("-") and markup[1:].isdigit():
            raise PricingError(NEGATIVE_MINER_MARKUP)
        ceiling = env.get("FUGAL_FEE_CEILING_BPS", "").strip()
        card = env.get("FUGAL_CARD_FEE_BPS", "").strip()
        return cls(
            margin_milli=parse_margin(margin) if margin else DEFAULT_MARGIN_MILLI,
            markup_bp=parse_markup_bp(markup) if markup else DEFAULT_MARKUP_BP,
            policy_by_class=parse_policy_map(env.get("FUGAL_PRICING_POLICY", "")),
            markup_bp_by_class=parse_markup_map(env.get("FUGAL_BILL_MARKUP_BP_BY_CLASS", "")),
            fee_ceiling_bps=parse_markup_bp(ceiling) if ceiling else DEFAULT_FEE_CEILING_BPS,
            card_fee_bps=parse_markup_bp(card) if card else DEFAULT_CARD_FEE_BPS,
        )

    def buyer_bill(
        self,
        bill: int,
        official: int | None,
        pay_tier: PayTier,
        *,
        demand_u_ppb: int = 0,
        card_funded: bool = False,
    ) -> int:
        """A fee-free ``bill`` as the buyer is charged it under rule 2 (module docstring):
        unchanged on every tier but ``paid``; on ``paid`` the card share (card-funded
        requests) and then the demand fee at ``demand_u_ppb``."""
        if pay_tier is not PayTier.PAID:
            return bill
        try:
            return buyer_pico(
                bill,
                official,
                u_ppb=check_u_ppb(demand_u_ppb),
                ceiling_bps=self.fee_ceiling_bps,
                card_fee_bps=self.card_fee_bps,
                card_funded=card_funded,
            )
        except MoneyError as e:
            raise PricingError(str(e)) from None


def _cached_rate(row: PriceRow) -> int:
    return row.in_pico if row.cached_in_pico is None else row.cached_in_pico


def _sizes(*rows: PriceRow) -> list[int]:
    """The request sizes at which the rows' rates can differ: 0 and just above each
    long-context threshold either row has."""
    sizes = {0}
    for r in rows:
        if r.long_context is not None:
            sizes.add(r.long_context.above_input_tokens + 1)
    return sorted(sizes)


def _row_above(row: PriceRow, retail: PriceRow) -> bool:
    """Whether ``row`` is above ``retail`` on input, output or cached input at any request
    size (its long-context rates against retail's, 2026-12-15)."""
    for n in _sizes(row, retail):
        r, cap = row.for_input(n), retail.for_input(n)
        if (
            r.in_pico > cap.in_pico
            or r.out_pico > cap.out_pico
            or _cached_rate(r) > _cached_rate(cap)
        ):
            return True
    return False


def _check_miner_row(route: SupplierRoute, retail: PriceRow) -> PriceRow:
    """A miner's row must not exceed retail on any rate, at any request size, or the bill
    could fall below the earning."""
    row = route.price
    if row is None:
        raise PricingError(f"miner route {route.route_id} has no price row")
    if _row_above(row, retail):
        raise PricingError(f"miner route {route.route_id} is priced above retail")
    return row


POLICY_MARKET_CAPPED = "market_capped"


def capped_miner_charge(
    route: SupplierRoute,
    usage: Usage,
    retail: PriceRow,
    config: PricingConfig,
    *,
    estimated: bool = False,
    pay_tier: PayTier = PayTier.PAID,
    demand_u_ppb: int = 0,
    card_funded: bool = False,
) -> Charge:
    """The conservative charge for a served miner answer whose price row turned out to be
    above the list price it is billed against (a router menu price that moved under the
    catalog's, found only at settlement). Never "free and unpaid":

    - the buyer pays ``min(retail(usage), ceil(earn x (1 + markup)))``: never more than the
      list price of the usage, which is what a miner route is reserved at;
    - the miner earns ``min(earn, bill)``: never more than the bill, so never more than
      what can be collected (the epoch then scales it by what was collected).

    Policy ``market_capped``, which the caller records as an anomaly. The demand fee
    applies as for any bill (``PricingConfig.buyer_bill``): computed on the capped bill,
    never above the list price; the earning is taken before it, so it never grows."""
    row = route.price
    if row is None or route.cls is not SupplierClass.MINER:
        raise PricingError("capped_miner_charge is for miner routes with a price row")
    earn_full = price_for_size(row, usage)
    official = official_price(retail, usage, cache_requested=miner_writes_requested(row))
    base = min(official, apply_markup(earn_full, config.markup_for(route.cls)))
    earn = min(earn_full, base)
    bill = config.buyer_bill(
        base, official, pay_tier, demand_u_ppb=demand_u_ppb, card_funded=card_funded
    )
    return Charge(
        cost_pico=earn,
        bill_pico=bill,
        miner_earn_pico=earn,
        policy=POLICY_MARKET_CAPPED,
        estimated=estimated,
    )


def miner_writes_requested(row: PriceRow | None) -> bool:
    """Whether a miner route's cap prices cache writes at the official write rates: True
    when its row states a write rate anywhere (base, long-context part or a time window),
    so its earning prices writes at a (discounted) write rate. A row with none (a product
    without automatic prompt caching, ``registry.offers.miner_price``) earns a write at its
    input rate, and its cap then prices the write as plain input, as Fugal's own routes do
    for a write nobody asked for. Read from the row, not the catalog, so the cap always
    follows the earning, also for a snapshot written before the rule."""
    if row is None:
        return False
    blocks = [row]
    if row.long_context is not None:
        blocks.append(row.long_context.rates)
    blocks.extend(w.rates for w in row.windows)
    return any(b.cache_write_pico is not None or b.cache_write_1h_pico is not None for b in blocks)


def miner_row_above(route: SupplierRoute, retail: PriceRow | None) -> bool:
    """Whether a miner route's row is above ``retail`` on any rate (``_check_miner_row``'s
    test, without raising)."""
    row = route.price
    if retail is None or row is None:
        return False
    return _row_above(row, retail)


def router_cap(menu: PriceRow | None, retail: PriceRow | None, entry_id: str) -> PriceRow | None:
    """The cap for a router answer, per token class: the catalog's official retail row for
    the picked model (already the row in force) when there is one, else the entry's menu
    price (owner decision 2026-12-29; from 2026-12-05 until then the LOWER of the two on
    each class, which billed some picks below what their pinned host charged: the pinned
    call now carries this cap as OpenRouter's ``provider.max_price``, so a pick never costs
    more than it can bill). The market bill is still cost plus the markup under the cap.
    A model the catalog does not price (menu only) has no published cached rate here: its
    cache reads are capped at 0 (the safe side: never above an official cached price,
    whatever it is), its writes at the input rate. None when neither exists: the pick
    cannot be reserved, so it is never served. The row is hashed under ``cap/<entry id>``."""
    from fugal_gateway.catalog.prices import make_price_row, with_extras

    if retail is None and menu is None:
        return None
    if retail is None:
        assert menu is not None
        base = PriceRow(in_pico=menu.in_pico, out_pico=menu.out_pico, cached_in_pico=0)
        long = None
    elif menu is None:
        base, long = retail.for_input(0), retail.long_context
    else:
        # The official row alone (2026-12-29): the menu price only orders the pinned route.
        base, long = retail.for_input(0), retail.long_context
    row = make_price_row(
        f"cap/{entry_id}",
        base.in_pico,
        base.out_pico,
        base.cached_in_pico,
        base.cache_write_pico,
        base.cache_write_1h_pico,
    )
    return row if long is None else with_extras(row, long_context=long)


def router_cap_for(
    catalog: Any, menu: PriceRow | None, pick: Any, when: Any = None
) -> PriceRow | None:
    """``router_cap`` for ``pick`` from ``catalog``: the picked model's retail row (its
    named product's, else the catalog's ``official_rows`` entry) in force at ``when`` (now
    by default) and ``menu``, the entry's menu row. THE one lookup: the serving process's
    ``Gateway.router_cap`` and the selector's ``pick_cap`` both use it."""
    import datetime as dt

    model = str((getattr(pick, "request_fields", None) or {}).get("model") or "")
    products = getattr(catalog, "products", None) or {}
    product = products.get(model) if model else None
    retail = getattr(product, "retail", None)
    if retail is None and model:
        retail = (getattr(catalog, "official_rows", None) or {}).get(model)
    when = when or dt.datetime.now(dt.UTC)
    return router_cap(menu, None if retail is None else retail.in_force(when), pick.entry_id)


def official_price(retail: PriceRow, usage: Usage, *, cache_requested: bool) -> int:
    """The official price of ``usage`` (2026-12-05, prompt caching): uncached input at the
    official input rate, cache reads at the official cached rate, cache writes at the
    official write rates, output at the official output rate (each falling back to the
    input rate where the row states none). A cache write the request did not ask for
    (``cache_requested`` false: a maker that caches only by marker, and no marker sent) is
    priced as plain input, never at a write premium."""
    rates = retail.for_input(usage.input_tokens)  # long-context rates above the threshold
    return price(rates, usage if cache_requested else usage.writes_as_input())


def compute_charge(
    route: SupplierRoute,
    usage: Usage,
    cost: Cost,
    retail: PriceRow | None,
    pay_tier: PayTier,
    config: PricingConfig,
    *,
    cache_requested: bool = False,
    cap_usage: Usage | None = None,
    miner_needs_purchase: bool = False,
    purchased_ever: bool | None = None,
    demand_u_ppb: int = 0,
    card_funded: bool = False,
) -> Charge:
    """The money for one finished request. Raises ``PricingError`` rather than guess.

    ``demand_u_ppb`` / ``card_funded`` (tokenomics v8, rule 2): the ``u`` the request was
    ADMITTED with (frozen on it; recorded in the journal's ``demand_u_ppb``) and whether it
    is paid from card credit (a user, not a hotkey wallet). Read only on the ``paid`` tier
    (``PricingConfig.buyer_bill``); with ``u`` 0 and no card share the bill is the fee-free
    bill exactly. The miner's earning never includes the fee.

    ``miner_needs_purchase`` (2026-12-13, owner decision): a miner route bills only an
    account that has bought credit (``purchased_ever`` True); selection already keeps every
    other account off miner routes, so this is the second check, never the first.

    ``cap_usage`` (2026-12-05, review of ce72337): a second reading of the same answer's
    counts (detection, where a pinned prompt-count convention read it differently); the
    official price is then the SMALLER of the two readings', so the pin can never raise a
    bill.

    Under the market policy the bill is the supplier's cost plus the class's markup, capped
    at the OFFICIAL price of what was used (``official_price``: each token class, cache
    reads and writes included, at the model's official rate for that class), so a cached
    answer is never billed above what the same tokens cost at the maker. The charge records
    that official price, whether the bill was held to it, and the markup."""
    if not isinstance(cost, Cost):
        raise PricingError("cost must be a Cost")
    if isinstance(cost.pico, bool) or not isinstance(cost.pico, int) or cost.pico < 0:
        raise PricingError("cost.pico must be a non-negative integer")
    estimated = cost.source is CostSource.ESTIMATED
    is_miner = route.cls is SupplierClass.MINER
    if (
        is_miner
        and miner_needs_purchase
        and purchased_ever is not True
        and pay_tier is not PayTier.STAKE
    ):
        # (The stake tier is the exception, tokenomics v8, 2026-12-19: such an account's
        # stake-tier request is paid from its lock allowance alone, never its starter
        # credit; the answer path admits it only so, ``Hold.allowance_only``.)
        raise PricingError(
            f"miner route {route.route_id} for an account that has never bought credit"
        )

    # A miner's cap prices cache writes as its earning does (2026-12-20, tokenomics v8
    # follow-up; ``miner_writes_requested``): at the official write rate where its row
    # states a write rate (a maker that caches automatically, where a write was asked for
    # anyway), else as plain input, exactly as Fugal's own routes cap a write nobody asked
    # for. A relay strips every cache marker, router picks included
    # (suppliers/miner_relay.py ``_shape``), so on a maker that does not cache automatically
    # no write is ever asked for, and its row carries no write rate
    # (registry.offers.miner_price): its earning prices a write at its discounted input
    # rate, at or below the official input rate the cap uses, so the bill never falls
    # below the earning. The caller's ``cache_requested`` is not used for a miner route.
    if is_miner:
        cache_requested = miner_writes_requested(route.price)
    official = (
        None if retail is None else official_price(retail, usage, cache_requested=cache_requested)
    )
    if official is not None and cap_usage is not None:
        official = min(official, official_price(retail, cap_usage, cache_requested=cache_requested))
    if pay_tier is PayTier.FREE:
        if is_miner:
            raise PricingError(f"free-tier request on miner route {route.route_id}")
        return Charge(
            cost_pico=cost.pico,
            bill_pico=0,
            miner_earn_pico=0,
            policy=Policy.FREE.value,
            estimated=estimated,
            official_pico=official,
        )

    policy = config.policy_for(route.cls)

    def buyer(bill: int) -> int:
        return config.buyer_bill(
            bill, official, pay_tier, demand_u_ppb=demand_u_ppb, card_funded=card_funded
        )

    if policy is Policy.LEGACY_MARGIN:
        return Charge(
            cost_pico=cost.pico,
            bill_pico=buyer(apply_margin(cost.pico, config.margin_milli)),
            miner_earn_pico=0,
            policy=policy.value,
            estimated=estimated,
            official_pico=official,
        )

    # market
    if retail is None:
        # No official price to cap at (2026-12-05: a router pick with no menu price and no
        # catalog row was cost plus the markup, uncapped). Never billed uncapped: such a
        # pick cannot be reserved (exposure.worst_case), so it is not served; if one were,
        # it bills nothing (policy unpriced) rather than above an official price.
        raise PricingError(f"market policy needs an official price (route {route.route_id})")
    assert official is not None
    retail_pico = official
    markup = config.markup_for(route.cls)

    if is_miner:
        earn = price_for_size(_check_miner_row(route, retail), usage)
        if cost.pico != earn:
            raise PricingError(
                f"miner route {route.route_id}: cost {cost.pico} != price_for_size(route.price, "
                "usage) "
                f"{earn}"
            )
        marked_up = apply_markup(earn, markup)
        # The miner's BASE bill: its earning plus the class's markup, capped at the official
        # price. A stake-tier request (any part paid from a lock allowance) is billed exactly
        # this, whatever any later fee adds for other tiers: one price per request
        # (tokenomics v8, Deviation 8, owner-approved 2026-12-19). Pinned by
        # tests/billing/test_stake_settle.py::test_the_stake_tier_is_billed_the_miners_base_bill.
        base_bill = min(retail_pico, marked_up)
        return Charge(
            cost_pico=earn,
            bill_pico=buyer(base_bill),
            miner_earn_pico=earn,
            policy=policy.value,
            estimated=estimated,
            official_pico=official,
            capped=marked_up > retail_pico,
            markup_bp=markup,
        )

    marked_up = apply_markup(cost.pico, markup)
    return Charge(
        cost_pico=cost.pico,
        bill_pico=buyer(min(retail_pico, marked_up)),
        miner_earn_pico=0,
        policy=policy.value,
        estimated=estimated,
        official_pico=official,
        capped=marked_up > retail_pico,
        markup_bp=markup,
    )


ALLOW_UNCAPPED_ENV = "FUGAL_GATEWAY_ALLOW_UNCAPPED"


def uncapped_routes(routes: Any, products: Mapping[str, Any], config: PricingConfig) -> list[str]:
    """The routes (catalog routes, and ``fugal/auto``'s pinned call as ``pinned:<class>``)
    that would bill under a policy WITHOUT the official-price cap (``legacy_margin``: cost
    times the margin, uncapped) while their product has an official price (2026-12-05: the
    public promise "never more than the official price" holds only without them)."""
    out = []
    for r in routes:
        product = products.get(r.product_id)
        if getattr(product, "retail", None) is None:
            continue
        if config.policy_for(r.cls) is Policy.LEGACY_MARGIN:
            out.append(r.route_id)
    if config.policy_for(SupplierClass.AGGREGATOR) is Policy.LEGACY_MARGIN:
        out.append(
            "pinned:aggregator (fugal/auto's router call, capped at the official row, "
            "else the menu price)"
        )
    return out


def uncapped_problem(names: list[str]) -> str:
    return (
        f"{len(names)} route(s) would bill under cost x margin, above the official price "
        f"(for example {', '.join(names[:3])}): set FUGAL_PRICING_POLICY=aggregator=market "
        "(deploy/env/pricing.market-2026-11-28.env), or set FUGAL_GATEWAY_ALLOW_UNCAPPED=1 to "
        "serve anyway (the public /health then says price_cap: false)"
    )
