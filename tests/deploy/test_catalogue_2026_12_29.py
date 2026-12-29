"""The 2026-12-29 catalogue step (``tools/catalog_2026_12_29.py``, 29a), checked on the files
as shipped: Muse Ember back through OpenRouter at its official row, DeepSeek V4 Flash at
Venice's list price, and every text model live on SayGM and Venice decided exactly once
(routed at or below retail, above an existing product's retail, or skipped with a reason).
No network: the lists of 2026-12-29 are saved under tests/fixtures/prices/."""

from __future__ import annotations

import copy
import json
import pathlib

import pytest

from fugal_gateway import board as B
from fugal_gateway import cli
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog import load_catalog
from fugal_gateway.catalog.prices import price_row_from_json
from fugal_gateway.control import load_model_ids
from fugal_gateway.registry.offers import upstream_model_for
from fugal_gateway.selection import HealthRegistry
from tools import catalog_2026_12_29 as STEP
from tools.catalog_2026_12_13 import above_cap, pico_usd

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
FIX = ROOT / "tests" / "fixtures"
CATALOG_PATH = FIX / "deploy" / "catalog.production-2026-12-29a.json"
IDS_PATH = FIX / "deploy" / "miner-model-ids.production-2026-12-29a.json"
BEFORE = FIX / "deploy" / "catalog.production-2026-12-23b.json"
IDS_BEFORE = FIX / "deploy" / "miner-model-ids.production-2026-12-23b.json"
A10 = json.loads((FIX / "deploy" / "catalog.production-2026-12-10a.json").read_text())
VENICE = json.loads((FIX / "prices" / "venice_models_2026-12-29.json").read_text())["data"]
SAYGM = json.loads((FIX / "prices" / "saygm_models_2026-12-29.json").read_text())["data"]
OPENROUTER = {
    pid: json.loads((ROOT / p).read_text()) for pid, p in STEP.OPENROUTER_FIXTURES.items()
}
DOC = json.loads(CATALOG_PATH.read_text())
ENTRIES = json.loads((DEPLOY / "suppliers.production.json").read_text())["suppliers"]
PROD = PricingConfig.from_env(
    {
        "FUGAL_PRICING_POLICY": "aggregator=market",
        "FUGAL_BILL_MARKUP_BP": "500",
        "FUGAL_BILL_MARKUP_BP_BY_CLASS": "miner=0",
    }
)
VBY = {m["id"]: m for m in VENICE}
SBY = {m["id"]: m for m in SAYGM}


def _before():
    return json.loads(BEFORE.read_text())


def _step(venice=VENICE, saygm=SAYGM, doc=None):
    return STEP.step(doc or _before(), venice, saygm, A10, OPENROUTER)


def _new_routes():
    return DOC["routes"][len(_before()["routes"]) :]


def test_the_step_regenerates_the_shipped_files_exactly():
    doc = _step()
    assert json.dumps(doc, indent=1) + "\n" == CATALOG_PATH.read_text()
    ids = STEP.model_ids_step(json.loads(IDS_BEFORE.read_text()), doc)
    assert json.dumps(ids, indent=1) + "\n" == IDS_PATH.read_text()
    assert load_catalog(CATALOG_PATH).version == STEP.VERSION == "production-2026-12-29a"
    assert _step() == doc  # deterministic


def test_everything_that_was_there_is_unchanged_and_in_place():
    before = _before()
    n, m = len(before["products"]), len(before["routes"])
    assert DOC["products"][:n] == before["products"]
    assert DOC["routes"][:m] == before["routes"]
    assert DOC["note"] == before["note"] + " " + STEP.NOTE
    # Counts (for the PR): 45 -> 119 products; 81 -> 170 routes (owner 2026-12-29: Venice's
    # unrestricted / abliterated models added, the obliterated Kimi copy held).
    assert (n, len(DOC["products"])) == (45, 119)
    assert (m, len(DOC["routes"])) == (81, 170)
    # official_rows lose exactly the two rows moved into products; the exceptions lose the
    # four router-menu ids that are products now.
    gone = {o["model"] for o in before["official_rows"]} - {
        o["model"] for o in DOC["official_rows"]
    }
    assert gone == {"meta/muse-ember", "xiaomi/mimo-v2.6-flash"}
    assert set(before["official_exceptions"]) - set(DOC["official_exceptions"]) == {
        "deepseek/deepseek-v4-flash",
        "openai/gpt-oss-120b",
        "qwen/qwen4-max",
        "google/gemma-4-31b-it",
    }
    assert set(DOC["official_exceptions"]) <= set(before["official_exceptions"])


