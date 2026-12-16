"""The 2026-12-15 zero-retention catalogue step (``tools/catalog_2026_12_15_zdr.py``,
15b -> 15c): the opt-in supplier ``openrouter-zdr`` (OpenRouter's zero-retention endpoints)
ADDED for every closed model a provider on OpenRouter's zero-retention list can serve at or
below the official price; every existing route stays. Checked on the file as shipped with the
gateway's own loader, suppliers and selector, and on OpenRouter's public list as read
2026-12-15. Nothing here reaches a network."""

from __future__ import annotations

import copy
import json
import pathlib
import random

import pytest

from fugal_gateway.board import is_closed_model
from fugal_gateway.catalog import load_catalog
from fugal_gateway.catalog.products import CatalogError, parse_catalog
from fugal_gateway.contracts.types import (
    OPT_IN_ZDR_SUPPLIER_ID,
    CostSource,
    SelectionInput,
    SupplierClass,
    TrustTier,
)
from tools import catalog_2026_12_15_zdr as STEP

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures"
# Its output, saved: the input of the 15d context step, which is what ships.
CATALOG_PATH = FIX / "deploy" / "catalog.production-2026-12-15c.json"
BEFORE = FIX / "deploy" / "catalog.production-2026-12-15b.json"
LISTING = FIX / "zdr" / "openrouter_endpoints_zdr_2026-12-15_closed.json"
ZDR = OPT_IN_ZDR_SUPPLIER_ID

CATALOG = load_catalog(CATALOG_PATH)
DOC = json.loads(CATALOG_PATH.read_text())
PRIOR = json.loads(BEFORE.read_text())

CLAUDE = (
    "anthropic/claude-haiku-4.5",
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-opus-4.8",
    "anthropic/claude-opus-5",
    "anthropic/claude-opus-5.5",
    "anthropic/claude-sonnet-4.6",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-sonnet-5.5",
)
GPT = (
    "openai/gpt-4o-mini",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "openai/gpt-5.5",
    "openai/gpt-5.6-luna",
    "openai/gpt-5.6-sol",
    "openai/gpt-5.6-terra",
    "openai/gpt-6-luna",
    "openai/gpt-6.1-sol",
    "openai/gpt-6.1-terra",
)
GROK = ("x-ai/grok-4.7",)
ADDED = (*CLAUDE, *GPT, *GROK)
# No zero-retention route at or below the official price on the 2026-12-15 list.
NOT_ZDR = {
    "anthropic/claude-fable-5.2": "no allow-listed zero-retention endpoint is listed",
    "openai/gpt-6.2-astra": "safety retention reported by azure, openai",
    "openai/gpt-6.2-sol": "safety retention reported by azure, openai",
    "x-ai/grok-4.3": "every allow-listed provider charges above the official price (xai)",
    **{
        pid: "safety retention reported by google-vertex"
        for pid in (
            "google/gemini-3.1-flash-lite",
            "google/gemini-3.1-pro-preview",
            "google/gemini-3.5-flash-lite",
            "google/gemini-3.8-flash",
            "google/gemini-4-carbon",
            "google/gemini-4-hydrogen",
            "google/gemini-4-neon",
        )
    },
}


def run(doc=None, listing=None):
    doc = PRIOR if doc is None else doc
    raw = LISTING.read_text() if listing is None else json.dumps(listing)
    return STEP.step(copy.deepcopy(doc), raw)


def test_the_step_regenerates_the_shipped_catalogue_exactly():
    out, _ = run()
    assert json.dumps(out, indent=1) + "\n" == CATALOG_PATH.read_text()
    assert CATALOG.version == STEP.VERSION == "production-2026-12-15c"
    assert PRIOR["version"] == STEP.FROM_VERSION == "production-2026-12-15b"


def test_the_input_version_is_checked():
    with pytest.raises(AssertionError):
        STEP.step({**copy.deepcopy(PRIOR), "version": "production-2026-12-15a"}, "{}")
    with pytest.raises(AssertionError):
        STEP.step({**copy.deepcopy(DOC), "version": STEP.FROM_VERSION}, LISTING.read_text())


