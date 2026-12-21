"""The miner cache-write rule (2026-12-20, owner decision, tokenomics v8 follow-up;
``registry.offers.miner_price``): on a product whose prompt caching is not ``automatic``
a miner's row carries no cache-write rate anywhere (base, long-context part, time
windows), so a write is priced at the miner's discounted input rate. A relay strips every
marker (tests/suppliers/test_relay_strips_cache_markers.py), so such a write is one nobody
asked for, as Fugal bills those on its own routes."""

from __future__ import annotations

import dataclasses
import json
import pathlib

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fugal_gateway.billing.exposure import worst_case
from fugal_gateway.billing.pricing import (
    Policy,
    PricingConfig,
    capped_miner_charge,
    compute_charge,
    miner_writes_requested,
    official_price,
)
from fugal_gateway.billing.rate_guard import (
    RateGuard,
    fugal_routes,
    official_rows,
    points,
    rates_of,
)
from fugal_gateway.catalog.prices import full_rates_from_json, full_rates_json, price_row_to_json
from fugal_gateway.catalog.products import CatalogError, parse_catalog_text
from fugal_gateway.contracts.money import (
    LongContext,
    PriceRow,
    RateWindow,
    Usage,
    price_for_size,
)
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.registry import snapshot as snap
from fugal_gateway.registry.offers import (
    OfferPolicy,
    OfferReason,
    ProviderView,
    WorkerView,
    decide_offer,
    evaluate,
    miner_price,
    without_writes,
)
from fugal_gateway.registry.store import RegistryStore
from fugal_gateway.selection.select import REFERENCE_USAGE, expected_charge_pico

ROOT = pathlib.Path(__file__).parents[2]
# Catalogue 19a, the catalogue this rule was measured on. Since 21a SayGM no longer serves
# Claude Sonnet 5.5, so Fugal's cheapest route for it, and the guard's threshold, moved
# (tests/deploy/test_catalogue_2026_12_21.py has the 21a figures).
PRODUCTION = (
    ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-19a.json"
).read_text()
CAT = parse_catalog_text(PRODUCTION)
SONNET = "anthropic/claude-sonnet-5.5"
ERGO = "amazon/ergo-1.0"
AUTO = "openai/gpt-6.1-terra"  # automatic caching, with a stated write rate
HK = "5CcyqxXnJucaCnQQvvUg5EPzj1uoNAxACZvzArHw5aVDvgNH"
T0 = 1_766_000_000
# Production pricing (deploy/env/pricing.market-2026-11-28.env).
PROD = PricingConfig(
    margin_milli=1400,
    markup_bp=500,
    policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET},
    markup_bp_by_class={SupplierClass.MINER: 0},
)
# The default configuration: a miner's bill is its earning plus 5%, so the cap can bind.
DEFAULT = PricingConfig()


def windowed(caching: str | None):
    """A product with base, long-context and windowed write rates."""
    rates = dict(cached_in_pico=100_000, cache_write_pico=1_250_000, cache_write_1h_pico=2_000_000)
    retail = PriceRow(
        in_pico=1_000_000,
        out_pico=5_000_000,
        row_id="retail/x/y",
        sha256="ab" * 32,
        long_context=LongContext(
            200_000,
            PriceRow(
                in_pico=2_000_000, out_pico=7_500_000, **{**rates, "cache_write_pico": 2_500_000}
            ),
        ),
        windows=(
            RateWindow(
                frozenset({0}), 0, 60, PriceRow(in_pico=500_000, out_pico=2_000_000, **rates)
            ),
        ),
        **rates,
    )
    return dataclasses.replace(CAT.product(SONNET), retail=retail, prompt_caching=caching)


def every_block(row: PriceRow) -> list[PriceRow]:
    out = [row]
    if row.long_context is not None:
        out.append(row.long_context.rates)
    out.extend(w.rates for w in row.windows)
    return out


def miner_route(product_id: str, row: PriceRow) -> SupplierRoute:
    return SupplierRoute(
        route_id=f"miner:wk_1:anthropic:{product_id}",
        supplier_id="miner",
        cls=SupplierClass.MINER,
        product_id=product_id,
        upstream_model=product_id,
        cost_source=CostSource.PRICED,
        price=row,
        miner_hotkey=HK,
        worker_id="wk_1",
        upstream_class=SupplierClass.MAKER,
    )


