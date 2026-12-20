"""A refreshed price row never loses a rate its catalog row states (2026-12-19).

The price refresh reads input, output and at most a cached rate, and stores only those. The
serving side bills a refreshed route from ``pricefeed.served_row``: those rates plus the
CURRENT catalog row's cache writes, long-context tier and windows. Before this fix the row
it served had nothing else, and on a PRICED route (Venice) that row is what the call is costed
and billed at (``suppliers.base`` puts it in place of the catalog row): a cache write was
costed at the input rate and a request above the long-context threshold at the short-context
rates, below what the supplier charges, and the bill (cost + markup, capped at the official
price) followed it down. Venice's list for ``openai/gpt-6.2-sol`` is the shape used here."""

from __future__ import annotations

import dataclasses
import json

import httpx

from fugal_gateway.billing.pricing import Policy, PricingConfig, compute_charge
from fugal_gateway.catalog import make_price_row, parse_catalog, price_row_to_json
from fugal_gateway.catalog.prices import price_row_from_json, with_extras
from fugal_gateway.contracts.money import LongContext, PriceRow, Usage
from fugal_gateway.contracts.types import CostSource, PayTier, SupplierClass
from fugal_gateway.handlers.answer import cheapest_route_guard
from fugal_gateway.pricefeed import PriceBook, PriceRefresher, served_row, targets_for
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec

PID = "openai/m"
RID = "venice:openai/m"
# Production's pricing: market for every class, 5% markup (deploy/tdx compose 17a).
PROD = PricingConfig(
    markup_bp=500,
    policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET},
    markup_bp_by_class={SupplierClass.MINER: 0},
)


def _row(row_id: str, write: int = 2_500_000, lc_in: int = 4_000_000) -> PriceRow:
    """$2 / $10 per million, cached $0.10, write $2.50; above 272k input $4 / $15, cached
    $0.20, write $5 (OpenAI's official gpt-6.2-sol row, which Venice lists unchanged)."""
    base = make_price_row(row_id, 2_000_000, 10_000_000, 100_000, write)
    lc = make_price_row(row_id + "/lc", lc_in, 15_000_000, 200_000, 5_000_000)
    row = with_extras(base, long_context=LongContext(272_000, lc))
    return price_row_from_json(price_row_to_json(row))  # as the catalog loads it


RETAIL = _row("retail/openai/m")
CATALOG_ROW = _row("est/venice/openai/m/models")
SRC = {
    "url": "https://api.venice.example/api/v1/models",
    "auth": "none",
    "list": "data",
    "id": "id",
    "input": "model_spec.pricing.input.usd",
    "output": "model_spec.pricing.output.usd",
    "unit": "usd_per_million",
}
ENTRIES = [{"supplier_id": "venice", "class": "aggregator", "price_source": SRC}]
LONG = Usage(input_tokens=300_000, output_tokens=2_000)  # above the 272k threshold
WRITE = Usage(input_tokens=100_000, output_tokens=1_000, cache_write_tokens=100_000)


def catalog(row: PriceRow = CATALOG_ROW):
    return parse_catalog(
        {
            "schema": "fugal.gateway.catalog/1",
            "version": "t",
            "products": [
                {"id": "fugal/auto", "kind": "auto"},
                {
                    "id": PID,
                    "kind": "model",
                    "retail": price_row_to_json(RETAIL),
                    "tools_allowance_tokens": 0,
                    "prompt_caching": "automatic",
                },
            ],
            "routes": [
                {
                    "route_id": RID,
                    "supplier_id": "venice",
                    "class": "aggregator",
                    "product_id": PID,
                    "upstream_model": "openai-m",
                    "cost_source": "priced",
                    "price": price_row_to_json(row),
                }
            ],
        }
    )


def venice(prompt: str, completion: str) -> httpx.MockTransport:
    body = {
        "data": [{"id": "openai-m", "model_spec": {"pricing": {"input": {"usd": 0}, "output": {}}}}]
    }
    text = json.dumps(body).replace('{"usd": 0}', '{"usd": ' + prompt + "}")
    text = text.replace('"output": {}', '"output": {"usd": ' + completion + "}")
    return httpx.MockTransport(lambda request: httpx.Response(200, content=text.encode()))


def supplier(book: PriceBook, key_env: str) -> OpenAICompatSupplier:
    return OpenAICompatSupplier(
        supplier_id="venice",
        cls=SupplierClass.AGGREGATOR,
        base_url="https://api.venice.example/api/v1",
        key_env=key_env,
        routes=[
            RouteSpec(product_id=PID, upstream_model="openai-m", price=CATALOG_ROW, route_id=RID)
        ],
        prices=book,
    )