def test_the_report_covers_every_closed_product():
    _, report = run()
    closed = {p["id"] for p in PRIOR["products"] if is_closed_model(p["id"])}
    assert {line["product"] for line in report} == closed
    assert {line["product"] for line in report if line["zero_retention"]} == set(ADDED)
    assert {line["product"]: line["why"] for line in report if "why" in line} == NOT_ZDR


def test_only_routes_are_added_and_nothing_else_changes():
    added = [r for r in DOC["routes"] if r["supplier_id"] == ZDR]
    assert sorted(r["product_id"] for r in added) == sorted(ADDED)
    assert [r for r in DOC["routes"] if r["supplier_id"] != ZDR] == PRIOR["routes"]
    assert DOC["products"] == PRIOR["products"]
    for key in ("schema", "official_rows", "official_exceptions"):
        assert DOC[key] == PRIOR[key], key
    assert DOC["note"].startswith(PRIOR["note"])
    for r in added:
        assert r == STEP.zdr_route(r["product_id"], r["zdr_providers"])
    by = {r["product_id"]: r["zdr_providers"] for r in added}
    for pid in (*CLAUDE, *GROK):
        assert by[pid] == ["amazon-bedrock", "google-vertex"], pid
    for pid in GPT:
        assert by[pid] == ["azure"], pid


def test_each_added_route_is_a_zero_retention_route_of_the_opt_in_supplier():
    for pid in ADDED:
        (r,) = [x for x in CATALOG.routes_for(pid) if x.supplier_id == ZDR]
        assert r.route_id == f"{ZDR}:{pid}" and r.upstream_model == pid
        assert r.zdr and r.zdr_request and r.zdr_providers
        assert r.cls is SupplierClass.AGGREGATOR
        assert r.cost_source is CostSource.REPORTED and r.price is None
        # Every route it had stays.
        assert len(CATALOG.routes_for(pid)) == 1 + sum(
            1 for x in PRIOR["routes"] if x["product_id"] == pid
        )


def _listing():
    return json.loads(LISTING.read_text())


def test_a_provider_a_hair_above_the_official_price_does_not_qualify():
    listing = _listing()
    pid = "openai/gpt-6-luna"  # official $0.10 / $0.50; Azure is its only qualifying provider
    for e in listing["data"]:
        if e["model_id"] == pid and e["tag"].startswith("azure"):
            e["pricing"]["completion"] = "0.00000050001"
    out, report = run(listing=listing)
    assert not next(x for x in report if x["product"] == pid)["zero_retention"]
    assert [r for r in out["routes"] if r["product_id"] == pid] == [
        r for r in PRIOR["routes"] if r["product_id"] == pid
    ]


def test_safety_retention_on_one_provider_drops_only_that_provider():
    listing = _listing()
    pid = "anthropic/claude-sonnet-5.5"
    for e in listing["data"]:
        if e["model_id"] == pid and e["tag"].startswith("google-vertex"):
            e["safety_retention"] = True
    out, _ = run(listing=listing)
    (r,) = [r for r in out["routes"] if r["product_id"] == pid and r["supplier_id"] == ZDR]
    assert r["zdr_providers"] == ["amazon-bedrock"]


def test_a_newly_qualifying_provider_adds_a_route():
    listing = _listing()
    pid = "anthropic/claude-fable-5.2"  # official $8 / $40, cached $0.20
    listing["data"].append(
        {
            "model_id": pid,
            "tag": "amazon-bedrock/us",
            "safety_retention": False,
            "pricing": {
                "prompt": "0.000008",
                "completion": "0.00004",
                "input_cache_read": "0.0000002",
            },
        }
    )
    out, _ = run(listing=listing)
    assert STEP.zdr_route(pid, ["amazon-bedrock"]) in out["routes"]
    parse_catalog(out)


