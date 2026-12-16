"""Cache reads and writes in the money types (2026-12-05, prompt caching).

``Usage`` counts the whole prompt in ``input_tokens``; of it ``cached_tokens`` were read
from a cache and ``cache_write_tokens`` written to one (``cache_write_1h_tokens`` of those
with a 1-hour lifetime). ``price`` charges each class at its own rate, falling back to the
input rate where a row states none, so a row without cache rates prices exactly as before.
A price row's hash covers the write rates only when it states them: every older row keeps
its hash."""

from __future__ import annotations

import pytest

from fugal_gateway.catalog.prices import make_price_row, price_row_from_json, price_row_to_json
from fugal_gateway.contracts.money import MoneyError, PriceRow, Usage, price

SONNET = PriceRow(
    in_pico=2_000_000,
    out_pico=10_000_000,
    cached_in_pico=100_000,
    cache_write_pico=2_500_000,
    cache_write_1h_pico=4_000_000,
)


def test_each_token_class_at_its_own_rate():
    u = Usage(
        input_tokens=1000,
        output_tokens=10,
        cached_tokens=600,
        cache_write_tokens=300,
        cache_write_1h_tokens=100,
    )
    assert u.uncached_tokens == 100 and u.cache_write_5m_tokens == 200
    assert price(SONNET, u) == (
        100 * 2_000_000 + 600 * 100_000 + 200 * 2_500_000 + 100 * 4_000_000 + 10 * 10_000_000
    )


def test_a_row_without_cache_rates_prices_as_before():
    plain = PriceRow(in_pico=7, out_pico=11)
    u = Usage(input_tokens=100, output_tokens=5, cached_tokens=40, cache_write_tokens=30)
    assert price(plain, u) == 100 * 7 + 5 * 11
    # A cached rate without write rates: writes at the input rate.
    cached = PriceRow(in_pico=7, out_pico=11, cached_in_pico=1)
    assert price(cached, u) == 60 * 7 + 40 * 1 + 5 * 11
    # A 1-hour write without its own rate is priced at the write rate.
    w = PriceRow(in_pico=7, out_pico=11, cache_write_pico=9)
    one_hour = Usage(input_tokens=10, cache_write_tokens=10, cache_write_1h_tokens=10)
    assert price(w, one_hour) == 90


@pytest.mark.parametrize(
    "kw",
    [
        {"input_tokens": 10, "cached_tokens": 6, "cache_write_tokens": 5},
        {"input_tokens": 10, "cache_write_tokens": 2, "cache_write_1h_tokens": 3},
        {"input_tokens": 10, "cache_write_tokens": -1},
    ],
)
def test_impossible_usage_is_refused(kw):
    with pytest.raises(MoneyError):
        Usage(**kw)


def test_writes_as_input():
    u = Usage(input_tokens=10, output_tokens=1, cached_tokens=2, cache_write_tokens=5)
    assert u.writes_as_input() == Usage(input_tokens=10, output_tokens=1, cached_tokens=2)


def test_an_older_row_keeps_its_hash_and_a_new_one_covers_its_write_rates():
    old = make_price_row(
        "retail/openai/gpt-4o-mini/openrouter-list-2026-11-28", 150000, 600000, 75000
    )
    # The production catalog's stored hash for this row, unchanged since 2026-11-28.
    from fugal_gateway.catalog import load_catalog

    cat = load_catalog("deploy/catalog.production.json")
    assert cat.products["openai/gpt-4o-mini"].retail.sha256 == old.sha256
    new = make_price_row("r/x", 2_000_000, 10_000_000, 100_000, 2_500_000, 4_000_000)
    doc = price_row_to_json(new)
    assert doc["cache_write_pico"] == 2_500_000 and doc["cache_write_1h_pico"] == 4_000_000
    assert price_row_from_json(doc) == new
    tampered = {**doc, "cache_write_1h_pico": 3_000_000}
    with pytest.raises(ValueError, match="sha256 mismatch"):
        price_row_from_json(tampered)


def test_a_miner_discount_applies_to_every_rate():
    d = SONNET.discounted(1000)
    assert (d.cached_in_pico, d.cache_write_pico, d.cache_write_1h_pico) == (
        90_000,
        2_250_000,
        3_600_000,
    )
