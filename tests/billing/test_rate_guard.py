"""The cheapest-route guard, rate by rate (``billing.rate_guard``; review of PR 88): a miner
route that passes bills STRICTLY less than every route Fugal sells the model on, for any
request (input, output, cache reads and writes, any context tier, any time window), so a
locker running its own miner cannot pick a request shape that pays itself more than Fugal
would have charged."""

from __future__ import annotations

import dataclasses
import types

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from fugal_gateway.billing.pricing import (
    Policy,
    PricingConfig,
    capped_miner_charge,
    compute_charge,
    miner_row_above,
)
from fugal_gateway.billing.rate_guard import RateGuard, fugal_routes, official_rows, points
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import (
    BP,
    LongContext,
    PriceRow,
    RateWindow,
    Usage,
    price,
    price_for_size,
)
from fugal_gateway.contracts.types import Cost, CostSource, PayTier, SupplierClass, SupplierRoute
from fugal_gateway.handlers.answer import cheapest_route_guard
from fugal_gateway.pricefeed import served_row

M = "x/model"
RETAIL = make_price_row("retail/x", 1_250_000, 10_000_000)
PRICING = PricingConfig()


def route(cls: SupplierClass, name: str, row: PriceRow | None) -> SupplierRoute:
    miner = cls is SupplierClass.MINER
    return SupplierRoute(
        route_id=f"{name}:{M}",
        supplier_id=name,
        cls=cls,
        product_id=M,
        upstream_model=M,
        cost_source=CostSource.PRICED if row is not None else CostSource.REPORTED,
        price=row,
        miner_hotkey="5Fminer" if miner else None,
        worker_id=name if miner else None,
        upstream_class=SupplierClass.MAKER if miner else None,
    )


def guard(fugal, retail=RETAIL, book=None, pricing=PRICING) -> RateGuard:
    return RateGuard(
        fugal_routes(fugal, pricing, retail, book), tuple(official_rows(retail)), pricing
    )


def bill(r: SupplierRoute, usage: Usage, retail: PriceRow, *, cost_row=None, cache=False) -> int:
    """What ``r`` bills ``usage``: ``compute_charge`` exactly (a miner row above retail goes
    through ``capped_miner_charge`` as ``handlers.charge`` sends it)."""
    tier = PayTier.STAKE if r.cls is SupplierClass.MINER else PayTier.PAID
    row = r.price if cost_row is None else cost_row
    cost = Cost(price_for_size(row if row is not None else retail, usage), CostSource.PRICED)
    if r.cls is SupplierClass.MINER and miner_row_above(r, retail):
        return capped_miner_charge(r, usage, retail, PRICING).bill_pico
    return compute_charge(r, usage, cost, retail, tier, PRICING, cache_requested=cache).bill_pico


# --------------------------------------------------------------------------- examples


def test_the_reviewers_shape_attack_is_refused():
    """Retail 1.25 / 10, a reseller at 1.125 / 4.00, a miner 20% off retail: at the
    expected 50k in / 1,024 out the miner was cheaper, at 50k in / 30k out it bills 1.65x
    Fugal's price. Rate by rate its output (8.40 with the markup) is above the reseller's
    (4.20): refused."""
    reseller = route(
        SupplierClass.RESELLER, "venice", make_price_row("venice/x", 1_125_000, 4_000_000)
    )
    miner = route(SupplierClass.MINER, "m", make_price_row("miner/x", 1_000_000, 8_000_000))
    g = guard([reseller])
    assert not g.admits(miner)
    shape = Usage(50_000, 30_000)
    assert bill(miner, shape, RETAIL) > bill(reseller, shape, RETAIL)  # the attack it stops
    # A miner below the reseller on every rate passes, and is cheaper at that shape too.
    fair = route(SupplierClass.MINER, "f", make_price_row("miner/f", 1_000_000, 3_800_000))
    assert g.admits(fair) and bill(fair, shape, RETAIL) < bill(reseller, shape, RETAIL)


def test_ties_and_rounding_never_favour_the_miner():
    reseller = route(SupplierClass.RESELLER, "r", make_price_row("r/x", 1_000_000, 4_000_000))
    same = route(SupplierClass.MINER, "s", make_price_row("s/x", 1_000_000, 4_000_000))
    assert not guard([reseller]).admits(same)
    # Equal on output after the markup (4.0 x 1.05 both sides): refused (strict on output).
    out_equal = route(SupplierClass.MINER, "o", make_price_row("o/x", 900_000, 4_000_000))
    assert not guard([reseller]).admits(out_equal)
    # A cache-read rate above Fugal's lowest refuses even with input and output below.
    cached_dear = route(
        SupplierClass.MINER,
        "c",
        make_price_row("c/x", 500_000, 2_000_000, cached_in_pico=1_200_000),
    )
    assert not guard([reseller]).admits(cached_dear)