@pytest.mark.parametrize("drop", ["zdr_endpoints", "zdr_providers"])
def test_the_loader_refuses_an_unrestricted_opt_in_route(drop):
    doc = copy.deepcopy(DOC)
    r = next(r for r in doc["routes"] if r["supplier_id"] == ZDR)
    del r[drop]
    with pytest.raises(CatalogError, match=ZDR):
        parse_catalog(doc)


async def test_the_shipped_files_serve_zero_retention_only_by_opt_in(tmp_path):
    """The shipped catalogue and suppliers file, the gateway's own suppliers and selector,
    and the zero-retention watch fed OpenRouter's list of 2026-12-15. A key that allows every
    supplier is served exactly as on 15b (the opt-in routes only as further failover). A key
    that allows only ``openrouter-zdr`` is served only on the zero-retention route, and on
    nothing before the first reading or after it ages out, while every other route keeps
    serving."""
    from fugal_gateway import cli
    from fugal_gateway.selection import DefaultSelector, HealthRegistry
    from fugal_gateway.supplier_config import read_doc
    from fugal_gateway.suppliers.openrouter import official_in_force
    from fugal_gateway.suppliers.zdr_watch import ZdrWatch
    from tests.deploy.test_saygm_supply import write_key

    secrets = tmp_path / "secrets"
    for sid in ("venice", "saygm"):
        write_key(secrets, sid)
    doc = read_doc(str(ROOT / "deploy" / "suppliers.production.json"), secrets_dir=str(secrets))

    def build(catalog):
        sups = cli.build_suppliers(
            catalog, list(doc.entries), doc.secrets_dir, openrouter_key_env="K"
        )
        sel = DefaultSelector(
            list(sups.values()), cli.NoParity(), HealthRegistry(), random.Random(0)
        )
        return sups, sel

    suppliers, selector = build(CATALOG)
    assert {ZDR, "openrouter"} <= set(suppliers)
    assert suppliers[ZDR].supplier_id == ZDR
    _, before = build(load_catalog(BEFORE))

    def chosen(sel, cat, pid, allow=None):
        inp = SelectionInput(
            product=cat.products[pid], pick=None, tier=TrustTier.ALL, allow_suppliers=allow
        )
        return [r.route_id for r in sel.select(inp)]

    only = frozenset({ZDR})
    old = load_catalog(BEFORE)
    for pid in ADDED:
        assert chosen(selector, CATALOG, pid, only) == [], pid  # no reading yet
        assert chosen(selector, CATALOG, pid) == chosen(before, old, pid), pid
    now = [1_000.0]

    async def fetch():
        return LISTING.read_bytes()

    watch = ZdrWatch(
        [suppliers["openrouter"], suppliers[ZDR]],
        fetch,
        max_age_s=2_700,
        official_for=official_in_force(CATALOG),
        clock=lambda: now[0],
    )
    found = await watch.run_once()
    assert all(why is None for why, _ in found.values()), found
    assert suppliers[ZDR].zdr_only[f"{ZDR}:anthropic/claude-sonnet-5.5"] == (
        "amazon-bedrock",
        "google-vertex",
    )
    for pid in ADDED:
        assert chosen(selector, CATALOG, pid, only) == [f"{ZDR}:{pid}"], pid
        default = chosen(selector, CATALOG, pid)
        # Cheapest first as on 15b; the zero-retention route is only further failover.
        assert default[: len(chosen(before, old, pid))] == chosen(before, old, pid), pid
        assert default[-1] == f"{ZDR}:{pid}", pid
    for pid in NOT_ZDR:
        assert chosen(selector, CATALOG, pid, only) == [], pid
    now[0] += 2_701  # the reading ages out: only the zero-retention routes go
    assert watch.problems()
    for pid in ADDED:
        assert chosen(selector, CATALOG, pid, only) == [], pid
        assert chosen(selector, CATALOG, pid) == chosen(before, old, pid), pid
