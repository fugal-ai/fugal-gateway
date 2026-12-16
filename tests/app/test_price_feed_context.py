"""``GET /v1/prices``: each named model's prompt limits from the catalog (2026-12-06,
owner-approved, additive): ``context_tokens`` (the catalog's ``max_input_tokens``: the most
prompt tokens a request naming the model may carry) and ``long_context_above_tokens`` (the
list row's ``long_context`` threshold). A model with no recorded figure carries no key."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from fugal_gateway import board as B
from fugal_gateway.catalog import parse_catalog

from . import world as W
from .test_price_feed import feed, gw_for
from .test_prompt_limit import limit_product

PRODUCTION = Path(__file__).resolve().parents[2] / "deploy" / "catalog.production.json"


def test_the_production_catalog_figures_are_exactly_its_own():
    doc = json.loads(PRODUCTION.read_text())
    catalog = parse_catalog(doc)
    seen = 0
    for p in doc["products"]:
        got = B.context_fields(catalog, catalog.products[p["id"]])
        want = {}
        if "max_input_tokens" in p:
            want["context_tokens"] = p["max_input_tokens"]
        lc = (p.get("retail") or {}).get("long_context")
        if lc:
            want["long_context_above_tokens"] = lc["above_input_tokens"]
        assert got == want, p["id"]
        seen += bool(want)
    assert seen >= 1  # the catalog records some (Claude Haiku 5.5: 100,000)
    haiku = catalog.products["anthropic/claude-haiku-5.5"]
    assert B.context_fields(catalog, haiku) == {
        "context_tokens": 1_000_000,  # lifted to the maker's window in catalogue 15d
        "long_context_above_tokens": 100_000,
    }
    assert B.context_fields(catalog, catalog.products["anthropic/claude-sonnet-5.5"]) == {}
    assert B.context_fields(catalog, catalog.products["fugal/auto"]) == {}


async def test_the_feed_carries_them_only_where_recorded(monkeypatch):
    real = W.catalog_doc

    def doc():
        d = copy.deepcopy(real())
        for p in d["products"]:
            if p["id"] == W.MODEL:
                limit_product(p, 64_000)
        return d

    monkeypatch.setattr(W, "catalog_doc", doc)
    _, body, _ = await feed(gw_for(cheap_miner_down=False))
    rows = {m["id"]: m for m in body["models"]}
    m = rows[W.MODEL]
    assert m["context_tokens"] == 64_000 and m["long_context_above_tokens"] == 64_000
    assert isinstance(m["context_tokens"], int)
    for mid, row in rows.items():
        if mid != W.MODEL:
            assert "context_tokens" not in row and "long_context_above_tokens" not in row


async def test_without_a_recorded_figure_no_key_is_present():
    _, body, _ = await feed(gw_for(cheap_miner_down=False))
    for row in body["models"]:
        assert "context_tokens" not in row and "long_context_above_tokens" not in row


# ``context`` (2026-12-15, additive): the maker's window and what a customer can send.


def _with_context(d: dict, pid: str, **ctx) -> None:
    for p in d["products"]:
        if p["id"] == pid:
            p["context"] = {"read": "2026-12-15", "source": "https://maker.example/m", **ctx}


async def _feed_rows(monkeypatch, edit):
    real = W.catalog_doc

    def doc():
        d = copy.deepcopy(real())
        edit(d)
        return d

    monkeypatch.setattr(W, "catalog_doc", doc)
    _, body, _ = await feed(gw_for(cheap_miner_down=False))
    return {m["id"]: m for m in body["models"]}


KEYS = {
    "window_tokens",
    "max_output_tokens",
    "served_window_tokens",
    "max_answer_tokens",
    "max_prompt_tokens",
    "prompt_limit",
    "source",
    "read",
    "missing",
}


async def test_the_catalogue_cap_is_not_a_prompt_limit(monkeypatch):
    """Since 2026-12-13 a prompt above the catalogue's ``max_input_tokens`` is served at the
    long-context rates, so the cap never lowers ``max_prompt_tokens``."""

    def edit(d):
        for p in d["products"]:
            if p["id"] == W.MODEL:
                limit_product(p, 64_000)
        _with_context(d, W.MODEL, window_tokens=400_000, max_output_tokens=128_000)

    m = (await _feed_rows(monkeypatch, edit))[W.MODEL]
    ceiling = next(p for p in W.catalog_doc()["products"] if p["id"] == W.MODEL).get(
        "max_output_tokens"
    )
    assert m["context"] == {
        "window_tokens": 400_000,
        "max_output_tokens": 128_000,
        "served_window_tokens": None,
        "max_prompt_tokens": 400_000,
        "prompt_limit": "maker",
        "max_answer_tokens": min(128_000, ceiling or 128_000),
        "source": "https://maker.example/m",
        "read": "2026-12-15",
        "missing": None,
    }
    # The older keys keep their meaning: context_tokens is still the catalogue's figure.
    assert m["context_tokens"] == 64_000 and m["long_context_above_tokens"] == 64_000


async def test_the_makers_limit_wins_when_it_is_lower_than_the_cap(monkeypatch):
    def edit(d):
        for p in d["products"]:
            if p["id"] == W.MODEL:
                limit_product(p, 500_000)
        _with_context(
            d, W.MODEL, window_tokens=400_000, max_output_tokens=128_000, input_limit_tokens=272_000
        )

    c = (await _feed_rows(monkeypatch, edit))[W.MODEL]["context"]
    # The maker's stated input limit (not the whole window) bounds the prompt.
    assert (c["max_prompt_tokens"], c["prompt_limit"]) == (272_000, "maker")
    assert c["window_tokens"] == 400_000


async def test_equal_limits_are_the_makers_and_no_cap_means_the_window(monkeypatch):
    def edit(d):
        for p in d["products"]:
            if p["id"] == W.MODEL:
                limit_product(p, 400_000)
        _with_context(d, W.MODEL, window_tokens=400_000, max_output_tokens=128_000)
        _with_context(d, W.OTHER_MODEL, window_tokens=131_072, max_output_tokens=8_192)

    rows = await _feed_rows(monkeypatch, edit)
    c = rows[W.MODEL]["context"]
    assert (c["max_prompt_tokens"], c["prompt_limit"]) == (400_000, "maker")
    o = rows[W.OTHER_MODEL]["context"]
    assert (o["max_prompt_tokens"], o["prompt_limit"]) == (131_072, "maker")
    assert "context_tokens" not in rows[W.OTHER_MODEL]


async def test_a_served_window_below_the_makers_sets_the_prompt_limit(monkeypatch):
    def edit(d):
        for p in d["products"]:
            if p["id"] == W.MODEL:
                limit_product(p, 64_000)
                p["max_output_tokens"] = 4_096
        _with_context(
            d,
            W.MODEL,
            window_tokens=262_144,
            max_output_tokens=65_536,
            served_window_tokens=32_000,
            served_note="the supplier's list",
        )

    c = (await _feed_rows(monkeypatch, edit))[W.MODEL]["context"]
    assert c["served_window_tokens"] == 32_000
    assert (c["max_prompt_tokens"], c["prompt_limit"]) == (32_000, "supplier")
    # The answer limit: the lower of the maker's and the catalogue's own ceiling.
    assert (c["max_output_tokens"], c["max_answer_tokens"]) == (65_536, 4_096)


async def test_a_null_figure_carries_its_reason_and_a_cap_alone_sets_no_limit(monkeypatch):
    def edit(d):
        for p in d["products"]:
            if p["id"] == W.MODEL:
                limit_product(p, 64_000)
        _with_context(
            d, W.MODEL, window_tokens=None, max_output_tokens=None, missing="not published"
        )

    c = (await _feed_rows(monkeypatch, edit))[W.MODEL]["context"]
    assert c["window_tokens"] is None and c["max_output_tokens"] is None
    assert c["missing"] == "not published"
    assert (c["max_prompt_tokens"], c["prompt_limit"]) == (None, None)


async def test_every_row_carries_every_key_null_when_not_recorded():
    _, body, _ = await feed(gw_for(cheap_miner_down=False))
    assert body["models"]
    for row in body["models"]:
        c = row["context"]
        assert set(c) == KEYS, row["id"]
        assert c["window_tokens"] is None and c["max_prompt_tokens"] is None
        assert c["prompt_limit"] is None
        assert c["missing"] == B.CONTEXT_NOT_RECORDED


def test_the_production_feed_context_for_every_product():
    catalog = parse_catalog(json.loads(PRODUCTION.read_text()))
    for pid, product in catalog.products.items():
        c = B.context_object(catalog, product)
        assert set(c) == KEYS, pid
        ctx = catalog.contexts[pid]
        assert c["window_tokens"] == ctx.window_tokens
        limits = (ctx.maker_input_tokens, ctx.served_window_tokens)
        sendable = [v for v in limits if v is not None]
        assert c["max_prompt_tokens"] == (min(sendable) if sendable else None), pid
        if ctx.served_window_tokens is not None:
            assert c["prompt_limit"] == "supplier", pid
        elif sendable:
            assert c["prompt_limit"] == "maker", pid
    # Claude Haiku 5.5: a 1M window; dearer above 100,000 prompt tokens, not refused.
    haiku = B.context_object(catalog, catalog.products["anthropic/claude-haiku-5.5"])
    assert haiku["window_tokens"] == 1_000_000
    assert (haiku["max_prompt_tokens"], haiku["prompt_limit"]) == (1_000_000, "maker")
    qwen = B.context_object(catalog, catalog.products["qwen/qwen3.6-35b-a3b:e2ee"])
    assert (qwen["max_prompt_tokens"], qwen["prompt_limit"]) == (32_000, "supplier")
    auto = B.context_object(catalog, catalog.products["fugal/auto"])
    assert auto["window_tokens"] is None and auto["missing"]
