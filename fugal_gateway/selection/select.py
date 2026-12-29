"""Which supplier route serves a request. docs/CONTRACTS.md section 3.

The rule this file exists for: a router head's odds describe ONE exact call, so
``fugal/auto`` stays on that pinned call unless another route holds a passing, signed
parity record for the pick's exact request hash. Never another model.

That hash, ``pick.request_sha256``, is the hash of the router entry's OWN pinned request,
not of the call after a buyer lowered ``max_tokens``: a capped request is still the same
entry, and the same records apply. The selector checks that the call being sent
(``pick.request_fields``) really is that entry's request with at most a different
``max_tokens``. It can do so by itself only when nothing was capped (the fields hash to
``request_sha256``). For a capped call it needs ``entry_request``, a function from the
entry id to the entry's own request (``CorePicker.entry_request``); without one a capped
call cannot be checked and stays on the pinned route.

How a result is built:

1. **Candidates.** Every route every supplier offers. A route that claims another
   supplier's id or class is dropped; a route id offered twice is dropped everywhere,
   because health, affinity and parity records are all keyed on it.
2. **Product.** Named model: the routes for that product. Auto: the pinned route, built
   here from the pick (a supplier's own ``pinned`` flag is never trusted), plus routes for
   the pick's model that hold a parity record.
3. **Hard drops**, both products, the pinned route included: the trust tier (a miner
   route is judged by its ``upstream_class``: ``TrustTier.admits(route)``), the internal
   route properties (``need_attested``: ``route.attested``; ``need_zdr``: ``route.zdr``;
   the pinned OpenRouter call has neither), the buyer's class list, the API key's
   supplier allow list (``allow_suppliers``, by ``supplier_id``: the pinned route is
   OpenRouter's), missing capabilities, an open circuit, and miner routes on the free tier.
   Gateway-side suppliers other than the pinned one also have a circuit of their own
   (``Health.supplier_healthy``, when the registry has one): a supplier that keeps failing
   on any of its routes is skipped for every model it offers until its cooldown ends.
4. **Miners.** Each worker keeps its cheapest surviving route: one entry per worker.
5. **Order.** Cheapest expected charge first: for THIS request when the caller gives its
   expected usage (``SelectionInput.expected_usage``, 2026-12-13: its input at the rates
   for its size, long context included, and the conversation's warm cache on its own
   route), else for the reference request (one million input plus one million output
   tokens). Saturated routes go last; for a named request carrying prompt-cache markers on
   a model whose maker caches by marker (``cache_markers``), the routes whose wire carries
   the markers come before those that would drop them (each group cheapest first:
   docs/WEB_CONTRACT.md "Prompt caching", the arithmetic there). The conversation's
   affinity route: when how warm it is is known (``Health.warmth``) it is priced with its
   cache and wins only when that makes it cheaper; when it is not known it goes first, if
   still eligible and not saturated. Exact ties are broken by class in ``CLASS_TIE_ORDER``
   (the maker first, miners after every direct gateway-side class, resellers and
   marketplaces last), then by route id; miners that tie share the traffic by a random
   rank per hotkey, then per worker within it, drawn on every request (the miner
   "lottery", fair per hotkey since 2026-12-13); that is the only random choice.
6. **Auto only.** Unless it is first, the pinned route is moved to the very end: it is
   the fallback of last resort.

An empty list is a normal answer (the caller returns 503). Only a caller's mistake raises:
the auto product without a pick, or a pick that names no model.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol
from urllib.parse import urlsplit

from fugal_gateway.catalog.products import above_retail
from fugal_gateway.contracts.money import (
    PriceRow,
    Usage,
    apply_margin,
    apply_markup,
    price,
)
from fugal_gateway.contracts.types import (
    OPT_IN_ZDR_SUPPLIER_ID,
    ParityIndex,
    ParityRecord,
    ProductKind,
    RouterPick,
    SelectionInput,
    Supplier,
    SupplierClass,
    SupplierRoute,
    effective_class,
    request_sha256,
    zdr_admits_class,
)

from .health import Health
from .router_pick import (
    PINNED_SUPPLIER_ID,
    pick_model,
    pinned_route,
    same_call_apart_from_cap,
)

log = logging.getLogger(__name__)

REFERENCE_USAGE = Usage(input_tokens=1_000_000, output_tokens=1_000_000)

# Route quality (2026-12-13): a route whose measured failure share is above this, or whose
# average time to first text is above SLOW_FACTOR times the median of the candidates (and
# at least SLOW_FLOOR_MS), is ordered behind every route that is neither.
FLAKY_FAIL_BP = 2_000
SLOW_FACTOR = 3
SLOW_FLOOR_MS = 5_000

# Ties on the order key are broken by this class order, then by route id. Miner routes
# all rank the same and keep the lottery's shuffled order among themselves.
CLASS_TIE_ORDER: Mapping[SupplierClass, int] = {
    SupplierClass.MAKER: 0,
    SupplierClass.CLOUD: 1,
    SupplierClass.ATTESTED_HOST: 2,
    SupplierClass.HOST: 3,
    SupplierClass.AGGREGATOR: 4,
    SupplierClass.MINER: 5,
    SupplierClass.RESELLER: 6,
    SupplierClass.MARKETPLACE: 7,
}


def tie_key(route: SupplierRoute) -> tuple[int, int, str]:
    """How routes with the same order amount are ranked: class, then (2026-12-15) the opt-in
    zero-retention supplier behind every other route of its class, then route id. Every miner
    route gets the same key, so workers tied on price stay in the shuffled order. The opt-in
    supplier's place keeps a key that allows every supplier on the order it had before that
    supplier existed (it is reached only as further failover at an equal price)."""
    if route.cls is SupplierClass.MINER:
        return CLASS_TIE_ORDER[SupplierClass.MINER], 0, ""
    opt_in = 1 if route.supplier_id == OPT_IN_ZDR_SUPPLIER_ID else 0
    return CLASS_TIE_ORDER.get(route.cls, len(CLASS_TIE_ORDER)), opt_in, route.route_id


DEFAULT_MARGIN_MILLI = 1400  # legacy_margin: aggregator cost x 1.4
DEFAULT_MARKUP_BP = 500  # market: cost + 5%, capped at retail


class Shuffler(Protocol):
    """The random source: ``random.Random`` and ``random.SystemRandom`` both fit."""

    def shuffle(self, x: Any) -> None: ...


def expected_cost_pico(
    route: SupplierRoute, retail: PriceRow | None, usage: Usage = REFERENCE_USAGE
) -> int | None:
    """What ``usage`` (by default the reference request) would cost US on this route, or
    None if unknown, at the rates for its input size (long context). A route without its
    own price row (the supplier reports cost afterwards) is estimated at the product's list
    price."""
    row = route.price if route.price is not None else retail
    return None if row is None else price(row.for_input(usage.input_tokens), usage)


def expected_charge_pico(
    route: SupplierRoute,
    retail: PriceRow | None,
    *,
    margin_milli: int = DEFAULT_MARGIN_MILLI,
    markup_bp: int = DEFAULT_MARKUP_BP,
    pricing: Any = None,
    usage: Usage = REFERENCE_USAGE,
    demand_u_ppb: int = 0,
    card_funded: bool = False,
) -> int | None:
    """What the BUYER would be charged for the reference request (CONTRACTS section 4):
    under ``legacy_margin`` cost times the margin, under ``market`` cost plus the class's
    markup and never above retail. Integers only. None if the cost is unknown.

    ``pricing`` (a ``billing.pricing.PricingConfig``): the policy and markup per class are
    read from it, exactly as the bill will be. Without it, aggregators are taken as
    ``legacy_margin`` at ``margin_milli`` and every other class as ``market`` at
    ``markup_bp`` (the defaults), and no demand fee applies.

    ``demand_u_ppb`` / ``card_funded`` (tokenomics v8, rule 2): with ``pricing``, the charge
    as a PAYING buyer is billed it (``PricingConfig.buyer_bill``): the card share for a
    card-funded request, then the demand fee at that ``u``, both against the official price
    of THIS usage (the cap above). 0 / False: the fee-free charge exactly."""
    cost = expected_cost_pico(route, retail, usage)
    if cost is None:
        return None
    official = None if retail is None else price(retail.for_input(usage.input_tokens), usage)
    if pricing is not None:
        # The billing configuration itself: the policy and the per-class markup the
        # charge will use (``billing.pricing.compute_charge``), so order and bill agree.
        if str(pricing.policy_for(route.cls)) == "legacy_margin":
            charge = apply_margin(cost, pricing.margin_milli)
        else:
            charge = apply_markup(cost, pricing.markup_for(route.cls))
            if official is not None:
                charge = min(charge, official)
        if not demand_u_ppb and not card_funded:
            return charge
        from fugal_gateway.contracts.types import PayTier

        return int(
            pricing.buyer_bill(
                charge,
                official,
                PayTier.PAID,
                demand_u_ppb=demand_u_ppb,
                card_funded=card_funded,
            )
        )
    if route.cls is SupplierClass.AGGREGATOR:
        return apply_margin(cost, margin_milli)
    charge = apply_markup(cost, markup_bp)
    if official is None:
        return charge
    return min(charge, official)


class DefaultSelector:
    """``Selector``. Holds no state of its own: suppliers say what they offer, the parity
    index says what is proven equivalent, the health registry says what is working."""

    def __init__(
        self,
        suppliers: Sequence[Supplier],
        parity: ParityIndex,
        health: Health,
        rng: Shuffler | None = None,
        *,
        margin_milli: int = DEFAULT_MARGIN_MILLI,
        markup_bp: int = DEFAULT_MARKUP_BP,
        pinned_supplier_id: str = PINNED_SUPPLIER_ID,
        pinned_price: Callable[[RouterPick], PriceRow | None] | None = None,
        auto_parity_fallbacks: bool = True,
        entry_request: Callable[[str], Mapping[str, Any] | None] | None = None,
        pricing: Any = None,
        router_vetted_supply: bool = False,
        subsidy: Any = None,
        router_miner_supply: bool = False,
        pick_cap: Callable[[RouterPick], PriceRow | None] | None = None,
    ) -> None:
        """``rng`` breaks price ties (default: the OS random source, so the miner lottery
        cannot be predicted). ``pinned_price`` may supply the menu price of a pick's entry
        so the pinned route can be ordered by charge; without it the pinned route's charge
        is unknown and it sorts after priced routes. ``auto_parity_fallbacks=False`` keeps
        the strict reading of section 3: for the auto product the only fallback after
        position 0 is the pinned route. ``entry_request`` gives an entry's own pinned
        request by entry id; it is what lets a call whose ``max_tokens`` the buyer lowered
        be matched to its entry's parity records (see the module docstring)."""
        self._suppliers = tuple(suppliers)
        ids = [s.supplier_id for s in self._suppliers]
        twice = sorted({i for i in ids if ids.count(i) > 1})
        if twice:
            raise ValueError(f"supplier ids configured twice: {twice}")
        self._parity = parity
        self._health = health
        self._rng: Shuffler = rng if rng is not None else random.SystemRandom()
        self._margin_milli = margin_milli
        self._markup_bp = markup_bp
        self._pinned_supplier_id = pinned_supplier_id
        self._pinned_price = pinned_price
        self._auto_parity_fallbacks = auto_parity_fallbacks
        self._entry_request = entry_request
        # The billing configuration (policy and markup per class); when given, the order
        # key is the charge the bill will compute, including FUGAL_PRICING_POLICY and
        # FUGAL_BILL_MARKUP_BP_BY_CLASS overrides.
        self._pricing = pricing
        # Router picks may also be bought from vetted gateway-side suppliers
        # (``vetted_pick_ok``; FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY, off by default).
        self._router_vetted_supply = router_vetted_supply
        # Router picks may also go to a healthy miner route (``vetted_miner_ok``; owner
        # decision 2026-12-29, FUGAL_GATEWAY_ROUTER_MINER_SUPPLY, off by default), priced
        # against the pick's bill cap (``pick_cap``: ``billing.pricing.router_cap``).
        self._router_miner_supply = router_miner_supply
        self._pick_cap = pick_cap
        # The daily subsidy allowance (``billing.subsidy.SubsidyBudget``): a subsidized route
        # is offered only while it is open. None: subsidized routes are never offered.
        self._subsidy = subsidy
        if pricing is not None:
            self._margin_milli = pricing.margin_milli
            self._markup_bp = pricing.markup_bp
        self._warned: set[str] = set()

    # ------------------------------------------------------------------ Selector

    def select(self, inp: SelectionInput) -> Sequence[SupplierRoute]:
        # A pick always means the parity rule applies, whatever the product says: a
        # caller that passes one will present its odds, so it gets the strict path.
        auto = inp.pick is not None or inp.product.kind is ProductKind.AUTO
        pinned: SupplierRoute | None = None
        if auto:
            if inp.pick is None:
                raise ValueError("the auto product cannot be selected without a router pick")
            pinned, pool = self._auto_pool(inp, inp.pick)
        else:
            pool = [r for r in self._candidates() if r.product_id == inp.product.id]

        survivors = [r for r in pool if self._admitted(r, inp)]
        ordered = self._order(survivors, inp)

        if pinned is not None and pinned in ordered and ordered[0] != pinned:
            ordered.remove(pinned)
            ordered.append(pinned)
        if auto and not self._auto_parity_fallbacks and ordered:
            head = ordered[0]
            ordered = [head] + ([pinned] if pinned in ordered[1:] else [])
        return ordered

    def with_demand(self, demand_u_ppb: int, card_funded: bool) -> DefaultSelector:
        """The same selector ordering routes by what a PAYING buyer would be charged with
        the demand fee at ``demand_u_ppb`` (the value frozen on the request) and, for a
        card-funded request, the card share (tokenomics v8, rule 2; ``order_amount``).
        Itself when neither can change a charge (u 0, no card share in force)."""
        import copy

        card = bool(card_funded) and bool(getattr(self._pricing, "card_fee_bps", 0))
        if not demand_u_ppb and not card:
            return self
        other = copy.copy(self)
        other._demand_u_ppb = int(demand_u_ppb)
        other._card_funded = bool(card_funded)
        other._plain = getattr(self, "_plain", None) or self  # the fee-free selector
        return other

    @property
    def fee_aware(self) -> bool:
        """Whether this selector's order key carries the demand fee or the card share."""
        return bool(getattr(self, "_demand_u_ppb", 0) or getattr(self, "_card_funded", False))

    def with_health(self, health: Health) -> DefaultSelector:
        """The same selector reading another health registry (the public price feed uses an
        empty one to tell a temporary outage from a lasting change). Shares everything else."""
        import copy

        other = copy.copy(self)
        other._health = health
        return other

    def parity_record_for(self, pick: RouterPick, route: SupplierRoute) -> ParityRecord | None:
        """The record that lets ``route`` serve ``pick``, or None. Re-checks everything the
        index promised (a careless index must not be able to widen eligibility) and, when
        the record carries them, the signed facts about the route: a route that has since
        changed class, upstream model or upstream host is not the route that was tested.
        The host the route really calls is the supplier's ``upstream_host(route)`` when it
        has one (a miner relay names the measured upstream behind it), else the host of
        its ``base_url``; a record naming a host is refused when neither can be told."""
        try:
            rec = self._parity.eligible(pick.request_sha256, route.route_id)
        except Exception:  # an index that breaks grants nothing
            log.exception("parity index failed for route %s", route.route_id)
            return None
        if rec is None:
            return None
        if (
            rec.verdict != "pass"
            or rec.entry_request_sha256 != pick.request_sha256
            or rec.route_id != route.route_id
            or rec.entry_id != pick.entry_id
        ):
            return None
        tested_model = getattr(rec, "upstream_model", "")
        tested_class = getattr(rec, "supplier_class", "")
        if tested_model and tested_model != route.upstream_model:
            return None
        if tested_class and tested_class != route.cls.value:
            return None
        tested_host = str(getattr(rec, "upstream_host", "") or "").strip().lower()
        if tested_host and tested_host != (self._route_host(route) or ""):
            return None
        return rec

    def _route_host(self, route: SupplierRoute) -> str | None:
        """The host ``route`` is actually served from (lower case, with any port), or None
        when its supplier cannot say."""
        supplier = next((s for s in self._suppliers if s.supplier_id == route.supplier_id), None)
        if supplier is None:
            return None
        try:
            named = getattr(supplier, "upstream_host", None)
            if callable(named):
                host = named(route)
                return str(host).strip().lower() if host else None
            base = getattr(supplier, "base_url", None)
            if isinstance(base, str) and base:
                return urlsplit(base).netloc.lower() or None
        except Exception:  # a supplier that cannot say grants nothing
            log.exception("supplier %s could not name its upstream host", route.supplier_id)
        return None

    # ------------------------------------------------------------------ candidates

    def _candidates(self) -> list[SupplierRoute]:
        seen: dict[str, SupplierRoute] = {}
        twice: set[str] = set()
        for s in self._suppliers:
            try:
                routes = list(s.routes())
            except Exception:  # a supplier that cannot list its routes offers none
                log.exception("supplier %s could not list its routes", s.supplier_id)
                continue
            for r in routes:
                if not isinstance(r, SupplierRoute):
                    continue
                if r.supplier_id != s.supplier_id or r.cls != s.cls:
                    self._warn_once(
                        f"mislabelled:{r.route_id}",
                        "route %s from supplier %s claims another supplier or class; dropped",
                        r.route_id,
                        s.supplier_id,
                    )
                    continue
                if r.route_id in seen:
                    twice.add(r.route_id)
                    continue
                seen[r.route_id] = r
        for route_id in twice:
            self._warn_once(
                f"twice:{route_id}", "route id %s is offered twice; dropped everywhere", route_id
            )
        return [r for route_id, r in seen.items() if route_id not in twice]

    def _auto_pool(
        self, inp: SelectionInput, pick: RouterPick
    ) -> tuple[SupplierRoute, list[SupplierRoute]]:
        model = pick_model(pick)
        pinned = pinned_route(
            pick,
            product_id=inp.product.id,
            supplier_id=self._pinned_supplier_id,
            caps=inp.product.caps,
            price=self._pinned_price(pick) if self._pinned_price is not None else None,
        )
        pool: list[SupplierRoute] = []
        if self._pinned_supplier_ok():
            pool.append(pinned)
        if not self._pick_intact(pick):
            # The call being sent is not provably the entry's own request (apart from the
            # buyer's max_tokens). No record can be trusted to describe it, so it stays
            # on the pinned route.
            return pinned, pool
        for r in self._candidates():
            if r.pinned or r.route_id == pinned.route_id:
                continue  # only this selector says which route is the pinned one
            if r.product_id != model:
                continue  # never another model, whatever a record says
            if self.parity_record_for(pick, r) is None:
                if self.vetted_pick_ok(pick, r):
                    pool.append(r)
                continue
            why = self.router_refusal(r, pick)
            if why is not None:
                self._warn_once(f"router-refusal:{r.route_id}:{why}", "%s: %s", r.route_id, why)
                continue
            pool.append(r)
        return pinned, pool

    def vetted_pick_ok(self, pick: RouterPick, r: SupplierRoute) -> bool:
        """Whether ``r`` may serve ``pick`` without a parity record, as a VETTED supplier's
        route (owner decision 2026-12-03, docs/CONTRACTS.md 3): only with
        ``router_vetted_supply`` on; a gateway-side route (not a miner, not the pinned
        aggregator) of the picked model; its supplier vetted (``vetted``: on, and its entry
        verified against the real API); its price row at or below the entry's menu price on
        every rate (the pick is billed against the menu price); and the supplier carries
        every setting of the entry's pinned request but its OpenRouter routing
        (``pick_carry_problems``). The request's own filters (the key's supplier list among
        them) apply after this, as to every route. A miner route is judged by
        ``vetted_miner_ok`` instead (2026-12-29)."""
        if not self._router_vetted_supply or r.pinned:
            return False
        if r.cls is SupplierClass.MINER:
            return self.vetted_miner_ok(pick, r)
        if r.cls is SupplierClass.AGGREGATOR:
            return False
        try:
            if r.product_id != pick_model(pick):
                return False
        except Exception:
            return False
        supplier = next((s for s in self._suppliers if s.supplier_id == r.supplier_id), None)
        if supplier is None or getattr(supplier, "vetted", False) is not True:
            return False
        menu = self._pinned_price(pick) if self._pinned_price is not None else None
        if menu is None or r.price is None or above_retail(r.price, menu):
            return False
        check = getattr(supplier, "pick_carry_problems", None)
        if not callable(check):
            return False
        try:
            problems = list(check(r, pick.request_fields, pick.temperature))
        except Exception:  # a supplier that cannot say grants nothing
            log.exception("supplier %s could not check a pick", r.supplier_id)
            return False
        if problems:
            self._warn_once(
                f"vetted-carry:{r.route_id}:{','.join(problems)}",
                "%s: cannot serve router picks of this entry: cannot carry %s",
                r.route_id,
                ", ".join(problems),
            )
            return False
        return True

    def pick_cap(self, pick: RouterPick) -> PriceRow | None:
        """The pick's bill cap (``billing.pricing.router_cap``): the picked model's official
        row, else the entry's menu price. Without a ``pick_cap`` source, the menu price."""
        source = self._pick_cap or self._pinned_price
        if source is None:
            return None
        try:
            return source(pick)
        except Exception:  # a source that cannot say grants nothing
            log.exception("pick cap lookup failed for %s", pick.entry_id)
            return None

    def vetted_miner_ok(self, pick: RouterPick, r: SupplierRoute) -> bool:
        """Whether miner route ``r`` may serve ``pick`` without a parity record (owner
        decision 2026-12-29, docs/CONTRACTS.md 3): only with ``router_vetted_supply`` AND
        ``router_miner_supply`` on; a miner route (an attested relay on the approved list,
        reselling through an accepted provider: SayGM or Venice) of the picked model; its
        price row (the miner's offer, what the buyer is billed) at or below the pick's bill
        cap on every rate, so the buyer never pays more than the pick may bill and the
        miner is never paid above it; and its relay path carries every setting of the
        entry's pinned request but its OpenRouter routing (``pick_carry_problems`` on the
        fields less ``provider``, the same carve-out as a vetted supplier: serving the pick
        through another host is the point). Health, the ramp's caps, the flaky/slow rule and
        the request's filters apply after this, as to every miner route; the pinned call
        stays the last fallback. A miner route WITH a parity record keeps the parity rule
        (``router_refusal``), provider order included."""
        if not (self._router_vetted_supply and self._router_miner_supply):
            return False
        if r.cls is not SupplierClass.MINER or r.pinned:
            return False
        try:
            if r.product_id != pick_model(pick):
                return False
        except Exception:
            return False
        cap = self.pick_cap(pick)
        if cap is None or r.price is None or above_retail(r.price, cap):
            return False
        supplier = next((s for s in self._suppliers if s.supplier_id == r.supplier_id), None)
        check = getattr(supplier, "pick_carry_problems", None)
        if not callable(check):
            return False
        fields = {k: v for k, v in pick.request_fields.items() if k != "provider"}
        try:
            problems = list(check(r, fields, pick.temperature))
        except Exception:  # a supplier that cannot say grants nothing
            log.exception("supplier %s could not check a pick", r.supplier_id)
            return False
        if problems:
            self._warn_once(
                f"vetted-miner-carry:{r.route_id}:{','.join(problems)}",
                "%s: cannot serve router picks of this entry: cannot carry %s",
                r.route_id,
                ", ".join(problems),
            )
            return False
        return True

    def router_refusal(self, r: SupplierRoute, pick: RouterPick) -> str | None:
        """Why a route holding a parity record still may not serve this router pick, or
        None. A miner route serves a pick only when its price row is at or below the picked
        entry's menu price on EVERY rate (the pick is billed against the menu price, and a
        miner is never paid above what the buyer is billed), and only when the miner path
        carries every setting of the entry's pinned request (``carries_pick``)."""
        if r.cls is not SupplierClass.MINER:
            return None
        menu = self._pinned_price(pick) if self._pinned_price is not None else None
        if menu is None:
            return "miner route refused for a router pick: the entry has no menu price"
        if r.price is None or above_retail(r.price, menu):
            return (
                "miner route refused for a router pick: its price is above the entry's menu "
                "price on a rate"
            )
        supplier = next((s for s in self._suppliers if s.supplier_id == r.supplier_id), None)
        check = getattr(supplier, "pick_carry_problems", None)
        if callable(check):
            try:
                problems = list(check(r, pick.request_fields, pick.temperature))
            except Exception:  # a supplier that cannot say grants nothing
                log.exception("supplier %s could not check a pick", r.supplier_id)
                problems = ["the check failed"]
            if problems:
                return "miner route refused for a router pick: cannot carry " + ", ".join(problems)
        return None

    def _pick_intact(self, pick: RouterPick) -> bool:
        """Whether ``pick.request_sha256`` really is the identity of the call in
        ``pick.request_fields``: the hash of the entry's own request, of which the sent
        call is a copy with at most a different ``max_tokens``."""
        try:
            if request_sha256(pick.request_fields) == pick.request_sha256:
                return True  # nothing was capped: the sent call is the entry's own
        except (TypeError, ValueError):
            log.error("pick %s: request fields are not plain JSON", pick.entry_id)
            return False
        if self._entry_request is None:
            self._warn_once(
                "no-entry-request",
                "a capped router pick cannot be matched to its entry's parity records: "
                "the selector was given no entry_request; such calls stay pinned",
            )
            return False
        try:
            entry = self._entry_request(pick.entry_id)
            ok = (
                isinstance(entry, Mapping)
                and request_sha256(entry) == pick.request_sha256
                and same_call_apart_from_cap(pick.request_fields, entry)
            )
        except Exception:  # a lookup that breaks grants nothing
            log.exception("entry request lookup failed for %s", pick.entry_id)
            return False
        if not ok:
            log.error("pick %s: request fields do not match the entry's request", pick.entry_id)
        return ok

    def _pinned_supplier_ok(self) -> bool:
        for s in self._suppliers:
            if s.supplier_id == self._pinned_supplier_id:
                if s.cls == SupplierClass.AGGREGATOR:
                    return True
                self._warn_once(
                    "pinned-class",
                    "supplier %s is not an aggregator; no pinned route",
                    s.supplier_id,
                )
                return False
        self._warn_once(
            "pinned-missing",
            "no supplier %s is configured; no pinned route",
            self._pinned_supplier_id,
        )
        return False

    # ------------------------------------------------------------------ rules

    def _admitted(self, r: SupplierRoute, inp: SelectionInput) -> bool:
        return self.refusal(r, inp) is None

    def refusal(self, r: SupplierRoute, inp: SelectionInput) -> str | None:
        """Why ``r`` is dropped for ``inp`` (a short phrase), or None when it is admitted.
        This IS the admission rule ``select`` applies; the price board shows it."""
        if not inp.tier.admits(r):
            if r.cls is SupplierClass.MINER:
                upstream = effective_class(r).value
                return f"the {inp.tier.value} supply tier excludes miner routes to {upstream}"
            return f"the {inp.tier.value} supply tier excludes {r.cls.value} routes"
        allow = getattr(inp, "allow_suppliers", None)
        if allow is not None and r.supplier_id not in allow:
            return "not among the suppliers this API key allows"
        if getattr(inp, "need_attested", False) and not r.attested:
            return "an attested route is needed"
        if getattr(inp, "need_zdr", False) and not r.zdr:
            return "a zero-retention route is needed"
        if getattr(inp, "need_zdr", False) and not zdr_admits_class(r):
            return f"zero retention does not admit {effective_class(r).value} routes"
        if (
            r.zdr_request
            and not getattr(inp, "need_zdr", False)
            and r.supplier_id != OPT_IN_ZDR_SUPPLIER_ID
        ):
            # The pinned aggregator's own zero-retention copies stay internal; the opt-in
            # zero-retention supplier (2026-12-15) serves any selection its key allows.
            return "a zero-retention-only route serves only a zero-retention selection"
        if inp.allow_classes is not None and r.cls not in inp.allow_classes:
            return "not in the buyer's X-Fugal-Providers list"
        if not inp.need_caps <= r.caps:
            return "missing " + ", ".join(sorted(inp.need_caps - r.caps))
        if inp.free_tier and r.cls is SupplierClass.MINER:
            return "miner routes never serve the free tier"
        if getattr(r, "subsidized", False):
            if inp.free_tier:
                return "a subsidized route never serves the free tier"
            if not self._subsidy_open():
                return "the daily subsidy allowance is used up (open again at 00:00 UTC)"
        if not self._health.healthy(r.route_id):
            return "circuit open after recent failures (tried again after the cooldown)"
        if not self._supplier_healthy(r):
            return (
                f"supplier {r.supplier_id} is failing on its routes (its circuit is open; "
                "tried again after the cooldown)"
            )
        return None

    def _subsidy_open(self) -> bool:
        """Whether subsidized routes may be offered (fails closed: no allowance configured,
        or one that cannot say, offers none)."""
        if self._subsidy is None:
            return False
        try:
            return bool(self._subsidy.is_open())
        except Exception:
            log.exception("subsidy allowance check failed")
            return False

    def _supplier_healthy(self, r: SupplierRoute) -> bool:
        """The per-supplier circuit: applies to gateway-side suppliers other than the
        pinned one (the router's pinned call is never moved by it, and one miner's faults
        must not take out every miner). A health registry without it admits everything."""
        if r.cls is SupplierClass.MINER or r.supplier_id == self._pinned_supplier_id:
            return True
        check = getattr(self._health, "supplier_healthy", None)
        if not callable(check):
            return True
        try:
            return bool(check(r.supplier_id))
        except Exception:  # a registry that breaks closes nothing
            log.exception("supplier health check failed for %s", r.supplier_id)
            return True

    def order_amount(
        self, r: SupplierRoute, inp: SelectionInput, *, warm_bp: int = 0
    ) -> int | None:
        """The amount routes are ordered by, cheapest first: the buyer's expected charge
        for this request (``inp.expected_usage``; without it the reference request, one
        million input plus one million output tokens), or on the free tier what the route
        costs us (every charge there is zero). With the demand fee (tokenomics v8, rule 2;
        a selector made by ``with_demand``) the charge includes the fee at the request's
        frozen ``u`` (and the card share), each route at the usage it is scored on and
        against the official price of THAT usage: so the route put first is the one with
        the lowest expected BUYER price given what selection knows (the expected usage, the
        warm route's cache share, the reliability penalty applied on top as before). Not
        guaranteed: that the actual answer's usage, and so the actual bill, keeps the same
        order. ``base_amount`` (the fee-free charge) breaks ties, so with ``u`` 0 the order
        is exactly the fee-free one. ``warm_bp``: the share of the input this
        route is expected to read from its prompt cache (the conversation's own route,
        2026-12-13); every other route is taken as cold. None when unknown (sorted after
        every priced route)."""
        retail = inp.product.retail
        usage = inp.expected_usage or REFERENCE_USAGE
        if warm_bp > 0 and inp.expected_usage is not None:
            usage = Usage(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_tokens=usage.input_tokens * min(warm_bp, 10_000) // 10_000,
            )
        if inp.free_tier:
            return expected_cost_pico(r, retail, usage)
        return expected_charge_pico(
            r,
            retail,
            margin_milli=self._margin_milli,
            markup_bp=self._markup_bp,
            pricing=self._pricing,
            usage=usage,
            demand_u_ppb=getattr(self, "_demand_u_ppb", 0),
            card_funded=getattr(self, "_card_funded", False),
        )

    def base_amount(self, r: SupplierRoute, inp: SelectionInput, *, warm_bp: int = 0) -> int | None:
        """``order_amount`` without the demand fee and the card share: the tie-break
        after it, and the whole key while ``u`` is 0."""
        if not self.fee_aware:
            return self.order_amount(r, inp, warm_bp=warm_bp)
        plain = getattr(self, "_plain", None)
        if plain is None or plain.fee_aware:
            import copy

            plain = copy.copy(self)
            plain._demand_u_ppb, plain._card_funded, plain._plain = 0, False, None
            self._plain = plain  # made once per fee-aware selector, not per call
        return plain.order_amount(r, inp, warm_bp=warm_bp)

    def router_could_serve(self, inp: SelectionInput) -> bool:
        """Whether ANY pick could be served under ``inp``'s restrictions (decidable before
        the router's pass: review finding F, 2026-12-05; the API key's supplier list since
        2026-12-14). The pinned call qualifies whenever nothing needs an attested or a
        zero-retention route (it has neither) and the key's list allows the pinned
        supplier. Otherwise a pick can leave its pinned call only for a route of its model
        holding a parity record (none exist while the parity index is empty) or a vetted
        supplier's route (``FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY``), so with neither possible,
        or no route of any model meeting the restrictions (health ignored: a failing route
        is an outage, not the restriction), no pick can be served. Never says no when one
        could."""
        allow = getattr(inp, "allow_suppliers", None)
        pinned_allowed = allow is None or self._pinned_supplier_id in allow
        if pinned_allowed and not (
            getattr(inp, "need_attested", False) or getattr(inp, "need_zdr", False)
        ):
            return True
        try:
            parity_any = len(self._parity) > 0  # type: ignore[arg-type]
        except TypeError:
            parity_any = True  # an index that cannot say may hold records
        if not parity_any and not self._router_vetted_supply:
            return False
        from .health import HealthRegistry

        healthy = self.with_health(HealthRegistry())
        for r in healthy._candidates():
            if healthy.refusal(r, inp) is not None:
                continue
            pinned_supplier = r.supplier_id == self._pinned_supplier_id
            if parity_any or (self._router_vetted_supply and not pinned_supplier):
                return True
        return False

    def carries_cache_control(self, r: SupplierRoute) -> bool:
        """Whether ``r``'s supplier sends prompt-cache markers on (its adapter's
        ``carries_cache_control``: OpenRouter, the native Anthropic wire, an OpenAI-wire
        supplier whose entry says so). A miner route never does."""
        if r.cls is SupplierClass.MINER:
            return False
        for s in self._suppliers:
            if s.supplier_id == r.supplier_id:
                return bool(getattr(s, "carries_cache_control", False))
        return False

    def candidates(self, product_id: str) -> list[SupplierRoute]:
        """Every route offered for ``product_id`` before any rule is applied: what a named
        model's selection starts from (for the price board)."""
        return [r for r in self._candidates() if r.product_id == product_id]

    def saturated(self, route_id: str) -> bool:
        """Whether the route is sorted last as rate limited (for the price board)."""
        return bool(self._health.saturated(route_id))

    def _order(self, routes: list[SupplierRoute], inp: SelectionInput) -> list[SupplierRoute]:
        routes = list(routes)
        # A uniform shuffle up front, so that when a worker's own routes tie on price the
        # one it keeps is chosen at random.
        self._rng.shuffle(routes)
        saturated = {r.route_id: bool(self._health.saturated(r.route_id)) for r in routes}

        caching = getattr(inp, "cache_markers", False)
        carries = {r.route_id: self.carries_cache_control(r) for r in routes} if caching else {}

        affinity: SupplierRoute | None = None
        warm_bp = 0
        priced_by_warmth = False
        if inp.affinity_key is not None:
            want = self._health.affinity(inp.affinity_key)
            affinity = next(
                (r for r in routes if r.route_id == want and not saturated[r.route_id]), None
            )
            warmth = getattr(self._health, "warmth", None)
            measured = (
                warmth(inp.affinity_key) if affinity is not None and callable(warmth) else None
            )
            if measured is not None and inp.expected_usage is not None:
                # The conversation's route and how warm it is are both known (2026-12-13):
                # it is ordered by this request's expected cost with its cache counted,
                # every other route cold. It stays first whenever its cache makes it the
                # cheaper choice, as OpenRouter's sticky routing does, and not otherwise.
                warm_bp, priced_by_warmth = measured, True

        # Fair ties among miners (2026-12-13): a random rank per HOTKEY, then per worker
        # within it, so a hotkey running eight workers wins a price tie no more often than
        # one running a single worker.
        hotkeys = sorted({r.miner_hotkey or "" for r in routes if r.cls is SupplierClass.MINER})
        self._rng.shuffle(hotkeys)
        hotkey_rank = {h: i for i, h in enumerate(hotkeys)}
        workers = sorted(
            {
                (r.miner_hotkey or "", r.worker_id or "")
                for r in routes
                if r.cls is SupplierClass.MINER
            }
        )
        self._rng.shuffle(workers)
        worker_rank = {w: i for i, w in enumerate(workers)}

        def tie(r: SupplierRoute) -> tuple[int, int, str, int, int]:
            cls, opt_in, rid = tie_key(r)
            if r.cls is not SupplierClass.MINER:
                return cls, opt_in, rid, 0, 0
            h, w = r.miner_hotkey or "", r.worker_id or ""
            return cls, opt_in, rid, hotkey_rank[h], worker_rank[(h, w)]

        # Reliability and speed (2026-12-13, owner plan M7): a worker's measured failure
        # share is charged on its amount (a route that fails a fifth of the time costs a
        # fifth more, in expected retries), and a route that is very flaky
        # (``FLAKY_FAIL_BP``) or far slower than the others (``SLOW_FACTOR`` times their
        # median time to first text, and at least ``SLOW_FLOOR_MS``) goes behind every
        # route that is neither, cheapest first among them.
        speed_of = getattr(self._health, "speed", None)
        speeds = {}
        if callable(speed_of):
            for r in routes:
                v = speed_of(r.route_id)
                if v is not None:
                    speeds[r.route_id] = v
        known = sorted(speeds.values())
        median = known[len(known) // 2] if known else None

        def poor(r: SupplierRoute) -> bool:
            fail = r.reliability_fail_bp
            if fail is not None and fail > FLAKY_FAIL_BP:
                return True
            v = speeds.get(r.route_id)
            return (
                v is not None
                and median is not None
                and len(known) >= 2
                and v >= SLOW_FLOOR_MS
                and v > SLOW_FACTOR * median
            )

        fee = self.fee_aware

        def penalised(amount: int | None, r: SupplierRoute) -> int | None:
            if amount is not None and r.reliability_fail_bp:
                return amount * (10_000 + min(r.reliability_fail_bp, 10_000)) // 10_000
            return amount

        def key(
            r: SupplierRoute,
        ) -> tuple[bool, bool, bool, bool, int, int, tuple[int, str, int, int]]:
            own = affinity is not None and r.route_id == affinity.route_id
            warm = warm_bp if own else 0
            amount = penalised(self.order_amount(r, inp, warm_bp=warm), r)
            # The fee-free amount breaks ties (rule 2): ``amount`` itself while no fee is set.
            base = penalised(self.base_amount(r, inp, warm_bp=warm), r) if fee else amount
            drops = caching and not carries[r.route_id]
            return (
                saturated[r.route_id],
                drops,
                poor(r),
                amount is None,
                amount or 0,
                base or 0,
                tie(r),
            )

        # Miners: one entry per worker, its cheapest route (the affinity route if it has one).
        best: dict[tuple[str | None, str | None], SupplierRoute] = {}
        for r in routes:
            if r.cls is not SupplierClass.MINER:
                continue
            worker = (r.miner_hotkey, r.worker_id)
            cur = best.get(worker)
            if cur is None or key(r) < key(cur):
                best[worker] = r
        if affinity is not None and affinity.cls is SupplierClass.MINER:
            best[(affinity.miner_hotkey, affinity.worker_id)] = affinity
        entries = [
            r
            for r in routes
            if r.cls is not SupplierClass.MINER or best[(r.miner_hotkey, r.worker_id)] is r
        ]

        # Shuffle again now that each worker is one entry. Without this a worker's entry
        # would sit where the earliest of its routes fell, and a worker listing five
        # routes would win a price tie far more often than a worker listing one.
        self._rng.shuffle(entries)
        entries.sort(key=key)  # stable: miner workers that tie stay in shuffled order
        if affinity is not None and not priced_by_warmth:
            # How warm the conversation's route is, is not known: it goes first, as before.
            entries.remove(affinity)
            entries.insert(0, affinity)
        return entries

    def _warn_once(self, tag: str, msg: str, *args: object) -> None:
        if tag not in self._warned:
            if len(self._warned) < 4096:
                self._warned.add(tag)
            log.warning(msg, *args)