# ------------------------------------------------------------------ the rule


@pytest.mark.parametrize("caching", ["explicit", None])
def test_no_write_rate_in_any_part_of_the_row(caching):
    product = windowed(caching)
    row = miner_price(product, 2_000)
    full = product.retail.discounted(2_000)
    for got, want in zip(every_block(row), every_block(full), strict=True):
        assert (got.cache_write_pico, got.cache_write_1h_pico) == (None, None)
        # Every other rate is the discounted retail rate, unchanged.
        assert (got.in_pico, got.out_pico, got.cached_in_pico) == (
            want.in_pico,
            want.out_pico,
            want.cached_in_pico,
        )
        # A write (5-minute or 1-hour) is priced at the discounted input rate.
        assert got.write_rate == got.write_1h_rate == want.in_pico
    assert row.long_context.above_input_tokens == 200_000
    assert [w.weekdays for w in row.windows] == [frozenset({0})]
    assert (row.row_id, row.sha256) == (product.retail.row_id, product.retail.sha256)


def test_automatic_caching_keeps_the_discounted_write_rates():
    product = windowed("automatic")
    assert miner_price(product, 2_000) == product.retail.discounted(2_000)
    real = CAT.product(AUTO)
    assert miner_price(real, 3_000) == real.retail.discounted(3_000)
    assert miner_price(real, 3_000).cache_write_pico is not None


def test_without_writes_is_a_no_op_on_a_row_without_them():
    row = PriceRow(in_pico=10, out_pico=20, cached_in_pico=1, row_id="r", sha256="s")
    assert without_writes(row) == row


def view():
    return WorkerView(
        "wk_1", HK, True, "", {"anthropic": ProviderView(slots=("aaaaaaaaaaaa",), healthy=True)}
    )


POLICY = OfferPolicy(upstream_models={("anthropic", SONNET): "claude-sonnet-5-5"})


def offer(model: str, discount_bp: int, provider: str = "anthropic"):
    return decide_offer(
        None,
        hotkey=HK,
        provider=provider,
        model=model,
        discount_bp=discount_bp,
        signed_ts=T0,
        now=T0,
        policy=POLICY,
    )


def test_evaluate_prices_routes_by_the_rule():
    st_ = evaluate(offer(SONNET, 4_593), CAT, [view()], POLICY)
    assert st_.reason is OfferReason.ELIGIBLE
    (route,) = st_.routes
    assert route.price == st_.price == miner_price(CAT.product(SONNET), 4_593)
    assert route.price.cache_write_pico is None and route.price.cache_write_1h_pico is None
    assert route.discount_bp == 4_593  # what the miner posted is unchanged


def test_a_stored_offer_picks_the_rule_up_at_its_next_evaluation(tmp_path):
    """An offer row stores only the discount; its price is derived at every evaluation, so
    an offer stored before the rule is priced by it with nothing posted again."""
    store = RegistryStore(tmp_path / "registry.sqlite")
    try:
        store.invite(HK, T0)
        store.apply_offer(
            HK,
            "anthropic",
            SONNET,
            digest="d1",
            signed_ts=T0,
            now=T0,
            decide=lambda cur: decide_offer(
                cur,
                hotkey=HK,
                provider="anthropic",
                model=SONNET,
                discount_bp=4_800,
                signed_ts=T0,
                now=T0,
                policy=POLICY,
            ),
        )
        (stored,) = store.offers(HK)
    finally:
        store.close()
    assert not hasattr(stored, "price")
    st_ = evaluate(stored, CAT, [view()], POLICY)
    assert st_.price == without_writes(CAT.product(SONNET).retail.discounted(4_800))


# ------------------------------------------------------------------ the snapshot


