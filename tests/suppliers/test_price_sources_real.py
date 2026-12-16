"""The production price sources against one real answer each (read 2026-12-04, saved as
fixtures in ``tests/fixtures/prices/``): the field paths and units in
``deploy/suppliers.production.json`` find every catalog route's model and give the rates
the supplier showed, exactly."""

from __future__ import annotations

import dataclasses
import json
import pathlib

import httpx
import pytest

from fugal_gateway.catalog import load_catalog
from fugal_gateway.pricefeed import (
    SHOWN,
    PriceRefresher,
    check_source,
    parse_source,
    shown_source,
    targets_for,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "prices"
# Frozen (2026-12-13): the files as shipped through production-2026-12-10a, before the
# Venice and SayGM step (tests/deploy/test_catalogue_2026_12_13.py checks today's files).
SUPPLIERS = json.loads(
    (ROOT / "tests" / "fixtures" / "deploy" / "suppliers.production-2026-12-10a.json").read_text()
)["suppliers"]
PRODUCTION = load_catalog(
    str(ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-10a.json")
)
# The answers of 2026-12-04 cover the supplier routes of that day (their price rows read
# 2026-11-30); the launch catalogue's routes of production-2026-12-08a (rows read
# 2026-12-07) are checked against the answers of 2026-12-07 below.
CATALOG = dataclasses.replace(
    PRODUCTION,
    routes=tuple(
        r for r in PRODUCTION.routes if r.price is None or "2026-11-30T" in r.price.row_id
    ),
)
ENTRY = {e["supplier_id"]: e for e in SUPPLIERS}
ANSWER = {
    "saygm": "saygm_models_2026-12-04.json",
    "engy": "engy_models_2026-12-04.json",
    "cheaperinference": "cheaperinference_models_zdr_2026-12-04.json",
}

# What each supplier showed for the catalog's models, picodollars per token (input,
# output), read by hand from the saved answers.
EXPECTED = {
    "saygm": {
        "gpt-6-luna": (51_500, 257_500),
        "gpt-6.1-terra": (515_000, 2_575_000),
        "gpt-6.1-sol": (1_030_000, 5_150_000),
        "gpt-6.2-sol": (937_300, 4_686_500),
        "gpt-6.2-astra": (3_419_600, 17_098_000),
        "claude-haiku-5-5": (51_500, 257_500),
        "claude-sonnet-5-5": (1_030_000, 5_150_000),
        "claude-opus-5-5": (2_060_000, 10_300_000),
        "deepseek-v4.1-flash-1017": (74_160, 296_640),
        "kimi-k3.1-pro": (1_030_000, 5_150_000),
    },
    "engy": {
        "deepseek-v4.1-flash-1017": (60_000, 240_000),
        "glm-5.3": (980_000, 3_080_000),
        "kimi-k3.1-pro": (240_000, 6_000_000),
    },
    "cheaperinference": {
        "gpt-6-luna": (75_000, 375_000),
        "gpt-6.1-terra": (750_000, 3_750_000),
        "gpt-6.1-sol": (1_500_000, 7_500_000),
        "gpt-6.2-sol": (1_500_000, 7_500_000),
        "gpt-6.2-astra": (6_158_519, 30_792_594),
        "gpt-4o-mini": (112_500, 450_000),
        "claude-haiku-5.5": (75_000, 375_000),
        "claude-sonnet-5.5": (1_667_337, 8_336_685),
        "claude-opus-5.5": (3_243_098, 16_215_490),
        "gemini-3.5-flash-lite": (225_000, 1_875_000),
        "gemini-4-hydrogen": (1_275_000, 6_375_000),
    },
}


# SayGM's highest current offer (price_range.route_ceiling) in the 2026-12-04 answer: the
# figure the public feed shows for its routes (shown_input / shown_output).
SHOWN_CEILING = {
    "gpt-6-luna": (86_520, 432_600),
    "gpt-6.1-terra": (875_500, 4_377_500),
    "gpt-6.1-sol": (1_751_000, 8_755_000),
    "gpt-6.2-sol": (1_751_000, 8_755_000),
    "gpt-6.2-astra": (7_004_000, 35_020_000),
    "claude-haiku-5-5": (51_500, 257_500),
    "claude-sonnet-5-5": (1_751_000, 8_755_000),
    "claude-opus-5-5": (3_502_000, 17_510_000),
    "deepseek-v4.1-flash-1017": (247_200, 988_800),
    "kimi-k3.1-pro": (1_854_000, 9_270_000),
}


def answer(sid: str) -> bytes:
    return (FIX / ANSWER[sid]).read_bytes()


@pytest.mark.parametrize("sid", sorted(ANSWER))
def test_the_production_source_reads_every_catalog_route_from_the_real_answer(sid):
    src = check_source(ENTRY[sid]["price_source"])
    got = parse_source(answer(sid), src)
    routes = [r for r in CATALOG.routes if r.supplier_id == sid]
    assert routes and {r.upstream_model for r in routes} == set(EXPECTED[sid])
    for r in routes:
        i, o, cached = got[r.upstream_model]
        assert (i, o) == EXPECTED[sid][r.upstream_model], r.route_id
        assert cached is None  # no cached rate is refreshed: no catalog row has one
        # Never above the maker's list price on the day it was read.
        retail = CATALOG.products[r.product_id].retail
        assert i <= retail.in_pico and o <= retail.out_pico, r.route_id


def test_saygms_refreshed_figure_is_its_floor_the_price_cheapest_routing_normally_buys():
    # pricing (basis cheapest_eligible_offer) is price_range.floor; the route ceiling is
    # what a call can cost at most when cheapest routing favours a dearer, healthier offer.
    doc = json.loads(answer("saygm"))
    for m in doc["data"]:
        if m["id"] not in EXPECTED["saygm"]:
            continue
        assert m["pricing"]["unit"] == "ndollars_per_mtok"
        assert m["pricing"]["basis"] == "cheapest_eligible_offer"
        assert m["pricing"]["dimensions"] == m["price_range"]["floor"]["dimensions"]
        ceiling = m["price_range"]["route_ceiling"]["dimensions"]["input_per_mtok_ndollars"]
        assert ceiling >= m["pricing"]["dimensions"]["input_per_mtok_ndollars"]


def test_cheaper_inferences_source_is_the_zero_retention_view():
    assert ENTRY["cheaperinference"]["price_source"]["url"].endswith("?zdr=true")
    for m in json.loads(answer("cheaperinference"))["data"]:
        assert m["pricing"]["zero_data_retention"] is True
        assert m["pricing"]["default_scope"]["zdr"] is True


def test_only_a_keyed_source_sends_the_key():
    assert ENTRY["cheaperinference"]["price_source"]["auth"] == "key"
    assert ENTRY["saygm"]["price_source"]["auth"] == "none"
    assert ENTRY["engy"]["price_source"]["auth"] == "none"


async def test_two_refreshes_of_the_real_answers_apply_rows_within_every_bound(tmp_path):
    # The whole job over the production catalog and suppliers file, the real answers
    # served by a fake transport: every price within the step, drift and list bounds is
    # applied on the second identical read; nothing is held.
    by_host = {
        "api.saygm.com": answer("saygm"),
        "api.engy.ai": answer("engy"),
        "api.cheaperinference.com": answer("cheaperinference"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        keyed = request.url.host == "api.cheaperinference.com"
        assert ("authorization" in request.headers) is keyed
        return httpx.Response(200, content=by_host[request.url.host])

    entries = [ENTRY[s] for s in ANSWER]
    targets = targets_for(CATALOG, entries, key_for=lambda e: lambda: "test-key")
    # One target per route, and a second for each SayGM route's shown figure.
    assert len(targets) == sum(len(v) for v in EXPECTED.values()) + len(SHOWN_CEILING)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        job = PriceRefresher(targets, str(tmp_path / "prices.json"), http, now=lambda: 1.0e9)
        await job.run_once()
        doc = await job.run_once()
    # Since 2026-12-05 DeepSeek's list is its off-peak price ($0.15): SayGM's highest offer
    # ($0.2472) is above it, so that shown figure is held, never shown above list.
    ds_shown = "saygm:deepseek/deepseek-v4.1-flash-1017" + SHOWN
    assert doc["problems"] == [
        f"A refreshed price for route {ds_shown} is held, not applied: its input rate is above "
        "the product's list price."
    ]
    for t in targets:
        entry = doc["routes"][t.route.route_id]
        if t.route.route_id == ds_shown:
            assert entry["held"] is not None
            continue
        shown = t.route.route_id.endswith(SHOWN)
        want = (SHOWN_CEILING if shown else EXPECTED[t.route.supplier_id])[t.route.upstream_model]
        assert entry["held"] is None and entry["confirmed_at"] == 1_000_000_000
        if entry["applied"] is None:  # the source showed the catalog row itself
            assert (t.route.price.in_pico, t.route.price.out_pico) == want
        else:
            assert (entry["applied"]["in_pico"], entry["applied"]["out_pico"]) == want


async def refresh_saygm(tmp_path, entry, *, passes=2, body=None, now=None):
    targets = targets_for(CATALOG, [entry])
    raw = body if body is not None else answer("saygm")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=raw))
    ) as http:
        job = PriceRefresher(
            targets, str(tmp_path / "prices.json"), http, now=now or (lambda: 1.0e9)
        )
        for _ in range(passes):
            doc = await job.run_once()
    return doc


async def test_saygms_ceiling_is_a_one_line_config_change_and_astra_is_held(tmp_path):
    # The owner's alternative (the operator runbook): estimate at SayGM's route ceiling, the
    # dearest offer cheapest routing may pick, instead of its floor. Same parser, same
    # bounds: on the 2026-12-04 answer every route applies except gpt-6.2-astra, whose
    # ceiling is 2.05x the catalog row (held until `fugal-gateway prices confirm`).
    entry = dict(ENTRY["saygm"])
    entry["price_source"] = {
        **entry["price_source"],
        "input": "price_range.route_ceiling.dimensions.input_per_mtok_ndollars",
        "output": "price_range.route_ceiling.dimensions.output_per_mtok_ndollars",
    }
    doc = await refresh_saygm(tmp_path, entry)
    routes = doc["routes"]
    assert "more than 2x in one step" in routes["saygm:openai/gpt-6.2-astra"]["held"]["reason"]
    assert routes["saygm:openai/gpt-6.2-sol"]["applied"]["in_pico"] == 1_751_000
    # DeepSeek's ceiling ($0.2472) is above its off-peak list ($0.15, 2026-12-05): held.
    ds = routes["saygm:deepseek/deepseek-v4.1-flash-1017"]["held"]
    assert "above the product's list price" in ds["reason"]
    assert routes["saygm:anthropic/claude-haiku-5.5"]["applied"] is None  # ceiling = floor
    held = sorted(r for r, e in routes.items() if e["held"])
    assert held == [
        "saygm:deepseek/deepseek-v4.1-flash-1017",
        "saygm:deepseek/deepseek-v4.1-flash-1017" + SHOWN,
        "saygm:openai/gpt-6.2-astra",
    ]


def test_the_ceiling_to_floor_ratios_the_docs_state():
    # docs/SUPPLIERS.md 4 and the operator runbook quote these from the 2026-12-04 answer.
    doc = json.loads(answer("saygm"))
    ratio = {}
    for m in doc["data"]:
        if m["id"] in EXPECTED["saygm"]:
            pr = m["price_range"]
            ratio[m["id"]] = round(
                pr["route_ceiling"]["dimensions"]["input_per_mtok_ndollars"]
                / pr["floor"]["dimensions"]["input_per_mtok_ndollars"],
                2,
            )
    assert ratio == {
        "claude-haiku-5-5": 1.0,
        "gpt-6-luna": 1.68,
        "gpt-6.1-terra": 1.7,
        "gpt-6.1-sol": 1.7,
        "claude-sonnet-5-5": 1.7,
        "claude-opus-5-5": 1.7,
        "kimi-k3.1-pro": 1.8,
        "gpt-6.2-sol": 1.87,
        "gpt-6.2-astra": 2.05,
        "deepseek-v4.1-flash-1017": 3.33,
    }


async def test_a_number_out_of_decimal_range_spoils_one_source_not_the_pass(tmp_path):
    # A huge number (1e999990) once raised decimal.Overflow out of the whole pass, before
    # the state was written. Now that source is a problem and the others are refreshed.
    bad = answer("engy").replace(b'"0.00000006"', b"1e999990", 1)  # x 10^12: Overflow
    assert bad != answer("engy")
    huge = answer("saygm").replace(b"51500000,", b"1e999990,", 1)  # in range, absurd
    by_host = {"api.saygm.com": huge, "api.engy.ai": bad}
    targets = targets_for(CATALOG, [ENTRY["saygm"], ENTRY["engy"]])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=by_host[r.url.host]))
    ) as http:
        job = PriceRefresher(targets, str(tmp_path / "prices.json"), http, now=lambda: 1.0e9)
        await job.run_once()
        doc = await job.run_once()
    assert json.loads((tmp_path / "prices.json").read_text())["routes"] == doc["routes"]
    for prefix in ("saygm:", "engy:"):
        spoiled = [
            e for r, e in doc["routes"].items() if r.startswith(prefix) and not r.endswith(SHOWN)
        ]
        assert spoiled and all("out of range" in e["source_error"] for e in spoiled)
    assert any("out of range" in p for p in doc["problems"])
    # A third, good source in the same pass is refreshed as usual.
    good = targets_for(CATALOG, [ENTRY["cheaperinference"]], key_for=lambda e: lambda: "k")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, content=answer("cheaperinference") if "cheaper" in r.url.host else bad
            )
        )
    ) as http:
        job = PriceRefresher([*good, *targets], str(tmp_path / "p2.json"), http, now=lambda: 1.0e9)
        doc = await job.run_once()
    ci = [e for r, e in doc["routes"].items() if r.startswith("cheaperinference:")]
    assert ci and all("source_error" not in e for e in ci)


