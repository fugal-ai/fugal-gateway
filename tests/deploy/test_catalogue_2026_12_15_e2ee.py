"""The 2026-12-15 E2EE catalogue step (tools/catalog_2026_12_15_e2ee.py): four new products
served only end-to-end encrypted by Venice's NEAR-hosted e2ee-* models, retail at the base
model's official row, the routes above it flagged subsidized (owner decisions 2026-12-15).
Nothing here reaches a network: Venice's list, Alibaba's quote and the attestation status
are saved under tests/fixtures/."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from fugal_gateway.catalog.products import CatalogError, load_catalog, parse_catalog
from fugal_gateway.contracts.money import PICO_PER_USD
from tools import catalog_2026_12_15_e2ee as STEP

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures"
# The step's output as shipped, kept as a fixture since the 2026-12-15 zero-retention step
# (tools/catalog_2026_12_15_zdr.py, 15c) builds on it.
CATALOG_PATH = FIX / "deploy" / "catalog.production-2026-12-15b.json"
BEFORE = FIX / "deploy" / "catalog.production-2026-12-15a.json"
VENICE = FIX / "prices" / "venice_models_e2ee_2026-12-15.json"
ALIBABA = FIX / "prices" / "alibaba_qwen3.6-35b-a3b_2026-12-15.json"
STATUS = FIX / "venice_e2ee" / "2026-12-15" / "status-e2ee-products-1939Z.json"
CATALOG = load_catalog(CATALOG_PATH)


def inputs():
    return json.loads(BEFORE.read_text()), json.loads(VENICE.read_text())["data"]


def per_m(pico_per_token: int | None) -> float | None:
    return None if pico_per_token is None else pico_per_token * 1_000_000 / PICO_PER_USD


def test_the_step_regenerates_the_shipped_catalogue_exactly():
    doc, venice = inputs()
    out, _ = STEP.step(doc, venice)
    assert json.dumps(out, indent=1) + "\n" == CATALOG_PATH.read_text()
    assert CATALOG.version == STEP.VERSION == "production-2026-12-15b"
    assert doc["version"] == STEP.FROM_VERSION


def test_four_new_products_and_nothing_else_changes():
    doc, venice = inputs()
    out, report = STEP.step(doc, venice)
    new = set(STEP.BASE)
    assert new == {
        "deepseek/deepseek-v4.1-flash-1017:e2ee",
        "z-ai/glm-5.3-flash:e2ee",
        "qwen/qwen3.8-27b:e2ee",
        "qwen/qwen3.6-35b-a3b:e2ee",
    }
    assert [p for p in out["products"] if p["id"] not in new] == doc["products"]
    assert [r for r in out["routes"] if r["product_id"] not in new] == doc["routes"]
    for k in doc:
        if k not in ("products", "routes", "version", "note"):
            assert out[k] == doc[k], k
    assert out["note"].startswith(doc["note"])
    assert [r["product"] for r in report] == list(STEP.BASE)


def test_each_new_product_is_e2ee_only_without_tools_and_one_near_route():
    for pid, (base, mid, max_out) in STEP.BASE.items():
        p = CATALOG.products[pid]
        assert p.e2ee is True and "tools" not in p.caps and p.caps == frozenset({"stream"})
        assert p.max_output_tokens == max_out
        assert not CATALOG.free_tier_allows(pid)
        (route,) = CATALOG.routes_for(pid)
        assert (route.route_id, route.supplier_id, route.upstream_model) == (
            f"venice:{pid}",
            "venice",
            mid,
        )
        assert route.cost_source.value == "priced" and route.zdr
        assert STEP.HOSTS[mid] == "near-ai"
        if base is not None:
            assert pid == base + ":e2ee"


def test_the_hosts_are_what_the_attestation_check_recorded():
    """The status file the gateway's own check wrote (2026-12-15 19:39 UTC, DCAP verified):
    every model's tee_provider is near-ai; none is Phala."""
    status = json.loads(STATUS.read_text())
    for mid in STEP.HOSTS:
        entry = status["models"][mid]
        assert entry["tee_provider"] == "near-ai" and entry["last_reason"] is None, mid
        assert entry["signing_key"] and entry["gpus"] >= 1, mid


def test_retail_is_the_base_models_official_row():
    before = load_catalog(BEFORE)
    for pid, (base, _, _) in STEP.BASE.items():
        mine = CATALOG.products[pid].retail
        if base is None:
            continue
        theirs = before.products[base].retail
        assert (mine.in_pico, mine.out_pico, mine.cached_in_pico) == (
            theirs.in_pico,
            theirs.out_pico,
            theirs.cached_in_pico,
        ), pid
        assert mine.row_id == f"retail/{pid}/{theirs.row_id.rsplit('/', 1)[-1]}"
    # Qwen 3.6 35B A3B is not a product: Alibaba's International row, as quoted.
    quote = json.loads(ALIBABA.read_text())
    q = CATALOG.products["qwen/qwen3.6-35b-a3b:e2ee"].retail
    assert "$0.375 | $2.25" in quote["quote"]
    assert (per_m(q.in_pico), per_m(q.out_pico), q.cached_in_pico) == (0.375, 2.25, None)


def test_retail_against_venice_and_which_routes_are_subsidized():
    rows = {}
    for pid in STEP.BASE:
        p = CATALOG.products[pid]
        (r,) = CATALOG.routes_for(pid)
        rows[pid] = (
            (per_m(p.retail.in_pico), per_m(p.retail.out_pico)),
            (per_m(r.price.in_pico), per_m(r.price.out_pico)),
            r.subsidized,
        )
    assert rows == {
        "deepseek/deepseek-v4.1-flash-1017:e2ee": ((0.15, 0.6), (0.3, 1.2), True),
        "z-ai/glm-5.3-flash:e2ee": ((0.15, 0.5), (0.16, 0.54), True),
        "qwen/qwen3.8-27b:e2ee": ((0.5, 3.0), (0.47, 3.53), True),
        "qwen/qwen3.6-35b-a3b:e2ee": ((0.375, 2.25), (0.182, 1.18), False),
    }
    raw = {r["route_id"]: r for r in json.loads(CATALOG_PATH.read_text())["routes"]}
    for pid, (_, _, subsidized) in rows.items():
        r = raw[f"venice:{pid}"]
        assert r.get("subsidized", False) is subsidized
        if subsidized:
            assert "owner approval 2026-12-15" in r["subsidy_note"]
        else:
            assert "subsidy_note" not in r


def test_without_the_subsidized_flag_the_loader_refuses_the_catalogue():
    doc = json.loads(CATALOG_PATH.read_text())
    bad = copy.deepcopy(doc)
    r = next(x for x in bad["routes"] if x["route_id"] == "venice:z-ai/glm-5.3-flash:e2ee")
    del r["subsidized"], r["subsidy_note"]
    with pytest.raises(CatalogError, match="above the product's retail"):
        parse_catalog(bad)


def test_a_phala_host_stops_the_step(monkeypatch):
    doc, venice = inputs()
    monkeypatch.setitem(STEP.HOSTS, "e2ee-glm-5-3-flash", "phala")
    with pytest.raises(SystemExit, match="phala"):
        STEP.step(doc, venice)


def test_the_step_refuses_another_input_version():
    doc, venice = inputs()
    doc["version"] = "production-2026-12-14b"
    with pytest.raises(AssertionError):
        STEP.step(doc, venice)
