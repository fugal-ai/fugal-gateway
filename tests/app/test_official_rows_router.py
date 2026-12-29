"""A router answer on a menu model that is not a named product is capped, and held, at the
catalog's official row for it (``official_rows``, 2026-12-06): the maker's cached-input rate
instead of 0, the lower of menu and official winning per class."""

from __future__ import annotations

import dataclasses

import pytest

from fugal_gateway.catalog import make_price_row
from fugal_gateway.handlers import run as run_module

from . import world as W
from .test_prompt_caching import MARKET

ENTRY = "xiaomi/mimo-v2.6-flash@none"  # menu price here: $0.10 / $0.30 (world.MENU_PRICES)
MIMO = make_price_row("official/xiaomi/mimo-v2.6-flash/t", 140_000, 280_000, 2_800)


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET, picker=W.PricedPicker(always=ENTRY))
    w.paid()
    yield w
    await w.aclose()


async def run_once(world, monkeypatch):
    seen: list = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    world.openrouter.usage = {
        "prompt_tokens": 1_000,
        "completion_tokens": 50,
        "prompt_tokens_details": {"cached_tokens": 900},
    }
    world.openrouter.cost_text = "1"  # far above: the cap binds
    prompt = W.PROMPT + " context" * 200  # long enough to tokenize to 1,000
    r = await world.post("/v1/chat/completions", W.chat(prompt, max_tokens=100))
    assert r.status_code == 200, r.text
    return seen[-1], world.rows()[-1]


async def test_without_a_row_cache_reads_are_capped_at_zero(world, monkeypatch):
    plan, row = await run_once(world, monkeypatch)
    assert plan.retail.cached_in_pico == 0
    assert row["official_pico"] == 100 * 100_000 + 900 * 0 + 50 * 300_000


async def test_with_an_official_row_cap_and_hold_use_its_rates(world, monkeypatch):
    world.gw.catalog = dataclasses.replace(
        world.gw.catalog, official_rows={"xiaomi/mimo-v2.6-flash": MIMO}
    )
    plan, row = await run_once(world, monkeypatch)
    # The official row ($0.14 / $0.28, cached $0.0028), not the menu ($0.10 / $0.30):
    # owner decision 2026-12-29.
    assert (plan.retail.in_pico, plan.retail.out_pico, plan.retail.cached_in_pico) == (
        140_000,
        280_000,
        2_800,
    )
    assert plan.hold.reserved_pico > 0  # held on the same row (reserve_rates)
    assert plan.reserve_rates.out_pico == 280_000
    assert row["official_pico"] == 100 * 140_000 + 900 * 2_800 + 50 * 280_000
    assert row["bill_pico"] <= row["official_pico"]


# Review 2, F5: an honest provider preamble on a router pick of a menu model.


@pytest.mark.parametrize("bought", [True, False])
async def test_f5_a_measured_preamble_is_held_and_billed_never_flagged(
    tmp_path, monkeypatch, bought
):
    from fugal_gateway.handlers.run import SUPPLIER_OVER_BOUND

    from .test_never_purchased import starter

    w = W.build_world(tmp_path, pricing=MARKET, picker=W.PricedPicker(always=ENTRY))
    try:
        w.gw.catalog = dataclasses.replace(
            w.gw.catalog, official_allowances={"xiaomi/mimo-v2.6-flash": 2048}
        )
        starter(w, 1_000_000, bought=bought)
        seen: list = []
        original = run_module.Run.start

        def start(self):
            seen.append(self.plan)
            original(self)

        monkeypatch.setattr(run_module.Run, "start", start)
        w.openrouter.usage = {"prompt_tokens": 1_660, "completion_tokens": 9}
        honest = 1_660 * 100_000 + 9 * 300_000  # the menu price, $0.10 / $0.30
        w.openrouter.cost_text = "%.12f" % (honest / 1e12)
        r = await w.post("/v1/chat/completions", W.chat(max_tokens=10))
        assert r.status_code == 200, r.text
        row = w.rows()[-1]
        plan = seen[-1]
        assert plan.input_allowance == 2048 and plan.reserved_input_tokens >= 1_660
        assert row["input_tokens"] == 1_660  # billed in full: the hold covered it
        assert row["bill_pico"] >= row["cost_pico"] and row["bill_pico"] <= plan.hold.reserved_pico
        assert SUPPLIER_OVER_BOUND not in w.gw.stats.anomalies
        if not bought:
            assert await w.gw.absorbed_total(W.USER) == 0
    finally:
        await w.aclose()


def test_the_core_picker_reads_the_live_menu_models():
    import types

    from fugal_gateway.selection.router_pick import CorePicker

    picker = CorePicker.__new__(CorePicker)
    entries = (
        types.SimpleNamespace(id="a/x@low", model="a/x"),
        types.SimpleNamespace(id="a/x@high", model="a/x"),
        types.SimpleNamespace(id="b/y@none", model="b/y"),
    )
    picker._fugal = types.SimpleNamespace(
        head=types.SimpleNamespace(menu=types.SimpleNamespace(entries=entries))
    )
    assert picker.menu_models() == frozenset({"a/x", "b/y"})
    picker._fugal = types.SimpleNamespace(head=None)
    assert picker.menu_models() is None
