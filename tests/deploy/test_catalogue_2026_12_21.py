"""The 2026-12-21 catalogue step (``tools/catalog_2026_12_21.py``, 21a), checked on the files
as shipped: the four SayGM routes whose upstream id SayGM's own list no longer has are gone,
a miner can no longer offer those four models through SayGM, and nothing else changes. The
four products stay on sale and priced on the public list from their other suppliers. No
network: SayGM's list of 2026-12-21 is saved under tests/fixtures/prices/."""

from __future__ import annotations

import json
import pathlib

from fugal_gateway import board as B
from fugal_gateway import cli
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.billing.rate_guard import RateGuard, fugal_routes, official_rows
from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.types import CostSource, SupplierClass, SupplierRoute
from fugal_gateway.control import load_model_ids
from fugal_gateway.registry.offers import (
    OfferPolicy,
    OfferReason,
    OfferRow,
    ProviderView,
    WorkerView,
    evaluate,
    miner_price,
    upstream_model_for,
)
from fugal_gateway.selection import HealthRegistry
from tools import catalog_2026_12_21 as STEP

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
FIX = ROOT / "tests" / "fixtures"
# 21a as shipped (production since 23b is the next step: tools/catalog_2026_12_23.py).
CATALOG_PATH = FIX / "deploy" / "catalog.production-2026-12-21a.json"
IDS_PATH = FIX / "deploy" / "miner-model-ids.production-2026-12-21a.json"
BEFORE = FIX / "deploy" / "catalog.production-2026-12-19a.json"
IDS_BEFORE = FIX / "deploy" / "miner-model-ids.production-2026-12-19a.json"
SAYGM = json.loads((FIX / "prices" / "saygm_models_2026-12-21.json").read_text())["data"]
LISTED = STEP.saygm_ids(SAYGM)
DOC = json.loads(CATALOG_PATH.read_text())
ENTRIES = json.loads((DEPLOY / "suppliers.production.json").read_text())["suppliers"]
# Production's pricing (deploy/tdx compose): market everywhere, 5% markup, miners 0%.
PROD = PricingConfig.from_env(
    {
        "FUGAL_PRICING_POLICY": "aggregator=market",
        "FUGAL_BILL_MARKUP_BP": "500",
        "FUGAL_BILL_MARKUP_BP_BY_CLASS": "miner=0",
    }
)
HK = "5CcyqxXnJucaCnQQvvUg5EPzj1uoNAxACZvzArHw5aVDvgNH"


def _before():
    return json.loads(BEFORE.read_text())


def test_the_step_regenerates_the_shipped_files_exactly():
    doc = STEP.step(_before(), LISTED)
    assert json.dumps(doc, indent=1) + "\n" == CATALOG_PATH.read_text()
    ids = STEP.model_ids_step(json.loads(IDS_BEFORE.read_text()), LISTED)
    assert json.dumps(ids, indent=1) + "\n" == IDS_PATH.read_text()
    assert load_catalog(CATALOG_PATH).version == STEP.VERSION == "production-2026-12-21a"
    assert STEP.step(_before(), LISTED) == doc  # deterministic


def test_only_the_four_saygm_routes_are_removed():
    before = _before()
    assert {k: v for k, v in DOC.items() if k not in ("routes", "version", "note")} == {
        k: v for k, v in before.items() if k not in ("routes", "version", "note")
    }
    assert DOC["note"] == before["note"] + " " + STEP.NOTE
    gone = {f"saygm:{pid}" for pid in STEP.GONE}
    assert [r for r in before["routes"] if r["route_id"] not in gone] == DOC["routes"]
    assert {r["route_id"] for r in before["routes"]} - {r["route_id"] for r in DOC["routes"]} == (
        gone
    )
    # Counts (for the PR): 44 products before and after; 84 routes -> 80; SayGM 27 -> 23.
    assert (len(before["products"]), len(DOC["products"])) == (44, 44)
    assert (len(before["routes"]), len(DOC["routes"])) == (84, 80)
    saygm = [r for r in DOC["routes"] if r["supplier_id"] == "saygm"]
    assert len(saygm) == 23


def test_every_saygm_route_left_sends_an_id_saygm_lists():
    for r in DOC["routes"]:
        if r["supplier_id"] == "saygm":
            assert r["upstream_model"] in LISTED, r["route_id"]
    for pid, mid in STEP.GONE.items():
        assert mid not in LISTED
        # Never mapped to a differently named SayGM model.
        assert all(
            not (r["supplier_id"] == "saygm" and r["product_id"] == pid) for r in DOC["routes"]
        )


def test_the_four_products_keep_their_other_routes():
    before = _before()
    for pid in STEP.GONE:
        old = [
            r for r in before["routes"] if r["product_id"] == pid and r["supplier_id"] != "saygm"
        ]
        new = [r for r in DOC["routes"] if r["product_id"] == pid]
        assert old == new and new, pid
    suppliers = {
        pid: sorted(r["supplier_id"] for r in DOC["routes"] if r["product_id"] == pid)
        for pid in STEP.GONE
    }
    assert suppliers == {
        "anthropic/claude-haiku-5.5": ["openrouter-zdr", "venice"],
        "anthropic/claude-sonnet-5.5": ["openrouter-zdr", "venice"],
        "anthropic/claude-fable-5.2": ["venice"],
        "anthropic/claude-sonnet-4.6": ["openrouter-zdr", "venice"],
    }