@pytest.mark.parametrize(
    "pool", [None, {"open": True}, {"open": True, "lockers_open": True, "buyers_open": False}]
)
@pytest.mark.parametrize("caching", ["explicit", "automatic"])
def test_the_row_round_trips_through_both_snapshot_versions(pool, caching):
    """Versions 4 and 5 both take a price with or without write rates (they were always
    optional); the reader, unchanged by the rule (so an older serving build reads it the
    same way), gives back the same row, and a missing write rate falls back to input."""
    row = miner_price(windowed(caching), 2_000)
    price_doc = full_rates_json(row)
    assert ("cache_write_pico" in price_doc) is (caching == "automatic")
    worker = {
        "worker_id": "wk_1",
        "hotkey": HK,
        "endpoint": "https://relay-1.test",
        "tls_spki_sha256": "b2" * 32,
        "node_secret": "5e" * 32,
        "reliability": {"ok": 0, "fail": 0, "since": T0},
        "providers": [{"provider": "anthropic", "slots": ["aaaaaaaaaaaa"]}],
        "routes": [
            {
                "route_id": f"miner:wk_1:anthropic:{SONNET}",
                "product_id": SONNET,
                "upstream_model": "claude-sonnet-5-5",
                "provider": "anthropic",
                "class": "miner",
                "price": price_doc,
                "discount_bp": 2_000,
                "caps": ["stream"],
            }
        ],
    }
    doc = snap.snapshot_document([worker], written_at=T0, pool=pool)
    want_version = 5 if pool and "lockers_open" in pool else 4
    assert doc["version"] == want_version
    loaded = snap.parse_snapshot(json.dumps(doc), now=T0)
    (route,) = loaded.workers[0].routes
    assert route.price == row == full_rates_from_json(price_doc, "t")
    if caching != "automatic":
        assert route.price.write_1h_rate == route.price.in_pico


# ------------------------------------------------------------------ the guard (production)


def guard_for(pid: str) -> RateGuard:
    p = CAT.product(pid)
    return RateGuard(
        fugal_routes(CAT.routes_for(pid), PROD, p.retail, None),
        tuple(official_rows(p.retail)),
        PROD,
    )


def least_passing(pid: str, row_at) -> int:
    g = guard_for(pid)
    lo, hi = 0, 9_990
    assert g.admits(miner_route(pid, row_at(hi)))
    while lo < hi:
        mid = (lo + hi) // 2
        if g.admits(miner_route(pid, row_at(mid))):
            hi = mid
        else:
            lo = mid + 1
    return lo


@pytest.mark.parametrize(("pid", "before", "after"), [(SONNET, 5_000, 4_593), (ERGO, 4_290, 2_863)])
def test_the_smallest_discount_the_guard_admits(pid, before, after):
    """The production catalog and pricing: the rule lowers the discount a miner needs to
    pass the cheapest-route guard (50.00% -> 45.93% on Claude, 42.90% -> 28.63% on ergo),
    and at that discount its input and output rates are above Fugal's cheapest cost."""
    product = CAT.product(pid)
    assert least_passing(pid, product.retail.discounted) == before
    assert least_passing(pid, lambda bp: miner_price(product, bp)) == after
    g = guard_for(pid)
    row = miner_price(product, after)
    for at in points(g.cuts(miner_route(pid, row))):
        mine = rates_of(row.for_input(at))
        for c in (0, 4):  # input, output
            cost = min(min(rates_of(r.for_input(at))[c] for r in f.cost_rows) for f in g.fugal)
            assert mine[c] * 100 >= cost * 104  # about 105% of Fugal's cheapest cost


# ------------------------------------------------------------------ a paid request


def both_rows(pid=SONNET, bp=4_593):
    p = CAT.product(pid)
    return p.retail, p.retail.discounted(bp), miner_price(p, bp)


@pytest.mark.parametrize("cfg", [PROD, DEFAULT])
def test_ordering_is_unchanged(cfg):
    retail, old, new = both_rows()
    assert REFERENCE_USAGE.cache_write_tokens == 0
    assert expected_charge_pico(
        miner_route(SONNET, old), retail, pricing=cfg
    ) == expected_charge_pico(miner_route(SONNET, new), retail, pricing=cfg)


