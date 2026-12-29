"""Router picks on a healthy miner route WITHOUT a parity record (owner decision 2026-12-29,
docs/CONTRACTS.md 3, ``DefaultSelector.vetted_miner_ok``): with
FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY and FUGAL_GATEWAY_ROUTER_MINER_SUPPLY on, a pick may be
served by a miner route of the picked model priced at or under the pick's bill cap whose
relay carries every setting of the entry's pinned request but its OpenRouter routing. The
routing is not sent. The pinned call stays the last fallback."""

from __future__ import annotations

import copy

from fugal_gateway.contracts.money import PICO_PER_MICRO
from fugal_gateway.finalizer.artifact import effective_earn_pico
from tests.app import world as W
from tests.fakes.picker import DEFAULT_ENTRIES

from . import world as LW
from .test_router_pick_on_a_miner import MARKET, PLAIN, Picker
from .world import build_loop

ON = {
    "FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY": "1",
    "FUGAL_GATEWAY_ROUTER_MINER_SUPPLY": "1",
    **MARKET,
}


def _loop(tmp_path, entry_id, *, env=ON, menu=None):
    picker = Picker(entries=(*DEFAULT_ENTRIES, PLAIN), always=entry_id)
    picker.menu = dict(menu or {PLAIN.id: (1_250_000, 10_000_000)})
    return build_loop(tmp_path, env=dict(env), picker=picker)


async def _ready(loop):
    await loop.make_active()
    loop.paid()
    (route,) = loop.gw.miners.routes()
    pick = loop.gw.picker.pick("q", max_tokens=None, client_system=None)
    return route, pick


async def test_a_pick_goes_to_a_healthy_miner_without_a_record(tmp_path):
    loop = _loop(tmp_path, PLAIN.id)
    try:
        route, pick = await _ready(loop)
        assert loop.gw.selector.parity_record_for(pick, route) is None
        assert loop.gw.selector.vetted_miner_ok(pick, route)
        before = loop.relay_calls()
        answer = await loop.ask("fugal/auto")
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["supplier"] == "miner" and meta["parity_record"] is None
        assert meta["final_model"] == PLAIN.id
        assert loop.relay_calls() == before + 1
        # The entry's OpenRouter routing never reaches the relay.
        sent = loop.relay.upstreams["openai"].requests[-1].json
        assert "provider" not in sent
        row = loop.row(meta["request_id"])
        earn = row["miner_earn_pico"]
        assert row["state"] == "settled" and earn > 0
        assert row["bill_pico"] == earn  # 0% over the miner, as for any miner answer
        assert row["collected_micro"] * PICO_PER_MICRO >= effective_earn_pico(row) == earn
    finally:
        await loop.aclose()


async def test_off_by_default_miners_still_need_a_record(tmp_path):
    env = {k: v for k, v in ON.items() if k != "FUGAL_GATEWAY_ROUTER_MINER_SUPPLY"}
    loop = _loop(tmp_path, PLAIN.id, env=env)
    try:
        route, pick = await _ready(loop)
        assert not loop.gw.selector.vetted_miner_ok(pick, route)
        answer = await loop.ask("fugal/auto")
        assert answer.json()["fugal"]["supplier"] == "openrouter"
    finally:
        await loop.aclose()


async def test_the_miner_switch_alone_does_nothing_without_vetted_supply(tmp_path):
    env = {k: v for k, v in ON.items() if k != "FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY"}
    loop = _loop(tmp_path, PLAIN.id, env=env)
    try:
        route, pick = await _ready(loop)
        assert not loop.gw.selector.vetted_miner_ok(pick, route)
    finally:
        await loop.aclose()


async def test_an_entry_whose_reasoning_the_relay_cannot_carry_stays_pinned(tmp_path):
    """Every production menu entry sets a reasoning effort, and relay image 3's SayGM and
    Venice entries document no reasoning field: such a pick never goes to a miner."""
    loop = _loop(tmp_path, W.ENTRY)  # "@high": reasoning effort high
    try:
        route, pick = await _ready(loop)
        assert pick.request_fields.get("reasoning") == {"effort": "high"}
        assert not loop.gw.selector.vetted_miner_ok(pick, route)
        answer = await loop.ask("fugal/auto")
        assert answer.json()["fugal"]["supplier"] == "openrouter"
    finally:
        await loop.aclose()


async def test_with_the_effort_documented_the_reasoning_entry_goes_to_the_miner(
    tmp_path, monkeypatch
):
    doc = copy.deepcopy(LW.UPSTREAMS_DOC)
    doc["upstreams"][0]["reasoning"] = {"reasoning_effort": ["low", "medium", "high"]}
    monkeypatch.setattr(LW, "UPSTREAMS_DOC", doc)
    loop = _loop(tmp_path, W.ENTRY, menu={W.ENTRY: (1_250_000, 10_000_000)})
    try:
        route, pick = await _ready(loop)
        assert loop.gw.selector.vetted_miner_ok(pick, route)
        answer = await loop.ask("fugal/auto")
        assert answer.json()["fugal"]["supplier"] == "miner", answer.text
        sent = loop.relay.upstreams["openai"].requests[-1].json
        assert sent["reasoning_effort"] == "high" and "provider" not in sent
    finally:
        await loop.aclose()


async def test_a_miner_priced_above_the_picks_cap_is_not_used(tmp_path, monkeypatch):
    loop = _loop(tmp_path, PLAIN.id)
    try:
        route, pick = await _ready(loop)
        sel = loop.gw.selector
        low = copy.copy(route.price)
        object.__setattr__(low, "in_pico", route.price.in_pico - 1)
        monkeypatch.setattr(sel, "pick_cap", lambda p: low)
        assert not sel.vetted_miner_ok(pick, route)
    finally:
        await loop.aclose()