# ---- the two named products -----------------------------------------------------------


def test_muse_ember_is_back_through_openrouter_at_its_official_row():
    pid = "meta/muse-ember"
    catalog = load_catalog(CATALOG_PATH)
    old_row = next(o for o in _before()["official_rows"] if o["model"] == pid)["retail"]
    product = next(p for p in DOC["products"] if p["id"] == pid)
    assert product["retail"] == old_row  # moved verbatim: Meta's row read 2026-12-07
    assert catalog.product(pid).retail.long_context.above_input_tokens == 200_000
    assert catalog.max_input_tokens[pid] == 200_000  # the 10a product's prompt cap
    (route,) = catalog.routes_for(pid)
    assert (route.route_id, route.cost_source.value, route.price) == (
        "openrouter:meta/muse-ember",
        "reported",
        None,
    )
    ids = json.loads(IDS_PATH.read_text())
    assert pid not in ids["venice"] and pid not in ids["saygm"]  # not on mechanism 1
    assert ids["openrouter"][pid] == pid


def test_deepseek_v4_flash_is_venices_weights_at_venices_list():
    pid = "deepseek/deepseek-v4-flash"
    catalog = load_catalog(CATALOG_PATH)
    retail = catalog.product(pid).retail
    assert retail.row_id == f"retail/{pid}/venice-list-2026-12-29"
    assert (retail.in_pico, retail.out_pico, retail.cached_in_pico) == (138_000, 275_000, 28_000)
    routes = {r.supplier_id: r for r in catalog.routes_for(pid)}
    assert set(routes) == {"venice", "openrouter"}
    assert routes["venice"].upstream_model == "deepseek-v4-flash" and routes["venice"].zdr
    assert routes["openrouter"].upstream_model == pid
    assert VBY["deepseek-v4-flash"]["model_spec"]["modelSource"].endswith(
        "deepseek-ai/DeepSeek-V4-Flash"
    )
    # SayGM's 0731 is another revision: never sent for this product.
    assert all(r.upstream_model != "deepseek-v4-flash-0731" for r in catalog.routes)
    assert pid not in catalog.official_exceptions
    ids = json.loads(IDS_PATH.read_text())
    assert ids["venice"][pid] == "deepseek-v4-flash" and pid not in ids["saygm"]
    note = next(p for p in DOC["products"] if p["id"] == pid)["context"]["note"]
    assert "Venice list price" in note


# ---- the sync -------------------------------------------------------------------------


def test_every_listed_model_is_decided_exactly_once():
    """The step stops on a listed model nobody decided, and on a decision for a model the
    lists no longer carry."""
    venice = copy.deepcopy(VENICE)
    extra = copy.deepcopy(VBY["hy4"])
    extra["id"] = "brand-new-model"
    with pytest.raises(AssertionError, match="listed but not decided"):
        _step(venice=venice + [extra])
    with pytest.raises(AssertionError, match="decided but not listed"):
        _step(saygm=[m for m in SAYGM if m["id"] != "gpt-5.4-nano"])


def test_venice_list_products_are_priced_at_the_saved_list_and_say_so():
    catalog = load_catalog(CATALOG_PATH)
    for pid in STEP.VENICE_LIST:
        vid = STEP.NEW[pid][0]
        pricing = VBY[vid]["model_spec"]["pricing"]
        r = catalog.product(pid).retail
        if pid in STEP.VENICE_HIGH:
            # The highest Venice list observed, above today's: never below cost on a swing.
            i, o, c, tag = STEP.VENICE_HIGH[pid]
            assert r.row_id == f"retail/{pid}/{tag}", pid
            assert (r.in_pico, r.out_pico, r.cached_in_pico) == tuple(map(pico_usd, (i, o, c)))
            assert r.in_pico >= pico_usd(pricing["input"]["usd"]), pid
            assert r.out_pico >= pico_usd(pricing["output"]["usd"]), pid
        else:
            assert r.row_id == f"retail/{pid}/venice-list-2026-12-29", pid
            assert r.in_pico == pico_usd(pricing["input"]["usd"]), pid
            assert r.out_pico == pico_usd(pricing["output"]["usd"]), pid
            cached = pricing.get("cache_input")
            want = None if cached is None else pico_usd(cached["usd"])
            assert r.cached_in_pico == want, pid
        assert (r.long_context is not None) == ("extended" in pricing), pid
        assert catalog.product(pid).prompt_caching is None, pid
        note = next(p for p in DOC["products"] if p["id"] == pid)["context"]["note"]
        assert "Venice list price" in note and "not a maker's official price" in note, pid
    # Fugal's own Venice route bills exactly the list: no margin, never above it.
    assert len(STEP.VENICE_LIST) == 51
    assert STEP.VENICE_HIGH == {}