@pytest.mark.parametrize("writes", [None, "5m", "1h"])
def test_the_worst_bill_reserved_is_unchanged(writes):
    retail, old, new = both_rows()
    usage = Usage(input_tokens=50_000, output_tokens=4_000)
    a = worst_case([miner_route(SONNET, old)], retail, usage, PROD, cache_writes=writes)
    b = worst_case([miner_route(SONNET, new)], retail, usage, PROD, cache_writes=writes)
    assert a[1] == b[1]  # the bill: a miner route is reserved at retail
    if writes is None:
        assert a[0] == b[0]
    else:  # the miner's own cost at the write worst case: its input rate now
        assert b[0] < a[0]
        assert b[0] == price_for_size(new, Usage(input_tokens=50_000, output_tokens=4_000))


def charge(row, usage, cfg, retail):
    earn = price_for_size(row, usage)
    return compute_charge(
        miner_route(SONNET, row), usage, Cost(earn, CostSource.PRICED), retail, PayTier.PAID, cfg
    )


@pytest.mark.parametrize("cfg", [PROD, DEFAULT])
def test_a_bill_without_writes_is_unchanged(cfg):
    retail, old, new = both_rows()
    usage = Usage(input_tokens=30_000, output_tokens=2_000, cached_tokens=20_000)
    a, b = charge(old, usage, cfg, retail), charge(new, usage, cfg, retail)
    assert (a.bill_pico, a.miner_earn_pico) == (b.bill_pico, b.miner_earn_pico)


@pytest.mark.parametrize("cfg", [PROD, DEFAULT])
def test_a_bill_with_writes_prices_them_at_the_miners_input_rate(cfg):
    retail, old, new = both_rows()
    usage = Usage(
        input_tokens=30_000,
        output_tokens=2_000,
        cache_write_tokens=10_000,
        cache_write_1h_tokens=4_000,
    )
    a, b = charge(old, usage, cfg, retail), charge(new, usage, cfg, retail)
    as_input = price_for_size(new, Usage(input_tokens=30_000, output_tokens=2_000))
    assert b.miner_earn_pico == as_input < a.miner_earn_pico
    assert b.bill_pico < a.bill_pico
    assert b.miner_earn_pico <= b.bill_pico


usages = st.builds(
    lambda n, out, cached, w, h: Usage(
        input_tokens=n,
        output_tokens=out,
        cached_tokens=min(cached, n),
        cache_write_tokens=min(w, n - min(cached, n)),
        cache_write_1h_tokens=min(h, min(w, n - min(cached, n))),
    ),
    st.integers(0, 2_000_000),
    st.integers(0, 200_000),
    st.integers(0, 2_000_000),
    st.integers(0, 2_000_000),
    st.integers(0, 2_000_000),
)


@settings(max_examples=600, deadline=None)
@given(
    usage=usages,
    pid=st.sampled_from(sorted(pid for pid, p in CAT.products.items() if p.retail is not None)),
    bp=st.integers(0, 9_990),
    cfg=st.sampled_from([PROD, DEFAULT]),
    u=st.sampled_from([0, 1, 250_000_000, 1_000_000_000]),
    card=st.booleans(),
    stale=st.booleans(),
)
def test_the_earning_is_never_above_the_bill(usage, pid, bp, cfg, u, card, stale):
    """Every production product (automatic caching or not), any discount, any usage (cache
    writes included), miner markup 0 (production) or 5% (the default), with and without the
    demand fee and the card share: the miner's earning is at or below the buyer's bill.
    ``stale``: a row as a snapshot written before the rule carries it (write rates kept)."""
    p = CAT.product(pid)
    row = p.retail.discounted(bp) if stale else miner_price(p, bp)
    c = compute_charge(
        miner_route(pid, row),
        usage,
        Cost(price_for_size(row, usage), CostSource.PRICED),
        p.retail,
        PayTier.PAID,
        cfg,
        demand_u_ppb=u,
        card_funded=card,
    )
    assert c.miner_earn_pico <= c.bill_pico
    assert c.bill_pico <= max(c.official_pico, c.miner_earn_pico)


WRITES = Usage(
    input_tokens=30_000, output_tokens=2_000, cache_write_tokens=10_000, cache_write_1h_tokens=4_000
)


