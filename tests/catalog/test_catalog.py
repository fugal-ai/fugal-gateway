"""Catalog loading: schema, hashes, duplicates, aliases, unknown models."""

import copy
import json
import pathlib

import jsonschema
import pytest

from fugal_gateway.catalog import (
    Catalog,
    CatalogError,
    UnknownProduct,
    catalog_schema,
    load_catalog,
    make_price_row,
    parse_catalog,
    parse_catalog_text,
    price_row_to_json,
)
from fugal_gateway.contracts.types import (
    AUTO_ALIASES,
    AUTO_PRODUCT_ID,
    CostSource,
    ProductKind,
    SupplierClass,
)

EXAMPLE = pathlib.Path(__file__).parents[2] / "data" / "catalog.example.json"


def _row(rid, i, o, c=None):
    return price_row_to_json(make_price_row(rid, i, o, c))


def minimal():
    return {
        "schema": "fugal.gateway.catalog/1",
        "version": "test-1",
        "products": [
            {"id": AUTO_PRODUCT_ID, "kind": "auto"},
            {
                "id": "x/m",
                "kind": "model",
                "retail": _row("retail/x/m", 10, 40, 1),
                "tools_allowance_tokens": 0,
            },
        ],
        "routes": [
            {
                "route_id": "agg:x/m",
                "supplier_id": "agg",
                "class": "aggregator",
                "product_id": "x/m",
                "upstream_model": "x/m",
                "cost_source": "reported",
            },
            {
                "route_id": "host:x/m",
                "supplier_id": "host",
                "class": "attested_host",
                "product_id": "x/m",
                "upstream_model": "org/m",
                "cost_source": "priced",
                "price": _row("cost/host/x/m", 5, 20),
            },
        ],
    }


def test_schema_is_valid_draft_2020_12():
    jsonschema.Draft202012Validator.check_schema(catalog_schema())


def test_example_catalog_loads():
    cat = load_catalog(EXAMPLE)
    assert isinstance(cat, Catalog)
    assert "EXAMPLE" in cat.note
    assert cat.auto.kind is ProductKind.AUTO and cat.auto.retail is None
    named = [p for p in cat.products.values() if p.kind is ProductKind.MODEL]
    assert 3 <= len(named) <= 6
    # Two rows carry real, dated capability observations (the walkthrough lab, 2026-11-29)
    # so a product added later starts from true data.
    haiku = cat.products["anthropic/claude-haiku-5.5"].capabilities
    assert haiku["refuses_params"] == ["temperature", "top_p", "top_k"]
    assert haiku["thinking"] == "adaptive" and "2026-11-29" in haiku["source"]
    gemini = cat.products["google/gemini-3.8-flash"].capabilities
    assert gemini["efforts"] == ["low", "high"] and gemini["probe"]["max_tokens"] == 512
    assert all(p.retail is not None for p in named)
    classes = {r.cls for r in cat.routes}
    assert {
        SupplierClass.AGGREGATOR,
        SupplierClass.RESELLER,
        SupplierClass.ATTESTED_HOST,
    } <= classes
    assert len(cat.sha256) == 64


def test_minimal_builds_typed_objects():
    cat = parse_catalog(minimal())
    p = cat.product("x/m")
    assert p.retail.in_pico == 10 and p.retail.cached_in_pico == 1
    assert p.retail.row_id == "retail/x/m" and len(p.retail.sha256) == 64
    host = cat.route("host:x/m")
    assert host.cost_source is CostSource.PRICED and host.price.out_pico == 20
    assert [r.route_id for r in cat.routes_for("x/m")] == ["agg:x/m", "host:x/m"]
    assert set(cat.price_rows) == {"retail/x/m", "cost/host/x/m"}


@pytest.mark.parametrize("alias", (AUTO_PRODUCT_ID, *AUTO_ALIASES))
def test_aliases_resolve_to_one_product(alias):
    cat = parse_catalog(minimal())
    assert cat.product(alias) is cat.auto
    assert cat.is_auto(alias)


@pytest.mark.parametrize("model", ["x/unknown", "", "X/M", "fugal/Auto", None, 7])
def test_unknown_model_raises(model):
    cat = parse_catalog(minimal())
    with pytest.raises(UnknownProduct):
        cat.product(model)


def test_routes_for_unknown_product_raises():
    with pytest.raises(UnknownProduct):
        parse_catalog(minimal()).routes_for("nope")


def test_hash_mismatch_refused():
    doc = minimal()
    doc["products"][1]["retail"]["in_pico"] = 9  # changed price, stale hash
    with pytest.raises(CatalogError, match="sha256 mismatch"):
        parse_catalog(doc)


def test_route_hash_mismatch_refused():
    doc = minimal()
    doc["routes"][1]["price"]["sha256"] = "0" * 64
    with pytest.raises(CatalogError, match="sha256 mismatch"):
        parse_catalog(doc)


def test_renamed_row_needs_new_hash():
    doc = minimal()
    doc["products"][1]["retail"]["row_id"] = "retail/x/m2"
    with pytest.raises(CatalogError, match="sha256 mismatch"):
        parse_catalog(doc)


def test_duplicate_product_refused():
    doc = minimal()
    dup = copy.deepcopy(doc["products"][1])
    dup["retail"] = _row("retail/x/m-other", 1, 1)
    doc["products"].append(dup)
    with pytest.raises(CatalogError, match="duplicate product"):
        parse_catalog(doc)


