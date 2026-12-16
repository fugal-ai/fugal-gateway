"""The selector against the real supplier adapters' route lists and the fake picker.
Routes are only listed here: nothing is sent anywhere."""

import random

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    AUTO_PRODUCT_ID,
    CostSource,
    Product,
    ProductKind,
    SelectionInput,
    SupplierClass,
    TrustTier,
)
from fugal_gateway.selection import (
    DefaultSelector,
    FileParityIndex,
    HealthRegistry,
    pinned_route,
    record_path,
)
from fugal_gateway.suppliers.base import RouteSpec
from fugal_gateway.suppliers.mock import MockSupplier
from fugal_gateway.suppliers.openrouter import OpenRouterSupplier
from tests.fakes.picker import FakePicker

from .helpers import PUBLIC_KEYS, UPSTREAM_HOST, grant

MODEL = "openai/gpt-6.1-sol"
AUTO = Product(id=AUTO_PRODUCT_ID, kind=ProductKind.AUTO, caps=frozenset({"tools", "stream"}))
NAMED = Product(id=MODEL, kind=ProductKind.MODEL, retail=PriceRow(1_250_000, 10_000_000))


def world(tmp_path):
    openrouter = OpenRouterSupplier(
        routes=[
            RouteSpec(product_id=MODEL),
            # A configuration that marks its own route pinned must not be believed.
            RouteSpec(product_id=MODEL, route_id="openrouter:claims-pinned", pinned=True),
        ]
    )
    maker = MockSupplier(
        supplier_id="openai",
        cls=SupplierClass.MAKER,
        host=UPSTREAM_HOST,  # the host the test records name
        routes=[
            RouteSpec(
                product_id=MODEL, upstream_model="gpt-6.1-sol", price=PriceRow(1_000_000, 8_000_000)
            )
        ],
    )
    reseller = MockSupplier(
        supplier_id="cheaper",
        cls=SupplierClass.RESELLER,
        host=UPSTREAM_HOST,
        routes=[RouteSpec(product_id=MODEL, price=PriceRow(500_000, 4_000_000))],
    )
    sel = DefaultSelector(
        [openrouter, maker, reseller],
        FileParityIndex(tmp_path, PUBLIC_KEYS, reload_interval_s=0),
        HealthRegistry(),
        random.Random(0),
    )
    return sel, openrouter, maker, reseller


def test_named_model_over_real_adapters(tmp_path):
    sel, *_ = world(tmp_path)
    direct = sel.select(SelectionInput(product=NAMED, pick=None, tier=TrustTier.DIRECT))
    assert [r.route_id for r in direct][0] == f"openai:{MODEL}"
    assert {r.supplier_id for r in direct} == {"openai", "openrouter"}
    everything = sel.select(SelectionInput(product=NAMED, pick=None, tier=TrustTier.ALL))
    assert everything[0].route_id == f"cheaper:{MODEL}" and len(everything) == 4


def test_auto_over_real_adapters(tmp_path):
    sel, openrouter, maker, reseller = world(tmp_path)
    pick = FakePicker(always=f"{MODEL}@high").pick("q", max_tokens=None, client_system=None)
    ask = SelectionInput(product=AUTO, pick=pick, tier=TrustTier.ALL)
    pinned = pinned_route(pick, caps=AUTO.caps)

    assert sel.select(ask) == [pinned]
    assert pinned.supplier_id == openrouter.supplier_id and pinned.cls is openrouter.cls
    assert pinned.cost_source is CostSource.REPORTED and pinned.upstream_model == MODEL

    # Default route ids contain a slash; the record path nests and still resolves.
    maker_route = maker.routes()[0]
    path = grant(tmp_path, maker_route, pick)
    assert path == record_path(tmp_path, pick.request_sha256, f"openai:{MODEL}")
    assert path.parent.name == "openai:openai"
    assert sel.select(ask) == [maker_route, pinned]

    # A genuine record does not rescue the route that called itself pinned.
    liar = next(r for r in openrouter.routes() if r.pinned)
    grant(tmp_path, liar, pick)
    assert sel.select(ask) == [maker_route, pinned]

    # The reseller gets in only with its own record, and only on the `all` tier.
    grant(tmp_path, reseller.routes()[0], pick)
    assert [r.supplier_id for r in sel.select(ask)] == ["cheaper", "openai", "openrouter"]
    direct = SelectionInput(product=AUTO, pick=pick, tier=TrustTier.DIRECT)
    assert sel.select(direct) == [maker_route, pinned]

    # The same question with a smaller budget is still the same entry: the hash a record is
    # keyed on is the entry's own, so the same records apply. The selector needs the
    # entry's request to check that only the budget differs; without it, it stays pinned.
    picker = FakePicker(always=f"{MODEL}@high")
    small = picker.pick("q", max_tokens=256, client_system=None)
    assert small.request_fields["max_tokens"] == 256
    assert small.request_sha256 == pick.request_sha256
    capped = SelectionInput(product=AUTO, pick=small, tier=TrustTier.ALL)
    assert sel.select(capped) == [pinned_route(small, caps=AUTO.caps)]
    checked = DefaultSelector(
        [openrouter, maker, reseller],
        FileParityIndex(tmp_path, PUBLIC_KEYS, reload_interval_s=0),
        HealthRegistry(),
        random.Random(0),
        entry_request=picker.entry_request,
    )
    assert [r.supplier_id for r in checked.select(capped)] == ["cheaper", "openai", "openrouter"]
