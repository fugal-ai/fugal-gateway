"""The price board (``fugal-gateway routes``): every route per product, its prices and
eligibility, and the route selection itself would call for a key that allows every
supplier (presets were removed on 2026-12-14).

Fixture: one product served by OpenRouter (pinned aggregator, cost reported after the
call), two gateway-side suppliers (a reseller and a maker) and two miners at different
prices, one of the miners with an open circuit."""

from __future__ import annotations

import json
import random

from fugal_gateway import board as B
from fugal_gateway import cli
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog import parse_catalog
from fugal_gateway.catalog.prices import make_price_row
from fugal_gateway.contracts.types import (
    CostSource,
    SelectionInput,
    SupplierClass,
    SupplierRoute,
    TrustTier,
)
from fugal_gateway.selection import DefaultSelector, HealthRegistry
from fugal_gateway.suppliers import OpenAICompatSupplier, OpenRouterSupplier, RouteSpec
from tests.app import world as W

MODEL = W.MODEL  # list price 1.25 in / 10 out per million tokens
RESELLER = make_price_row("cost/cheaper/v1", 500_000, 4_000_000)  # 0.50 / 4.00
MAKER = make_price_row("cost/maker/v1", 1_000_000, 8_000_000)  # 1.00 / 8.00
MINER_CHEAP = make_price_row("miner/cheap", 375_000, 3_000_000)  # 0.375 / 3.00
MINER_DEAR = make_price_row("miner/dear", 875_000, 7_000_000)  # 0.875 / 7.00
HOT_A = "5FcheapMinerHotkeyAAAAAAAAAAAAAAAAAAAAAAAAAAA"
HOT_B = "5FdearMinerHotkeyBBBBBBBBBBBBBBBBBBBBBBBBBBBB"


class Miners:
    """A stand-in for the miner relay supplier: routes only (the board calls nothing)."""

    supplier_id = "miner"
    cls = SupplierClass.MINER

    def __init__(self, routes):
        self._routes = routes

    def routes(self):
        return self._routes


def miner_route(worker: str, hotkey: str, row, upstream=SupplierClass.MAKER) -> SupplierRoute:
    return SupplierRoute(
        route_id=f"miner:{worker}:openai:{MODEL}",
        supplier_id="miner",
        cls=SupplierClass.MINER,
        product_id=MODEL,
        upstream_model="gpt-6.1-sol",
        cost_source=CostSource.PRICED,
        price=row,
        caps=frozenset({"stream", "tools"}),
        miner_hotkey=hotkey,
        worker_id=worker,
        upstream_class=upstream,
    )


def fixture(*, cheap_miner_down: bool, pricing=None, cheap_upstream=SupplierClass.MAKER):
    catalog = parse_catalog(json.loads(json.dumps(W.catalog_doc())))
    caps = frozenset({"stream", "tools"})
    suppliers = [
        OpenRouterSupplier(routes=[RouteSpec(product_id=MODEL, caps=caps)]),
        OpenAICompatSupplier(
            supplier_id="cheaper",
            cls=SupplierClass.RESELLER,
            base_url="https://cheaper.test/v1",
            key_env="CHEAPER_API_KEY",
            routes=[RouteSpec(product_id=MODEL, price=RESELLER, caps=caps)],
        ),
        OpenAICompatSupplier(
            supplier_id="maker",
            cls=SupplierClass.MAKER,
            base_url="https://maker.test/v1",
            key_env="MAKER_API_KEY",
            routes=[RouteSpec(product_id=MODEL, price=MAKER, caps=caps)],
        ),
        Miners(
            [
                miner_route("wk_a", HOT_A, MINER_CHEAP, cheap_upstream),
                miner_route("wk_b", HOT_B, MINER_DEAR),
            ]
        ),
    ]
    health = HealthRegistry()
    if cheap_miner_down:
        B.apply_marks(health, {"open": [f"miner:wk_a:openai:{MODEL}"], "saturated": []})
    pricing = pricing or PricingConfig()
    selector = DefaultSelector(suppliers, cli.NoParity(), health, random.Random(0), pricing=pricing)
    return catalog, selector, pricing


