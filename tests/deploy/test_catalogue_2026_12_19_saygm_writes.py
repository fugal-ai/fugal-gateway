"""The 2026-12-19 catalogue step (``tools/catalog_2026_12_19_saygm_writes.py``, 19a), checked
on the file as shipped: the SayGM rows of the 8 OpenAI models SayGM lists with one write rate
take that rate on the base tier, nothing else changes, and the lock allowance's
cheapest-route guard (``billing.rate_guard``) then needs a 45.93% miner discount on those
models instead of 56.74%. No network: SayGM's lists are saved under tests/fixtures/prices/."""

from __future__ import annotations

import dataclasses
import json
import pathlib

import pytest

from fugal_gateway.billing.pricing import Policy, PricingConfig
from fugal_gateway.billing.rate_guard import (
    RateGuard,
    fugal_routes,
    official_rows,
    points,
    rates_of,
)
from fugal_gateway.catalog import load_catalog, price_row_from_json, price_row_to_json
from fugal_gateway.catalog.products import parse_catalog_text
from fugal_gateway.contracts.types import CostSource, SupplierClass, SupplierRoute
from tools import catalog_2026_12_19_saygm_writes as STEP

ROOT = pathlib.Path(__file__).resolve().parents[2]
# 19a as shipped (production since 21a is the next step: tools/catalog_2026_12_21.py).
CATALOG_PATH = ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-19a.json"
BEFORE = ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-15d.json"
PRICES = ROOT / "tests" / "fixtures" / "prices"
SAYGM = json.loads((PRICES / "saygm_models_2026-12-13_subset.json").read_text())["data"]
# SayGM's list read again 2026-12-19 (public, no key), for the drift check below.
SAYGM_19 = json.loads((PRICES / "saygm_models_2026-12-19_subset.json").read_text())["data"]
DOC = json.loads(CATALOG_PATH.read_text())

# Production's pricing (deploy/tdx compose 17a): market everywhere, 5% markup, miners 0%.
PROD = PricingConfig(
    markup_bp=500,
    policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET},
    markup_bp_by_class={SupplierClass.MINER: 0},
)


def _before():
    return json.loads(BEFORE.read_text())


def test_the_step_regenerates_the_shipped_catalogue_exactly():
    doc = STEP.step(_before(), SAYGM)
    assert json.dumps(doc, indent=1) + "\n" == CATALOG_PATH.read_text()
    assert load_catalog(CATALOG_PATH).version == STEP.VERSION == "production-2026-12-19a"
    assert STEP.step(_before(), SAYGM) == doc  # deterministic


def test_only_the_saygm_write_rates_of_the_8_products_change():
    before = _before()
    assert {k: v for k, v in DOC.items() if k not in ("routes", "version", "note")} == {
        k: v for k, v in before.items() if k not in ("routes", "version", "note")
    }
    assert DOC["note"] == before["note"] + " " + STEP.NOTE
    assert [r["route_id"] for r in DOC["routes"]] == [r["route_id"] for r in before["routes"]]
    changed = set()
    for new, old in zip(DOC["routes"], before["routes"], strict=True):
        if new == old:
            continue
        assert new["supplier_id"] == "saygm" and new["product_id"] in STEP.CHANGED
        assert {k: v for k, v in new.items() if k not in ("price", "shown_price")} == {
            k: v for k, v in old.items() if k not in ("price", "shown_price")
        }
        for key in ("price", "shown_price"):
            a = price_row_from_json(new[key], where=new["route_id"])
            b = price_row_from_json(old[key], where=old["route_id"])
            assert b.cache_write_pico is None and a.cache_write_pico is not None
            assert a.row_id == b.row_id + STEP.SUFFIX and a.sha256 != b.sha256
            # Every other rate, the long-context tier included, as before.
            assert dataclasses.replace(a, row_id=b.row_id, cache_write_pico=None, sha256="") == (
                dataclasses.replace(b, sha256="")
            )
            changed.add((new["product_id"], key))
    assert changed == {(p, k) for p in STEP.CHANGED for k in ("price", "shown_price")}


