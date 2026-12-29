"""The 2026-12-23 catalogue step (``tools/catalog_2026_12_23.py``, 23b), checked on the files
as shipped: one obliterated open-weight model Venice hosts is on sale as its OWN product, at
Venice's public list (there is no maker price), through Venice only; Venice's other one is
held; and nothing else changes. No network: Venice's list of 2026-12-23 is saved under
tests/fixtures/prices/."""

from __future__ import annotations

import copy
import json
import pathlib

import pytest

from fugal_gateway import board as B
from fugal_gateway import cli
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog import load_catalog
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
from tools import catalog_2026_12_23 as STEP

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
FIX = ROOT / "tests" / "fixtures"
# The files as 23b shipped them (29a moved on: tests/deploy/test_catalogue_2026_12_29.py).
CATALOG_PATH = FIX / "deploy" / "catalog.production-2026-12-23b.json"
IDS_PATH = FIX / "deploy" / "miner-model-ids.production-2026-12-23b.json"
BEFORE = FIX / "deploy" / "catalog.production-2026-12-21a.json"
IDS_BEFORE = FIX / "deploy" / "miner-model-ids.production-2026-12-21a.json"
VENICE = json.loads((FIX / "prices" / "venice_models_2026-12-23_subset.json").read_text())["data"]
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
PID = "obliteratus/deepseek-v4.1-flash-1214-obliterated"
VENICE_ID = "deepseek-v4-1-flash-1214-unrestricted"
HELD_ID = "obliteratus-kimi-k3-1-pro"
# Venice's list, dollars per million tokens -> picodollars per token: in, out, cached in.
RATES = (75_000, 300_000, 3_750)


def _before():
    return json.loads(BEFORE.read_text())


def test_the_step_regenerates_the_shipped_files_exactly():
    doc = STEP.step(_before(), VENICE)
    assert json.dumps(doc, indent=1) + "\n" == CATALOG_PATH.read_text()
    ids = STEP.model_ids_step(json.loads(IDS_BEFORE.read_text()))
    assert json.dumps(ids, indent=1) + "\n" == IDS_PATH.read_text()
    assert load_catalog(CATALOG_PATH).version == STEP.VERSION == "production-2026-12-23b"
    assert STEP.step(_before(), VENICE) == doc  # deterministic


def test_only_one_product_and_one_route_are_added():
    before = _before()
    assert set(STEP.NEW) == {PID}
    assert {k: v for k, v in DOC.items() if k not in ("products", "routes", "version", "note")} == {
        k: v for k, v in before.items() if k not in ("products", "routes", "version", "note")
    }
    assert DOC["note"] == before["note"] + " " + STEP.NOTE
    # Appended: everything that was there is there, unchanged and in place.
    assert DOC["products"][:-1] == before["products"] and DOC["products"][-1]["id"] == PID
    assert DOC["routes"][:-1] == before["routes"]
    assert DOC["routes"][-1]["route_id"] == f"venice:{PID}"
    # Counts (for the PR): 44 products -> 45; 80 routes -> 81; Venice 29 -> 30.
    assert (len(before["products"]), len(DOC["products"])) == (44, 45)
    assert (len(before["routes"]), len(DOC["routes"])) == (80, 81)
    assert len([r for r in DOC["routes"] if r["supplier_id"] == "venice"]) == 30


def test_it_is_its_own_product_never_its_base_models():
    """An obliterated copy is other weights: it is never sold under a base model's id, and
    no other product sends its Venice id."""
    catalog = load_catalog(CATALOG_PATH)
    sent = [r.product_id for r in catalog.routes if r.upstream_model == VENICE_ID]
    assert sent == [PID]
    assert [r.supplier_id for r in catalog.routes_for(PID)] == ["venice"]
    assert not catalog.product(PID).e2ee
    # The DeepSeek product already on sale is another snapshot and is untouched.
    before = load_catalog(BEFORE)
    old = "deepseek/deepseek-v4.1-flash-1017"
    assert [r.route_id for r in catalog.routes_for(old)] == [
        r.route_id for r in before.routes_for(old)
    ]


def test_venices_other_obliterated_model_is_held():
    """``obliteratus-kimi-k3-1-pro`` is in the saved list (so the decision has its evidence)
    and is not sold: no route sends its id, and the step refuses to add it."""
    assert HELD_ID in {m["id"] for m in VENICE} and HELD_ID in STEP.HELD
    assert all(r["upstream_model"] != HELD_ID for r in DOC["routes"])
    assert not any("kimi-k3.1-pro-obliterated" in p["id"] for p in DOC["products"])
    ids = json.loads(IDS_PATH.read_text())
    assert all(HELD_ID not in rows.values() for rows in ids.values())
    kimi = {**STEP.NEW[PID], "venice": HELD_ID}
    try:
        STEP.NEW = {"obliteratus/kimi-k3.1-pro-obliterated": kimi}  # type: ignore[misc]
        with pytest.raises(SystemExit, match="is held"):
            STEP.step(_before(), VENICE)
    finally:
        STEP.NEW = {PID: {**kimi, "venice": VENICE_ID}}  # type: ignore[misc]
    assert STEP.step(_before(), VENICE) == DOC