def test_no_new_route_is_above_retail_at_any_request_size():
    catalog = load_catalog(CATALOG_PATH)
    for r in _new_routes():
        retail = catalog.product(r["product_id"]).retail
        if "price" in r:
            row = price_row_from_json(r["price"], where=r["route_id"])
            assert above_cap(row, retail) is None, r["route_id"]
        if "shown_price" in r:
            shown = price_row_from_json(r["shown_price"], where=r["route_id"])
            assert above_cap(shown, retail) is None, r["route_id"]
        if r["supplier_id"] == "venice":
            assert r["cost_source"] == "priced"
            private = VBY[r["upstream_model"]]["model_spec"]["privacy"] == "private"
            assert r.get("zdr_endpoints", False) is private, r["route_id"]
        else:
            assert r["cost_source"] == "reported", r["route_id"]


def test_the_official_rows_read_today_are_the_pages_figures():
    """Anthropic's and OpenAI's pricing pages read 2026-12-29T20:09Z (saved under the build
    folder's prices/official/)."""
    catalog = load_catalog(CATALOG_PATH)
    want = {
        # pid: (in, out, cached, write, write_1h) picodollars per token
        "anthropic/claude-opus-5.6": (4_000_000, 20_000_000, 200_000, 5_000_000, 8_000_000),
        "anthropic/claude-sonnet-5.6": (2_000_000, 10_000_000, 100_000, 2_500_000, 4_000_000),
        "anthropic/claude-fable-5": (10_000_000, 50_000_000, 1_000_000, 12_500_000, 20_000_000),
        "anthropic/claude-fable-5.1": (10_000_000, 50_000_000, 250_000, 12_500_000, 20_000_000),
        "anthropic/claude-opus-4.7": (5_000_000, 25_000_000, 500_000, 6_250_000, 10_000_000),
        "anthropic/claude-opus-4.6": (5_000_000, 25_000_000, 500_000, 6_250_000, 10_000_000),
        "openai/gpt-6.3-astra": (8_000_000, 40_000_000, 400_000, 10_000_000, None),
        "openai/gpt-6-astra": (10_000_000, 50_000_000, 1_000_000, 12_500_000, None),
        "openai/gpt-6-sol": (2_000_000, 10_000_000, 200_000, 2_500_000, None),
        "openai/gpt-5.2": (1_750_000, 14_000_000, 175_000, None, None),
        "openai/gpt-5.5-pro": (30_000_000, 180_000_000, None, None, None),
        "openai/gpt-5.4-nano": (200_000, 1_250_000, 20_000, None, None),
    }
    for pid, rates in want.items():
        r = catalog.product(pid).retail
        got = (r.in_pico, r.out_pico, r.cached_in_pico, r.cache_write_pico, r.cache_write_1h_pico)
        assert got == rates, pid
    lc = catalog.product("openai/gpt-6.3-astra").retail.long_context
    assert lc.above_input_tokens == 272_000
    assert (lc.rates.in_pico, lc.rates.out_pico, lc.rates.cached_in_pico) == (
        16_000_000,
        60_000_000,
        800_000,
    )


def test_existing_products_keep_their_retail_and_get_back_their_saygm_routes():
    before = load_catalog(BEFORE)
    catalog = load_catalog(CATALOG_PATH)
    for pid in before.products:
        assert catalog.products[pid].retail == before.products[pid].retail, pid
    for pid, mid in (
        ("anthropic/claude-haiku-5.5", "claude-haiku-5-5"),
        ("anthropic/claude-sonnet-5.5", "claude-sonnet-5-5"),
        ("anthropic/claude-fable-5.2", "claude-fable-5-2"),
    ):
        r = catalog.route(f"saygm:{pid}")
        assert r.upstream_model == mid and r.cost_source.value == "reported"
        assert upstream_model_for(catalog, "saygm", pid, load_model_ids(str(IDS_PATH))) == mid
    # Venice above an existing product's official row: no route, and the price not raised.
    for sup, mid in STEP.ABOVE_RETAIL:
        assert not any(r.supplier_id == sup and r.upstream_model == mid for r in catalog.routes)