async def test_a_price_that_never_settles_becomes_a_problem_after_the_stale_window(tmp_path):
    # A source alternating A, B, A, B never passes "two reads in a row": nothing is
    # applied and the refresh itself reports nothing. The serving side then reports the
    # route once its price has gone unconfirmed for longer than stale_after_s.
    from fugal_gateway.pricefeed import PriceBook

    raw = json.loads(answer("saygm"))

    def variant(k):
        d = json.loads(json.dumps(raw))
        for m in d["data"]:
            if m["id"] == "gpt-6-luna":
                m["pricing"]["dimensions"]["input_per_mtok_ndollars"] = 60_000_000 + k
        return json.dumps(d).encode()

    n = {"i": 0}

    def handler(request):
        n["i"] += 1
        return httpx.Response(200, content=variant(n["i"] % 2))

    targets = [
        t for t in targets_for(CATALOG, [ENTRY["saygm"]]) if t.route.upstream_model == "gpt-6-luna"
    ]
    clock = {"t": 1.0e9}
    path = str(tmp_path / "prices.json")
    book = PriceBook(path, CATALOG, now=lambda: clock["t"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        job = PriceRefresher(targets, path, http, now=lambda: clock["t"], stale_after_s=3600)
        for _ in range(5):
            doc = await job.run_once()
            clock["t"] += 600
        assert doc["problems"] == [] and book.problems() == []  # under an hour: quiet
        for _ in range(3):
            doc = await job.run_once()
            clock["t"] += 600
    entry = doc["routes"]["saygm:openai/gpt-6-luna"]
    assert entry["applied"] is None and entry.get("confirmed_at") is None
    assert doc["problems"] == []  # the refresh alone never says so
    (problem,) = book.problems()
    assert "saygm:openai/gpt-6-luna has not been confirmed by its source for over 60 min" in (
        problem
    )


async def test_a_stopped_refresh_is_a_problem_on_the_serving_side(tmp_path):
    from fugal_gateway.pricefeed import PriceBook

    clock = {"t": 1.0e9}
    targets = targets_for(CATALOG, [ENTRY["engy"]])
    path = str(tmp_path / "prices.json")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=answer("engy")))
    ) as http:
        job = PriceRefresher(targets, path, http, now=lambda: clock["t"], stale_after_s=3600)
        await job.run_once()
    book = PriceBook(path, CATALOG, now=lambda: clock["t"])
    assert book.problems() == []
    clock["t"] += 3601  # the control process stopped: the file is frozen
    problems = book.problems()
    assert any("has not written its file for over 60 minutes" in p for p in problems)
    assert len(problems) == 1 + len(targets)  # and every route's price is now unconfirmed


