"""Price rows: deterministic hashes, round trip, and retail for a router pick."""

import hashlib

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fugal_gateway.catalog import (
    PriceRowError,
    make_price_row,
    menu_entry_row,
    price_row_from_json,
    price_row_to_json,
    row_hash_ok,
    row_sha256,
)
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import canonical_json

rates = st.integers(min_value=0, max_value=10**12)


def test_hash_is_sha256_of_canonical_json():
    want = hashlib.sha256(
        canonical_json({"row_id": "r/1", "in_pico": 3, "out_pico": 4, "cached_in_pico": None})
    ).hexdigest()
    assert row_sha256("r/1", 3, 4, None) == want
    assert make_price_row("r/1", 3, 4).sha256 == want


@given(rates, rates, st.none() | rates)
def test_round_trip(i, o, c):
    row = make_price_row("r/x", i, o, c)
    assert row_hash_ok(row)
    back = price_row_from_json(price_row_to_json(row))
    assert back == row


def test_hash_changes_with_any_field():
    base = row_sha256("r", 1, 2, 3)
    assert len({base, row_sha256("r2", 1, 2, 3), row_sha256("r", 9, 2, 3)}) == 3
    assert (
        len({row_sha256("r", 1, 9, 3), row_sha256("r", 1, 2, 9), row_sha256("r", 1, 2, None)}) == 3
    )
    assert base not in {row_sha256("r", 1, 9, 3), row_sha256("r", 1, 2, None)}


def test_unknown_key_refused():
    d = price_row_to_json(make_price_row("r", 1, 2))
    d["extra"] = 1
    with pytest.raises(PriceRowError, match="unknown keys"):
        price_row_from_json(d)


@pytest.mark.parametrize("bad", ["", "-lead", "has space", "x" * 201])
def test_bad_row_id_refused(bad):
    with pytest.raises(PriceRowError):
        make_price_row(bad, 1, 1)


def test_menu_entry_row():
    row = menu_entry_row("openai/gpt-6.1-sol@high", 1_250_000, 10_000_000)
    assert isinstance(row, PriceRow)
    assert row.row_id == "menu/openai/gpt-6.1-sol@high"
    assert (row.in_pico, row.out_pico, row.cached_in_pico) == (1_250_000, 10_000_000, None)
    assert row_hash_ok(row)
    assert row == menu_entry_row("openai/gpt-6.1-sol@high", 1_250_000, 10_000_000)
    assert row.sha256 != menu_entry_row("openai/gpt-6.1-sol@high", 1_250_001, 10_000_000).sha256


@pytest.mark.parametrize("bad", [1.5, True, -1, "7"])
def test_menu_entry_row_refuses_non_integers(bad):
    with pytest.raises(PriceRowError):
        menu_entry_row("e", bad, 1)
    with pytest.raises(PriceRowError):
        menu_entry_row("e", 1, bad)


def test_menu_entry_row_needs_id():
    with pytest.raises(PriceRowError):
        menu_entry_row("", 1, 1)


def test_discounted_row_keeps_source_identity():
    # Frozen contract behaviour: a miner's discounted row names the retail row it came from.
    row = make_price_row("retail/x", 1000, 2000).discounted(1000)
    assert row.row_id == "retail/x" and not row_hash_ok(row)