def test_duplicate_route_refused():
    doc = minimal()
    doc["routes"].append(copy.deepcopy(doc["routes"][0]))
    with pytest.raises(CatalogError, match="duplicate route"):
        parse_catalog(doc)


def test_duplicate_row_id_refused():
    doc = minimal()
    doc["routes"][1]["price"] = _row("retail/x/m", 10, 40, 1)
    with pytest.raises(CatalogError, match="duplicate price row"):
        parse_catalog(doc)


def test_duplicate_json_key_refused():
    text = json.dumps(minimal())
    text = text.replace('"version": "test-1"', '"version": "test-1", "version": "test-2"')
    with pytest.raises(CatalogError, match="duplicate JSON key"):
        parse_catalog_text(text)


def test_priced_route_without_price_refused():
    doc = minimal()
    del doc["routes"][1]["price"]
    with pytest.raises(CatalogError, match="price"):
        parse_catalog(doc)


def test_named_model_without_retail_refused():
    doc = minimal()
    del doc["products"][1]["retail"]
    with pytest.raises(CatalogError):
        parse_catalog(doc)


def test_auto_with_retail_refused():
    doc = minimal()
    doc["products"][0]["retail"] = _row("retail/auto", 1, 1)
    with pytest.raises(CatalogError):
        parse_catalog(doc)


def test_missing_auto_refused():
    doc = minimal()
    del doc["products"][0]
    with pytest.raises(CatalogError, match="fugal/auto"):
        parse_catalog(doc)


def test_auto_under_another_id_refused():
    doc = minimal()
    doc["products"][0]["id"] = "other/auto"
    with pytest.raises(CatalogError, match="auto product"):
        parse_catalog(doc)


@pytest.mark.parametrize("alias", AUTO_ALIASES)
def test_alias_cannot_be_a_named_model(alias):
    doc = minimal()
    doc["products"].append(
        {
            "id": alias,
            "kind": "model",
            "retail": _row("retail/a", 1, 1),
            "tools_allowance_tokens": 0,
        }
    )
    with pytest.raises(CatalogError, match="reserved"):
        parse_catalog(doc)


def test_route_for_unknown_product_refused():
    doc = minimal()
    doc["routes"][0]["product_id"] = "x/missing"
    with pytest.raises(CatalogError, match="unknown product"):
        parse_catalog(doc)


def test_miner_route_refused():
    doc = minimal()
    doc["routes"][0]["class"] = "miner"
    with pytest.raises(CatalogError):
        parse_catalog(doc)


def test_float_literal_refused():
    text = json.dumps(minimal()).replace('"in_pico": 5,', '"in_pico": 5.0,')
    assert "5.0" in text
    with pytest.raises(CatalogError, match="float"):
        parse_catalog_text(text)


def test_float_object_refused():
    doc = minimal()
    doc["routes"][1]["price"]["in_pico"] = 5.0
    with pytest.raises(CatalogError):
        parse_catalog(doc)


def test_bool_amount_refused():
    doc = minimal()
    doc["routes"][1]["price"]["in_pico"] = True
    with pytest.raises(CatalogError):
        parse_catalog(doc)


def test_negative_amount_refused():
    doc = minimal()
    doc["routes"][1]["price"]["in_pico"] = -1
    with pytest.raises(CatalogError):
        parse_catalog(doc)


def test_route_caps_default_to_product_caps():
    doc = minimal()
    doc["products"][1]["caps"] = ["stream", "tools"]
    doc["routes"][1]["caps"] = ["stream"]
    cat = parse_catalog(doc)
    assert cat.route("agg:x/m").caps == frozenset({"stream", "tools"})
    assert cat.route("host:x/m").caps == frozenset({"stream"})


def test_catalog_hash_is_stable_and_content_bound():
    a = parse_catalog(minimal())
    b = parse_catalog(minimal())
    assert a.sha256 == b.sha256
    doc = minimal()
    doc["version"] = "test-2"
    assert parse_catalog(doc).sha256 != a.sha256


def test_wrong_schema_id_refused():
    doc = minimal()
    doc["schema"] = "fugal.gateway.catalog/2"
    with pytest.raises(CatalogError):
        parse_catalog(doc)


@pytest.mark.parametrize(
    "row, rate",
    [
        (_row("cost/host/x/m", 11, 20), "input"),
        (_row("cost/host/x/m", 5, 41), "output"),
        (_row("cost/host/x/m", 5, 20, 2), "cached input"),
    ],
)
def test_a_priced_route_above_retail_is_refused_at_load(row, rate):
    # Under the market policy the bill is capped at retail: such a route sells below cost.
    doc = minimal()
    doc["routes"][1]["price"] = row
    with pytest.raises(CatalogError, match=f"its {rate} rate is above the product's retail"):
        parse_catalog(doc)
    # At or under retail on every rate is fine, and so is a route stating no cached rate.
    doc["routes"][1]["price"] = _row("cost/host/x/m", 10, 40)
    parse_catalog(doc)


def test_free_tier_is_the_router_unless_a_product_is_marked():
    cat = parse_catalog(minimal())
    assert cat.free_tier_allows(AUTO_PRODUCT_ID) and cat.free_tier_allows("fugu2")
    assert not cat.free_tier_allows("x/m")
    doc = minimal()
    doc["products"][1]["free_tier"] = True
    assert parse_catalog(doc).free_tier_allows("x/m")
    doc["products"][1]["free_tier"] = "yes"
    with pytest.raises(CatalogError, match="schema"):
        parse_catalog(doc)