def test_a_long_context_tier_one_side_has_is_compared_too():
    """The miner is cheap below 200k tokens but its long-context rates are above the
    reseller's flat ones: refused. The union of thresholds is compared."""
    reseller = route(SupplierClass.RESELLER, "r", make_price_row("r/x", 1_000_000, 4_000_000))
    lc = LongContext(200_000, make_price_row("lc/x", 2_000_000, 9_000_000))
    miner_row = dataclasses.replace(make_price_row("m/x", 500_000, 2_000_000), long_context=lc)
    assert not guard([reseller]).admits(route(SupplierClass.MINER, "m", miner_row))
    flat = route(SupplierClass.MINER, "f", make_price_row("m/f", 500_000, 2_000_000))
    assert guard([reseller]).admits(flat)


def test_no_fugal_route_admits_nothing():
    assert not guard([]).admits(route(SupplierClass.MINER, "m", make_price_row("m", 1, 1)))


def test_a_refreshed_price_that_halved_lowers_fugals_rates():
    """The guard prices Fugal's routes at the lower of the catalog row and the refreshed
    price-book row (``gw.prices.row_for``), rate by rate."""
    catalog_row = make_price_row("r/x", 1_000_000, 4_000_000)
    reseller = route(SupplierClass.RESELLER, "r", catalog_row)
    miner = route(SupplierClass.MINER, "m", make_price_row("m/x", 600_000, 3_000_000))
    assert guard([reseller]).admits(miner)
    halved = make_price_row("book/r/x", 500_000, 2_000_000)
    book = {reseller.route_id: halved}.get
    assert not guard([reseller], book=book).admits(miner)
    # Through the answer path's builder too.
    product = types.SimpleNamespace(id=M, retail=RETAIL)
    gw = types.SimpleNamespace(
        catalog=types.SimpleNamespace(routes_for=lambda pid: (reseller,)),
        pricing=PRICING,
        prices=types.SimpleNamespace(row_for=book),
    )
    assert not cheapest_route_guard(gw, product).admits(miner)
    gw.prices = None
    assert cheapest_route_guard(gw, product).admits(miner)


