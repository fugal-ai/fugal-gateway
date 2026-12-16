"""The 2026-12-14b catalogue step (``tools/catalog_2026_12_14.py``), checked on its output,
saved as tests/fixtures/deploy/catalog.production-2026-12-14b.json (the input of the
2026-12-15a step, tests/deploy/test_catalogue_2026_12_15.py, which is what ships), with the
gateway's own loader: Gemini goes back on its OpenRouter routes (owner
decision 2026-12-14, "keep Gemini on OpenRouter and release"; the paid route probe of
2026-12-14 found SayGM rejects every Gemini request, 7 of 7). Nothing here reaches a network.
"""

from __future__ import annotations

import json
import pathlib

from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.types import CostSource, SupplierClass
from tools import catalog_2026_12_13 as STEP_13
from tools import catalog_2026_12_14 as STEP

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
FIX = ROOT / "tests" / "fixtures" / "deploy"
CATALOG_PATH = FIX / "catalog.production-2026-12-14b.json"
SUPPLIERS_PATH = DEPLOY / "suppliers.production.json"
BEFORE_14A = FIX / "catalog.production-2026-12-14a.json"
BEFORE_10A = FIX / "catalog.production-2026-12-10a.json"
CATALOG = load_catalog(CATALOG_PATH)
DOC = json.loads(CATALOG_PATH.read_text())
A14 = json.loads(BEFORE_14A.read_text())
A10 = json.loads(BEFORE_10A.read_text())


def test_the_step_regenerates_the_saved_14b_catalogue_exactly():
    doc = STEP.step(json.loads(BEFORE_14A.read_text()), json.loads(BEFORE_10A.read_text()))
    assert json.dumps(doc, indent=1) + "\n" == CATALOG_PATH.read_text()
    assert CATALOG.version == "production-2026-12-14b"


def test_the_seven_gemini_products_have_only_their_10a_openrouter_route():
    assert len(STEP.GEMINI) == 7
    old = {r["route_id"]: r for r in A10["routes"]}
    for pid in STEP.GEMINI:
        mine = [r for r in DOC["routes"] if r["product_id"] == pid]
        assert [r["route_id"] for r in mine] == [f"openrouter:{pid}"], pid
        # Byte-equal to what production serves today: the probe treats it as not new.
        assert json.dumps(mine[0]) == json.dumps(old[f"openrouter:{pid}"]), pid
        assert mine[0]["cost_source"] == "reported"
        assert pid in CATALOG.products
    assert not any(
        r["supplier_id"] == "saygm" and r["product_id"].startswith("google/gemini")
        for r in DOC["routes"]
    )


def test_suppliers_and_every_other_route_are_14as():
    assert {r.supplier_id for r in CATALOG.routes} == {"venice", "saygm", "openrouter"}
    # OpenRouter: the seven Gemini routes and nothing else (no zero-retention route).
    assert {r.route_id for r in CATALOG.routes if r.supplier_id == "openrouter"} == {
        f"openrouter:{p}" for p in STEP.GEMINI
    }
    rest = [r for r in DOC["routes"] if r["product_id"] not in STEP.GEMINI]
    rest_14a = [r for r in A14["routes"] if r["product_id"] not in STEP.GEMINI]
    assert rest == rest_14a
    assert len(DOC["routes"]) == len(A14["routes"]) == 59
    # Products, retail rows, official rows and exceptions are 14a's.
    for key in ("products", "official_rows", "official_exceptions", "schema"):
        assert DOC[key] == A14[key], key
    assert "google/gemma-4-26b-a4b-it" not in CATALOG.products
    assert not any(r.supplier_id == "cheaperinference" for r in CATALOG.routes)
    assert DOC["note"].startswith(A14["note"])


def test_every_route_is_at_or_below_retail_and_health_says_price_cap_true():
    from fugal_gateway.billing.pricing import PricingConfig, uncapped_routes

    for r in CATALOG.routes:
        if r.price is None:
            # The OpenRouter Gemini routes carry no row of their own (as in 10a): billed at
            # what OpenRouter reports, capped at retail.
            assert r.supplier_id == "openrouter" and r.cost_source is CostSource.REPORTED
            continue
        assert STEP_13.above_cap(r.price, CATALOG.products[r.product_id].retail) is None
    env = {}
    for line in (DEPLOY / "env" / "pricing.market-2026-11-28.env").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip()
    pricing = PricingConfig.from_env(env)
    assert uncapped_routes(CATALOG.routes, CATALOG.products, pricing) == []


def test_the_suppliers_file_needs_no_openrouter_entry(tmp_path):
    """OpenRouter is built in, keyed from the environment: the shipped suppliers file (only
    Venice and SayGM switched on) serves 14b unchanged, the Gemini routes on OpenRouter."""
    from fugal_gateway import cli
    from fugal_gateway.supplier_config import read_doc
    from tests.deploy.test_saygm_supply import write_key

    entries = json.loads(SUPPLIERS_PATH.read_text())["suppliers"]
    assert "openrouter" not in {e["supplier_id"] for e in entries}
    assert {e["supplier_id"] for e in entries if e["enabled"]} == {"venice", "saygm"}
    secrets = tmp_path / "secrets"
    for sid in ("venice", "saygm"):
        write_key(secrets, sid)
    doc = read_doc(str(SUPPLIERS_PATH), secrets_dir=str(secrets))
    suppliers = cli.build_suppliers(
        CATALOG, list(doc.entries), doc.secrets_dir, openrouter_key_env="K"
    )
    assert set(suppliers) == {"openrouter", "venice", "saygm"}
    named = {r.product_id for r in suppliers["openrouter"].routes() if not r.pinned}
    assert named == set(STEP.GEMINI)
    assert suppliers["openrouter"].cls is SupplierClass.AGGREGATOR
    assert suppliers["openrouter"].cost_source is CostSource.REPORTED
    assert not any(r.product_id.startswith("google/") for r in suppliers["saygm"].routes())
