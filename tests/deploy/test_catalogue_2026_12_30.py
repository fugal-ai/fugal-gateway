"""The 2026-12-30 catalogue step (``tools/catalog_2026_12_30.py``, 30a): the 16-model check
of the listings 29a skipped (SayGM's 14 ``-tee`` listings and two Venice listings), and
SayGM's Gemini models as miner ids under ``saygm_gemini`` (relay image 4). No network: the
SayGM list read 2026-12-29 ~21:57 UTC is saved under tests/fixtures/prices/."""

from __future__ import annotations

import json
import pathlib

from fugal_gateway.catalog import load_catalog
from fugal_gateway.catalog.prices import price_row_from_json
from fugal_gateway.control import load_model_ids, load_probe_plan
from fugal_gateway.registry.offers import upstream_model_for
from tools import catalog_2026_12_29 as STEP29
from tools import catalog_2026_12_30 as STEP
from tools.catalog_2026_12_13 import above_cap, pico_usd

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
FIX = ROOT / "tests" / "fixtures"
CATALOG_PATH = DEPLOY / "catalog.production.json"
IDS_PATH = DEPLOY / "miner-model-ids.production.json"
BEFORE = FIX / "deploy" / "catalog.production-2026-12-29a.json"
IDS_BEFORE = FIX / "deploy" / "miner-model-ids.production-2026-12-29a.json"
SAYGM = json.loads((FIX / "prices" / "saygm_models_2026-12-29b.json").read_text())["data"]
DOC = json.loads(CATALOG_PATH.read_text())


def test_the_step_regenerates_the_shipped_files_exactly():
    doc = STEP.step(json.loads(BEFORE.read_text()), SAYGM)
    assert json.dumps(doc, indent=1) + "\n" == CATALOG_PATH.read_text()
    ids = STEP.model_ids_step(json.loads(IDS_BEFORE.read_text()))
    assert json.dumps(ids, indent=1) + "\n" == IDS_PATH.read_text()
    assert load_catalog(CATALOG_PATH).version == STEP.VERSION == "production-2026-12-30a"


def test_everything_that_was_there_is_unchanged_and_one_product_is_added():
    before = json.loads(BEFORE.read_text())
    n, m = len(before["products"]), len(before["routes"])
    assert DOC["products"][:n] == before["products"]
    assert DOC["routes"][:m] == before["routes"]
    assert DOC["note"] == before["note"] + " " + STEP.NOTE
    assert [p["id"] for p in DOC["products"][n:]] == ["qwen/qwen3.5-27b"]
    assert [r["route_id"] for r in DOC["routes"][m:]] == ["saygm:qwen/qwen3.5-27b"]
    # GLM-5.1 waits for a passing probe
    assert set(STEP.PROBE_FAILED) == {"z-ai/glm-5.1"}
    assert "z-ai/glm-5.1" not in {p["id"] for p in DOC["products"]}


def test_the_sixteen_listings_are_each_decided_once():
    skipped29 = {k for k, why in STEP29.SKIP.items() if "-tee" in k[1] or "unsure" in why}
    assert len(skipped29) == 16
    added = {("saygm", STEP.NEW[pid][0]) for pid in STEP.NEW}
    assert skipped29 == set(STEP.NOT_ADDED) | added
    assert not set(STEP.NOT_ADDED) & added


def test_the_new_product_is_at_the_makers_official_row_and_its_route_below_it():
    catalog = load_catalog(CATALOG_PATH)
    p = next(x for x in DOC["products"] if x["id"] == "qwen/qwen3.5-27b")
    retail = price_row_from_json(p["retail"], where="retail")
    assert (retail.in_pico, retail.out_pico) == (pico_usd("0.3"), pico_usd("2.4"))
    assert retail.cached_in_pico is None and "prompt_caching" not in p
    route = next(r for r in DOC["routes"] if r["route_id"] == "saygm:qwen/qwen3.5-27b")
    assert route["upstream_model"] == "qwen3.5-27b-tee" and route["class"] == "marketplace"
    for key in ("price", "shown_price"):
        assert above_cap(price_row_from_json(route[key], where=key), retail) is None
    assert catalog.version == "production-2026-12-30a"


def test_saygm_gemini_miner_ids_name_sayGMs_gemini_models_of_sold_products():
    catalog = load_catalog(CATALOG_PATH)
    ids = load_model_ids(str(IDS_PATH))
    plan = load_probe_plan(str(DEPLOY / "relay-upstreams.image4.json"))
    assert plan.wire_for("saygm_gemini").wire == "gemini"
    listed = {m["id"]: m for m in SAYGM}
    products = {p["id"] for p in DOC["products"]}
    doc = json.loads(IDS_PATH.read_text())
    assert doc["saygm_gemini"] == STEP.SAYGM_GEMINI and len(doc["saygm_gemini"]) == 7
    for pid, mid in doc["saygm_gemini"].items():
        assert pid in products
        assert "generateContent" in listed[mid]["api_shapes"]
        assert upstream_model_for(catalog, "saygm_gemini", pid, ids) == mid
    assert upstream_model_for(catalog, "saygm", "qwen/qwen3.5-27b", ids) == "qwen3.5-27b-tee"
