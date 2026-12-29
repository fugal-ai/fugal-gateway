"""A miner on a model with long-context official rates gets a figure on the price list
(2026-12-20).

The board's per-million figures are RATES at short context (``board._list_now``). A miner's
row on such a model carries the maker's long-context rates too (``miner_price`` discounts
every rate), and the billing code checks a miner's row against the official row at every
request size. The board passed it only the short-context official row, so every miner
route on the 15 production models with a long-context tier was refused as "priced above
retail" and showed no figure: whenever the miner came first, the model's ``price``,
``price_max`` and ``best`` on ``/v1/prices`` were null and the miner was missing from its
``suppliers``. The board now reads the miner's row at its short-context rates too.

Bills were never affected: the request path checks the miner's whole row against the
official row in force with its long-context part (tested below at real sizes)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib

import pytest

from fugal_gateway import board as B
from fugal_gateway import cli
from fugal_gateway.billing.exposure import worst_case
from fugal_gateway.billing.pricing import (
    PricingConfig,
    PricingError,
    compute_charge,
    miner_row_above,
)
from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.money import (
    LongContext,
    PriceRow,
    Usage,
    apply_markup,
    price,
    price_for_size,
)
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    ProductKind,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.registry.offers import miner_price
from fugal_gateway.selection import HealthRegistry
from fugal_gateway.selection.select import expected_charge_pico
from fugal_gateway.suppliers.base import compute_cost
from tests.deploy.test_price_list_cap import above_official

ROOT = pathlib.Path(__file__).resolve().parents[2]
CATALOG = load_catalog(ROOT / "deploy" / "catalog.production.json")
ENTRIES = json.loads((ROOT / "deploy" / "suppliers.production.json").read_text())["suppliers"]
DISCOUNT_BP = 4650  # the launch offer: 46.5% off
# Production's configuration (deploy/tdx/docker-compose.yaml), and the default markup on
# every class (so the miner's markup is exercised too).
PRODUCTION = PricingConfig.from_env(
    {
        "FUGAL_PRICING_POLICY": "aggregator=market",
        "FUGAL_BILL_MARKUP_BP": "500",
        "FUGAL_BILL_MARKUP_BP_BY_CLASS": "miner=0",
    }
)
MARKUP = PricingConfig.from_env(
    {"FUGAL_PRICING_POLICY": "aggregator=market", "FUGAL_BILL_MARKUP_BP": "500"}
)
PRICED = [
    p for p in CATALOG.products.values() if p.retail is not None and p.kind is not ProductKind.AUTO
]
LONG = sorted(p.id for p in PRICED if p.retail.long_context is not None)
SHORT = sorted(p.id for p in PRICED if p.retail.long_context is None)
MILLION_ROWS = (B.MILLION_IN, B.MILLION_OUT)


def miner(product, row=None, worker="wk_a") -> SupplierRoute:
    return SupplierRoute(
        route_id=f"miner:{worker}:saygm:{product.id}",
        supplier_id="miner",
        cls=SupplierClass.MINER,
        product_id=product.id,
        upstream_model=product.id,
        cost_source=CostSource.PRICED,
        price=miner_price(product, DISCOUNT_BP) if row is None else row,
        caps=product.caps,
        miner_hotkey="5FakeMinerHotkey" + "X" * 32,
        worker_id=worker,
        upstream_class=SupplierClass.AGGREGATOR,
    )


def old_buyer(r, product, pricing, demand_u_ppb=0):
    """``board._buyer`` as it was before this fix (7dd338e), verbatim but for names: the
    reference every unaffected route must still match exactly."""
    retail = B._list_now(product.retail)
    row = r.price if r.price is not None else retail
    note = "" if r.price is not None else "cost reported after each call; estimated at list"
    if row is None:
        return None, None, "no price known before the call"
    out = []
    for usage in MILLION_ROWS:
        cost = Cost(pico=price(row, usage), source=CostSource.PRICED)
        try:
            charge = compute_charge(
                r,
                usage,
                cost,
                retail,
                PayTier.PAID,
                pricing,
                demand_u_ppb=demand_u_ppb,
                card_funded=True,
            )
            out.append(charge.bill_pico)
        except PricingError:
            out.append(None)
    return out[0], out[1], note


def old_buyer_cached(r, row, product, pricing, demand_u_ppb=0):
    """``board._buyer_cached`` before this fix, likewise."""
    if row is None:
        return None
    retail = B._list_now(product.retail)
    cost = Cost(pico=price(row, B.MILLION_CACHED), source=CostSource.PRICED)
    try:
        return compute_charge(
            dataclasses.replace(r, price=row),
            B.MILLION_CACHED,
            cost,
            retail,
            PayTier.PAID,
            pricing,
            demand_u_ppb=demand_u_ppb,
            card_funded=True,
        ).bill_pico
    except PricingError:
        return None


class Miners:
    """A stand-in for the miner relay supplier: routes only (the board calls nothing)."""

    supplier_id = "miner"
    cls = SupplierClass.MINER

    def __init__(self, routes):
        self._routes = routes

    def routes(self):
        return self._routes


def production_selector(tmp_path, pricing, miner_routes=()):
    """The production suppliers (``deploy/suppliers.production.json``) with fake key files,
    plus the given miner routes, built the way ``serve`` and ``routes`` build them."""
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    for e in ENTRIES:
        if e.get("enabled"):
            for name in {e.get("key_file"), e.get("key_env"), e["supplier_id"]} - {None}:
                f = secrets / str(name)
                f.write_text("sk-test-not-a-real-key\n")
                f.chmod(0o600)
    built = dict(cli.build_suppliers(CATALOG, ENTRIES, str(secrets), openrouter_key_env="K"))
    if miner_routes:
        built["miner"] = Miners(list(miner_routes))
    return cli.make_selector(built, cli.NoParity(), HealthRegistry(), pricing)


def test_the_production_catalog_has_the_long_context_models():
    # 15 until 23b; production-2026-12-29a adds 10 (Muse Ember back; GPT-6 Astra, GPT-6 Sol,
    # GPT-6.3 Astra, GPT-5.4 Pro and GPT-5.5 Pro at OpenAI's rows; Qwen3.7 Plus, Grok 4.5,
    # 4.6 and 4.20 at Venice's list, which carries their long-context tier), and Qwen 3.6
    # Plus Unrestricted (owner, 2026-12-29; Venice's extended tier).
    assert len(LONG) == 26
    assert {
        "openai/gpt-5.5",
        "anthropic/claude-haiku-5.5",
        "google/gemini-3.1-pro-preview",
        "x-ai/grok-4.3",
        "x-ai/grok-4.7",
        "minimax/minimax-m3",
    } <= set(LONG)


# ---- the fault and the fix, per model ---------------------------------------------------


@pytest.mark.parametrize("pid", LONG)
@pytest.mark.parametrize("pricing", [PRODUCTION, MARKUP], ids=["miner=0", "miner=5%"])
def test_a_miner_on_a_long_context_model_gets_its_short_context_rate(pid, pricing):
    product = CATALOG.product(pid)
    route = miner(product)
    # The fault: no figure at all.
    assert old_buyer(route, product, pricing)[:2] == (None, None)
    official = B._list_now(product.retail)
    short = route.price.for_input(0)
    markup = pricing.markup_for(SupplierClass.MINER)
    want = [
        min(apply_markup(price(short, u), markup), price(official, u))
        for u in (*MILLION_ROWS, B.MILLION_CACHED)
    ]
    bi, bo, note = B._buyer(route, product, pricing)
    assert (bi, bo, note) == (want[0], want[1], "")
    assert B._buyer_cached(route, route.price, product, pricing) == want[2]
    # A discounted miner is below the official rate, so it is not capped.
    assert bi < price(official, B.MILLION_IN) and bo < price(official, B.MILLION_OUT)


@pytest.mark.parametrize("pid", SHORT)
def test_a_miner_on_a_model_without_the_tier_is_unchanged(pid):
    product = CATALOG.product(pid)
    route = miner(product)
    for pricing in (PRODUCTION, MARKUP):
        assert B._buyer(route, product, pricing) == old_buyer(route, product, pricing)
        assert B._buyer_cached(route, route.price, product, pricing) == old_buyer_cached(
            route, route.price, product, pricing
        )
        assert B._buyer(route, product, pricing)[0] is not None


# ---- the real refusal is kept ------------------------------------------------------------


def test_a_miner_above_the_short_context_official_rate_is_still_refused():
    product = CATALOG.product("openai/gpt-5.5")
    official = product.retail
    dear = dataclasses.replace(
        miner_price(product, DISCOUNT_BP), in_pico=official.in_pico + 1, out_pico=official.out_pico
    )
    route = miner(product, dear)
    assert B._buyer(route, product, PRODUCTION) == (None, None, "")
    assert B._buyer_cached(route, route.price, product, PRODUCTION) is None


def test_a_miner_above_only_the_long_context_official_rate_is_still_refused():
    """Its short-context rates are below the list, but billing checks the whole row and
    would refuse every request through it, so the list shows no price for it."""
    product = CATALOG.product("openai/gpt-5.5")
    row = miner_price(product, DISCOUNT_BP)
    lc = product.retail.long_context
    dear_long = dataclasses.replace(
        row,
        long_context=LongContext(
            lc.above_input_tokens,
            PriceRow(in_pico=lc.rates.in_pico + 1, out_pico=lc.rates.out_pico),
        ),
    )
    route = miner(product, dear_long)
    assert miner_row_above(route, product.retail)
    assert B._buyer(route, product, PRODUCTION) == (None, None, "")
    assert B._buyer_cached(route, route.price, product, PRODUCTION) is None


# ---- nothing else changes, over the whole production catalog ------------------------------


def test_every_other_route_on_the_production_board_is_unchanged(tmp_path):
    """Every route of the production suppliers (no miner) on every product, plus a miner on
    every product without a long-context tier: the buyer figures (in, out, cached, under
    the production and the all-5% configuration, with and without a demand fee) are
    exactly the pre-fix ones."""
    selector = production_selector(tmp_path, PRODUCTION)
    checked = 0
    for product in PRICED:
        routes = list(selector.candidates(product.id))
        if product.id in SHORT:
            routes.append(miner(product))
        for r in routes:
            assert r.cls is not SupplierClass.MINER or product.retail.long_context is None
            for pricing in (PRODUCTION, MARKUP):
                for u in (0, 250_000_000):
                    assert B._buyer(r, product, pricing, u) == old_buyer(r, product, pricing, u)
                    for row in (r.price, B._list_now(product.retail)):
                        assert B._buyer_cached(r, row, product, pricing, u) == old_buyer_cached(
                            r, row, product, pricing, u
                        )
            checked += 1
    assert checked >= 80  # 61 supplier routes and 28 miners on 2026-12-20


def _feed(tmp_path, pricing, miner_products):
    routes = [miner(CATALOG.product(pid)) for pid in miner_products]
    selector = production_selector(tmp_path, pricing, routes)
    boards = B.build_board(CATALOG, selector, pricing)
    return boards, B.price_feed(boards, CATALOG)


def test_the_feed_without_miners_is_what_it_was(tmp_path, monkeypatch):
    boards, feed = _feed(tmp_path, PRODUCTION, ())
    monkeypatch.setattr(B, "_buyer", old_buyer)
    monkeypatch.setattr(B, "_buyer_cached", old_buyer_cached)
    old_boards, old_feed = _feed(tmp_path, PRODUCTION, ())
    assert B.board_json(boards) == B.board_json(old_boards)
    assert feed == old_feed


def test_with_a_miner_on_every_model_only_the_long_context_miner_figures_change(
    tmp_path, monkeypatch
):
    every = [p.id for p in PRICED]
    boards, feed = _feed(tmp_path, PRODUCTION, every)
    monkeypatch.setattr(B, "_buyer", old_buyer)
    monkeypatch.setattr(B, "_buyer_cached", old_buyer_cached)
    old_boards, old_feed = _feed(tmp_path, PRODUCTION, every)
    changed = set()
    for new, old in zip(B.board_json(boards), B.board_json(old_boards), strict=True):
        assert {k: v for k, v in new.items() if k != "routes"} == {
            k: v for k, v in old.items() if k != "routes"
        }
        for a, b in zip(new["routes"], old["routes"], strict=True):
            if a != b:
                changed.add((new["product_id"], a["route_id"]))
    assert changed == {(pid, f"miner:wk_a:saygm:{pid}") for pid in LONG}
    rows_changed = {n["id"] for n, o in zip(feed, old_feed, strict=True) if n != o}
    assert rows_changed == set(LONG)


# ---- end to end: /v1/prices for a model whose first route is a miner ---------------------


def test_the_feed_shows_the_miner_first_on_a_long_context_model(tmp_path):
    pid = "openai/gpt-5.5"
    product = CATALOG.product(pid)
    boards, feed = _feed(tmp_path, PRODUCTION, [pid])
    board = next(b for b in boards if b.product_id == pid)
    assert board.choice_all == f"miner:wk_a:saygm:{pid}"
    row = next(m for m in feed if m["id"] == pid)
    assert row["long_context_above_tokens"] == product.retail.long_context.above_input_tokens
    short = miner_price(product, DISCOUNT_BP).for_input(0)
    # 46.5% off the official short-context rates, no miner markup in production.
    want_in = B._per_million_number(price(short, B.MILLION_IN))
    want_out = B._per_million_number(price(short, B.MILLION_OUT))
    want_cached = B._per_million_number(price(short, B.MILLION_CACHED))
    official = B._list_now(product.retail)
    assert short.in_pico == official.in_pico * (10_000 - DISCOUNT_BP) // 10_000
    assert short.out_pico == official.out_pico * (10_000 - DISCOUNT_BP) // 10_000
    assert row["price"] == {
        "in": want_in,
        "out": want_out,
        "cached_in": want_cached,
        "estimated": False,
        "price_checked_at": None,
    }
    assert row["price_max"] == {"in": want_in, "out": want_out, "cached_in": want_cached}
    assert row["price_basis"] == "exact"
    assert (row["best"]["in"], row["best"]["out"]) == (want_in, want_out)
    assert row["best"]["supplier_class"] == "miner"
    first = row["suppliers"][0]
    assert first["id"] == "miner" and first["label"] == "Independent operator (TEE)"
    assert first["price"] == row["price_max"] == first["price_max"]
    assert [e["id"] for e in row["suppliers"][1:]] == ["saygm", "venice"]
    assert above_official(feed) == []


def test_every_long_context_model_keeps_a_price_with_a_miner_in_production(tmp_path):
    _, feed = _feed(tmp_path, PRODUCTION, LONG)
    rows = {m["id"]: m for m in feed}
    for pid in LONG:
        assert rows[pid]["price"] is not None, pid
        assert "miner" in [e["id"] for e in rows[pid]["suppliers"]], pid
    assert above_official(feed) == []


# ---- the request path was never affected ------------------------------------------------


@pytest.mark.parametrize("pid", LONG)
@pytest.mark.parametrize("pricing", [PRODUCTION, MARKUP], ids=["miner=0", "miner=5%"])
def test_a_miner_request_is_billed_at_short_and_long_context(pid, pricing):
    """What the answer path does (``handlers/answer.py``: the official row in force WITH its
    long-context part; ``handlers/charge.py``: the miner-row check, then
    ``compute_charge``; ``billing/exposure.worst_case``: the reservation, at the official
    row resolved for the size; selection's
    ``expected_charge_pico``): a 46.5%-off miner is billed normally at a short and at a
    long-context size, never refused, never below its earning, never above official."""
    product = CATALOG.product(pid)
    route = miner(product)
    retail = product.retail.in_force(dt.datetime.now(dt.UTC))
    assert not miner_row_above(route, retail)
    threshold = retail.long_context.above_input_tokens
    for usage in (
        Usage(input_tokens=2_000, output_tokens=500),
        Usage(input_tokens=threshold + 1_000, output_tokens=500),
    ):
        cost = compute_cost(route, usage, None)
        assert cost.pico == price_for_size(route.price, usage)
        charge = compute_charge(
            route,
            usage,
            cost,
            retail,
            PayTier.PAID,
            pricing,
            purchased_ever=True,
            miner_needs_purchase=True,
            card_funded=True,
        )
        assert charge.miner_earn_pico == cost.pico
        assert cost.pico <= charge.bill_pico <= price(retail.for_input(usage.input_tokens), usage)
        assert not charge.capped
        # The reservation is given the official row resolved for the request's size
        # (``handlers/answer.py``: ``reserve_retail=plan.retail.for_input(upper)``).
        reserve_retail = retail.for_input(usage.input_tokens)
        _, reserved = worst_case([route], reserve_retail, usage, pricing, card_funded=True)
        assert reserved >= charge.bill_pico
        expected = expected_charge_pico(route, retail, pricing=pricing, usage=usage)
        assert expected is not None and expected <= charge.bill_pico