def test_the_price_is_venices_list_and_says_so():
    catalog = load_catalog(CATALOG_PATH)
    listed = {m["id"]: m["model_spec"] for m in VENICE}
    pin, pout, cached = RATES
    retail = catalog.product(PID).retail
    # The row id names Venice's list: this is not a maker's official price.
    assert retail.row_id == f"retail/{PID}/venice-list-2026-12-23"
    assert (retail.in_pico, retail.out_pico, retail.cached_in_pico) == (pin, pout, cached)
    assert (retail.cache_write_pico, retail.long_context, retail.windows) == (None, None, ())
    (route,) = catalog.routes_for(PID)
    assert route.cost_source.value == "priced" and route.zdr
    assert (route.price.in_pico, route.price.out_pico, route.price.cached_in_pico) == RATES
    # Straight from the saved list, dollars per million.
    pricing = listed[route.upstream_model]["pricing"]
    assert set(pricing) == {"input", "output", "cache_input"}
    assert STEP.pico_usd(pricing["input"]["usd"]) == pin
    assert STEP.pico_usd(pricing["output"]["usd"]) == pout
    assert STEP.pico_usd(pricing["cache_input"]["usd"]) == cached
    note = DOC["products"][-1]["context"]["note"]
    assert "Venice's list price" in note and "no official price" in note
    assert "an eight-bit copy (fp8)" in note
    # No claim that nobody else hosts it: only what was looked at, and when.
    assert "only" not in note and "on 2026-12-23 neither" in note


def test_limits_come_from_venices_list_because_the_card_states_none():
    catalog = load_catalog(CATALOG_PATH)
    assert catalog.product(PID).max_output_tokens == 131_072
    context = DOC["products"][-1]["context"]
    assert context["window_tokens"] is None and context["served_window_tokens"] == 1_000_000
    assert context["max_output_tokens"] is None and context["missing"]
    assert context["source"] == STEP.NEW[PID]["source"]
    assert catalog.product(PID).prompt_caching is None  # no caching claimed by the card


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.__setitem__("offline", True),
        lambda s: s.__setitem__("betaModel", True),
        lambda s: s.__setitem__("privacy", "anonymized"),
        lambda s: s.__setitem__("uncensored", False),
        lambda s: s.__setitem__("deprecation", {"date": "2027-01-01T00:00:00.000Z"}),
        lambda s: s.__setitem__("modelSource", "https://huggingface.co/someone/else"),
        lambda s: s["capabilities"].__setitem__("quantization", "fp4"),
        lambda s: s["capabilities"].__setitem__("supportsFunctionCalling", False),
        lambda s: s["capabilities"].__setitem__("supportsE2EE", True),
        lambda s: s["pricing"].__setitem__("cache_write", {"usd": 1.25}),
    ],
)
def test_the_step_stops_when_venices_entry_is_not_what_it_describes(change):
    listing = copy.deepcopy(VENICE)
    change(next(m for m in listing if m["id"] == VENICE_ID)["model_spec"])
    with pytest.raises(SystemExit):
        STEP.step(_before(), listing)


def test_the_step_stops_when_venice_no_longer_lists_it():
    with pytest.raises(SystemExit, match="has no"):
        STEP.step(_before(), [m for m in VENICE if m["id"] != VENICE_ID])


# ---- miners ---------------------------------------------------------------------------


def test_a_miner_can_offer_it_through_venice_only():
    catalog = load_catalog(CATALOG_PATH)
    ids = load_model_ids(str(IDS_PATH))
    before, now = json.loads(IDS_BEFORE.read_text()), json.loads(IDS_PATH.read_text())
    assert {k: v for k, v in now.items() if k != "venice"} == {
        k: v for k, v in before.items() if k != "venice"
    }
    assert {k: v for k, v in now["venice"].items() if k != PID} == before["venice"]
    assert now["venice"][PID] == VENICE_ID
    assert upstream_model_for(catalog, "venice", PID, ids) == VENICE_ID
    policy = OfferPolicy(upstream_models=ids)
    for provider in ("openrouter", "saygm"):
        assert PID not in now[provider]
        assert upstream_model_for(catalog, provider, PID, ids) is None
        worker = WorkerView(
            "wk_a",
            HK,
            True,
            "",
            {provider: ProviderView(slots=("aaaaaaaaaaaa",), healthy=True)},
            models={},
        )
        st = evaluate(
            OfferRow(HK, provider, PID, 500, 0, None, None, None, 0, 0), catalog, [worker], policy
        )
        assert st.reason is OfferReason.NO_UPSTREAM_MODEL and not st.eligible, provider


def test_a_miners_discount_is_off_venices_list():
    """With no official price, 'retail less discount' is Venice's list less the discount:
    5% off is 5% below what Venice charges the miner."""
    pin, pout, cached = RATES
    row = miner_price(load_catalog(CATALOG_PATH).product(PID), 500)
    assert (row.in_pico, row.out_pico) == (pin * 9_500 // 10_000, pout * 9_500 // 10_000)
    assert row.cached_in_pico <= cached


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


def test_it_is_on_the_price_list_at_venices_price_and_nothing_else_moves(tmp_path):
    old = _feed(tmp_path, BEFORE)
    new = _feed(tmp_path, CATALOG_PATH)
    assert set(new) - set(old) == {PID}
    for pid, row in old.items():
        assert new[pid] == row, pid
    row = new[PID]
    assert [e["id"] for e in row["suppliers"]] == ["venice"]
    # The site keys its "Venice's list price" wording on this maker: the feed's `list` is
    # NOT an official price for it (docs/WEB_CONTRACT.md).
    assert row["maker"] == "obliteratus"
    # Fugal's own route bills what Venice charges: the 5% markup is capped at retail, and
    # retail IS Venice's list. So Fugal's price is exactly the list, with no margin.
    assert (row["list"]["in"], row["list"]["out"]) == (0.075, 0.3)
    assert row["price"]["in"] == row["list"]["in"] and row["price"]["out"] == row["list"]["out"]