def test_every_saygm_row_states_each_write_rate_saygm_publishes():
    """Base tier and long-context tier alike: a SayGM row now bills a cache write at
    SayGM's own write rate wherever SayGM publishes one (5-minute, else its only one)."""
    from tools.catalog_2026_12_13 import saygm_write_rates

    sby = {m["id"]: m for m in SAYGM}
    for r in DOC["routes"]:
        if r["supplier_id"] != "saygm":
            continue
        dims = sby[r["upstream_model"]]["pricing"]["dimensions"]
        row = price_row_from_json(r["price"], where=r["route_id"])
        assert (row.cache_write_pico, row.cache_write_1h_pico) == saygm_write_rates(dims)
        if row.long_context is not None:
            lc = row.long_context.rates
            want = saygm_write_rates(dims, "long_context_")
            assert (lc.cache_write_pico, lc.cache_write_1h_pico) == want, r["route_id"]


def test_saygms_list_of_2026_12_19_still_publishes_these_rows():
    """The fresh read (2026-12-19): SayGM's floor for the 8 products is unchanged since
    2026-12-13 on every rate, the write rate included, so the rows are current."""
    sby = {m["id"]: m for m in SAYGM_19}
    for r in DOC["routes"]:
        if r["supplier_id"] != "saygm" or r["product_id"] not in STEP.CHANGED:
            continue
        dims = sby[r["upstream_model"]]["pricing"]["dimensions"]
        assert STEP._with_writes(r["price"], dims, r["route_id"]) is None


def test_a_row_with_another_rate_or_another_write_stops_the_step():
    doc = _before()
    r = next(r for r in doc["routes"] if r["route_id"] == "saygm:openai/gpt-6.2-sol")
    row = price_row_from_json(r["price"])
    r["price"] = price_row_to_json(dataclasses.replace(row, in_pico=row.in_pico + 1))
    with pytest.raises(AssertionError):
        STEP.step(doc, SAYGM)
    doc = _before()
    r = next(r for r in doc["routes"] if r["route_id"] == "saygm:openai/gpt-6.2-sol")
    r["price"] = price_row_to_json(dataclasses.replace(row, cache_write_pico=1))
    with pytest.raises(AssertionError):
        STEP.step(doc, SAYGM)


# --------------------------------------------------------------------------- the guard


def _miner(pid, row):
    return SupplierRoute(
        route_id=f"m:{pid}",
        supplier_id="m",
        cls=SupplierClass.MINER,
        product_id=pid,
        upstream_model=pid,
        cost_source=CostSource.PRICED,
        price=row,
        miner_hotkey="5Fminer",
        worker_id="w",
        upstream_class=SupplierClass.MAKER,
    )


def _need(cat, pid):
    """The smallest uniform discount (basis points) at which a miner offering ``pid`` at
    the official row less that discount passes the guard, and the guard."""
    p = cat.products[pid]
    g = RateGuard(
        fugal_routes(cat.routes_for(pid), PROD, p.retail), tuple(official_rows(p.retail)), PROD
    )

    def ok(bp):
        return g.admits(_miner(pid, p.retail.discounted(bp)))

    assert ok(9990)
    lo, hi = 0, 9990
    while lo < hi:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if ok(mid) else (mid + 1, hi)
    return lo, g


@pytest.mark.parametrize("pid", STEP.CHANGED)
def test_the_guard_needs_the_same_discount_as_on_the_other_openai_models(pid):
    """Before: Fugal's SayGM floor billed a write at the input rate, so a miner had to sell
    writes below SayGM's input rate: 56.74% off. After: 45.93%, as on gpt-5.4 and gpt-5.5
    (whose SayGM rows had no such gap), and at that discount the miner still sells input and
    output above Fugal's cheapest cost row at every request size (104.9% of it)."""
    old = parse_catalog_text(BEFORE.read_text())
    new = parse_catalog_text(CATALOG_PATH.read_text())
    assert _need(old, pid)[0] == 5674
    bp, g = _need(new, pid)
    assert bp == 4593 == _need(new, "openai/gpt-5.4")[0]
    m = new.products[pid].retail.discounted(bp)
    for at in points(g.cuts()):
        rates = rates_of(m.for_input(at))
        for c in (0, 4):  # input, output
            cost = min(rates_of(r.for_input(at))[c] for f in g.fugal for r in f.cost_rows)
            assert rates[c] * 1000 >= cost * 1049, (pid, at, c)
