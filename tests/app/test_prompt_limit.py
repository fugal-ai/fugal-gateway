"""A named model's list price that holds only up to a prompt size (catalog
``max_input_tokens``; Claude Haiku 5.5 costs five times more above 100,000 prompt tokens).
Until 2026-12-13 a larger prompt was refused with a 400; since then (owner plan B2, as
OpenRouter and the makers do) it is served, reserved at the product's long-context rates
whenever it could cross the size and billed at them when it did."""

from __future__ import annotations

import copy
import json

import pytest

from fugal_gateway.billing.exposure import prompt_tokens

from . import world as W

BASE = "x" * 400


def estimate(prompt: str) -> int:
    """The gateway's estimate for a one-message chat request (``_sent_bytes``: the messages
    as JSON, one token per two bytes, plus 256)."""
    sent = json.dumps([{"role": "user", "content": prompt}], ensure_ascii=False)
    return prompt_tokens(len(sent.encode()))


LIMIT = estimate(BASE)


def limit_product(product: dict, limit: int) -> None:
    """Set a prompt limit on a catalog product, with the maker's dearer long-context rates
    from that size (the loader requires them with a limit, review of a5e4f28)."""
    from fugal_gateway.catalog.prices import price_row_to_json, with_extras
    from fugal_gateway.contracts.money import LongContext, PriceRow

    dearer = PriceRow(in_pico=W.RETAIL.in_pico * 2, out_pico=W.RETAIL.out_pico * 2)
    row = with_extras(W.RETAIL, long_context=LongContext(limit, dearer))
    product.update(retail=price_row_to_json(row), max_input_tokens=limit)


@pytest.fixture
def limited(tmp_path, monkeypatch):
    real = W.catalog_doc

    def doc():
        d = copy.deepcopy(real())
        for p in d["products"]:
            if p["id"] == W.MODEL:
                limit_product(p, LIMIT)
        return d

    monkeypatch.setattr(W, "catalog_doc", doc)
    world = W.build_world(tmp_path)
    yield world


def _nothing_spent(world, credit_before: int) -> None:
    assert world.openrouter.calls == 0 and world.cheaper.calls == 0
    assert world.rows() == []  # no journal row: nothing was opened
    assert world.settlements() == {}
    assert world.sb.credit[W.USER] == credit_before
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_a_prompt_at_the_limit_is_served(limited):
    world = limited
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(BASE, model=W.MODEL, max_tokens=20))
        assert r.status_code == 200, r.text
        assert world.openrouter.calls + world.cheaper.calls == 1
    finally:
        await world.aclose()


def _held(r) -> float:
    return float(r.headers["x-fugal-held-usd"])


async def test_one_token_over_is_served_and_held_at_the_long_context_rates(limited):
    world = limited
    try:
        world.paid()
        at = await world.post("/v1/chat/completions", W.chat(BASE, model=W.MODEL, max_tokens=20))
        assert at.status_code == 200, at.text
        over = BASE + "xx"  # two more bytes: one more estimated token
        assert estimate(over) == LIMIT + 1
        r = await world.post("/v1/chat/completions", W.chat(over, model=W.MODEL, max_tokens=20))
        assert r.status_code == 200, r.text
        assert world.openrouter.calls + world.cheaper.calls == 2
        # The hold counts one token per byte, so a prompt that COULD cross the size is held
        # at the dearer rates (twice the base here) already: both of these are.
        assert _held(r) >= _held(at)
        short = await world.post("/v1/chat/completions", W.chat("x", model=W.MODEL, max_tokens=20))
        assert short.status_code == 200
        assert _held(at) > _held(short)  # a short prompt is held at the base rates
    finally:
        await world.aclose()


async def test_the_messages_shape_is_served_the_same_way(limited):
    world = limited
    try:
        world.paid()
        body = W.messages("y" * 4000, model=W.MODEL)
        r = await world.post("/v1/messages", body)
        assert r.status_code == 200, r.text
    finally:
        await world.aclose()


async def test_a_router_request_is_not_limited_by_a_named_models_row(limited):
    """The limit is the named product's; a fugal/auto pick is priced by its menu entry."""
    world = limited
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat("z" * 4000))
        assert r.status_code == 200, r.text
    finally:
        await world.aclose()


def test_the_loader_refuses_a_limit_on_the_auto_product_or_a_non_integer():
    from fugal_gateway.catalog import CatalogError, parse_catalog

    doc = W.catalog_doc()
    doc["products"][0]["max_input_tokens"] = 1000
    with pytest.raises(CatalogError, match="max_input_tokens is for a named model"):
        parse_catalog(doc)
    doc = W.catalog_doc()
    doc["products"][1]["max_input_tokens"] = True
    with pytest.raises(CatalogError, match="max_input_tokens"):
        parse_catalog(doc)
    doc = W.catalog_doc()
    doc["products"][1]["max_input_tokens"] = 0
    with pytest.raises(CatalogError, match="max_input_tokens"):
        parse_catalog(doc)
    doc = W.catalog_doc()
    doc["products"][1]["max_input_tokens"] = 100_000
    with pytest.raises(CatalogError, match="long-context"):
        parse_catalog(doc)  # a limit without the maker's dearer rates above it
    doc = W.catalog_doc()
    limit_product(doc["products"][1], 100_000)
    assert parse_catalog(doc).max_input_tokens == {W.MODEL: 100_000}
