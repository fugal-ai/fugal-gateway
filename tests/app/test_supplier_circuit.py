"""The per-supplier circuit, through the real answer path: a gateway-side supplier with no
key is taken out of selection for every model at once; the router's pinned aggregator is
never put behind it."""

from __future__ import annotations

from . import world as W

ALL = {"x-test-all-suppliers": "1"}
NAMED = W.chat(model=W.MODEL)


async def test_a_supplier_with_no_key_is_skipped_at_once_for_every_model(world, monkeypatch):
    world.paid()
    monkeypatch.delenv("CHEAPER_API_KEY")
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    assert r.status_code == 200 and r.json()["fugal"]["supplier"] == "openrouter"
    assert world.gw.health.marks()["suppliers_open"] == ["cheaper"]
    assert not world.gw.health.supplier_healthy("cheaper")
    # The next request does not try it at all (no attempt, no journal row for it).
    before = len(world.rows())
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    assert r.json()["fugal"]["supplier"] == "openrouter"
    assert len(world.rows()) == before + 1


async def test_the_pinned_aggregator_is_never_marked(world):
    world.paid()
    world.openrouter.statuses = [503] * 10
    for _ in range(6):
        await world.post("/v1/chat/completions", W.chat())
    assert "openrouter" not in world.gw.health.marks()["suppliers_open"]


async def test_the_meta_names_the_supplier_that_served_and_no_tier(world):
    world.paid()
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    meta = r.json()["fugal"]
    assert meta["supplier"] == "cheaper" and meta["upstream_class"] is None
    assert "supply_tier" not in meta and "supplier_class" not in meta  # removed 2026-12-14
    r = await world.post("/v1/chat/completions", NAMED)  # the world's list: no reseller
    meta = r.json()["fugal"]
    assert meta["supplier"] == "openrouter"