def _lc_row(row_id: str, i: int, o: int, write: int, lc_i: int, lc_o: int, lc_w: int) -> PriceRow:
    base = make_price_row(row_id, i, o, i // 10, write)
    lc = make_price_row(row_id + "/lc", lc_i, lc_o, lc_i // 10, lc_w)
    return dataclasses.replace(base, long_context=LongContext(272_000, lc))


LC_RETAIL = _lc_row("retail/lc", 2_000_000, 10_000_000, 2_500_000, 4_000_000, 15_000_000, 5_000_000)


def test_a_refreshed_row_as_served_does_not_lower_the_floor():
    """The price refresh reads input, output and cached rates only. The price book serves a
    refreshed route as ``pricefeed.served_row``: those rates plus the catalog row's cache
    writes and long-context tier, the row it is billed from. At the catalog's own base
    rates that row leaves Fugal's floor where the catalog row puts it (2026-12-19)."""
    catalog_row = _lc_row("r/lc", 1_000_000, 5_000_000, 1_250_000, 2_000_000, 7_500_000, 2_500_000)
    priced = route(SupplierClass.AGGREGATOR, "venice", catalog_row)
    bare = make_price_row("refresh/v", 1_000_000, 5_000_000, 100_000)
    served = {priced.route_id: served_row(bare, catalog_row)}.get
    plain = guard([priced], LC_RETAIL, pricing=PROD)
    refreshed = guard([priced], LC_RETAIL, book=served, pricing=PROD)
    for at in points(plain.cuts()) + [300_000]:
        assert refreshed.floor(at) == plain.floor(at), at
    # A miner at 50% off list (its writes above the catalog's input rate, its long-context
    # rates above the catalog's short-context ones) passes on the catalog row, and still does.
    miner = route(SupplierClass.MINER, "m", LC_RETAIL.discounted(5_000))
    assert plain.admits(miner) and refreshed.admits(miner)
    # A book that served the bare row would BILL writes at its input rate and long requests
    # at its short-context rates; the guard prices it as billed and refuses the miner.
    assert not guard([priced], LC_RETAIL, book={priced.route_id: bare}.get, pricing=PROD).admits(
        miner
    )


def test_a_refreshed_rate_below_the_catalogs_lowers_the_floor():
    catalog_row = _lc_row("r/lc", 1_000_000, 5_000_000, 1_250_000, 2_000_000, 7_500_000, 2_500_000)
    priced = route(SupplierClass.AGGREGATOR, "venice", catalog_row)
    miner = route(SupplierClass.MINER, "m", LC_RETAIL.discounted(5_000))
    assert guard([priced], LC_RETAIL, pricing=PROD).admits(miner)
    cut = served_row(make_price_row("refresh/c", 900_000, 5_000_000, 100_000), catalog_row)
    g = guard([priced], LC_RETAIL, book={priced.route_id: cut}.get, pricing=PROD)
    assert g.floor(0)[0] == 945_000 and not g.admits(miner)


def test_a_cheaper_time_window_of_the_official_row_caps_fugal():
    window = RateWindow(frozenset(range(7)), 0, 60, make_price_row("win/x", 400_000, 3_000_000))
    retail = dataclasses.replace(RETAIL, windows=(window,))
    host = route(SupplierClass.HOST, "h", make_price_row("h/x", 1_000_000, 8_000_000))
    miner = route(SupplierClass.MINER, "m", make_price_row("m/x", 500_000, 3_500_000))
    assert guard([host], retail=RETAIL).admits(miner)
    assert not guard([host], retail=retail).admits(miner)


# --------------------------------------------------------------------------- property

rate = st.integers(1, 20_000_000)
opt_rate = st.one_of(st.none(), rate)


@st.composite
def rows(draw, prefix: str) -> PriceRow:
    row = make_price_row(
        f"{prefix}/{draw(st.integers(0, 10**6))}",
        draw(rate),
        draw(rate),
        draw(opt_rate),
        draw(opt_rate),
        draw(opt_rate),
    )
    if draw(st.booleans()):
        lc = make_price_row(f"{prefix}/lc", draw(rate), draw(rate), draw(opt_rate), draw(opt_rate))
        row = dataclasses.replace(
            row, long_context=LongContext(draw(st.integers(1_000, 300_000)), lc)
        )
    return row


@st.composite
def usages(draw) -> Usage:
    total = draw(st.integers(0, 1_000_000))
    cached = draw(st.integers(0, total))
    writes = draw(st.integers(0, total - cached))
    w1h = draw(st.integers(0, writes))
    out = draw(st.integers(0, 200_000))
    return Usage(total, out, cached, writes, w1h)


FUGAL_CLASSES = st.sampled_from(
    [SupplierClass.RESELLER, SupplierClass.HOST, SupplierClass.AGGREGATOR, SupplierClass.MAKER]
)


@given(
    retail=rows("retail"),
    fugal=st.lists(
        st.tuples(FUGAL_CLASSES, st.one_of(st.none(), rows("f"))), min_size=1, max_size=3
    ),
    book=st.lists(st.one_of(st.none(), rows("b")), min_size=3, max_size=3),
    scale=st.integers(1, 100),
    usage=usages(),
    pick=st.integers(0, 1),
    cache=st.booleans(),
)
@settings(max_examples=400, deadline=None)
def test_a_miner_that_passes_bills_less_than_every_fugal_route(
    retail, fugal, book, scale, usage, pick, cache
):
    """Fugal's routes, price-book rows and the official row drawn at random; the miner
    drawn below the guard's floor (so it is admitted) by a random factor; any usage."""
    routes = [route(cls, f"f{i}", row) for i, (cls, row) in enumerate(fugal)]
    books = {r.route_id: book[i] for i, r in enumerate(routes) if book[i] is not None}
    g = guard(routes, retail=retail, book=books.get)
    assume(g.has_fugal_route)  # a route with no listed price contributes nothing
    low = [min(g.floor(at)[i] for at in points(g.cuts())) for i in range(5)]
    up = BP + PRICING.markup_for(SupplierClass.MINER)

    def below(i: int) -> int:
        top = low[i] - 1 if i in (0, 4) else low[i]  # strictly below on input and output
        return max(0, top) * BP // up * scale // 100

    miner = route(
        SupplierClass.MINER, "m", make_price_row("m/x", *(below(i) for i in (0, 4, 1, 2, 3)))
    )
    assume(low[0] >= 1 and low[4] >= 1)
    assert g.admits(miner)
    assume(usage.uncached_tokens > 0 or usage.output_tokens > 0)
    miner_bill = bill(miner, usage, retail)
    for r in routes:
        # The cost row billing actually uses: the price book's when it has one, else the
        # catalog's.
        rows_used = [x for x in (r.price, books.get(r.route_id)) if x is not None]
        if not rows_used:
            continue  # no listed price: not in the guard (and its bill is not bounded here)
        cost_row = rows_used[pick % len(rows_used)]
        assert miner_bill < bill(r, usage, retail, cost_row=cost_row, cache=cache), r.route_id


@given(retail=rows("retail"), f=rows("f"), m=rows("m"), usage=usages())
@settings(max_examples=300, deadline=None)
def test_whatever_the_rows_an_admitted_miner_is_never_dearer(retail, f, m, usage):
    """Independent rows (mostly refused): whenever one is admitted, it is cheaper."""
    reseller = route(SupplierClass.RESELLER, "r", f)
    miner = route(SupplierClass.MINER, "m", m)
    if not guard([reseller], retail=retail).admits(miner):
        return
    assert bill(miner, usage, retail) <= bill(reseller, usage, retail)
    assert bill(miner, usage, retail) <= price(retail.for_input(usage.input_tokens), usage)


# --------------------------------------------------------------------------- unpriced routes

PROD = PricingConfig(
    markup_bp=500,
    policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET},
    markup_bp_by_class={SupplierClass.MINER: 0},
)


def _production_catalog():
    import pathlib

    from fugal_gateway.catalog.products import parse_catalog_text

    root = pathlib.Path(__file__).resolve().parents[2]
    return parse_catalog_text((root / "deploy" / "catalog.production.json").read_text())


def test_a_model_whose_only_route_reports_its_cost_admits_no_miner():
    """The second review's case, on the real catalog: google/gemini-4-neon's only Fugal
    route is OpenRouter's plain route, priced by no row (its cost is reported after the
    call). Its bill on a reported cost is ``min(official, ceil(1.05 x cost))``, so a miner
    10% off list would be dearer than Fugal whenever OpenRouter reports below about 85% of
    list. Such a route contributes no rate: no Fugal route with a listed price, check A
    fails, and the answer path logs why (``allowance_no_priced_fugal_route``)."""
    cat = _production_catalog()
    product = cat.products["google/gemini-4-neon"]
    listed = cat.routes_for(product.id)
    assert listed and all(
        r.price is None and r.cost_source is CostSource.REPORTED
        for r in listed
        if r.cls is not SupplierClass.MINER
    )
    miner = route(SupplierClass.MINER, "m", product.retail.discounted(1000))
    gw = types.SimpleNamespace(
        catalog=cat, pricing=PROD, prices=types.SimpleNamespace(row_for=lambda rid: None)
    )
    g = cheapest_route_guard(gw, product)
    assert not g.has_fugal_route and g.unpriced_routes == len(listed)
    assert not g.admits(miner)
    # Why it must refuse: at 80% of list reported, Fugal bills less than the miner.
    u = Usage(50_000, 5_000)
    m_bill = compute_charge(
        miner, u, Cost(price_for_size(miner.price, u), CostSource.PRICED), product.retail,
        PayTier.STAKE, PROD,
    ).bill_pico  # fmt: skip
    reported = price_for_size(product.retail, u) * 80 // 100
    f_bill = compute_charge(
        listed[0], u, Cost(reported, CostSource.REPORTED), product.retail, PayTier.PAID, PROD
    ).bill_pico
    assert f_bill < m_bill


def test_a_mixed_product_uses_only_the_priced_routes_rates():
    """A reported-cost route with no row (whose official-row estimate alone would admit
    the miner) beside a priced route: only the priced route's rates count."""
    plain = route(SupplierClass.AGGREGATOR, "openrouter", None)
    priced = route(SupplierClass.RESELLER, "r", make_price_row("r/x", 600_000, 3_000_000))
    miner = route(SupplierClass.MINER, "m", make_price_row("m/x", 900_000, 7_000_000))
    g = guard([plain, priced], pricing=PROD)
    assert [f.route_id for f in g.fugal] == [priced.route_id]
    assert not g.admits(miner)  # dearer than the priced route
    cheap = route(SupplierClass.MINER, "c", make_price_row("c/x", 500_000, 2_500_000))
    assert g.admits(cheap)
    assert not guard([plain], pricing=PROD).has_fugal_route
    # The same route with a refreshed price-book row is priced by it.
    book = {plain.route_id: make_price_row("book/or", 1_000_000, 8_000_000)}.get
    assert guard([plain], pricing=PROD, book=book).has_fugal_route
