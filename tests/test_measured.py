"""Measured prices: what customers paid against list, per model, from the real journal.

Rows are driven through a real ``SqliteJournal`` by its legal transitions (open, usage,
settled), so the query reads exactly what production writes."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from ulid import ULID

from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import (
    AUTO_PRODUCT_ID,
    Charge,
    Cost,
    CostSource,
    JournalOpen,
    PayTier,
    Principal,
    PrincipalKind,
    SupplierClass,
    SupplierRoute,
    TrustTier,
)
from fugal_gateway.handlers import info
from fugal_gateway.handlers.limits import RateLimiter
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.measured import (
    SCOPE,
    MeasuredPrices,
    Thresholds,
    at_least,
    cap_level,
    measure,
    readonly_uri,
)

LUNA = "openai/gpt-6-luna"
SONNET = "anthropic/claude-sonnet-5.5"
LIST = PriceRow(in_pico=100_000, out_pico=500_000, cached_in_pico=10_000, row_id="retail/luna")
NOW = 1_796_400_000.0
DAY_MS = 86_400_000
LOW = Thresholds(window_s=7 * 86_400, min_requests=1, min_accounts=2, min_official_pico=1)


@pytest.fixture
def journal(tmp_path):
    j = SqliteJournal(tmp_path / "journal.sqlite")
    yield j
    j.close()


def user(n: int, *, kind=PrincipalKind.API_KEY, tier=TrustTier.ALL) -> Principal:
    return Principal(
        user_id=f"00000000-0000-4000-8000-{n:012d}",
        kind=kind,
        key_id=f"key-{n}" if kind is PrincipalKind.API_KEY else None,
        tier=tier,
    )


def route(route_id=f"saygm:{LUNA}", product=LUNA, upstream="gpt-6-luna", pinned=False):
    return SupplierRoute(
        route_id=route_id,
        supplier_id=route_id.split(":", 1)[0],
        cls=SupplierClass.AGGREGATOR if pinned else SupplierClass.MARKETPLACE,
        product_id=product,
        upstream_model=upstream,
        cost_source=CostSource.REPORTED,
        price=None if pinned else PriceRow(in_pico=1, out_pico=1),
        pinned=pinned,
    )


def served(
    journal,
    *,
    who=1,
    product=LUNA,
    r=None,
    tokens=(1000, 100, 0),
    bill=None,
    policy="market",
    pay=PayTier.PAID,
    retail=LIST,
    state="settled",
    at_ms=None,
    balance=5_000_000,
    principal=None,
    purchased=True,
):
    """One request driven to ``state``; returns its id. ``bill`` defaults to 60% of list.
    ``purchased``: the account's ``purchased_ever`` at admission (True, False, None)."""
    rid = str(ULID())
    usage = Usage(input_tokens=tokens[0], output_tokens=tokens[1], cached_tokens=tokens[2])
    if bill is None:
        from fugal_gateway.contracts.money import price

        bill = 0 if pay is PayTier.FREE else price(retail or LIST, usage) * 6 // 10
    journal.open(
        JournalOpen(
            request_id=rid,
            principal=principal or user(who),
            product_id=product,
            route=r or route(),
            pay_tier=pay,
            entry_id="luna-low" if product == AUTO_PRODUCT_ID else None,
            retail=retail,
            purchased_ever=purchased,
        )
    )
    if state == "abandoned":
        journal.abandon(rid, "upstream failed")
        return rid
    journal.usage_known(rid, usage, Cost(bill, CostSource.REPORTED), Charge(bill, bill, 0, policy))
    if state == "settled":
        journal.settled(rid, balance)
    elif state == "rejected":
        journal.rejected(rid, "account deleted")
    if at_ms is not None and state == "settled":  # tests only: move the settle time
        with sqlite3.connect(journal.path) as c:
            c.execute("DROP TRIGGER IF EXISTS requests_settlement_frozen")
            c.execute("UPDATE requests SET settled_at_ms = ? WHERE request_id = ?", (at_ms, rid))
    return rid


def figures(journal, thresholds=LOW, now=NOW):
    return measured(journal, thresholds, now)[0]