def bill(route, usage: Usage, sup) -> tuple[int, int]:
    """(cost, bill) of ``usage`` on ``route``: the supplier's cost (its row, at the
    request's size) and the charge to a paying buyer under production's pricing."""
    cost = sup.cost(route, usage, None)
    assert cost.source is CostSource.PRICED
    charge = compute_charge(route, usage, cost, RETAIL, PayTier.PAID, PROD, cache_requested=True)
    return cost.pico, charge.bill_pico


def stripped(row_id: str) -> dict:
    """An applied row as the refresh wrote it before 2026-12-19: input, output, cached."""
    return price_row_to_json(make_price_row(row_id, 2_000_000, 10_000_000, 100_000))


def write_state(path, applied: dict) -> None:
    path.write_text(
        json.dumps(
            {
                "schema": "fugal.gateway.prices/1",
                "routes": {RID: {"applied": applied, "confirmed_at": 1}},
                "problems": [],
            }
        )
    )


async def applied_by_refresh(tmp_path) -> dict:
    clock = iter(range(1_766_000_000, 1_766_100_000, 600))
    async with httpx.AsyncClient(transport=venice("1.80", "9.00")) as http:
        job = PriceRefresher(
            targets_for(catalog(), ENTRIES), str(tmp_path / "p.json"), http, now=lambda: next(clock)
        )
        await job.run_once()
        doc = await job.run_once()
    return doc["routes"][RID]["applied"]


async def test_the_refresh_stores_only_what_the_source_states(tmp_path):
    """The state file keeps the format the previous build reads (rollback): input, output,
    cached, no copy of the catalog's other rates to go stale."""
    applied = await applied_by_refresh(tmp_path)
    assert set(applied) == {"row_id", "in_pico", "out_pico", "cached_in_pico", "sha256"}
    row = price_row_from_json(applied)
    assert (row.in_pico, row.out_pico, row.cached_in_pico) == (1_800_000, 9_000_000, 100_000)
    # Served with the catalog's writes and tier.
    served = PriceBook(str(tmp_path / "p.json"), catalog()).row_for(RID)
    assert (served.in_pico, served.out_pico, served.cached_in_pico) == (
        1_800_000,
        9_000_000,
        100_000,
    )
    assert served.cache_write_pico == 2_500_000 and served.long_context == CATALOG_ROW.long_context
    assert served.row_id == f"{row.row_id}+{CATALOG_ROW.sha256[:12]}"
    assert price_row_from_json(price_row_to_json(served)) == served  # hash over its content


async def test_a_later_catalog_correction_reaches_a_route_with_an_applied_row(tmp_path):
    """The catalog's write and long-context rates are read from the CURRENT catalog every
    time the file is read, never frozen into the state file when the row was applied."""
    await applied_by_refresh(tmp_path)
    corrected = _row("est/venice/openai/m/models-2", write=2_400_000, lc_in=3_900_000)
    served = PriceBook(str(tmp_path / "p.json"), catalog(corrected)).row_for(RID)
    assert (served.in_pico, served.out_pico, served.cached_in_pico) == (
        1_800_000,
        9_000_000,
        100_000,
    )
    assert served.cache_write_pico == 2_400_000
    assert served.long_context.rates.in_pico == 3_900_000
    assert served.row_id.endswith("+" + corrected.sha256[:12])
    # The next refresh under the corrected catalog, the source unchanged: nothing moves.
    async with httpx.AsyncClient(transport=venice("1.80", "9.00")) as http:
        job = PriceRefresher(
            targets_for(catalog(corrected), ENTRIES), str(tmp_path / "p.json"), http,
            now=lambda: 1_766_200_000,
        )  # fmt: skip
        before = json.loads((tmp_path / "p.json").read_text())["routes"][RID]["applied"]
        entry = (await job.run_once())["routes"][RID]
    assert entry["applied"] == before
    assert entry["pending"] is None and entry["held"] is None
    assert "source_error" not in entry