# ---- miners ---------------------------------------------------------------------------


def test_a_miner_cannot_offer_the_four_through_saygm():
    catalog = load_catalog(CATALOG_PATH)
    ids = load_model_ids(str(IDS_PATH))
    before = json.loads(IDS_BEFORE.read_text())
    now = json.loads(IDS_PATH.read_text())
    assert {k: v for k, v in now.items() if k != "saygm"} == {
        k: v for k, v in before.items() if k != "saygm"
    }
    assert now["saygm"] == {k: v for k, v in before["saygm"].items() if k not in STEP.GONE}
    policy = OfferPolicy(upstream_models=ids)
    # A worker that is active, with a healthy SayGM provider and per-model checks on.
    worker = WorkerView(
        "wk_a",
        HK,
        True,
        "",
        {"saygm": ProviderView(slots=("aaaaaaaaaaaa",), healthy=True)},
        models={},
    )
    for pid in STEP.GONE:
        assert upstream_model_for(catalog, "saygm", pid, ids) is None
        offer = OfferRow(HK, "saygm", pid, 4647, 0, None, None, None, 0, 0)
        st = evaluate(offer, catalog, [worker], policy)
        # Said plainly, before any worker check (it was "model check pending" forever).
        assert st.reason is OfferReason.NO_UPSTREAM_MODEL and not st.eligible
        assert st.routes == () and "no catalog model id" in st.hint
        # Still offerable through Venice (and OpenRouter where the file names it).
        assert upstream_model_for(catalog, "venice", pid, ids) is not None
    # A model SayGM still lists is unaffected.
    assert upstream_model_for(catalog, "saygm", "anthropic/claude-opus-5.5", ids) == (
        "claude-opus-5-5"
    )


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


def test_the_four_still_show_a_price_and_nothing_else_on_the_list_moves(tmp_path):
    old = _feed(tmp_path, BEFORE)
    new = _feed(tmp_path, CATALOG_PATH)
    assert set(old) == set(new)
    for pid, row in new.items():
        if pid in STEP.GONE:
            continue
        assert row == old[pid], pid
    for pid in STEP.GONE:
        row = new[pid]
        assert row["price"] is not None and row["price"]["in"] and row["price"]["out"], pid
        assert row["list"] == old[pid]["list"]
        ids = [e["id"] for e in row["suppliers"]]
        assert "saygm" not in ids and ids, pid
        assert "saygm" in [e["id"] for e in old[pid]["suppliers"]], pid
        # Never above the official price printed beside it.
        assert row["price"]["in"] <= row["list"]["in"]
        assert row["price"]["out"] <= row["list"]["out"]


# ---- the lock allowance's cheapest-route guard ----------------------------------------


def _least_discount(catalog, pid) -> int:
    p = catalog.product(pid)
    g = RateGuard(
        fugal_routes(catalog.routes_for(pid), PROD, p.retail, None),
        tuple(official_rows(p.retail)),
        PROD,
    )

    def admits(bp: int) -> bool:
        return g.admits(
            SupplierRoute(
                route_id=f"miner:wk_a:venice:{pid}",
                supplier_id="miner",
                cls=SupplierClass.MINER,
                product_id=pid,
                upstream_model=pid,
                cost_source=CostSource.PRICED,
                price=miner_price(p, bp),
                caps=p.caps,
                miner_hotkey=HK,
                worker_id="wk_a",
            )
        )

    lo, hi = 0, 9_990
    assert admits(hi)
    while lo < hi:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if admits(mid) else (mid + 1, hi)
    return lo


def test_the_guard_threshold_of_the_four_moves_with_fugals_cheapest_route():
    """With SayGM gone, Fugal's cheapest priced route for these four is Venice, at the
    official price, so the smallest miner discount the lock allowance's guard admits falls
    from 45.93% to 0.01%. Recorded for the owner: an allowance can now pay a miner (through
    Venice or OpenRouter) on these four at almost the official price."""
    old = load_catalog(BEFORE)
    new = load_catalog(CATALOG_PATH)
    got = {pid: (_least_discount(old, pid), _least_discount(new, pid)) for pid in STEP.GONE}
    assert got == EXPECTED_GUARD, got


# product -> (least discount in basis points the guard admits on 19a, on 21a): 45.93% with
# SayGM's floor as Fugal's cheapest route; 0.01% with Venice (at the official price) as
# Fugal's cheapest: any miner below the official price on every rate passes.
EXPECTED_GUARD = {
    "anthropic/claude-haiku-5.5": (4593, 1),
    "anthropic/claude-sonnet-5.5": (4593, 1),
    "anthropic/claude-fable-5.2": (4593, 1),
    "anthropic/claude-sonnet-4.6": (4593, 1),
}
