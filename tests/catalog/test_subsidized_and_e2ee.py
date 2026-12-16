"""The loader's two 2026-12-15 rules (owner approval): a route above its product's retail row
is admitted ONLY when flagged ``subsidized`` with a ``subsidy_note``; an ``e2ee`` product has
only Venice ``e2ee-*`` routes, no tools and no free tier. And what follows from them: the
selector, the registry and the price refresh."""

from __future__ import annotations

import random
from typing import Any

import pytest

from fugal_gateway.attest import venice_e2ee
from fugal_gateway.billing.subsidy import SubsidyBudget
from fugal_gateway.catalog import make_price_row, parse_catalog, price_row_to_json
from fugal_gateway.catalog import products as P
from fugal_gateway.catalog.products import CatalogError
from fugal_gateway.contracts.types import (
    CostSource,
    SelectionInput,
    SupplierClass,
    SupplierRoute,
    TrustTier,
)
from fugal_gateway.registry.offers import OfferReason, evaluate
from fugal_gateway.registry.store import OfferRow
from fugal_gateway.selection import DefaultSelector, HealthRegistry

RETAIL = make_price_row("retail/x/m/v1", 100_000, 200_000, 20_000)
ABOVE = make_price_row("cost/venice/x/m/v1", 300_000, 600_000, 30_000)
BELOW = make_price_row("cost/venice/x/m:e2ee/v1", 50_000, 100_000)
NOTE = "owner approval test 2026-12-15: sold at the official price"


def doc(**route: Any) -> dict[str, Any]:
    r = {
        "route_id": "venice:x/m",
        "supplier_id": "venice",
        "class": "aggregator",
        "product_id": "x/m",
        "upstream_model": "x-m",
        "cost_source": "priced",
        "price": price_row_to_json(ABOVE),
        **route,
    }
    return {
        "schema": "fugal.gateway.catalog/1",
        "version": "t",
        "products": [
            {"id": "fugal/auto", "kind": "auto"},
            {
                "id": "x/m",
                "kind": "model",
                "retail": price_row_to_json(RETAIL),
                "caps": ["stream"],
                "tools_allowance_tokens": 0,
            },
        ],
        "routes": [r],
    }


def e2ee_doc(**product: Any) -> dict[str, Any]:
    d = doc(subsidized=True, subsidy_note=NOTE)
    d["routes"][0].update(route_id="venice:x/m:e2ee", product_id="x/m:e2ee",
                          upstream_model="e2ee-x-m")  # fmt: skip
    d["products"][1].update(id="x/m:e2ee", e2ee=True, **product)
    return d


# --------------------------------------------------------------- the subsidized rule


def test_a_route_above_retail_is_refused_without_the_flag():
    with pytest.raises(CatalogError, match="above the product's retail rate"):
        parse_catalog(doc())


def test_with_the_flag_and_a_note_it_is_admitted_and_marked():
    cat = parse_catalog(doc(subsidized=True, subsidy_note=NOTE))
    (r,) = cat.routes
    assert r.subsidized and r.price.in_pico > RETAIL.in_pico


@pytest.mark.parametrize(
    "route,why",
    [
        ({"subsidized": True}, "needs subsidy_note"),
        ({"subsidized": True, "subsidy_note": " "}, "needs subsidy_note"),
        ({"subsidy_note": NOTE}, "subsidy_note without subsidized"),
        (
            {"subsidized": True, "subsidy_note": NOTE, "price": price_row_to_json(BELOW)},
            "not above the product's retail",
        ),
        (
            {"subsidized": True, "subsidy_note": NOTE, "cost_source": "reported"},
            "only a priced route can be subsidized",
        ),
    ],
)
def test_the_flag_is_refused_where_it_does_not_belong(route, why):
    with pytest.raises(CatalogError, match=why):
        parse_catalog(doc(**route))


def test_a_reported_route_without_a_row_cannot_be_subsidized():
    d = doc(subsidized=True, subsidy_note=NOTE, cost_source="reported")
    del d["routes"][0]["price"]
    with pytest.raises(CatalogError, match="only a priced route"):
        parse_catalog(d)


def test_the_contract_refuses_a_subsidized_miner_or_reported_route():
    with pytest.raises(ValueError, match="priced, non-miner"):
        SupplierRoute("r", "s", SupplierClass.HOST, "p", "m", CostSource.REPORTED, subsidized=True)


