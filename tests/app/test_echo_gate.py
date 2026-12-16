"""Model echo on resold supply (marketplace and reseller routes): a different model than
the one asked for is never billed as the product, and the buyer is served by the next
route when it is caught before the first byte (handlers/run.py ECHO_GATED_CLASSES)."""

from __future__ import annotations

import pytest

from fugal_gateway.selection.health import OPEN

from . import world as W

NAMED = W.chat(model=W.MODEL)
BEST = {"x-test-all-suppliers": "1"}
CHEAPER_ROUTE = f"cheaper:{W.MODEL}"


@pytest.mark.parametrize("stream", [False, True])
async def test_a_reseller_answering_with_another_model_falls_back_unbilled(tmp_path, stream):
    w = W.build_world(tmp_path, cheaper=W.answering(cost_text=None, model_echo="gpt-4o-mini"))
    try:
        w.paid()
        r = await w.post("/v1/chat/completions", W.chat(model=W.MODEL, stream=stream), BEST)
        assert r.status_code == 200, r.text
        assert "openrouter" in r.text and "ANSWER-CANARY" in r.text
        assert w.cheaper.calls == 1 and w.openrouter.calls == 1
        rows = {row["route_id"]: row for row in w.rows()}
        wrong = rows[CHEAPER_ROUTE]
        assert wrong["bill_pico"] == 0 and wrong["pricing_policy"] == "model_mismatch"
        for _ in range(2):
            await w.post("/v1/chat/completions", NAMED, BEST)
        assert w.gw.health.state(CHEAPER_ROUTE) == OPEN  # out for the cool-down
    finally:
        await w.aclose()


async def test_a_matching_echo_is_served_by_the_reseller(world):
    world.paid()
    r = await world.post("/v1/chat/completions", NAMED, BEST)
    assert r.status_code == 200 and r.json()["fugal"]["supplier"] == "cheaper"
