"""The 2026-12-15a catalogue step (``tools/catalog_2026_12_15.py``), checked on the file as
shipped with the gateway's own loader: Grok goes back on sale through its OpenRouter routes
at xAI's official price (owner decision 2026-12-15, "put Grok on sale through OpenRouter at
the official price, like Gemini in 14b"). Nothing here reaches a network: OpenRouter's public
list, read 2026-12-15, is the saved subset under tests/fixtures/prices/.
"""

from __future__ import annotations

import json
import pathlib
from decimal import Decimal

from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.types import CostSource, SupplierClass
from tools import catalog_2026_12_13 as STEP_13
from tools import catalog_2026_12_15 as STEP

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
FIX = ROOT / "tests" / "fixtures"
# Its output, saved: the input of the 2026-12-15b E2EE step
# (tests/deploy/test_catalogue_2026_12_15_e2ee.py), which is what ships.
CATALOG_PATH = FIX / "deploy" / "catalog.production-2026-12-15a.json"
SUPPLIERS_PATH = DEPLOY / "suppliers.production.json"
BEFORE_14B = FIX / "deploy" / "catalog.production-2026-12-14b.json"
BEFORE_10A = FIX / "deploy" / "catalog.production-2026-12-10a.json"
OPENROUTER = FIX / "prices" / "openrouter_models_2026-12-15_xai_subset.json"
CATALOG = load_catalog(CATALOG_PATH)
DOC = json.loads(CATALOG_PATH.read_text())
B14 = json.loads(BEFORE_14B.read_text())
A10 = json.loads(BEFORE_10A.read_text())
GROK_ROUTES = {f"openrouter:{p}" for p in STEP.GROK}


def test_the_step_regenerates_the_saved_15a_catalogue_exactly():
    doc = STEP.step(json.loads(BEFORE_14B.read_text()), json.loads(BEFORE_10A.read_text()))
    assert json.dumps(doc, indent=1) + "\n" == CATALOG_PATH.read_text()
    assert CATALOG.version == "production-2026-12-15a"
    # Deterministic: the same inputs give the same bytes.
    again = STEP.step(json.loads(BEFORE_14B.read_text()), json.loads(BEFORE_10A.read_text()))
    assert json.dumps(again, indent=1) == json.dumps(doc, indent=1)


def test_the_two_grok_products_are_10as_entries_with_only_their_10a_openrouter_route():
    assert STEP.GROK == ("x-ai/grok-4.7", "x-ai/grok-4.3")
    old_p = {p["id"]: p for p in A10["products"]}
    old_r = {r["route_id"]: r for r in A10["routes"]}
    for pid in STEP.GROK:
        mine = [p for p in DOC["products"] if p["id"] == pid]
        assert len(mine) == 1 and json.dumps(mine[0]) == json.dumps(old_p[pid]), pid
        routes = [r for r in DOC["routes"] if r["product_id"] == pid]
        assert [r["route_id"] for r in routes] == [f"openrouter:{pid}"], pid
        # Byte-equal to the route production served until 14a: same route id.
        assert json.dumps(routes[0]) == json.dumps(old_r[f"openrouter:{pid}"]), pid
        assert routes[0]["cost_source"] == "reported"
        assert "price" not in routes[0] and "shown_price" not in routes[0]
        assert pid in CATALOG.products
    # The 10a zero-retention route stays out.
    assert "openrouter:zdr:x-ai/grok-4.7" in old_r
    assert not any(r.zdr_request for r in CATALOG.routes if r.product_id in STEP.GROK)


def test_retail_is_xais_official_row_and_openrouter_lists_exactly_it():
    """Retail is xAI's own row (the cap), and OpenRouter's public list of 2026-12-15 charges
    exactly that on every rate it states, long context (from 200,000 prompt tokens) included:
    the official price, no markup."""
    listed = {m["id"]: m["pricing"] for m in json.loads(OPENROUTER.read_text())["data"]}
    assert set(listed) == set(STEP.GROK)

    def pico(usd_per_token: str) -> int:
        v = Decimal(usd_per_token) * Decimal(10**12)
        assert v == v.to_integral_value()
        return int(v)

    for pid in STEP.GROK:
        retail = CATALOG.products[pid].retail
        assert retail.row_id.startswith(f"retail/{pid}/xai-pricing-"), retail.row_id
        pr = listed[pid]
        (over,) = pr["overrides"]
        lc = retail.long_context
        assert lc is not None and lc.above_input_tokens + 1 == over["min_prompt_tokens"]
        for n, rates in ((0, pr), (over["min_prompt_tokens"], over)):
            row = retail.for_input(n)
            assert (row.in_pico, row.out_pico, row.cached_in_pico) == (
                pico(rates["prompt"]),
                pico(rates["completion"]),
                pico(rates["input_cache_read"]),
            ), (pid, n)


