"""The 2026-12-15 E2EE products end to end in the gateway (owner decisions 2026-12-15):
a subsidized route bills the buyer at most retail and records the subsidy (cost minus
charge) against the day's allowance; past the allowance the product pauses (503
product_paused); a model without tools refuses tools 400 before any call; an E2EE product
refuses tool history and non-text content; the feed marks E2EE products and pauses. The
subsidized supplier is a plain fake host here (the mechanism is generic; Venice's E2EE
adapter has its own tests). Nothing reaches a network."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.billing.pricing import Policy, PricingConfig
from fugal_gateway.catalog import make_price_row, price_row_to_json
from fugal_gateway.config import GatewayConfig
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec

from . import world as W

SUB = "example/sub-8b"
E2EE = "example/sub-8b:e2ee-only"  # an e2ee product; its Venice route is never called here
SUB_RETAIL = make_price_row("retail/example/sub-8b/v1", 100_000, 200_000)
SUB_COST = make_price_row("cost/sub/sub-8b/v1", 300_000, 600_000)  # above retail
E2EE_RETAIL = make_price_row("retail/example/sub-8b:e2ee-only/v1", 100_000, 200_000)
E2EE_COST = make_price_row("cost/venice/sub-8b/v1", 50_000, 100_000)
NOTE = "owner approval test 2026-12-15"
MARKET = PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})
USAGE = Usage(input_tokens=12, output_tokens=5)  # the fake upstream's default report
COST = price(SUB_COST, USAGE)
BILL = price(SUB_RETAIL, USAGE)  # capped at the official price


def catalog_doc():
    doc = ORIGINAL()
    doc["products"] += [
        {
            "id": SUB,
            "kind": "model",
            "retail": price_row_to_json(SUB_RETAIL),
            "caps": ["stream"],
            "max_output_tokens": 100,
            "tools_allowance_tokens": 0,
        },
        {
            "id": E2EE,
            "kind": "model",
            "retail": price_row_to_json(E2EE_RETAIL),
            "caps": ["stream"],
            "max_output_tokens": 100,
            "tools_allowance_tokens": 0,
            "e2ee": True,
        },
    ]
    doc["routes"] += [
        {
            "route_id": f"sub:{SUB}",
            "supplier_id": "sub",
            "class": "host",
            "product_id": SUB,
            "upstream_model": "org/sub-8b",
            "cost_source": "priced",
            "price": price_row_to_json(SUB_COST),
            "subsidized": True,
            "subsidy_note": NOTE,
        },
        {
            "route_id": f"venice:{E2EE}",
            "supplier_id": "venice",
            "class": "aggregator",
            "product_id": E2EE,
            "upstream_model": "e2ee-sub-8b",
            "cost_source": "priced",
            "price": price_row_to_json(E2EE_COST),
        },
    ]
    return doc


ORIGINAL = W.catalog_doc


def build(tmp_path, monkeypatch, cap_pico: int):
    monkeypatch.setattr(W, "catalog_doc", catalog_doc)
    monkeypatch.setenv("SUB_API_KEY", W.RESELLER_KEY)
    up = W.answering(cost_text=None)
    sub = OpenAICompatSupplier(
        supplier_id="sub",
        cls=SupplierClass.HOST,
        base_url="https://sub.test/v1",
        key_env="SUB_API_KEY",
        routes=[
            RouteSpec(
                product_id=SUB,
                upstream_model="org/sub-8b",
                price=SUB_COST,
                caps=frozenset({"stream"}),
                subsidized=True,
            )
        ],  # fmt: skip
        transport=up.transport(),
        max_retries=0,
        backoff_s=0.0,
    )
    journal = tmp_path / "journal.sqlite"
    cfg = GatewayConfig(
        rate_limit_per_min=0, pick_queued=0, pick_queued_new=0, grace_s=0.3,
        journal_path=str(journal), max_running_paid=8, subsidy_daily_pico=cap_pico,
    )  # fmt: skip
    w = W.build_world(tmp_path, pricing=MARKET, config=cfg, more_suppliers={"sub": sub})
    # As serve wires it (cli.make_selector): the selector reads the gateway's allowance.
    w.gw.selector._subsidy = w.gw.subsidy  # tests only
    w.extra["sub"] = up
    w.paid(credit_micro=5_000_000)
    return w


@pytest.fixture
async def world(tmp_path, monkeypatch):
    w = build(tmp_path, monkeypatch, 1_000_000_000)  # $0.001 a day
    yield w
    await w.aclose()


def body(model=SUB, **kw):
    return {"model": model, "max_tokens": 50,
            "messages": [{"role": "user", "content": "hi"}], **kw}  # fmt: skip


def journal_subsidies(w) -> list[dict]:
    rows = w.journal._conn.execute("SELECT * FROM subsidies").fetchall()  # tests only
    return [dict(r) for r in rows]


async def test_the_buyer_pays_retail_and_the_house_records_the_subsidy(world, request_lines):
    r = await world.post("/v1/chat/completions", body())
    assert r.status_code == 200, r.text
    assert world.extra["sub"].calls == 1
    assert BILL < COST
    (line,) = [x for x in request_lines() if x.get("product") == SUB]
    assert line["bill_pico"] == BILL and line["cost_pico"] == COST
    assert line["subsidy_pico"] == COST - BILL and "shortfall_pico" not in line
    assert line["subsidy_held_pico"] >= COST - BILL
    (row,) = journal_subsidies(world)
    assert row["pico"] == COST - BILL and row["route_id"] == f"sub:{SUB}"
    budget = world.gw.subsidy
    assert budget.spent_today_pico() == COST - BILL and budget.held_pico() == 0
    assert "below_cost" not in world.gw.stats.anomalies


async def test_past_the_allowance_the_product_pauses_until_midnight(world):
    world.gw.subsidy.load()
    world.gw.subsidy.record(world.gw.subsidy.daily_pico)  # the day's allowance used up
    r = await world.post("/v1/chat/completions", body())
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["code"] == "product_paused" and "paused until 00:00 UTC" in err["message"]
    assert 0 < int(r.headers["retry-after"]) <= 86_400
    assert world.extra["sub"].calls == 0
    # The feed shows it paused, with no supplier.
    feed = (await world.get("/v1/prices")).json()
    row = next(m for m in feed["models"] if m["id"] == SUB)
    assert row["paused"] == {"reason": "daily_subsidy_allowance_used",
                             "until": world.gw.subsidy.resets_at()}  # fmt: skip
    assert row["suppliers"] == [] and row["price"] is None


async def test_a_request_whose_worst_case_does_not_fit_is_paused_too(tmp_path, monkeypatch):
    w = build(tmp_path, monkeypatch, COST - BILL)  # less than any request's worst case
    try:
        r = await w.post("/v1/chat/completions", body())
        assert r.status_code == 503 and r.json()["error"]["code"] == "product_paused"
        assert w.extra["sub"].calls == 0 and w.gw.subsidy.held_pico() == 0
    finally:
        await w.aclose()


async def test_without_an_allowance_a_subsidized_product_is_never_served(tmp_path, monkeypatch):
    w = build(tmp_path, monkeypatch, 0)  # the default
    try:
        r = await w.post("/v1/chat/completions", body())
        assert r.status_code == 503 and r.json()["error"]["code"] == "product_paused"
        assert w.extra["sub"].calls == 0
    finally:
        await w.aclose()


async def test_the_subsidy_never_counts_toward_a_starter_accounts_brake(world):
    world.sb.purchased = set()  # nobody has bought credit: the starter brake applies
    r = await world.post("/v1/chat/completions", body())
    assert r.status_code == 200, r.text
    assert await world.gw.absorbed_total(W.USER) == 0
    assert world.gw.subsidy.spent_today_pico() == COST - BILL


@pytest.mark.parametrize("model", [SUB, E2EE])
async def test_tools_are_refused_400_before_anything_is_called(world, model):
    tools = [{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}]
    r = await world.post("/v1/chat/completions", body(model, tools=tools))
    assert r.status_code == 400
    err = r.json()["error"]
    assert err["code"] == "tools_not_supported" and "does not take tools" in err["message"]
    assert world.extra["sub"].calls == 0 and world.gw.subsidy.held_pico() == 0


async def test_an_e2ee_product_refuses_earlier_tool_calls_and_images(world):
    history = [
        {"role": "user", "content": "weather?"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "sunny"},
        {"role": "user", "content": "thanks"},
    ]  # fmt: skip
    r = await world.post("/v1/chat/completions", {**body(E2EE), "messages": history})
    assert r.status_code == 400 and r.json()["error"]["code"] == "tools_not_supported"
    png = {"url": "data:image/png;base64,iVBORw0KGgo="}
    parts = [{"type": "text", "text": "what is this"}, {"type": "image_url", "image_url": png}]
    image = [{"role": "user", "content": parts}]
    r = await world.post("/v1/chat/completions", {**body(E2EE), "messages": image})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "unsupported_content"
    assert "end-to-end encrypted" in r.json()["error"]["message"]


async def test_the_feed_marks_e2ee_products_and_the_switch_says_why_it_is_off(world):
    feed = (await world.get("/v1/prices")).json()
    rows = {m["id"]: m for m in feed["models"]}
    assert rows[E2EE]["e2ee"] is True and rows[E2EE]["sealed"] is True
    assert rows[E2EE]["paused"] is None
    assert rows[SUB]["e2ee"] is False and rows[SUB]["sealed"] is False
    assert rows[W.MODEL]["e2ee"] is False and rows[W.MODEL]["paused"] is None
    # The E2EE product has no supplier here (no Venice adapter): not on sale, so off.
    sw = feed["e2ee"]["open_models"]
    assert sw["on"] is False and sw["off"] == [E2EE] and sw["models"] == []
    json.dumps(feed)  # plain JSON throughout


async def test_an_over_delivering_subsidized_route_bills_max_tokens_and_pays_the_rest(
    world, request_lines
):
    """The 15e blocker's billing rule on a priced, subsidized route: the supplier says it
    produced 500 output tokens for a request of max_tokens 50. The buyer is billed 50 at the
    official price; the house's cost is all 500 at the supplier's row, and the difference is
    recorded as subsidy (cost minus charge), never hidden."""
    up = world.extra["sub"]
    up.usage = {"prompt_tokens": 12, "completion_tokens": 500, "total_tokens": 512}
    r = await world.post("/v1/chat/completions", body(max_tokens=50))
    assert r.status_code == 200, r.text
    (line,) = [x for x in request_lines() if x.get("product") == SUB]
    reported = Usage(input_tokens=12, output_tokens=500)
    billed = Usage(input_tokens=12, output_tokens=50)
    assert line["cost_pico"] == price(SUB_COST, reported)
    assert line["bill_pico"] == price(SUB_RETAIL, billed)
    assert line["usage_capped"]["output_bound"] == 50
    assert line["subsidy_pico"] == price(SUB_COST, reported) - price(SUB_RETAIL, billed)
    assert world.gw.subsidy.spent_today_pico() == line["subsidy_pico"]
