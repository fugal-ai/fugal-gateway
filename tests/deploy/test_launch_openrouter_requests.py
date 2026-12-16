"""Every OpenRouter request the shipped catalogue can make, built through the serving path
(``cli.build_suppliers`` on ``deploy/catalog.production.json`` and the production suppliers
file, as ``serve`` builds them): review 8, findings 1 and 2. Offline: bodies are built, never
sent."""

from __future__ import annotations

import pathlib

import pytest

from fugal_gateway import cli
from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.types import ProductKind, UpstreamRequest
from fugal_gateway.supplier_config import read_doc
from fugal_gateway.suppliers.openrouter import NEVER_PROVIDERS, max_price, official_in_force

ROOT = pathlib.Path(__file__).resolve().parents[2]
# Frozen (2026-12-13): the files as shipped through production-2026-12-10a, before the
# Venice and SayGM step (tests/deploy/test_catalogue_2026_12_13.py checks today's files).
CATALOG = load_catalog(
    ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-10a.json"
)
NAMED = {pid for pid, p in CATALOG.products.items() if p.kind is ProductKind.MODEL}


@pytest.fixture(scope="module")
def openrouter(tmp_path_factory):
    secrets = tmp_path_factory.mktemp("secrets")
    d = read_doc(
        str(ROOT / "tests" / "fixtures" / "deploy" / "suppliers.production-2026-12-10a.json"),
        secrets_dir=str(secrets),
    )
    built = cli.build_suppliers(CATALOG, list(d.entries), d.secrets_dir, openrouter_key_env="K")
    return built["openrouter"]


def plain_routes(sup):
    return [r for r in sup.routes() if sup.is_plain(r)]


def request(route, **kw) -> UpstreamRequest:
    return UpstreamRequest(
        model=route.upstream_model,
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=8,
        **kw,
    )


def test_every_named_model_has_exactly_one_plain_openrouter_route(openrouter):
    routes = plain_routes(openrouter)
    assert len(NAMED) == 52
    assert sorted(r.product_id for r in routes) == sorted(NAMED)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"provider": {"ignore": [], "max_price": {"prompt": 999, "completion": 999}}},
        {"provider": "x"},
    ],
)
def test_no_plain_openrouter_request_is_built_without_the_ignore_list_and_price_limit(
    openrouter, stream, extra
):
    official_for = official_in_force(CATALOG)
    for route in plain_routes(openrouter):
        body = openrouter.payload(route, request(route, stream=stream, extra=extra))
        assert set(NEVER_PROVIDERS) <= set(body["provider"]["ignore"]), route.route_id
        official = official_for(route)
        assert official is not None, route.route_id
        assert body["provider"]["max_price"] == max_price(official), route.route_id
