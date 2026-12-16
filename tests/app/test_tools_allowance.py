"""The maker's hidden tool-use system prompt (2026-12-05, review of ce72337).

Anthropic adds a tool-use system prompt whenever a request carries tools (its pricing page,
Tool use pricing, read 2026-12-05: 286 tokens on Haiku, Sonnet and Opus 5.5 with
tool_choice auto or none, 406 on Haiku 5.5 with any or tool). The catalog's
``tools_allowance_tokens`` (512 on those, 1024 on Fable 5.2) is added to the input
allowance whenever tools are present: the upper bound and the reservation count it."""

from __future__ import annotations

import dataclasses
import json
import pathlib

import pytest

from fugal_gateway.catalog import load_catalog
from fugal_gateway.catalog.products import CatalogError

from . import world as W
from .test_never_purchased import reservations, starter
from .test_prompt_caching import MARKET, SONNET, caching_model, direct

TOOL = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    yield w
    await w.aclose()


def with_tools_allowance(world, n: int | None) -> None:
    cat = world.gw.catalog
    p = cat.products[W.MODEL]
    products = {**cat.products, W.MODEL: dataclasses.replace(p, tools_allowance_tokens=n)}
    world.gw.catalog = dataclasses.replace(cat, products=products)


def test_the_production_catalog_carries_the_makers_figures():
    cat = load_catalog(ROOT / "deploy/catalog.production.json")
    got = {pid: p.tools_allowance_tokens for pid, p in cat.products.items()}
    assert got["anthropic/claude-haiku-5.5"] == 512
    assert got["anthropic/claude-sonnet-5.5"] == 512
    assert got["anthropic/claude-opus-5.5"] == 512
    assert got["anthropic/claude-fable-5.2"] == 1024
    # Every figure is above the maker's published one with a margin (406 the largest for
    # the 5.5 family, 804 the table's largest for the unlisted Fable 5.2).
    assert all(v in (0, None) for pid, v in got.items() if not pid.startswith("anthropic/"))


def test_a_bad_figure_is_refused(tmp_path):
    doc = json.loads((ROOT / "deploy/catalog.production.json").read_text())
    doc["products"][0]["tools_allowance_tokens"] = -1
    (tmp_path / "c.json").write_text(json.dumps(doc))
    with pytest.raises(CatalogError):
        load_catalog(tmp_path / "c.json")


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
async def test_tools_add_the_allowance_to_the_reservation(world, monkeypatch, path):
    seen = reservations(monkeypatch)
    caching_model(world, "explicit", retail=SONNET)
    starter(world, 1_000_000, bought=False)
    body = {"model": W.MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    if path == "/v1/messages":
        tools = {"tools": [{"name": "f", "input_schema": {"type": "object"}}]}
    else:
        tools = {"tools": [TOOL]}
    reserved = []
    for n, extra in [(None, {}), (512, {}), (None, tools), (512, tools)]:
        with_tools_allowance(world, n)
        r = await world.post(path, {**body, **extra}, direct())
        assert r.status_code == 200, r.text
        reserved.append(seen[-1].reserved_input_tokens)
    assert reserved[0] == reserved[1]  # no tools: no allowance
    assert reserved[3] - reserved[2] == 512  # tools: the maker's prompt, with its margin


async def test_a_never_bought_account_at_its_edge_with_tools_stays_at_or_above_zero(world):
    """The supplier reports one token per byte sent plus Anthropic's largest published
    tool-use system prompt for the family (406); the balance never goes below zero."""
    caching_model(world, "explicit", retail=SONNET)
    with_tools_allowance(world, 512)
    for credit in range(2_000, 9_000, 250):
        starter(world, credit, bought=False)
        body = {
            "model": W.MODEL,
            "max_tokens": 16,
            "tools": [TOOL],
            "messages": [{"role": "user", "content": "t" * 2_000}],
        }
        n = len(json.dumps(body["messages"]).encode()) + len(json.dumps([TOOL]).encode()) + 406
        world.openrouter.usage = {"prompt_tokens": n, "completion_tokens": 16}
        world.openrouter.cost_text = "%.12f" % ((n * SONNET.in_pico + 16 * SONNET.out_pico) / 1e12)
        r = await world.post("/v1/chat/completions", body, direct())
        await world.settle()
        assert r.status_code in (200, 402), r.text
        assert world.sb.balance(W.USER) >= 0, credit


# Loader checks (review of a5e4f28, item 4).


def _production_doc() -> dict:
    return json.loads((ROOT / "deploy/catalog.production.json").read_text())


def test_every_named_model_states_its_tools_allowance(tmp_path):
    doc = _production_doc()
    assert all(
        isinstance(p.get("tools_allowance_tokens"), int)
        for p in doc["products"]
        if p["kind"] == "model"
    )
    gpt = next(p for p in doc["products"] if p["id"].startswith("openai/"))
    del gpt["tools_allowance_tokens"]
    (tmp_path / "c.json").write_text(json.dumps(doc))
    with pytest.raises(CatalogError, match="needs tools_allowance_tokens"):
        load_catalog(tmp_path / "c.json")


@pytest.mark.parametrize("threshold, problem", [(None, "long-context"), (2_000, "starts above")])
def test_a_prompt_limit_needs_the_long_context_rates(threshold, problem):
    from fugal_gateway.catalog import make_price_row
    from fugal_gateway.catalog.prices import price_row_to_json, with_extras
    from fugal_gateway.catalog.products import parse_catalog
    from fugal_gateway.contracts.money import LongContext, PriceRow

    from ..catalog.test_catalog import minimal

    row = make_price_row("retail/x/m", 10, 40, 1)
    if threshold is not None:
        row = with_extras(
            row, long_context=LongContext(threshold, PriceRow(in_pico=50, out_pico=200))
        )
    doc = minimal()
    product = next(p for p in doc["products"] if p["id"] == "x/m")
    product.update(retail=price_row_to_json(row), max_input_tokens=1_000)
    with pytest.raises(CatalogError, match=problem):
        parse_catalog(doc)
    # Starting at the limit, it loads.
    row = with_extras(
        make_price_row("retail/x/m", 10, 40, 1),
        long_context=LongContext(1_000, PriceRow(in_pico=50, out_pico=200)),
    )
    product.update(retail=price_row_to_json(row))
    assert parse_catalog(doc).max_input_tokens["x/m"] == 1_000