def test_saygm_gemini_and_the_held_models_are_not_sold():
    sent = {(r["supplier_id"], r["upstream_model"]) for r in DOC["routes"]}
    for m in SAYGM:
        if m["id"].startswith("gemini"):
            assert ("saygm", m["id"]) not in sent, m["id"]
            assert "chat.completions" not in m["api_shapes"], m["id"]
    for mid in (
        "muse-wonder",
        "openai-gpt-62-sol-pro",
        "deepseek-v4-flash-0731",
        "obliteratus-kimi-k3-1-pro",  # owner 2026-12-29: licence grants no commercial use
    ):
        assert ("venice", mid) not in sent and ("venice", mid) in STEP.SKIP, mid
    # Owner decision 2026-12-29: Venice's unrestricted, obliterated and abliterated models
    # are sold, each under an id that says what it is (never the base model's).
    for mid, pid in (
        ("qwen-3-6-plus", "venice/qwen3.6-plus-unrestricted"),
        ("venice-uncensored-1-2", "venice/venice-uncensored-1.2"),
        ("venice-uncensored-role-play", "venice/venice-uncensored-role-play"),
        ("abliteration-abliterated-model-large-v2", "abliteration/abliterated-model-large-v2"),
    ):
        assert ("venice", mid) in sent and ("venice", mid) not in STEP.SKIP, mid
        assert any(r["route_id"] == f"venice:{pid}" for r in DOC["routes"]), pid
    assert ("saygm", "deepseek-v4-flash-0731") not in sent
    # Muse Wonder keeps its official row (the router's cap stays at Meta's price).
    assert "meta/muse-wonder" in {o["model"] for o in DOC["official_rows"]}


def test_a_failed_probe_takes_its_route_out_and_a_routeless_product_off_sale(monkeypatch):
    """PROBE_FAILED is empty in this build (the 2026-12-29 run was refused on every key);
    once a re-run fills it, the route goes, and a product with no route left is not sold."""
    assert STEP.PROBE_FAILED == {}
    monkeypatch.setattr(
        STEP,
        "PROBE_FAILED",
        {"venice:tencent/hy4": "FAIL", "saygm:anthropic/claude-haiku-5.5": "FAIL"},
    )
    doc = _step()
    assert "tencent/hy4" not in {p["id"] for p in doc["products"]}
    rids = {r["route_id"] for r in doc["routes"]}
    assert "venice:tencent/hy4" not in rids and "saygm:anthropic/claude-haiku-5.5" not in rids
    assert "venice:anthropic/claude-haiku-5.5" in rids  # an existing route is never removed


# ---- miners ---------------------------------------------------------------------------


def test_every_new_route_is_offerable_by_a_miner_with_the_same_model_id():
    catalog = load_catalog(CATALOG_PATH)
    ids = load_model_ids(str(IDS_PATH))
    before, now = json.loads(IDS_BEFORE.read_text()), json.loads(IDS_PATH.read_text())
    for provider, rows in before.items():  # nothing that was there changes
        assert {k: now[provider][k] for k in rows} == rows, provider
    for r in _new_routes():
        assert (
            upstream_model_for(catalog, r["supplier_id"], r["product_id"], ids)
            == (r["upstream_model"])
        ), r["route_id"]
    added = {r["product_id"] for r in _new_routes()}
    for provider in ("venice", "saygm"):
        site = {r["product_id"] for r in _new_routes() if r["supplier_id"] == provider}
        assert set(now[provider]) - set(before[provider]) == site, provider
    assert set(now["openrouter"]) - set(before["openrouter"]) == set(STEP.OPENROUTER)
    assert added >= set(STEP.NEW)


# ---- the public price list ------------------------------------------------------------


def _feed(tmp_path, catalog_path):
    catalog = load_catalog(catalog_path)
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    for e in ENTRIES:
        if e.get("enabled"):
            for name in {e.get("key_file"), e.get("key_env"), e["supplier_id"]} - {None}:
                f = secrets / str(name)
                f.write_text("sk-test-not-a-real-key\n")
                f.chmod(0o600)
    built = dict(cli.build_suppliers(catalog, ENTRIES, str(secrets), openrouter_key_env="K"))
    selector = cli.make_selector(built, cli.NoParity(), HealthRegistry(), PROD)
    boards = B.build_board(catalog, selector, PROD)
    return {m["id"]: m for m in B.price_feed(boards, catalog)}


def test_the_price_list_gains_the_new_products_and_list_prices_do_not_move(tmp_path):
    old = _feed(tmp_path, BEFORE)
    new = _feed(tmp_path, CATALOG_PATH)
    assert set(new) - set(old) == set(STEP.NEW)
    for pid, row in old.items():
        assert new[pid]["list"] == row["list"], pid
    row = new["deepseek/deepseek-v4-flash"]
    assert (row["list"]["in"], row["list"]["out"]) == (0.138, 0.275)
    assert {e["id"] for e in row["suppliers"]} == {"venice", "openrouter"}
