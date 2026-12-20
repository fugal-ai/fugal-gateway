"""The 2026-12-13 catalogue step (production-2026-12-14a) and the suppliers file that serves
it: the site resells Venice and SayGM only (owner decisions 2026-12-13,
an internal note, as amended 2026-12-14:
never above the official price). Checked on the step's output, saved as
tests/fixtures/deploy/catalog.production-2026-12-14a.json (the input of the 2026-12-14b step,
tests/deploy/test_catalogue_2026_12_14.py, which is what ships), and on the suppliers file as
shipped, with the gateway's own loader. Nothing here reaches a network.

- Retail is the maker's official row on every rate, unchanged from 10a (the cap).
- Every product has a route for each of Venice and SayGM that carries it at or below retail
  on every rate and request size, and no other supplier's route; a route above it is left
  out.
- Products with no such route, and products neither supplier carries, are off sale; those
  the router menu names keep their row in ``official_rows`` (or an exception).
"""

from __future__ import annotations

import dataclasses
import json
import pathlib

import pytest

from fugal_gateway.catalog import load_catalog
from fugal_gateway.catalog.prices import price_row_from_json, price_row_to_json
from fugal_gateway.catalog.products import above_retail
from fugal_gateway.contracts.money import LongContext, PriceRow
from fugal_gateway.contracts.types import ProductKind
from tools import catalog_2026_12_13 as STEP

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
FIX = ROOT / "tests" / "fixtures"
CATALOG_PATH = FIX / "deploy" / "catalog.production-2026-12-14a.json"
SUPPLIERS_PATH = DEPLOY / "suppliers.production.json"
BEFORE = FIX / "deploy" / "catalog.production-2026-12-10a.json"
VENICE = json.loads((FIX / "prices" / "venice_models_2026-12-13_subset.json").read_text())["data"]
SAYGM = json.loads((FIX / "prices" / "saygm_models_2026-12-13_subset.json").read_text())["data"]
CATALOG = load_catalog(CATALOG_PATH)
DOC_ROUTES = {r["route_id"]: r for r in json.loads(CATALOG_PATH.read_text())["routes"]}
VBY = {m["id"]: m for m in VENICE}
SBY = {m["id"]: m for m in SAYGM}


# The 8 OpenAI models SayGM lists with a single cache-write rate (``cache_write``): the step
# as first written read only the 5-minute key and gave their rows no write rate (fixed
# 2026-12-19, ``STEP.saygm_write_rates``; the shipped rows are corrected by
# tools/catalog_2026_12_19_saygm_writes.py).
SINGLE_WRITE = (
    "openai/gpt-6-luna",
    "openai/gpt-6.1-terra",
    "openai/gpt-6.1-sol",
    "openai/gpt-6.2-sol",
    "openai/gpt-6.2-astra",
    "openai/gpt-5.6-sol",
    "openai/gpt-5.6-terra",
    "openai/gpt-5.6-luna",
)