# --------------------------------------------------------------- the e2ee rule


def test_an_e2ee_product_loads_with_its_venice_e2ee_route():
    cat = parse_catalog(e2ee_doc())
    assert cat.products["x/m:e2ee"].e2ee and cat.routes[0].upstream_model == "e2ee-x-m"
    assert (P.E2EE_SUPPLIER_ID, P.E2EE_MODEL_PREFIX) == (
        venice_e2ee.SUPPLIER_ID,
        venice_e2ee.MODEL_PREFIX,
    )


@pytest.mark.parametrize(
    "change,why",
    [
        ({"route": {"upstream_model": "x-m"}}, "only routes are venice e2ee-"),
        ({"route": {"supplier_id": "saygm", "route_id": "s"}}, "only routes are venice e2ee-"),
        ({"product": {"caps": ["stream", "tools"]}}, "cannot carry tools"),
        ({"route": {"caps": ["stream", "tools"]}}, "cannot carry tools"),
        ({"product": {"free_tier": True}}, "never on the free tier"),
        ({"no_route": True}, "has no route"),
    ],
)
def test_an_e2ee_product_is_refused_with_anything_else(change, why):
    d = e2ee_doc(**change.get("product", {}))
    d["routes"][0].update(change.get("route", {}))
    if change.get("no_route"):
        d["routes"] = []
    with pytest.raises(CatalogError, match=why):
        parse_catalog(d)


def test_miners_cannot_offer_an_e2ee_product():
    cat = parse_catalog(e2ee_doc())
    offer = OfferRow("hk", "venice", "x/m:e2ee", 0, 0, None, None, None, 0, 0)
    assert evaluate(offer, cat, []).reason is OfferReason.NOT_OFFERABLE


# --------------------------------------------------------------- selection


class Supplier:
    supplier_id = "venice"
    cls = SupplierClass.AGGREGATOR

    def __init__(self, routes):
        self._routes = tuple(routes)

    def routes(self):
        return self._routes


def select(cat, subsidy, *, free: bool = False):
    sel = DefaultSelector([Supplier(cat.routes)], None, HealthRegistry(), random.Random(0),
                          subsidy=subsidy)  # fmt: skip
    inp = SelectionInput(product=cat.products["x/m"], pick=None, tier=TrustTier.ALL,
                         free_tier=free)  # fmt: skip
    return sel.select(inp), sel.refusal(cat.routes[0], inp)


def test_selection_offers_a_subsidized_route_only_within_an_open_allowance(tmp_path):
    cat = parse_catalog(doc(subsidized=True, subsidy_note=NOTE))
    used_up = "the daily subsidy allowance is used up (open again at 00:00 UTC)"
    assert select(cat, None)[1] == used_up
    assert select(cat, SubsidyBudget(0))[0] == []
    budget = SubsidyBudget(1_000_000)
    routes, why = select(cat, budget)
    assert [r.route_id for r in routes] == ["venice:x/m"] and why is None
    assert select(cat, budget, free=True)[1] == "a subsidized route never serves the free tier"
    budget.record(1_000_000)  # the day's allowance used up
    assert select(cat, budget)[0] == []


async def test_the_price_refresh_does_not_hold_a_subsidized_route_for_being_above_list(tmp_path):
    """Above list is the point of a subsidized route: a new Venice price above retail is
    applied (the other rules, steps and drift, still hold); a plain route's is held."""
    import httpx

    from fugal_gateway.pricefeed import PriceRefresher, targets_for
    from tests.suppliers.test_pricefeed import SRC, Clock, Source

    entries = [{"supplier_id": "venice", "class": "aggregator", "price_source": SRC}]
    d = doc(subsidized=True, subsidy_note=NOTE)
    d["routes"][0]["upstream_model"] = "zai-org/GLM"
    src = Source("0.25", "0.55")  # Venice lowers its price, still above the $0.10 / $0.20 list
    http = httpx.AsyncClient(transport=src.transport())
    r = PriceRefresher(targets_for(parse_catalog(d), entries), str(tmp_path / "p.json"), http,
                       max_step=10, now=Clock())  # fmt: skip
    await r.run_once()
    entry = (await r.run_once())["routes"]["venice:x/m"]
    assert entry["held"] is None and entry["applied"]["in_pico"] == 250_000