def test_a_state_file_from_before_the_fix_is_billed_at_the_catalog_rates(tmp_path, key_env):
    """The live case: a priced route whose refresh applied a row before this fix. The old
    book served that row as it was; a long request and a cache write then billed below
    Venice's price. The same file is now served with the catalog's rates."""
    write_state(tmp_path / "p.json", stripped(f"refresh/{RID}/20261216T000000Z"))
    book = PriceBook(str(tmp_path / "p.json"), catalog())
    sup = supplier(book, key_env)
    (route,) = sup.routes()
    assert route.price.row_id.startswith(f"refresh/{RID}/20261216T000000Z+")
    assert route.price.long_context == CATALOG_ROW.long_context
    assert route.price.cache_write_pico == 2_500_000
    # Long request: 300,000 input and 2,000 output at $4 / $15 = $1.23, billed $1.23 (the
    # cost plus 5% is above the official price of the same tokens, $1.23, so capped).
    assert bill(route, LONG, sup) == (1_230_000_000_000, 1_230_000_000_000)
    # Cache write: 100,000 written at $2.50 and 1,000 out at $10 = $0.26, billed $0.26.
    assert bill(route, WRITE, sup) == (260_000_000_000, 260_000_000_000)
    # What the old book served, and what it billed (the under-billing this fixes): the
    # long request at $2 / $10 = $0.62 cost, $0.651 billed ($0.579 short, and Venice is
    # paid $1.23); the write at $2 = $0.21 cost, $0.2205 billed ($0.0395 short).
    old = dataclasses.replace(route, price=price_row_from_json(stripped("old")))
    assert bill(old, LONG, sup) == (620_000_000_000, 651_000_000_000)
    assert bill(old, WRITE, sup) == (210_000_000_000, 220_500_000_000)


def test_the_guard_prices_the_route_from_the_row_the_book_serves(tmp_path):
    """One row for billing and the lock guard: ``cheapest_route_guard`` reads
    ``PriceBook.row_for``, the served row. At the catalog's base rates it leaves Fugal's
    floor where the catalog row puts it."""
    import types

    write_state(tmp_path / "p.json", stripped(f"refresh/{RID}/20261216T000000Z"))
    cat = catalog()
    product = cat.products[PID]
    with_book = types.SimpleNamespace(
        catalog=cat, pricing=PROD, prices=PriceBook(str(tmp_path / "p.json"), cat)
    )
    without = types.SimpleNamespace(catalog=cat, pricing=PROD, prices=None)
    a, b = cheapest_route_guard(with_book, product), cheapest_route_guard(without, product)
    for at in (0, 272_001):
        assert a.floor(at) == b.floor(at), at


def test_a_supplier_that_raised_its_base_rates_never_leaves_a_cheaper_write_or_tier():
    """SayGM's floor rows sit below list. If SayGM raises input within the refresh's step,
    the catalog's write (1.25 x the OLD input) and long-context rates could fall below the
    new short-context rates: a write cheaper than plain input, a 272,001-token request
    cheaper than a 272,000-token one. ``served_row`` raises them to the tier's floor."""
    from fugal_gateway.contracts.money import price_for_size

    lc = make_price_row("s/lc", 2_060_000, 7_725_000, 103_000, 2_575_000)
    saygm = with_extras(
        make_price_row("est/saygm/openai/gpt-6.2-sol", 1_030_000, 5_150_000, 51_500, 1_287_500),
        long_context=LongContext(272_000, lc),
    )
    saygm = price_row_from_json(price_row_to_json(saygm))  # as the catalog loads it
    raised = make_price_row("refresh/saygm", 1_940_000, 10_000_000, 51_500)
    row = served_row(raised, saygm)
    assert row.cache_write_pico == 1_940_000  # not 1,287,500, below the new input rate
    tier = row.long_context.rates
    assert (tier.in_pico, tier.out_pico) == (2_060_000, 10_000_000)  # output raised to base
    at, above = Usage(272_000, 1_000), Usage(272_001, 1_000)
    assert price_for_size(row, above) >= price_for_size(row, at)
    # At the catalog's own rates nothing is raised: every catalog row already satisfies it.
    same = served_row(make_price_row("refresh/s", 1_030_000, 5_150_000, 51_500), saygm)
    assert same.cache_write_pico == 1_287_500 and same.long_context == saygm.long_context


def test_served_row_is_the_refreshed_row_when_there_is_nothing_to_add():
    bare = make_price_row("b", 1, 2)
    assert served_row(bare, None) is bare
    assert served_row(bare, make_price_row("c", 5, 6)) is bare  # the catalog states nothing more


def test_a_row_that_cannot_take_the_suffix_leaves_the_catalog_price(tmp_path):
    write_state(tmp_path / "p.json", stripped("x" * 199))  # the longest id a row may have
    assert PriceBook(str(tmp_path / "p.json"), catalog()).row_for(RID) is None


# --------------------------------------------------------------------------- the sweep