async def test_one_route_that_cannot_be_judged_never_stops_the_others(tmp_path, monkeypatch):
    targets = targets_for(CATALOG, [ENTRY["engy"]])
    real = PriceRefresher._judge

    def judge(self, t, entry, found, stamp, problems):
        if t.route.upstream_model == "glm-5.3":
            raise ArithmeticError("odd figures")
        return real(self, t, entry, found, stamp, problems)

    monkeypatch.setattr(PriceRefresher, "_judge", judge)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=answer("engy")))
    ) as http:
        job = PriceRefresher(targets, str(tmp_path / "p.json"), http, now=lambda: 1.0e9)
        doc = await job.run_once()
    glm = doc["routes"]["engy:z-ai/glm-5.3"]
    assert glm["source_error"] == "its price could not be judged (ArithmeticError)"
    assert any("engy:z-ai/glm-5.3 could not be refreshed" in p for p in doc["problems"])
    others = [e for r, e in doc["routes"].items() if r != "engy:z-ai/glm-5.3"]
    assert others and all(e["confirmed_at"] == 1_000_000_000 for e in others)


def test_saygms_shown_figure_is_its_highest_current_offer_and_its_order_row_its_floor():
    src = check_source(ENTRY["saygm"]["price_source"])
    assert src["input"] == "pricing.dimensions.input_per_mtok_ndollars"
    assert src["shown_input"] == "price_range.route_ceiling.dimensions.input_per_mtok_ndollars"
    shown = parse_source(answer("saygm"), shown_source(src))
    for r in CATALOG.routes:
        if r.supplier_id != "saygm":
            continue
        if r.product_id.startswith("deepseek/"):
            # No shown figure since 2026-12-05: SayGM's highest offer is above the off-peak
            # list price, and a shown price is never above list.
            assert r.route_id not in CATALOG.shown_prices
            continue
        row = CATALOG.shown_prices[r.route_id]
        assert (row.in_pico, row.out_pico) == SHOWN_CEILING[r.upstream_model], r.route_id
        assert shown[r.upstream_model][:2] == SHOWN_CEILING[r.upstream_model]
        assert r.price.row_id.startswith(f"est/saygm/{r.product_id}/floor-2026-11-30T")
    assert all(not sid.startswith(("cheaper", "engy")) for sid in CATALOG.shown_prices)


