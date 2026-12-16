"""Typical prices (2026-12-15, seventh entry): the feed's ``price`` is what a request is
usually charged; ``price_max`` the most at current offers; ``price_basis`` says where the
typical figure comes from. Journal rows go through a real ``SqliteJournal``."""

from __future__ import annotations

import json
import sqlite3
from fractions import Fraction
from types import SimpleNamespace

import pytest

from fugal_gateway import board as B
from fugal_gateway.config import GatewayConfig
from fugal_gateway.contracts.money import PriceRow, Usage, price
from fugal_gateway.contracts.types import (
    Charge,
    Cost,
    CostSource,
    JournalOpen,
    PayTier,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.handlers import info
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.measured import readonly_uri
from fugal_gateway.typical import (
    Typical,
    TypicalPrices,
    TypicalThresholds,
    measure_typical,
    weighted_median,
)
from tests.test_measured import DAY_MS, LIST, LUNA, NOW, route, user

LOW = TypicalThresholds(window_s=7 * 86_400, min_requests=1, min_accounts=2)


@pytest.fixture
def journal(tmp_path):
    j = SqliteJournal(tmp_path / "journal.sqlite")
    yield j
    j.close()


def charged(
    journal,
    *,
    who=1,
    share=Fraction(1, 2),
    r=None,
    tokens=(1000, 100, 0),
    policy="market",
    pay=PayTier.PAID,
    purchased=True,
    official=True,
    at_ms=None,
):
    """One settled request billed ``share`` of the official price of what it used."""
    from ulid import ULID

    rid = str(ULID())
    usage = Usage(input_tokens=tokens[0], output_tokens=tokens[1], cached_tokens=tokens[2])
    cap = price(LIST, usage)
    bill = int(cap * share)
    journal.open(
        JournalOpen(
            request_id=rid,
            principal=user(who),
            product_id=LUNA,
            route=r or route(),
            pay_tier=pay,
            retail=LIST,
            purchased_ever=purchased,
        )
    )
    journal.usage_known(
        rid,
        usage,
        Cost(bill, CostSource.REPORTED),
        Charge(bill, bill, 0, policy, official_pico=cap if official else None),
    )
    journal.settled(rid, 5_000_000)
    with sqlite3.connect(journal.path) as c:
        c.execute("DROP TRIGGER IF EXISTS requests_settlement_frozen")
        c.execute(
            "UPDATE requests SET settled_at_ms = ? WHERE request_id = ?",
            (at_ms if at_ms is not None else int(NOW * 1000) - DAY_MS, rid),
        )
    return rid


def figures(journal, thresholds=LOW):
    conn = sqlite3.connect(readonly_uri(str(journal.path)), uri=True)
    try:
        return measure_typical(
            conn,
            now=NOW,
            thresholds=thresholds,
            route_product={f"saygm:{LUNA}": LUNA},
            products={LUNA},
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- the median


def test_every_account_weighs_the_same_and_the_dearer_middle_wins():
    f = Fraction
    # One heavy account (ten cheap requests) cannot set the figure: two accounts at 0.9.
    heavy = {"a": [f(1, 10)] * 10, "b": [f(9, 10)], "c": [f(9, 10)]}
    assert weighted_median(heavy) == f(9, 10)
    # Two accounts, an exact tie of weight: the higher (never understate a price).
    assert weighted_median({"a": [f(4, 10)], "b": [f(6, 10)]}) == f(6, 10)
    assert weighted_median({"a": [f(3, 10), f(5, 10)], "b": [f(5, 10)], "c": [f(7, 10)]}) == f(
        5, 10
    )
    assert weighted_median({}) is None


# --------------------------------------------------------------------------- the journal


def test_the_share_is_the_bill_over_the_official_price_per_supplier(journal):
    for who in (1, 2, 3):
        charged(journal, who=who, share=Fraction(433, 1000))
    cheaper = route(f"cheaperinference:{LUNA}")
    for who in (1, 2):
        charged(journal, who=who, share=Fraction(9, 10), r=cheaper)
    got, problems = figures(journal)
    assert problems == []
    saygm = got[(LUNA, "saygm")]
    assert saygm.share == pytest.approx(0.433, abs=1e-6)
    assert saygm.public() == {"requests": 2, "window_s": 604_800, "as_of": int(NOW)}
    assert got[(LUNA, "cheaperinference")].share == pytest.approx(0.9, abs=1e-6)


def test_an_older_row_without_the_recorded_cap_uses_its_list_row(journal):
    for who in (1, 2):
        charged(journal, who=who, share=Fraction(1, 2), official=False)
    got, _ = figures(journal)
    assert got[(LUNA, "saygm")].share == pytest.approx(0.5, abs=1e-6)


@pytest.mark.parametrize(
    "excluded",
    [
        {"pay": PayTier.FREE, "share": Fraction(0)},
        {"policy": "legacy_margin"},
        {"purchased": False},  # starter credit only: Fugal's gift
        {"purchased": None},  # unknown buyer: the safe side
        {"at_ms": int(NOW * 1000) - 8 * DAY_MS},  # outside the window
    ],
)
def test_only_paid_market_priced_rows_of_buying_accounts_in_the_window_count(journal, excluded):
    charged(journal, who=1)
    charged(journal, who=2, **excluded)
    assert figures(journal)[0] == {}  # one account left: below the threshold


def test_thresholds_on_requests_and_accounts(journal):
    for who in (1, 2, 3):
        for _ in range(7):
            charged(journal, who=who)
    assert figures(journal, TypicalThresholds(min_requests=22, min_accounts=3))[0] == {}
    assert (LUNA, "saygm") in figures(journal, TypicalThresholds(min_requests=21, min_accounts=3))[
        0
    ]
    assert figures(journal, TypicalThresholds(min_requests=21, min_accounts=4))[0] == {}
    charged(journal, who=4)
    assert (LUNA, "saygm") in figures(journal, TypicalThresholds(min_requests=21, min_accounts=4))[
        0
    ]


def test_a_charge_above_the_official_price_is_not_counted_and_is_a_problem(journal):
    charged(journal, who=1)
    charged(journal, who=2)
    charged(journal, who=3, share=Fraction(11, 10))
    got, problems = figures(journal)
    assert got[(LUNA, "saygm")].share == pytest.approx(0.5, abs=1e-6)
    assert len(problems) == 1 and "above the official price" in problems[0]


async def test_a_failed_pass_is_a_problem_and_old_figures_stop_being_shown(journal, tmp_path):
    from tests.test_measured import world_catalog

    for who in (1, 2):
        charged(journal, who=who)
    clock = {"t": NOW}
    t = TypicalPrices(
        str(journal.path), world_catalog(), LOW, interval_s=600, clock=lambda: clock["t"]
    )
    await t.run_once()
    assert t.get(LUNA, "saygm") is None  # not a product of the world catalog
    t._products.add(LUNA)
    await t.run_once()
    assert t.get(LUNA, "saygm") is not None and t.problems() == []
    t.journal_path = str(tmp_path / "missing.sqlite")
    with pytest.raises(sqlite3.Error):
        await t.run_once()
    assert t.problems() == [
        "The typical prices could not be computed (OperationalError); the last figures are "
        "shown for at most 3 intervals."
    ]
    assert info.typical_problems(SimpleNamespace(typical=t)) == t.problems()
    clock["t"] = NOW + 3 * 600 + 1
    assert t.get(LUNA, "saygm") is None


def test_off_by_default_and_the_settings_have_floors():
    cfg = GatewayConfig.from_env({})
    assert (cfg.typical_s, cfg.typical_window_s) == (0.0, 604_800)
    assert (cfg.typical_min_requests, cfg.typical_min_accounts) == (20, 3)
    with pytest.raises(ValueError):
        TypicalThresholds(min_accounts=1)
    with pytest.raises(ValueError):
        TypicalThresholds(window_s=60)


# --------------------------------------------------------------------------- the feed


def _production_feed(tmp_path, typical_for=None):
    from fugal_gateway.catalog import load_catalog
    from tests.deploy.test_saygm_supply import CATALOG, market_pricing, selector

    sel = selector(tmp_path, market_pricing())
    catalog = load_catalog(CATALOG)

    def shown_for(route_id):
        row = catalog.shown_prices.get(route_id)
        return None if row is None else (row, None)

    boards = B.build_board(
        catalog, sel, market_pricing(), shown_for=shown_for, typical_for=typical_for
    )
    return {m["id"]: m for m in B.price_feed(boards, catalog)}


def _measured(share):
    fig = Typical(share=share, requests=50, window_s=604_800, as_of=int(NOW))
    return lambda product_id, supplier_id: fig if supplier_id == "saygm" else None


def test_a_measured_share_sets_the_typical_price_of_that_supplier(tmp_path):
    luna = _production_feed(tmp_path, _measured(Fraction(433, 1000)))["openai/gpt-6-luna"]
    # 0.433 of the official $0.10 / $0.50 per million.
    assert (luna["price"]["in"], luna["price"]["out"]) == (0.0433, 0.2165)
    assert luna["price_basis"] == "measured"
    assert luna["price_measured"] == {"requests": 50, "window_s": 604_800, "as_of": int(NOW)}
    assert (luna["price_max"]["in"], luna["price_max"]["out"]) == (0.090846, 0.45423)
    assert luna["best"]["in"] == luna["price"]["in"]
    ci = next(e for e in luna["suppliers"] if e["id"] == "cheaperinference")
    assert ci["price_basis"] == "estimate" and ci["price_measured"] is None


def test_a_measured_figure_above_current_offers_is_held_to_the_max(tmp_path):
    luna = _production_feed(tmp_path, _measured(Fraction(95, 100)))["openai/gpt-6-luna"]
    assert luna["price_basis"] == "measured"
    for side in ("in", "out"):
        assert luna["price"][side] == luna["price_max"][side]


def test_typical_is_never_above_max_and_max_never_above_the_official_price(tmp_path):
    for typical_for in (None, _measured(Fraction(1)), _measured(Fraction(1, 3))):
        feed = _production_feed(tmp_path, typical_for)
        checked = 0
        for m in feed.values():
            lst = m["list"]
            entries = [(m["price"], m["price_max"])] if m["price"] else []
            entries += [(e["price"], e["price_max"]) for e in m["suppliers"]]
            for typ, most in entries:
                for side in ("in", "out", "cached_in"):
                    if side in typ:
                        assert typ[side] <= most[side], (m["id"], side)
                for side in ("in", "out"):
                    assert most[side] <= lst[side], (m["id"], side)
                checked += 1
        assert checked > 20


def test_an_exact_route_ignores_a_measured_figure():
    r = SupplierRoute(
        route_id="venice:x",
        supplier_id="venice",
        cls=SupplierClass.AGGREGATOR,
        product_id="x",
        upstream_model="x",
        cost_source=CostSource.PRICED,
        price=PriceRow(in_pico=50_000, out_pico=250_000),
    )
    product = SimpleNamespace(retail=LIST)
    fig = Typical(share=Fraction(1, 10), requests=50, window_s=1, as_of=1)
    got = B._typical(r, product, fig, (60, 70), 5, (60, 70, 5))
    assert got == (60, 70, 5, "exact", None)


def test_a_reported_route_without_a_row_is_estimated_at_list():
    r = SupplierRoute(
        route_id="openrouter:x",
        supplier_id="openrouter",
        cls=SupplierClass.AGGREGATOR,
        product_id="x",
        upstream_model="x",
        cost_source=CostSource.REPORTED,
        price=None,
    )
    got = B._typical(r, SimpleNamespace(retail=LIST), None, (100, 500), None, (100, 500, None))
    assert got == (100, 500, None, "list", None)


async def test_the_served_feed_reads_the_typical_prices(journal):
    from tests.app.world import MODEL
    from tests.test_measured import feed, feed_gw

    t = SimpleNamespace(get=lambda pid, sid: None, problems=lambda: [])
    gw = feed_gw()
    gw.typical = t
    body = await feed(gw)
    row = next(x for x in body["models"] if x["id"] == MODEL)
    assert row["price_basis"] in ("exact", "estimate", "list")
    assert row["price_measured"] is None
    seen = []
    gw2 = feed_gw()
    gw2.typical = SimpleNamespace(
        get=lambda pid, sid: seen.append((pid, sid)) or None, problems=lambda: []
    )
    await feed(gw2)
    assert any(pid == MODEL for pid, _ in seen)
    text = json.dumps(body)
    assert "share" not in text