def test_every_other_product_and_route_is_14bs():
    assert len(DOC["routes"]) == len(B14["routes"]) + 2 == 61
    assert len(DOC["products"]) == len(B14["products"]) + 2
    assert [r for r in DOC["routes"] if r["route_id"] not in GROK_ROUTES] == B14["routes"]
    assert [p for p in DOC["products"] if p["id"] not in STEP.GROK] == B14["products"]
    for key in ("official_rows", "official_exceptions", "schema"):
        assert DOC[key] == B14[key], key
    assert {r.supplier_id for r in CATALOG.routes} == {"venice", "saygm", "openrouter"}
    # OpenRouter: the seven 14b Gemini routes plus the two Grok routes, nothing else.
    gemini = {r["route_id"] for r in B14["routes"] if r["supplier_id"] == "openrouter"}
    assert len(gemini) == 7
    assert {r.route_id for r in CATALOG.routes if r.supplier_id == "openrouter"} == (
        gemini | GROK_ROUTES
    )
    assert DOC["note"].startswith(B14["note"])


def test_every_route_is_at_or_below_retail_and_health_says_price_cap_true():
    from fugal_gateway.billing.pricing import PricingConfig, uncapped_routes

    for r in CATALOG.routes:
        if r.price is None:
            # The OpenRouter routes carry no row of their own: billed at what OpenRouter
            # reports, capped at retail.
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


def test_openrouter_is_sent_xais_row_as_max_price_and_long_context_is_never_reached():
    """The adapter sends each plain OpenRouter route its product's official row in force as
    ``provider.max_price``: xAI's standard rates, so OpenRouter's priority endpoints (twice
    the row) are never used. Both products accept at most 199,999 input tokens, so the
    long-context rates (from 200,000) never apply."""
    from fugal_gateway.suppliers.openrouter import max_price, official_in_force

    official = official_in_force(CATALOG)
    by_id = {r.route_id: r for r in CATALOG.routes}
    want = {
        "x-ai/grok-4.7": {"prompt": 2, "completion": 6},
        "x-ai/grok-4.3": {"prompt": 1.25, "completion": 2.5},
    }
    for pid in STEP.GROK:
        assert max_price(official(by_id[f"openrouter:{pid}"])) == want[pid], pid
        lc = CATALOG.products[pid].retail.long_context
        assert CATALOG.max_input_tokens[pid] == lc.above_input_tokens == 199_999


def test_the_suppliers_file_needs_no_openrouter_entry(tmp_path):
    """OpenRouter is built in, keyed from the environment: the shipped suppliers file (only
    Venice and SayGM switched on) serves 15a unchanged, Gemini and Grok on OpenRouter."""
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
    assert set(STEP.GROK) <= named and len(named) == 9
    assert suppliers["openrouter"].cls is SupplierClass.AGGREGATOR
    assert suppliers["openrouter"].cost_source is CostSource.REPORTED
    for sid in ("venice", "saygm"):
        assert not any(r.product_id.startswith("x-ai/") for r in suppliers[sid].routes())


def test_a_miner_route_for_grok_names_openrouters_product_id_or_venices():
    """Miners resell Grok through OpenRouter (the id file maps it to the product id) and,
    since 2026-12-16 (owner-approved), through Venice under Venice's own id. SayGM does not
    list it. The site has no Venice Grok route (Venice is above the official price), but a
    miner route never bills above the official row."""
    ids = json.loads((DEPLOY / "miner-model-ids.production.json").read_text())
    venice = {"x-ai/grok-4.3": "grok-4-3", "x-ai/grok-4.7": "grok-4-7"}
    for pid in STEP.GROK:
        assert ids["openrouter"][pid] == pid
        assert ids["venice"][pid] == venice[pid]
        assert pid not in ids["saygm"]