async def test_both_figures_are_held_by_the_same_rules(tmp_path):
    # A shown figure that jumps more than 2x, or goes above list, is held like an
    # ordering row; the ordering row is judged on its own.
    raw = json.loads(answer("saygm"))
    for m in raw["data"]:
        if m["id"] == "gpt-6-luna":
            m["price_range"]["route_ceiling"]["dimensions"]["input_per_mtok_ndollars"] = 99_000_000
        if m["id"] == "gpt-6.1-terra":  # above its $1.00 list
            m["price_range"]["route_ceiling"]["dimensions"]["input_per_mtok_ndollars"] = (
                1_100_000_000
            )
    body = json.dumps(raw).encode()
    doc = await refresh_saygm(tmp_path, ENTRY["saygm"], body=body)
    routes = doc["routes"]
    luna, terra = (
        routes["saygm:openai/gpt-6-luna#shown"],
        routes["saygm:openai/gpt-6.1-terra#shown"],
    )
    assert luna["applied"] is None and luna["held"] is None  # 99/86.52: inside 2x, pending
    assert "above the product's list price" in terra["held"]["reason"]
    assert routes["saygm:openai/gpt-6.1-terra"]["held"] is None  # its ordering row is fine
    for m in raw["data"]:
        if m["id"] == "gpt-6-luna":  # more than 2x in one step
            m["price_range"]["route_ceiling"]["dimensions"]["input_per_mtok_ndollars"] = 20_000_000
    doc = await refresh_saygm(tmp_path, ENTRY["saygm"], body=json.dumps(raw).encode())
    assert "more than 2x" in doc["routes"]["saygm:openai/gpt-6-luna#shown"]["held"]["reason"]