def test_the_step_regenerates_the_saved_14a_catalogue_but_for_the_fixed_write_rates():
    """The saved 14a is what shipped. The step regenerates it exactly, except that since
    the 2026-12-19 fix the SayGM rows of ``SINGLE_WRITE`` (ordering and shown rows) carry
    SayGM's write rate; with that one rate taken out again, the rows are byte for byte the
    saved ones (row id and hash included)."""
    doc = STEP.step(json.loads(BEFORE.read_text()), VENICE, SAYGM)
    saved = json.loads(CATALOG_PATH.read_text())
    assert {k: v for k, v in doc.items() if k != "routes"} == {
        k: v for k, v in saved.items() if k != "routes"
    }
    assert [r["route_id"] for r in doc["routes"]] == [r["route_id"] for r in saved["routes"]]
    fixed = set()
    for new, old in zip(doc["routes"], saved["routes"], strict=True):
        if new == old:
            continue
        assert new["supplier_id"] == "saygm" and new["product_id"] in SINGLE_WRITE, new
        for key in ("price", "shown_price"):
            row = price_row_from_json(new[key], where=new["route_id"])
            assert row.cache_write_pico == -(-row.in_pico * 5 // 4)  # 1.25 x input, rounded up
            assert row.cache_write_1h_pico is None
            back = dataclasses.replace(row, cache_write_pico=None)
            assert price_row_to_json(back) == old[key], (new["route_id"], key)
            fixed.add((new["product_id"], key))
        assert {k: v for k, v in new.items() if k not in ("price", "shown_price")} == {
            k: v for k, v in old.items() if k not in ("price", "shown_price")
        }
    assert fixed == {(p, k) for p in SINGLE_WRITE for k in ("price", "shown_price")}


def test_saygm_rows_carry_every_write_rate_saygm_publishes():
    """The generator's SayGM rows state the base-tier write rate SayGM publishes: its
    5-minute write where it lists one (Anthropic, with the 1-hour write), else its only
    write rate (OpenAI); a model SayGM lists no write rate for has none."""
    doc = STEP.step(json.loads(BEFORE.read_text()), VENICE, SAYGM)
    seen = {"5m": 0, "single": 0, "none": 0}
    for r in doc["routes"]:
        if r["supplier_id"] != "saygm":
            continue
        m = SBY[r["upstream_model"]]
        blocks = [("price", m["pricing"]["dimensions"])]
        if "shown_price" in r:
            blocks.append(("shown_price", m["price_range"]["route_ceiling"]["dimensions"]))
        for key, dims in blocks:
            row = price_row_from_json(r[key], where=r["route_id"])
            five = dims.get("cache_write_5m_per_mtok_ndollars")
            single = dims.get("cache_write_per_mtok_ndollars")
            hour = dims.get("cache_write_1h_per_mtok_ndollars")
            if five is not None:
                assert row.cache_write_pico == STEP.pico_ndollars(five), r["route_id"]
                seen["5m"] += 1
            elif single is not None:
                assert row.cache_write_pico == STEP.pico_ndollars(single), r["route_id"]
                seen["single"] += 1
            else:
                assert row.cache_write_pico is None, r["route_id"]
                seen["none"] += 1
            want_hour = None if hour is None else STEP.pico_ndollars(hour)
            assert row.cache_write_1h_pico == want_hour, r["route_id"]
    assert seen["5m"] and seen["single"] and seen["none"], seen


def test_saygm_write_rates_prefers_the_5_minute_write_and_falls_back_to_the_only_one():
    nd = 1_000_000_000  # $1 per million tokens, SayGM's unit
    assert STEP.saygm_write_rates({}) == (None, None)
    assert STEP.saygm_write_rates({"cache_write_per_mtok_ndollars": nd}) == (1_000_000, None)
    both = {
        "cache_write_5m_per_mtok_ndollars": 2 * nd,
        "cache_write_per_mtok_ndollars": nd,
        "cache_write_1h_per_mtok_ndollars": 3 * nd,
    }
    assert STEP.saygm_write_rates(both) == (2_000_000, 3_000_000)
    lc = {"long_context_cache_write_per_mtok_ndollars": nd}
    assert STEP.saygm_write_rates(lc) == (None, None)
    assert STEP.saygm_write_rates(lc, "long_context_") == (1_000_000, None)


def test_counts_and_suppliers():
    named = [p for p in CATALOG.products.values() if p.kind is ProductKind.MODEL]
    assert CATALOG.version == "production-2026-12-14a"
    assert len(STEP.MAP) == 46 and len(STEP.ABOVE_OFFICIAL_ONLY) == 9
    assert len(named) == len(STEP.MAP) - len(STEP.ABOVE_OFFICIAL_ONLY) == 37
    assert {r.supplier_id for r in CATALOG.routes} == {"venice", "saygm"}
    venice = [r for r in CATALOG.routes if r.supplier_id == "venice"]
    saygm = [r for r in CATALOG.routes if r.supplier_id == "saygm"]
    assert sum(1 for v, _ in STEP.MAP.values() if v) == 44
    assert len(venice) == 44 - len(STEP.VENICE_ABOVE_OFFICIAL) == 25
    assert len(saygm) == sum(1 for _, s in STEP.MAP.values() if s) == 34


def test_every_product_has_each_supplier_that_carries_it_and_nothing_else():
    by_product: dict[str, set[tuple[str, str]]] = {}
    for r in CATALOG.routes:
        by_product.setdefault(r.product_id, set()).add((r.supplier_id, r.upstream_model))
    for pid, (vid, sid) in STEP.MAP.items():
        want = {("venice", vid)} if vid and pid not in STEP.VENICE_ABOVE_OFFICIAL else set()
        want |= {("saygm", sid)} if sid else set()
        assert by_product.get(pid, set()) == want, pid
        assert (pid in CATALOG.products) is bool(want), pid
        if vid:
            assert vid in VBY, vid
        if sid:
            assert sid in SBY, sid


def test_removed_products_are_off_sale_and_menu_ones_keep_an_official_row():
    for pid in (*STEP.REMOVED, *STEP.ABOVE_OFFICIAL_ONLY):
        assert pid not in CATALOG.products
        assert not any(r.product_id == pid for r in CATALOG.routes)
    assert set(STEP.ROUTER_ONLY) <= set(CATALOG.official_rows)
    assert set(STEP.ROUTER_EXCEPTIONS) <= set(CATALOG.official_exceptions)
    # The 2026-12-14 ones: only Venice carried them, above the maker's price.
    assert set(STEP.ABOVE_OFFICIAL_ONLY) <= set(STEP.VENICE_ABOVE_OFFICIAL)
    assert all(STEP.MAP[p][1] is None for p in STEP.ABOVE_OFFICIAL_ONLY)
    before = {p["id"]: p.get("retail") for p in json.loads(BEFORE.read_text())["products"]}
    doc = json.loads(CATALOG_PATH.read_text())
    rows = {o["model"]: o.get("retail") for o in doc["official_rows"]}
    assert rows["meta/muse-wonder"] == before["meta/muse-wonder"]


def test_retail_is_the_makers_row_and_every_route_is_at_or_below_it():
    before = json.loads(BEFORE.read_text())
    official_before = {p["id"]: p["retail"] for p in before["products"] if p["kind"] == "model"}
    doc = json.loads(CATALOG_PATH.read_text())
    assert not any("official" in p for p in doc["products"])
    assert "max-official" not in CATALOG_PATH.read_text()
    for pid, product in CATALOG.products.items():
        if product.kind is not ProductKind.MODEL:
            continue
        # Unchanged from 10a: the same row, under the same id and hash.
        assert product.retail == price_row_from_json(official_before[pid], where=pid), pid
        assert not hasattr(product, "official")
    for r in CATALOG.routes:
        retail = CATALOG.products[r.product_id].retail
        assert STEP.above_cap(r.price, retail) is None, r.route_id
        shown = DOC_ROUTES[r.route_id].get("shown_price")
        if shown is not None:
            assert STEP.above_cap(price_row_from_json(shown, where=r.route_id), retail) is None
    # Venice's dearer list (read 2026-12-13): every Gemini it sells, Gemma 4, both Grok
    # models, the DeepSeek, GLM, Kimi, Qwen, MiniMax and Muse models it prices above the
    # maker. Their Venice routes are left out.
    dropped = set()
    for pid, (vid, _) in STEP.MAP.items():
        if vid is None:
            continue
        official = price_row_from_json(official_before[pid], where=pid)
        if STEP.above_cap(STEP.venice_row(pid, VBY[vid]["model_spec"]), official):
            dropped.add(pid)
            assert f"venice:{pid}" not in DOC_ROUTES
        else:
            assert f"venice:{pid}" in DOC_ROUTES
    assert dropped == set(STEP.VENICE_ABOVE_OFFICIAL) and len(dropped) == 19
    # Claude and GPT: Venice's list equals the maker's, so Venice serves them.
    for pid in ("anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5", "openai/gpt-6.2-sol"):
        assert f"venice:{pid}" in DOC_ROUTES


def test_saygm_keeps_a_route_whose_ceiling_is_above_list_but_shows_its_floor():
    """DeepSeek v4.1 Flash: SayGM's floor is under DeepSeek's price, its highest current
    offer is above it. The route stays (ordered by the floor; the bill is capped at retail)
    and carries no shown row (the loader refuses one above retail)."""
    r = DOC_ROUTES["saygm:deepseek/deepseek-v4.1-flash-1017"]
    assert "shown_price" not in r
    saygm = [r for r in DOC_ROUTES.values() if r["supplier_id"] == "saygm"]
    assert sum("shown_price" not in r for r in saygm) == 1


def test_a_long_context_product_keeps_its_prompt_limit_at_or_above_the_tier():
    for pid, limit in CATALOG.max_input_tokens.items():
        lc = CATALOG.products[pid].retail.long_context
        assert lc is not None and lc.above_input_tokens <= limit, pid


def test_venice_private_routes_are_zero_retention_and_anonymized_never():
    for r in CATALOG.routes:
        if r.supplier_id != "venice":
            continue
        privacy = VBY[r.upstream_model]["model_spec"]["privacy"]
        assert privacy in ("private", "anonymized")
        assert bool(DOC_ROUTES[r.route_id].get("zdr_endpoints")) is (privacy == "private")
    # Every Claude, GPT and Gemini model Venice sells is passed on to its maker.
    for r in CATALOG.routes:
        maker = r.product_id.split("/")[0]
        if r.supplier_id == "venice" and (
            maker in ("anthropic", "openai") or r.product_id.startswith("google/gemini")
        ):
            assert "zdr_endpoints" not in DOC_ROUTES[r.route_id], r.route_id


def test_venice_routes_carry_every_rate_venice_lists():
    for r in CATALOG.routes:
        if r.supplier_id != "venice":
            continue
        pr = VBY[r.upstream_model]["model_spec"]["pricing"]
        assert r.cost_source.value == "priced"
        assert r.price.in_pico == STEP.pico_usd(pr["input"]["usd"]), r.route_id
        assert r.price.out_pico == STEP.pico_usd(pr["output"]["usd"]), r.route_id
        if "cache_input" in pr:
            assert r.price.cached_in_pico == STEP.pico_usd(pr["cache_input"]["usd"]), r.route_id
        if "cache_write" in pr:
            assert r.price.cache_write_pico == STEP.pico_usd(pr["cache_write"]["usd"])
        if "extended" in pr:
            lc = r.price.long_context
            assert lc.above_input_tokens == pr["extended"]["context_token_threshold"]


def test_saygm_routes_are_reported_ordered_by_floor_and_shown_at_their_ceiling():
    for r in CATALOG.routes:
        if r.supplier_id != "saygm":
            continue
        m = SBY[r.upstream_model]
        floor = m["pricing"]["dimensions"]
        ceiling = m["price_range"]["route_ceiling"]["dimensions"]
        assert r.cost_source.value == "reported"
        assert r.price.in_pico == STEP.pico_ndollars(floor["input_per_mtok_ndollars"])
        assert r.price.out_pico == STEP.pico_ndollars(floor["output_per_mtok_ndollars"])
        if "shown_price" not in DOC_ROUTES[r.route_id]:  # its ceiling is above list
            ceiling_row = STEP._dims_row("c", ceiling)
            assert STEP.above_cap(ceiling_row, CATALOG.products[r.product_id].retail)
            continue
        shown = price_row_from_json(DOC_ROUTES[r.route_id]["shown_price"], where=r.route_id)
        assert shown.in_pico == STEP.pico_ndollars(ceiling["input_per_mtok_ndollars"])
        assert shown.in_pico >= r.price.in_pico
        assert above_retail(shown, CATALOG.products[r.product_id].retail) is None


def test_only_venice_and_saygm_are_switched_on():
    entries = json.loads(SUPPLIERS_PATH.read_text())["suppliers"]
    assert {e["supplier_id"] for e in entries if e["enabled"]} == {"venice", "saygm"}


def _row(i: int, o: int, cached: int | None = None, lc: LongContext | None = None) -> PriceRow:
    return PriceRow(in_pico=i, out_pico=o, cached_in_pico=cached, row_id="t", long_context=lc)


@pytest.mark.parametrize(
    ("route", "cap", "want"),
    [
        (_row(100, 500, 10), _row(100, 500, 10), None),
        (_row(90, 400, 10), _row(100, 500, 10), None),
        (_row(100, 600, 10), _row(100, 500, 10), "output"),
        # No cached rate on the cap: cache reads bill at its input rate.
        (_row(90, 400, 20), _row(100, 500), None),
        # A route with no cached rate of its own is not compared on it (``above_retail``).
        (_row(100, 500, None), _row(100, 500, 10), None),
        # The route's long-context tier above the cap's base rates.
        (
            _row(100, 500, 10, LongContext(800, _row(150, 500, 10))),
            _row(100, 500, 10),
            "input (above 800 input tokens)",
        ),
        # The cap's tier starts later than the route's: between the two, base vs tier.
        (
            _row(100, 500, 10, LongContext(800, _row(200, 1000, 20))),
            _row(100, 500, 10, LongContext(1000, _row(200, 1000, 20))),
            "input (above 800 input tokens)",
        ),
        (
            _row(100, 500, 10, LongContext(1000, _row(200, 1000, 20))),
            _row(100, 500, 10, LongContext(800, _row(200, 1000, 20))),
            None,
        ),
    ],
)
def test_above_cap_checks_every_rate_at_every_request_size(route, cap, want):
    assert STEP.above_cap(route, cap) == want


def test_with_both_key_files_the_gateway_builds_venice_saygm_and_the_routers_openrouter(
    tmp_path,
):
    from fugal_gateway import cli
    from fugal_gateway.contracts.types import CostSource, SupplierClass
    from fugal_gateway.supplier_config import read_doc
    from tests.deploy.test_saygm_supply import write_key

    secrets = tmp_path / "secrets"
    for sid in ("venice", "saygm", "engy", "chutes", "cheaperinference"):
        write_key(secrets, sid)  # keys left on a box from before stay unused
    doc = read_doc(str(SUPPLIERS_PATH), secrets_dir=str(secrets))
    states: list = []
    suppliers = cli.build_suppliers(
        CATALOG, list(doc.entries), doc.secrets_dir, openrouter_key_env="K", states=states
    )
    # OpenRouter stays built in for the router's pinned call only: it has no named route.
    assert set(suppliers) == {"openrouter", "venice", "saygm"}
    assert suppliers["openrouter"].routes() == [] or all(
        r.pinned for r in suppliers["openrouter"].routes()
    )
    by = {s.supplier_id: s for s in states}
    for sid in ("engy", "chutes", "cheaperinference"):
        assert not by[sid].enabled, sid
    assert suppliers["saygm"].cls is SupplierClass.MARKETPLACE
    assert suppliers["saygm"].cost_source is CostSource.REPORTED
    assert {r.product_id for r in suppliers["venice"].routes()} == {
        p for p, (v, _) in STEP.MAP.items() if v and p not in STEP.VENICE_ABOVE_OFFICIAL
    }
    assert {r.product_id for r in suppliers["saygm"].routes()} == {
        p for p, (_, s) in STEP.MAP.items() if s
    }


def test_the_loader_refuses_a_product_official_row_now_that_retail_is_the_cap():
    """2026-12-14: the optional ``official`` row of 2026-12-13 (retail above the maker's
    row) is gone; a catalog that still carries one does not load."""
    from fugal_gateway.catalog import CatalogError, parse_catalog
    from fugal_gateway.catalog.prices import make_price_row, price_row_to_json

    doc = json.loads(CATALOG_PATH.read_text())
    i = next(n for n, p in enumerate(doc["products"]) if p["id"] == "google/gemini-4-carbon")
    bad = json.loads(json.dumps(doc))
    bad["products"][i]["official"] = price_row_to_json(
        make_price_row("official/old", 4_000_000, 20_000_000, 400_000)
    )
    with pytest.raises(CatalogError):
        parse_catalog(bad)


def test_under_the_market_policy_health_says_price_cap_true_and_it_is():
    """``/health`` ``price_cap`` (``serve``: no route bills under cost x margin) is true with
    the production pricing file, and true in fact: every retail row is the maker's (above)
    and no route or shown price is above it."""
    from fugal_gateway.billing.pricing import PricingConfig, uncapped_routes

    env = {}
    for line in (DEPLOY / "env" / "pricing.market-2026-11-28.env").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip()
    pricing = PricingConfig.from_env(env)
    assert uncapped_routes(CATALOG.routes, CATALOG.products, pricing) == []
    for r in CATALOG.routes:
        assert STEP.above_cap(r.price, CATALOG.products[r.product_id].retail) is None
