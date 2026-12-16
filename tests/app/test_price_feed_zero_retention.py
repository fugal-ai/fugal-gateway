"""``GET /v1/prices`` zero retention (2026-12-15, additive; opt-in; docs/WEB_CONTRACT.md):
each supplier entry's and ``key_suppliers`` entry's ``zero_retention`` (every route of it
keeps nothing and is of a class zero retention admits), each model row's ``zero_retention``
(zero retention is AVAILABLE: some supplier listed for it has it), and the top-level
``zero_retention.closed_models_available``. Same board, same selector: the default order
(``price``, ``suppliers[0]``) is cheapest first whatever zero retention there is."""

from __future__ import annotations

import random
from types import SimpleNamespace

from fugal_gateway import board as B
from fugal_gateway import cli
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.types import OPT_IN_ZDR_SUPPLIER_ID, SupplierClass
from fugal_gateway.handlers.limits import RateLimiter
from fugal_gateway.selection import DefaultSelector, HealthRegistry
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec

from .test_price_board import MAKER, MODEL, fixture
from .test_price_feed import feed


def _gw(*, with_zdr: bool, reseller_zdr: bool = False):
    """The board's fixture (MODEL = openai/gpt-6.1-sol: OpenRouter's pinned call, a
    reseller, the maker and two miners), plus, ``with_zdr``, a cloud supplier that keeps
    nothing at the maker's price (an opt-in zero-retention supplier as the feed sees it).
    ``reseller_zdr``: the reseller says it keeps nothing too (not on the whitelist)."""
    catalog, selector, pricing = fixture(cheap_miner_down=False)
    caps = frozenset({"stream", "tools"})
    suppliers = list(selector._suppliers)
    if reseller_zdr:
        reseller = next(s for s in suppliers if s.supplier_id == "cheaper")
        suppliers[suppliers.index(reseller)] = OpenAICompatSupplier(
            supplier_id="cheaper",
            cls=SupplierClass.RESELLER,
            base_url="https://cheaper.test/v1",
            key_env="CHEAPER_API_KEY",
            routes=[
                RouteSpec(
                    product_id=MODEL, price=reseller._priced()[0].price, caps=caps, zdr_policy=True
                )
            ],
        )
    if with_zdr:
        suppliers.append(
            OpenAICompatSupplier(
                supplier_id="cloud",
                cls=SupplierClass.CLOUD,
                base_url="https://cloud.test/v1",
                key_env="CLOUD_API_KEY",
                routes=[RouteSpec(product_id=MODEL, price=MAKER, caps=caps, zdr_policy=True)],
            )
        )
    selector = DefaultSelector(
        suppliers, cli.NoParity(), HealthRegistry(), random.Random(0), pricing=PricingConfig()
    )
    return SimpleNamespace(
        catalog=catalog,
        selector=selector,
        pricing=pricing,
        suppliers={s.supplier_id: s for s in suppliers},
        route_limiter=RateLimiter(100),
        client_ip=lambda request: "203.0.113.7",
    )


async def test_a_zero_retention_supplier_is_flagged_and_the_default_order_stays():
    _, before, _ = await feed(_gw(with_zdr=False))
    status, body, _ = await feed(_gw(with_zdr=True))
    assert status == 200
    row = {m["id"]: m for m in body["models"]}[MODEL]
    old = {m["id"]: m for m in before["models"]}[MODEL]
    # Cheapest first, as before: the same first supplier and the same price.
    assert row["suppliers"][0]["id"] == old["suppliers"][0]["id"] != "cloud"
    assert row["price"] == old["price"]
    flags = {e["id"]: e["zero_retention"] for e in row["suppliers"]}
    assert flags["cloud"] is True
    assert not any(v for k, v in flags.items() if k != "cloud")
    assert row["zero_retention"] is True and old["zero_retention"] is False
    keys = {e["id"]: e for e in body["key_suppliers"]}
    assert keys["cloud"]["zero_retention"] is True
    assert keys["openrouter"]["zero_retention"] is False  # the router's pinned call
    rows = {m["id"]: m for m in body["models"]}
    assert rows["fugal/auto"]["zero_retention"] is False
    avail = body["zero_retention"]["closed_models_available"]
    assert avail["on"] is True and avail["suppliers"] == ["cloud"]
    assert avail["makers"]["openai"] == {"on": True, "models": 1, "zero_retention_models": 1}


async def test_keeping_nothing_is_not_enough_outside_the_whitelist():
    """A reseller that says it keeps nothing is ``keeps_nothing`` but not
    ``zero_retention`` (a middleman still sees the request: owner decision 2026-12-05)."""
    _, body, _ = await feed(_gw(with_zdr=False, reseller_zdr=True))
    row = {m["id"]: m for m in body["models"]}[MODEL]
    cheaper = next(e for e in row["suppliers"] if e["id"] == "cheaper")
    assert cheaper["keeps_nothing"] is True and cheaper["zero_retention"] is False
    assert row["zero_retention"] is False
    avail = body["zero_retention"]["closed_models_available"]
    assert avail["on"] is False and avail["not_available"] == [MODEL]


def _row(mid, *, zr, on_sale=True, sid=OPT_IN_ZDR_SUPPLIER_ID):
    listed = [{"id": "saygm", "zero_retention": False}]
    if zr:
        listed.append({"id": sid, "zero_retention": True})
    return {"id": mid, "suppliers": listed if on_sale else []}


def test_the_switch_needs_zero_retention_available_on_every_closed_model_on_sale():
    rows = [
        _row("anthropic/claude-sonnet-5.5", zr=True),
        _row("openai/gpt-6-luna", zr=True),
        _row("google/gemini-4-neon", zr=False),
        _row("x-ai/grok-4.7", zr=True),
    ]
    got = B.zdr_closed_models_available(rows)
    assert got["on"] is False and got["not_available"] == ["google/gemini-4-neon"]
    assert got["suppliers"] == [OPT_IN_ZDR_SUPPLIER_ID]
    assert got["makers"]["x-ai"]["on"] and not got["makers"]["google"]["on"]
    rows[2] = _row("google/gemini-4-neon", zr=False, on_sale=False)  # off sale: not counted
    assert B.zdr_closed_models_available(rows)["on"] is True


def test_open_models_and_other_makers_are_outside_the_switch():
    rows = [
        _row("anthropic/claude-haiku-5.5", zr=True),
        _row("google/gemma-4-26b-a4b-it", zr=False),
        _row("openai/gpt-oss-120b", zr=False),
        _row("deepseek/deepseek-v4.1-flash-1017", zr=False),
    ]
    got = B.zdr_closed_models_available(rows)
    assert got["on"] is True and got["not_available"] == []
    assert not B.is_closed_model("google/gemma-4-26b-a4b-it")
    assert B.is_closed_model("x-ai/grok-4.3")
    assert B.zdr_closed_models_available([_row("deepseek/x", zr=True)])["on"] is False


def test_a_row_says_available_only_from_its_suppliers_as_shown():
    assert B.row_zero_retention(_row("openai/gpt-6-luna", zr=True)) is True
    assert B.row_zero_retention(_row("openai/gpt-6-luna", zr=False)) is False
    assert B.row_zero_retention({"id": "fugal/auto", "suppliers": []}) is False
    live = [{**_row("openai/gpt-6-luna", zr=False, on_sale=False), "zero_retention": False}]
    healthy = [{**_row("openai/gpt-6-luna", zr=True), "zero_retention": True}]
    shown = B.smooth_feed(live, healthy, {}, now=0.0)
    assert shown[0]["zero_retention"] is True  # smoothed suppliers, recomputed flag