@pytest.mark.parametrize("pid", [SONNET, ERGO])
@pytest.mark.parametrize("cfg", [PROD, DEFAULT])
def test_the_cap_prices_an_unasked_write_as_input_like_fugals_own_routes(pid, cfg):
    """Without automatic caching the cap prices a miner's write token at the official
    INPUT rate, as Fugal's own routes cap a write nobody asked for (``cache_requested``
    false), never at the official write rate (2026-12-20, review of 1b02ad5)."""
    p = CAT.product(pid)
    row = miner_price(p, 4_593)
    c = charge(row, WRITES, cfg, p.retail)
    assert c.official_pico == official_price(p.retail, WRITES, cache_requested=False)
    assert c.official_pico < official_price(p.retail, WRITES, cache_requested=True)
    # The caller's flag is not used for a miner route.
    forced = compute_charge(
        miner_route(pid, row),
        WRITES,
        Cost(price_for_size(row, WRITES), CostSource.PRICED),
        p.retail,
        PayTier.PAID,
        cfg,
        cache_requested=True,
    )
    assert forced.official_pico == c.official_pico
    capped = capped_miner_charge(miner_route(pid, row), WRITES, p.retail, cfg)
    assert capped.official_pico is None or capped.official_pico == c.official_pico
    assert capped.miner_earn_pico <= capped.bill_pico


@pytest.mark.parametrize("cfg", [PROD, DEFAULT])
def test_automatic_caching_keeps_the_write_rate_cap(cfg):
    p = CAT.product(AUTO)
    row = miner_price(p, 3_000)
    assert miner_writes_requested(row)
    c = charge(row, WRITES, cfg, p.retail)
    assert c.official_pico == official_price(p.retail, WRITES, cache_requested=True)


def test_a_stale_row_with_write_rates_keeps_the_write_rate_cap():
    """A row a snapshot carried before the rule still earns writes at its write rate: its
    cap follows its row, so the bill never falls below the earning."""
    p = CAT.product(SONNET)
    row = p.retail.discounted(4_593)
    assert miner_writes_requested(row) and not miner_writes_requested(miner_price(p, 4_593))
    c = charge(row, WRITES, DEFAULT, p.retail)
    assert c.official_pico == official_price(p.retail, WRITES, cache_requested=True)
    assert c.miner_earn_pico <= c.bill_pico


def test_the_production_bill_is_the_earning():
    """Production pricing (miner markup 0, demand fee off, no card share): a miner's bill
    equals its earning, with the old write-rate cap or the new input-rate cap alike, so
    aligning the cap changes no production bill."""
    for pid in (SONNET, ERGO):
        p = CAT.product(pid)
        row = miner_price(p, 4_593)
        c = charge(row, WRITES, PROD, p.retail)
        assert c.bill_pico == c.miner_earn_pico == price_for_size(row, WRITES)


# ------------------------------------------------------------------ the catalog check


@pytest.mark.parametrize(
    ("where", "caching", "refused"),
    [
        ("base", "explicit", True),
        ("long_context", None, True),
        ("window", "explicit", True),
        ("window", "automatic", False),
    ],
)
def test_the_loader_refuses_a_write_rate_below_input(where, caching, refused):
    """A load-time check (``catalog.products.writes_below_input``): a product without
    automatic caching may not state a write rate below its input rate, in its base rates,
    its long-context part or a time window, or a miner's earning (a write at its input
    rate) could pass the buyer's cap (the write at the official write rate)."""
    doc = json.loads(PRODUCTION)
    (prod,) = [p for p in doc["products"] if p["id"] == SONNET]
    r = prod["retail"]
    if where == "base":
        r["cache_write_1h_pico"] = r["in_pico"] - 1
    elif where == "long_context":
        r["long_context"] = {
            "above_input_tokens": 200_000,
            "in_pico": 10,
            "out_pico": 20,
            "cache_write_pico": 9,
        }
    else:
        r["windows"] = [
            {
                "weekdays": [0],
                "from": "00:00",
                "to": "01:00",
                "in_pico": 10,
                "out_pico": 20,
                "cache_write_pico": 9,
            }
        ]
    if caching is None:
        prod.pop("prompt_caching", None)
    else:
        prod["prompt_caching"] = caching
    # Re-hash the edited row as the catalog tooling does.
    prod["retail"] = price_row_to_json(full_rates_from_json(r, "t"))
    text = json.dumps(doc)
    if refused:
        with pytest.raises(CatalogError, match="below the input rate"):
            parse_catalog_text(text)
    else:
        parse_catalog_text(text)