def board_for(product_id: str, **kw) -> B.ProductBoard:
    catalog, selector, pricing = fixture(**kw)
    return next(b for b in B.build_board(catalog, selector, pricing) if b.product_id == product_id)


def test_every_route_is_listed_with_its_kind_tier_and_prices():
    b = board_for(MODEL, cheap_miner_down=True)
    assert (b.list_in, b.list_out) == ("1.25", "10")
    by_id = {r.route_id: r for r in b.routes}
    assert set(by_id) == {
        f"openrouter:{MODEL}",
        f"cheaper:{MODEL}",
        f"maker:{MODEL}",
        f"miner:wk_a:openai:{MODEL}",
        f"miner:wk_b:openai:{MODEL}",
    }
    pinned = by_id[f"openrouter:{MODEL}"]
    assert pinned.kind == "pinned aggregator" and pinned.tier_needed == "direct"
    assert pinned.supplier_in is None  # reported after the call
    assert (pinned.buyer_in, pinned.buyer_out) == ("1.75", "14")  # list x 1.4 (legacy margin)
    assert "estimated at list" in pinned.note
    cheaper = by_id[f"cheaper:{MODEL}"]
    assert cheaper.kind == "gateway-side reseller" and cheaper.tier_needed == "all"
    assert (cheaper.supplier_in, cheaper.supplier_out) == ("0.5", "4")
    assert (cheaper.buyer_in, cheaper.buyer_out) == ("0.525", "4.2")  # cost + 5%
    assert cheaper.eligible_all == "yes"
    maker = by_id[f"maker:{MODEL}"]
    assert (maker.buyer_in, maker.buyer_out) == ("1.05", "8.4")
    down = by_id[f"miner:wk_a:openai:{MODEL}"]
    assert down.kind == "miner 5FcheapM -> maker" and down.eligible_all.startswith("circuit open")
    dear = by_id[f"miner:wk_b:openai:{MODEL}"]
    assert (dear.buyer_in, dear.buyer_out) == ("0.91875", "7.35")
    assert dear.eligible_all == "yes"


def test_the_choice_is_what_select_itself_returns():
    catalog, selector, pricing = fixture(cheap_miner_down=True)
    b = next(x for x in B.build_board(catalog, selector, pricing) if x.product_id == MODEL)
    product = catalog.product(MODEL)
    ordered = selector.select(SelectionInput(product=product, pick=None, tier=TrustTier.ALL))
    assert b.choice_all == ordered[0].route_id
    assert b.order_all == [r.route_id for r in ordered]  # who serves, then the failover order
    # The cheap miner is out; the reseller (0.525 + 4.2) undercuts the dearer miner
    # (0.91875 + 7.35).
    assert b.choice_all == f"cheaper:{MODEL}"
    assert b.order_all[1] == f"miner:wk_b:openai:{MODEL}"


def test_with_every_route_healthy_the_cheapest_miner_wins():
    b = board_for(MODEL, cheap_miner_down=False)
    assert b.choice_all == f"miner:wk_a:openai:{MODEL}"
    assert b.ties_all == []


def test_equal_prices_are_a_random_pick_and_the_board_says_so():
    catalog, selector, pricing = fixture(cheap_miner_down=False)
    twin = miner_route("wk_c", "5FtwinMinerHotkeyCCCCCCCCCCCCCCCCCCCCCCCCCCCC", MINER_CHEAP)
    selector._suppliers[3]._routes.append(twin)  # tests only: a third miner, same price
    b = next(x for x in B.build_board(catalog, selector, pricing) if x.product_id == MODEL)
    assert sorted(b.ties_all) == sorted([f"miner:wk_a:openai:{MODEL}", twin.route_id])
    text = B.board_text([b])
    assert "a random pick each request among" in text


def test_the_router_product_says_picks_stay_pinned():
    b = board_for("fugal/auto", cheap_miner_down=False)
    assert b.routes == [] and "stay on the pinned OpenRouter call" in b.note
    assert "parity record" in b.note