def _range(cat: int, cap: int | None, subsidized: bool) -> list[int]:
    """Five rates across what the refresh may apply from ``cat``: within 2x of it (step and
    drift), at least 10% of list, at most list (unless the route is subsidized)."""
    lo = -(-cat // 2) if not cap else max(-(-cap // 10), -(-cat // 2))
    hi = cat * 2 if (not cap or subsidized) else min(cap, cat * 2)
    if lo > hi:
        return [cat]
    return sorted(
        {lo + (hi - lo) * k // 4 for k in range(5)} | ({cat} if lo <= cat <= hi else set())
    )


def test_served_rows_across_the_production_catalog_and_the_refresh_range():
    """The reviewer's sweep (2026-12-19), over every priced route of the production
    catalogue and refreshed input, output and cached rates across the refresh's allowed
    range: a carried rate is never below the catalog's, the clamp never fires at catalog
    rates, no served rate is above the official rate for its class and tier, and no bill
    from a served row is above the official price."""
    import itertools
    import pathlib

    from fugal_gateway.billing.pricing import official_price
    from fugal_gateway.catalog import load_catalog
    from fugal_gateway.contracts.money import price_for_size
    from fugal_gateway.contracts.types import Cost

    root = pathlib.Path(__file__).resolve().parents[2]
    cat = load_catalog(root / "deploy" / "catalog.production.json")
    usages = (
        Usage(10_000, 1_000),
        Usage(300_000, 2_000),
        Usage(100_000, 1_000, cache_write_tokens=100_000),
        Usage(100_000, 1_000, cache_write_tokens=100_000, cache_write_1h_tokens=100_000),
        Usage(300_000, 1_000, cache_write_tokens=300_000, cache_write_1h_tokens=300_000),
        Usage(300_000, 1_000, cached_tokens=290_000),
        Usage(272_000, 1_000),
        Usage(272_001, 1_000),
    )

    def classes(r):
        return (r.in_pico, r.out_pico, r.cached_rate, r.write_rate, r.write_1h_rate)

    def carried(r):
        out = [r.cache_write_pico, r.cache_write_1h_pico]
        if r.long_context is not None:
            lc = r.long_context.rates
            out += [lc.in_pico, lc.out_pico, lc.cached_in_pico, lc.cache_write_pico]
            out += [lc.cache_write_1h_pico, r.long_context.above_input_tokens]
        return out

    seen = 0
    for r in cat.routes:
        c, retail = r.price, cat.products[r.product_id].retail
        if c is None or r.cls is SupplierClass.MINER or retail is None:
            continue
        subs = bool(getattr(r, "subsidized", False))
        # At the catalog's own rates the served row bills exactly as the catalog row.
        same = served_row(make_price_row("refresh/x", c.in_pico, c.out_pico, c.cached_in_pico), c)
        for at in (0, 272_001, 1_000_001):
            assert classes(same.for_input(at)) == classes(c.for_input(at)), (r.route_id, at)
        assert carried(same) == carried(c), r.route_id
        cached = (
            [None]
            if c.cached_in_pico is None
            else _range(c.cached_in_pico, retail.cached_rate, subs)
        )
        ins = _range(c.in_pico, retail.in_pico, subs)
        outs = _range(c.out_pico, retail.out_pico, subs)
        for i, o, ch in itertools.product(ins, outs, cached):
            seen += 1
            s = served_row(make_price_row("refresh/x", i, o, ch), c)
            for a, b in zip(carried(s), carried(c), strict=True):
                assert b is None or (a is not None and a >= b), (r.route_id, i, o, ch)
            # The tier rules hold: a write never below its tier's input, a 1-hour write
            # never below the write, a long-context rate never below its short-context one.
            short = classes(s.for_input(0))
            assert short[3] >= short[0] and short[4] >= short[3], (r.route_id, i, o, ch)
            if s.long_context is not None:
                long = classes(s.for_input(s.long_context.above_input_tokens + 1))
                assert long[3] >= long[0] and long[4] >= long[3], (r.route_id, i, o, ch)
                assert all(a >= b for a, b in zip(long, short, strict=True)), (r.route_id, i, o)
            if not subs:
                cuts = {0} | {
                    x.long_context.above_input_tokens + 1 for x in (s, retail) if x.long_context
                }
                for at in cuts:
                    got, off = classes(s.for_input(at)), classes(retail.for_input(at))
                    assert all(a <= b for a, b in zip(got, off, strict=True)), (
                        r.route_id,
                        at,
                        i,
                        o,
                        ch,
                    )
            route = dataclasses.replace(r, price=s)
            for u in usages:
                cost = Cost(pico=price_for_size(s, u), source=CostSource.PRICED)
                for asked in (True, False):
                    bill_ = compute_charge(
                        route, u, cost, retail, PayTier.PAID, PROD, cache_requested=asked
                    )
                    assert bill_.bill_pico <= official_price(retail, u, cache_requested=asked)
            assert price_for_size(s, usages[7]) >= price_for_size(s, usages[6]), r.route_id
    assert seen > 1_000, seen
