"""Gamma units: 10^9 units per gamma (gamma.mdx), one gamma = one US dollar."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fugal_gateway.contracts.money import PICO_PER_USD
from fugal_gateway.credits.gamma import (
    MICRO_PER_GAMMA,
    UNITS_PER_GAMMA,
    credited_micro,
    units_to_micro_floor,
    units_to_pico,
)


def test_constants():
    assert UNITS_PER_GAMMA == 1_000_000_000
    assert MICRO_PER_GAMMA == 1_000_000
    assert units_to_pico(UNITS_PER_GAMMA) == PICO_PER_USD  # one gamma is one dollar


@pytest.mark.parametrize(
    "units,text,micro",
    [
        (0, "0.000000000", 0),
        (1, "0.000000001", 0),
        (999, "0.000000999", 0),
        (1000, "0.000001000", 1),
        (1999, "0.000001999", 1),
        (100_000_000, "0.100000000", 100_000),  # the chain's 0.1 gamma minimum spend
        (999_999_999, "0.999999999", 999_999),
        (1_000_000_000, "1.000000000", 1_000_000),
        (1_000_000_001, "1.000000001", 1_000_000),
        (5_250_000_000, "5.250000000", 5_250_000),
        (2**64 - 1, "18446744073.709551615", 18_446_744_073_709_551),  # u64 max
    ],
)
def test_boundaries(units, text, micro):
    # ``text`` documents the amount in gamma; only integers are ever computed with.
    assert units_to_micro_floor(units) == micro
    whole, frac = text.split(".")
    assert int(whole) * UNITS_PER_GAMMA + int(frac) == units


@pytest.mark.parametrize("bad", [-1, 1.0, True, "5", None])
def test_rejects_non_units(bad):
    with pytest.raises(ValueError):
        units_to_micro_floor(bad)


def test_credits_round_down_but_never_lose_across_increments():
    assert credited_micro(0, 500) == 0
    assert credited_micro(500, 1000) == 1  # the two halves add up to one microdollar
    assert credited_micro(0, 1000) == 1
    assert credited_micro(1000, 1000) == 0
    assert credited_micro(5000, 1000) == 0  # lower is never negative


@given(st.lists(st.integers(min_value=0, max_value=10**15), min_size=1, max_size=20))
def test_cumulative_credit_equals_floor_of_final(steps):
    total, credited = 0, 0
    for s in steps:
        new = total + s
        credited += credited_micro(total, new)
        total = new
    assert credited == units_to_micro_floor(total) == total // 1000


@given(st.integers(min_value=0, max_value=2**64 - 1), st.integers(min_value=0, max_value=2**64))
def test_fake_database_rule_matches_ours(old, new):
    # tests/fakes/supabase.py credits new // 1000 - old // 1000 for a higher total
    expected = new // 1000 - old // 1000 if new > old else 0
    assert credited_micro(old, new) == expected