def test_text_and_json_render():
    catalog, selector, pricing = fixture(cheap_miner_down=True)
    boards = B.build_board(catalog, selector, pricing)
    text = B.board_text(boards, ["header line"])
    assert text.startswith("header line")
    assert f"selection for a key that allows every supplier: cheaper:{MODEL}" in text
    assert f"then, on failure, in order: miner:wk_b:openai:{MODEL}" in text
    assert "direct-tier" not in text and "preset" not in text
    doc = json.loads(json.dumps(B.board_json(boards)))
    assert [p["product_id"] for p in doc][0] == "fugal/auto"


def test_the_cli_command_builds_the_board_from_the_serving_configuration(tmp_path):
    (tmp_path / "catalog.json").write_text(json.dumps(W.catalog_doc()))
    (tmp_path / "suppliers.json").write_text(json.dumps(W.SUPPLIERS_DOC))
    env = {
        "FUGAL_GATEWAY_CATALOG": str(tmp_path / "catalog.json"),
        "FUGAL_GATEWAY_SUPPLIERS": str(tmp_path / "suppliers.json"),
        "FUGAL_GATEWAY_PORT": "1",  # nothing listens: live marks are unknown
    }

    class Out:
        text = ""

        def write(self, s):
            self.text += s

    out = Out()
    assert cli.main(["routes"], env, out) == 0
    assert "live circuit marks: unknown" in out.text and f"== {MODEL}" in out.text
    out = Out()
    assert cli.main(["routes", "--json", "--offline"], env, out) == 0
    doc = json.loads(out.text)
    assert doc["live_marks"] is False and doc["miner_supply"] is False
    model = next(p for p in doc["products"] if p["product_id"] == MODEL)
    assert {r["supplier_id"] for r in model["routes"]} >= {"openrouter", "cheaper"}


def test_routes_reads_the_serving_units_environment(tmp_path, monkeypatch):
    """Review of #4: `sudo fugal-gateway routes` alone had no catalog and looked for the old
    server's port. `--from-unit` takes Environment= and EnvironmentFile= from systemd, the
    files overriding the lines, as systemd applies them."""
    (tmp_path / "catalog.json").write_text(json.dumps(W.catalog_doc()))
    (tmp_path / "suppliers.json").write_text(json.dumps(W.SUPPLIERS_DOC))
    env_file = tmp_path / "gateway.env"
    env_file.write_text("# comment\nFUGAL_BILL_MARGIN=1.4\nFUGAL_GATEWAY_PORT=1\n")
    shown = {
        "Environment": (
            f"FUGAL_GATEWAY_PORT=8190 FUGAL_GATEWAY_CATALOG={tmp_path / 'catalog.json'} "
            f'"FUGAL_GATEWAY_SUPPLIERS={tmp_path / "suppliers.json"}"\n'
        ),
        "EnvironmentFiles": f"{env_file} (ignore_errors=no)\n",
    }
    calls = []

    class Done:
        def __init__(self, out):
            self.returncode, self.stdout = 0, out

    def fake_run(argv, **kw):
        calls.append(argv)
        return Done(shown[argv[4]])

    env = cli.unit_environment("fugal-gateway.service", run=fake_run)
    assert calls[0][:3] == ["systemctl", "show", "fugal-gateway.service"]
    assert env["FUGAL_GATEWAY_CATALOG"] == str(tmp_path / "catalog.json")
    assert env["FUGAL_GATEWAY_PORT"] == "1"  # the env file overrides Environment=
    assert env["FUGAL_BILL_MARGIN"] == "1.4"

    seen_ports = []
    monkeypatch.setattr(cli, "unit_environment", lambda unit: env)
    monkeypatch.setattr(cli, "live_route_marks", lambda port: seen_ports.append(port))

    class Out:
        text = ""

        def write(self, s):
            self.text += s

    out = Out()
    assert cli.main(["routes", "--from-unit", "fugal-gateway.service"], {}, out) == 0
    assert seen_ports == [1] and f"== {MODEL}" in out.text


def test_parse_env_file():
    assert cli.parse_env_file("A=1\n# x\n\nB='two words'\nC=\"q\"\nbad\n") == {
        "A": "1",
        "B": "two words",
        "C": "q",
    }
