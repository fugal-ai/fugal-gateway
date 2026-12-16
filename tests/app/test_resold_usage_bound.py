"""A marketplace or reseller that reports more tokens than the request could have used (a
hidden prompt, an inflated count) never passes them on:
the buyer is billed at the bound, the supplier's cost is kept, the anomaly is counted and
becomes a /health problem when it recurs."""

from __future__ import annotations

from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.handlers.info import pricing_problems
from fugal_gateway.handlers.run import RESOLD_OVER_BOUND, RESOLD_OVER_BOUND_PROBLEM_AT

from . import world as W

BEST = {"x-test-all-suppliers": "1"}
INFLATED = {
    "prompt_tokens": 1222,
    "completion_tokens": 5,
    "total_tokens": 1227,
    "prompt_tokens_details": {"cached_tokens": 1152},
}


async def test_an_inflated_prompt_count_is_billed_at_the_bound_and_counted(tmp_path):
    w = W.build_world(tmp_path, cheaper=W.answering(cost_text=None, usage=INFLATED))
    try:
        w.paid()
        r = await w.post("/v1/chat/completions", W.chat(model=W.MODEL), BEST)
        assert r.status_code == 200, r.text
        meta = r.json()["fugal"]
        assert meta["supplier"] == "cheaper"
        billed_in = meta["input_tokens"]
        assert 0 < billed_in < 1222 and meta["output_tokens"] == 5
        (row,) = w.rows()
        # Our cost is what the supplier counted (we owe it); the bill is at most the list
        # price of what the request could have used.
        owed = price(
            W.RESELLER_PRICE, Usage(input_tokens=1222, output_tokens=5, cached_tokens=1152)
        )
        assert row["cost_pico"] == owed
        assert row["bill_pico"] <= price(W.RETAIL, Usage(input_tokens=billed_in, output_tokens=5))
        assert w.gw.stats.anomalies[RESOLD_OVER_BOUND] == 1
        assert not any("keeps reporting more tokens" in p for p in pricing_problems(w.gw))
        for _ in range(RESOLD_OVER_BOUND_PROBLEM_AT - 1):
            await w.post("/v1/chat/completions", W.chat(model=W.MODEL), BEST)
        assert any("keeps reporting more tokens" in p for p in pricing_problems(w.gw))
    finally:
        await w.aclose()


async def test_usage_within_the_bound_is_billed_as_reported(world):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL), BEST)
    meta = r.json()["fugal"]
    assert meta["supplier"] == "cheaper" and meta["input_tokens"] == 12
    assert RESOLD_OVER_BOUND not in world.gw.stats.anomalies