# ---- the launch catalogue (production-2026-12-08a) against the answers of 2026-12-07 ------
# SayGM's and Engy's keyless /v1/models, read 2026-12-07 18:48 UTC for the catalogue research
# (verbatim copies of an internal note*.json).
# Cheaper Inference's production source is keyed (/v1/models?zdr=true): its new rows were read
# from its public /markets page that day, so no saved answer of the source exists for them.
ANSWER_1207 = {
    "saygm": "saygm_models_2026-12-07.json",
    "engy": "engy_models_2026-12-07.json",
}
NEW_ROUTES = [
    r for r in PRODUCTION.routes if r.price is not None and "2026-12-07T1848Z" in r.price.row_id
]


@pytest.mark.parametrize("sid", sorted(ANSWER_1207))
def test_the_production_source_reads_every_new_route_from_the_answer_of_its_day(sid):
    src = check_source(ENTRY[sid]["price_source"])
    got = parse_source((FIX / ANSWER_1207[sid]).read_bytes(), src)
    routes = [r for r in NEW_ROUTES if r.supplier_id == sid]
    assert routes
    for r in routes:
        i, o, _ = got[r.upstream_model]
        # The catalog's estimate is exactly what the source gives (rounded up the same way).
        assert (r.price.in_pico, r.price.out_pico) == (i, o), r.route_id
        retail = PRODUCTION.products[r.product_id].retail
        assert i < retail.in_pico and o < retail.out_pico, r.route_id
    if sid == "saygm":
        shown = parse_source((FIX / ANSWER_1207[sid]).read_bytes(), shown_source(src))
        for r in routes:
            row = PRODUCTION.shown_prices[r.route_id]
            assert (row.in_pico, row.out_pico) == shown[r.upstream_model][:2], r.route_id


def test_cheaper_inference_has_no_saved_answer_for_its_new_routes():
    ci = [r for r in NEW_ROUTES if r.supplier_id == "cheaperinference"]
    assert len(ci) == 27
    known = set(EXPECTED["cheaperinference"])
    assert not {r.upstream_model for r in ci} & known
    assert all(r.route_id not in PRODUCTION.shown_prices for r in ci)
