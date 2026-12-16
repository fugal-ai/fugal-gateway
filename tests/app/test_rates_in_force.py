"""The cap is the official price in force when the request ran (time windows), and a
maker's long-context rates apply above its threshold, in the cap and the reservation
(2026-12-05, review of 89ca858, items 2 and 8)."""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from fugal_gateway.billing.pricing import Policy, PricingConfig, official_price
from fugal_gateway.board import _list_now
from fugal_gateway.catalog import make_price_row
from fugal_gateway.catalog.prices import with_extras
from fugal_gateway.contracts.money import LongContext, PriceRow, RateWindow, Usage
from fugal_gateway.contracts.types import SupplierClass

from . import world as W
from .test_prompt_caching import caching_model

UTC = dt.UTC
OFF = make_price_row("retail/x/offpeak", 150_000, 600_000, 3_000)
PEAK = PriceRow(in_pico=300_000, out_pico=1_200_000, cached_in_pico=6_000)
WINDOWED = with_extras(OFF, windows=(RateWindow(frozenset({0, 1, 2, 3, 4}), 60, 240, PEAK),))
MONDAY = dt.datetime(2026, 12, 7, tzinfo=UTC)  # a Monday


@pytest.mark.parametrize(
    "when, rate",
    [
        (MONDAY.replace(hour=0, minute=59), 150_000),
        (MONDAY.replace(hour=1, minute=0), 300_000),  # the window's first minute
        (MONDAY.replace(hour=3, minute=59), 300_000),  # its last
        (MONDAY.replace(hour=4, minute=0), 150_000),  # the end is excluded
        (MONDAY.replace(day=12, hour=2), 150_000),  # Saturday: no window
        (dt.datetime(2026, 12, 7, 2, 30, tzinfo=dt.timezone(dt.timedelta(hours=8))), 150_000),
    ],
)
def test_the_rates_in_force_at_the_window_edges(when, rate):
    row = WINDOWED.in_force(when)
    assert row.in_pico == rate
    assert (row.row_id, row.sha256) == (WINDOWED.row_id, WINDOWED.sha256)
    assert _list_now(WINDOWED, when).in_pico == rate


async def test_a_named_answer_is_capped_at_the_rates_in_force(tmp_path, monkeypatch):
    from fugal_gateway.handlers import answer

    w = W.build_world(
        tmp_path, pricing=PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})
    )
    try:
        w.paid()
        caching_model(w, "automatic", retail=WINDOWED)
        w.openrouter.usage = {"prompt_tokens": 1_000, "completion_tokens": 100}
        w.openrouter.cost_text = "1"  # far above: the cap binds
        # Long enough to tokenize to 1,000 (billed input is at most what was held).
        prompt = W.PROMPT + " context" * 150
        body = {"model": W.MODEL, "messages": [{"role": "user", "content": prompt}]}
        for when, rates in ((MONDAY.replace(hour=2), PEAK), (MONDAY.replace(hour=5), OFF)):
            monkeypatch.setattr(answer, "_utcnow", lambda when=when: when)
            r = await w.post("/v1/chat/completions", body, {})
            assert r.status_code == 200
            row = w.rows()[-1]
            assert row["retail_in_pico"] == rates.in_pico
            assert row["bill_pico"] == 1_000 * rates.in_pico + 100 * rates.out_pico
    finally:
        await w.aclose()


HAIKU = with_extras(
    make_price_row("retail/x/haiku", 100_000, 500_000, 10_000, 125_000, 200_000),
    long_context=LongContext(
        100_000,
        PriceRow(
            in_pico=500_000,
            out_pico=2_500_000,
            cached_in_pico=50_000,
            cache_write_pico=625_000,
            cache_write_1h_pico=1_000_000,
        ),
    ),
)


def test_the_cap_uses_long_context_rates_above_the_threshold():
    at = Usage(input_tokens=100_000, output_tokens=10)
    above = Usage(input_tokens=100_001, output_tokens=10)
    assert official_price(HAIKU, at, cache_requested=True) == 100_000 * 100_000 + 10 * 500_000
    assert official_price(HAIKU, above, cache_requested=True) == (
        100_001 * 500_000 + 10 * 2_500_000
    )


async def test_the_reservation_takes_long_context_rates_when_the_prompt_could_cross(
    tmp_path, monkeypatch
):
    """Dense text (about one byte a token) can be twice the two-bytes-a-token estimate: a
    prompt whose estimate is under the threshold but whose bytes are over it is reserved at
    the long-context rates."""
    from fugal_gateway.handlers import answer

    w = W.build_world(tmp_path)
    try:
        w.paid(credit_micro=50_000_000)
        lc = dataclasses.replace(
            HAIKU,
            long_context=LongContext(1_500, HAIKU.long_context.rates),
        )
        caching_model(w, "explicit", retail=with_extras(lc))
        seen = []
        real = answer.worst_case

        def spy(routes, retail, usage, pricing, **kw):
            seen.append(retail)
            return real(routes, retail, usage, pricing, **kw)

        monkeypatch.setattr(answer, "worst_case", spy)
        dense = "一" * 600  # 1,800 bytes: estimate about 1,156 tokens, upper 2,000+
        body = {"model": W.MODEL, "messages": [{"role": "user", "content": dense}]}
        assert (await w.post("/v1/chat/completions", body, {})).status_code == 200
        assert seen and seen[0].in_pico == 500_000  # the long-context input rate
        seen.clear()
        short = {"model": W.MODEL, "messages": [{"role": "user", "content": "hi"}]}
        assert (await w.post("/v1/chat/completions", short, {})).status_code == 200
        assert seen and seen[0].in_pico == 100_000
    finally:
        await w.aclose()