def measured(journal, thresholds=LOW, now=NOW):
    conn = sqlite3.connect(readonly_uri(str(journal.path)), uri=True)
    try:
        return measure(
            conn,
            now=now,
            thresholds=thresholds,
            route_product={f"saygm:{LUNA}": LUNA, f"cheaperinference:{SONNET}": SONNET},
            products={LUNA, SONNET},
        )
    finally:
        conn.close()


def recent(journal, **kw):
    return served(journal, at_ms=int(NOW * 1000) - DAY_MS, **kw)


def test_the_ratio_is_paid_over_list_for_the_same_tokens_and_mixed_sizes(journal):
    # A: 10,000 in (4,000 cached, the list row has a cached rate), 50 out.
    # B: 200 in, 4,000 out, billed at list (ratio 1 on its own).
    a_list = 6_000 * 100_000 + 4_000 * 10_000 + 50 * 500_000
    b_list = 200 * 100_000 + 4_000 * 500_000
    recent(journal, who=1, tokens=(10_000, 50, 4_000), bill=a_list // 2)
    recent(journal, who=2, tokens=(200, 4_000, 0), bill=b_list)
    got = figures(journal)[LUNA]
    # Two accounts, min_accounts 2: the cap holds B's larger list value to A's.
    keep = a_list / b_list
    want = round((a_list // 2 + b_list * keep) / (a_list + b_list * keep), 3)
    assert got == {
        "ratio": want,
        "requests": 2,
        "scope": SCOPE,
        "window_s": 604_800,
        "as_of": int(NOW),
    }


def test_cached_tokens_count_only_where_the_makers_cached_list_rate_is_known(journal):
    # Second review, E2 finding 1: a list row without a cached rate priced cached tokens at
    # the full input rate, so the maker's own cache discount showed as a Fugal saving
    # (ratio under 0.2 from cache alone). Such rows now count in neither sum.
    from fugal_gateway.contracts.money import price

    nocache = PriceRow(in_pico=100_000, out_pico=500_000, row_id="retail/luna")
    supplier = PriceRow(in_pico=100_000, out_pico=500_000, cached_in_pico=10_000)
    usage = Usage(10_000, 10, 9_000)
    for who in (1, 2):
        recent(
            journal,
            who=who,
            retail=nocache,
            tokens=(10_000, 10, 9_000),
            bill=price(supplier, usage),
        )
    assert figures(journal) == {}
    for who in (3, 4):  # the same without cache, at list: counted, ratio 1
        recent(
            journal,
            who=who,
            retail=nocache,
            tokens=(1_000, 10, 0),
            bill=price(nocache, Usage(1_000, 10)),
        )
    assert figures(journal)[LUNA]["ratio"] == 1.0
    for who in (5, 6):  # cached tokens on a row WITH the maker's cached rate: counted
        recent(journal, who=who, tokens=(10_000, 10, 9_000), bill=price(LIST, usage))
    assert figures(journal)[LUNA]["requests"] == 2  # at least 2 (4 counted)


def test_legacy_margin_is_not_counted_and_a_ratio_above_one_is_never_published(journal):
    # Second review, E2 finding 2: cost x 1.4 (cutover-day pricing) is not capped at list.
    from fugal_gateway.contracts.money import price

    lst = price(LIST, Usage(1000, 100, 0))
    for who in (1, 2):
        recent(journal, who=who, policy="legacy_margin", bill=lst * 14 // 10)
    assert figures(journal) == {}
    for who in (3, 4):  # market, but billed above list (a broken row): not published
        recent(journal, who=who, bill=lst * 14 // 10)
    got, problems = measured(journal)
    assert got == {}
    assert problems == [
        f"The measured price of {LUNA} is outside (0, 1] of list; it is not published "
        "(a pricing rule above list, or a journal row to check)."
    ]


def test_one_person_is_one_account_whatever_the_credential(journal):
    # Second review, E2 finding 3: a browser session and an API key of the same Supabase
    # user counted as two accounts.
    recent(journal, principal=user(1, kind=PrincipalKind.SUPABASE))
    recent(journal, principal=user(1, kind=PrincipalKind.API_KEY))
    assert figures(journal) == {}  # one account: below min_accounts 2
    recent(journal, who=2)
    assert LUNA in figures(journal)


def test_one_account_can_neither_set_nor_mirror_the_figure(journal):
    # Second review, E2 finding 4: four tiny accounts and one big one published the big
    # one's own ratio (0.25). Each account is capped at 1/min_accounts of the list value.
    from fugal_gateway.contracts.money import price

    for who in (1, 2, 3, 4):
        recent(journal, who=who, tokens=(100, 10, 0), bill=price(LIST, Usage(100, 10, 0)))
    for _ in range(46):
        recent(
            journal,
            who=5,
            tokens=(100_000, 10_000, 0),
            bill=price(LIST, Usage(100_000, 10_000, 0)) // 4,
        )
    got = figures(journal, Thresholds(min_official_pico=1))[LUNA]
    assert got["ratio"] == 0.85  # (4 x 1 + 1 x 0.25) / 5: the big account weighs a fifth
    assert got["requests"] == 50


def test_a_balanced_sample_is_not_changed_by_the_cap(journal):
    for who in range(1, 6):
        for bill_share in (5, 7):
            recent(journal, who=who, bill=150_000_000 * bill_share // 10)  # list $0.00015
    assert cap_level([3] * 5, 5) is None
    got = figures(journal, Thresholds(min_requests=10, min_accounts=5, min_official_pico=1))
    assert got[LUNA]["ratio"] == 0.6


def test_the_cap_level_is_the_fixed_point():
    from fractions import Fraction

    assert cap_level([1, 1, 1, 1, 100], 5) == 1
    assert cap_level([2, 2, 2, 2, 2], 5) is None
    c = cap_level([1, 2, 3, 4, 50, 60], 5)
    assert sum(min(v, c) for v in [1, 2, 3, 4, 50, 60]) == 5 * c and c == Fraction(3)


def test_direct_only_requests_are_not_counted_and_the_figure_says_its_scope(journal):
    # Second review, E2 finding 5: the figure belongs to the Best price tab only.
    for who in (1, 2):
        recent(journal, principal=user(who, tier=TrustTier.DIRECT))
    assert figures(journal) == {}
    for who in (3, 4):
        recent(journal, who=who)
    assert figures(journal)[LUNA]["scope"] == "all_presets_except_direct"


def test_a_router_answer_counts_under_the_model_that_answered(journal):
    recent(journal, who=1, product=AUTO_PRODUCT_ID)  # a vetted supplier's catalog route
    pinned = route("openrouter:pinned:sonnet-high", AUTO_PRODUCT_ID, SONNET, pinned=True)
    recent(journal, who=2, product=AUTO_PRODUCT_ID, r=pinned)  # the pinned call: its slug
    recent(journal, who=3, product=SONNET, r=route(f"cheaperinference:{SONNET}", SONNET, "s"))
    # A miner route serving a router pick maps to no catalog product: left out (no miner
    # serves at launch; documented).
    miner = route("miner:w1:openai:x", AUTO_PRODUCT_ID, "gpt-6-luna")
    recent(journal, who=4, product=AUTO_PRODUCT_ID, r=miner)
    got = figures(journal)
    assert set(got) == {SONNET} and got[SONNET]["requests"] == 2
    recent(journal, who=5, product=AUTO_PRODUCT_ID)
    assert figures(journal)[LUNA]["requests"] == 2


@pytest.mark.parametrize(
    "excluded",
    [
        {"policy": "model_mismatch"},
        {"policy": "receipt_rejected"},
        {"policy": "not_delivered"},
        {"policy": "stream_cut"},
        {"policy": "relay_cut"},
        {"policy": "unpriced"},
        {"policy": "legacy_margin"},
        {"policy": "free", "pay": PayTier.FREE},
        {"pay": PayTier.STAKE},
        {"state": "rejected"},
        {"state": "usage_known"},
        {"state": "abandoned"},
        {"balance": -1},  # not fully collected: a debt nobody paid
        {"bill": 0},
        {"retail": None},
        {"purchased": False},  # only ever the starter credit
        {"purchased": None},  # unknown: an older build's row, or a database without it
    ],
)
def test_only_settled_paid_fully_collected_market_priced_rows_count(journal, excluded):
    recent(journal, who=1)
    recent(journal, who=2)
    before = figures(journal)[LUNA]
    for who in (3, 4, 5):
        served(journal, who=who, at_ms=int(NOW * 1000) - DAY_MS, **excluded)
    assert figures(journal)[LUNA] == before


def test_five_starter_only_accounts_publish_nothing(journal):
    # The starter credit (fugal-web 2026-12-04): $1 to each new Google or GitHub account.
    # Five such accounts spending it on one model (10 requests each, $1.50 of list value
    # billed $0.90: inside the $1), past every default threshold in requests, accounts and
    # list value ($7.50), set no public figure.
    for who in range(1, 6):
        for _ in range(10):
            recent(journal, who=who, tokens=(1_000_000, 100_000, 0), purchased=False)
    t = Thresholds()
    assert figures(journal, t) == {}
    # The same sample from accounts that bought credit is published: the thresholds, not
    # the sample size, were what held it back.
    for who in range(11, 16):
        for _ in range(10):
            recent(journal, who=who, tokens=(1_000_000, 100_000, 0))
    assert figures(journal, t)[LUNA]["requests"] == at_least(50)


def test_a_mixed_sample_counts_only_the_accounts_that_bought(journal):
    # (1000, 100) tokens at LIST is 150_000_000 pico: billed 30_000_000 is a ratio of 0.2.
    recent(journal, who=1, bill=30_000_000)
    recent(journal, who=2, bill=30_000_000)
    for who in (3, 4, 5):  # starter-only, billed at list: would pull the ratio up
        recent(journal, who=who, bill=150_000_000, purchased=False)
    recent(journal, who=6, bill=150_000_000, purchased=None)  # unknown: the same
    fig = figures(journal)[LUNA]
    assert fig["ratio"] == 0.2 and fig["requests"] == at_least(2)


def test_the_window_has_edges(journal):
    week_ms = 7 * DAY_MS
    now_ms = int(NOW * 1000)
    served(journal, who=1, at_ms=now_ms - week_ms)  # exactly at the start: counted
    served(journal, who=2, at_ms=now_ms)  # exactly now: counted
    served(journal, who=3, at_ms=now_ms - week_ms - 1)  # a millisecond too old
    served(journal, who=4, at_ms=now_ms + 1)  # after now (a clock step): not yet
    assert figures(journal)[LUNA]["requests"] == 2


def test_thresholds_on_requests_accounts_and_list_value(journal):
    for i in range(6):
        recent(journal, who=1 + i % 3, tokens=(1_000, 100, 0))  # list $0.00015 each
    t = Thresholds(min_requests=6, min_accounts=3, min_official_pico=6 * 150_000_000)
    assert LUNA in figures(journal, t)
    for too_much in (
        {"min_requests": 7},
        {"min_accounts": 4},
        {"min_official_pico": 6 * 150_000_000 + 1},
    ):
        t2 = Thresholds(**{**t.__dict__, **too_much})
        assert figures(journal, t2) == {}, too_much
    assert figures(journal, Thresholds()) == {}  # the defaults: three tiny callers set nothing


def test_published_counts_are_coarse_steps():
    # Second review, E2 finding 7: below 100 the old rounding gave the exact count.
    assert [at_least(n) for n in (0, 1, 3, 49, 50, 51, 99, 100, 412, 1_999, 2_000, 123_456)] == [
        0,
        1,
        2,
        20,
        50,
        50,
        50,
        100,
        200,
        1_000,
        2_000,
        100_000,
    ]


def test_an_existing_journal_gains_the_index_on_open_and_the_query_uses_it(tmp_path):
    # Second review, E2 finding 8: a file made by the previous build has no index.
    path = tmp_path / "journal.sqlite"
    SqliteJournal(path).close()
    with sqlite3.connect(path) as c:
        c.execute("DROP INDEX requests_settled_at")
    j = SqliteJournal(path)  # this build opens it
    try:
        with sqlite3.connect(path) as c:
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            plan = " ".join(
                str(r[-1])
                for r in c.execute(
                    "EXPLAIN QUERY PLAN SELECT 1 FROM requests WHERE state = 'settled' "
                    "AND settled_at_ms >= ? AND settled_at_ms <= ?",
                    (0, 1),
                )
            )
        assert "requests_settled_at" in names and "requests_settled_at" in plan
    finally:
        j.close()


def test_the_journal_is_read_through_an_escaped_read_only_uri(tmp_path):
    odd = tmp_path / "odd ?#%dir"
    odd.mkdir()
    j = SqliteJournal(odd / "journal.sqlite")
    j.close()
    uri = readonly_uri(str(odd / "journal.sqlite"))
    assert uri.endswith("?mode=ro") and "%3F" in uri and "%23" in uri and "%25" in uri
    conn = sqlite3.connect(uri, uri=True)
    try:
        assert conn.execute("SELECT count(*) FROM requests").fetchone() == (0,)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE x (a)")
    finally:
        conn.close()


# --------------------------------------------------------------------------- the feed


def feed_gw(measured_prices=None):
    from tests.app.test_price_board import fixture

    catalog, selector, pricing = fixture(cheap_miner_down=False)
    gw = SimpleNamespace(
        catalog=catalog,
        selector=selector,
        pricing=pricing,
        route_limiter=RateLimiter(100),
        client_ip=lambda request: "203.0.113.7",
    )
    if measured_prices is not None:
        gw.measured = measured_prices
    return gw


async def feed(gw):
    req = Request({"type": "http", "method": "GET", "path": "/v1/prices", "headers": []})
    r = await info.prices(gw, req)
    assert r.status_code == 200
    return json.loads(r.body)


def world_catalog():
    from fugal_gateway.catalog import parse_catalog
    from tests.app.world import catalog_doc

    return parse_catalog(json.loads(json.dumps(catalog_doc())))


async def test_off_the_feed_is_unchanged():
    from fugal_gateway.config import GatewayConfig

    off = await feed(feed_gw())
    assert all("measured" not in m for m in off["models"])
    assert GatewayConfig.from_env({}).measured_s == 0


async def test_the_feed_carries_the_figure_and_nothing_per_request_or_per_account(journal):
    from tests.app.world import MODEL

    for who in range(1, 6):
        for _ in range(12):
            recent(journal, who=who, product=MODEL, r=route(f"x:{MODEL}", MODEL, "m"))
    m = MeasuredPrices(
        str(journal.path),
        world_catalog(),
        Thresholds(min_requests=50, min_accounts=5, min_official_pico=1),
        interval_s=600,
        clock=lambda: NOW,
    )
    await m.run_once()
    body = await feed(feed_gw(m))
    row = next(x for x in body["models"] if x["id"] == MODEL)
    assert row["measured"] == {
        "ratio": 0.6,
        "requests": 50,
        "scope": SCOPE,
        "window_s": 604_800,
        "as_of": int(NOW),
    }
    assert all("measured" not in x for x in body["models"] if x["id"] != MODEL)
    text = json.dumps(body)
    for private in ("00000000-0000-4000-8000", "key-", "principal", "request_id", "x:"):
        assert private not in text, private


async def test_a_failed_pass_is_a_problem_and_old_figures_stop_being_shown(journal, tmp_path):
    # Second review, E2 finding 6.
    from tests.app.world import MODEL

    for who in (1, 2):
        recent(journal, who=who, product=MODEL, r=route(f"x:{MODEL}", MODEL, "m"))
    clock = {"t": NOW}
    m = MeasuredPrices(
        str(journal.path), world_catalog(), LOW, interval_s=600, clock=lambda: clock["t"]
    )
    await m.run_once()
    assert m.get(MODEL) is not None and m.problems() == []
    m.journal_path = str(tmp_path / "missing.sqlite")
    with pytest.raises(sqlite3.Error):
        await m.run_once()
    assert m.problems() == [
        "The measured prices could not be computed (OperationalError); the last figures are "
        "shown for at most 3 intervals."
    ]
    assert info.measured_problems(SimpleNamespace(measured=m)) == m.problems()
    clock["t"] = NOW + 3 * 600
    assert m.get(MODEL)["requests"] == 2  # still within three intervals
    clock["t"] = NOW + 3 * 600 + 1
    assert m.get(MODEL) is None  # too old: not shown


async def test_a_failure_is_logged_once(journal, tmp_path, caplog):
    import logging

    from fugal_gateway.handlers.jobs import JobRunner, PeriodicJob

    caplog.set_level(logging.DEBUG)
    m = MeasuredPrices(str(tmp_path / "missing.sqlite"), world_catalog(), LOW, interval_s=600)
    runner = JobRunner([PeriodicJob("measured-prices", 600, m.run_once)])
    assert not await runner.run_once("measured-prices")
    lines = [r for r in caplog.records if "OperationalError" in r.getMessage()]
    assert len(lines) == 1
