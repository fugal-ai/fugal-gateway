"""Money rules: integers only, exact parsing, rounding always in the platform's favour."""

from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fugal_gateway.contracts import money as m

amounts = st.integers(min_value=0, max_value=10**18)
rates = st.integers(min_value=0, max_value=10**9)
tokens = st.integers(min_value=0, max_value=10**8)


@pytest.mark.parametrize(
    "text,pico",
    [
        ("0", 0),
        ("1", 10**12),
        ("0.000000000001", 1),
        ("0.00012345", 123_450_000),
        ("1.2e-05", 12_000_000),
        ("3E-3", 3 * 10**9),
        ("12.5", 12_500_000_000_000),
    ],
)
def test_usd_text_exact(text, pico):
    assert m.usd_text_to_pico(text) == pico


def test_usd_text_rounds_up_below_a_picodollar():
    assert m.usd_text_to_pico("0.0000000000001") == 1
    assert m.usd_text_to_pico("0.0000000000001", round_up=False) == 0


@pytest.mark.parametrize("bad", ["", "-1", "1e", "nan", "0x10", "1,000", " . ", "+1"])
def test_usd_text_rejects(bad):
    with pytest.raises(m.MoneyError):
        m.usd_text_to_pico(bad)


def test_usd_text_rejects_float():
    with pytest.raises(m.MoneyError):
        m.usd_text_to_pico(0.1)  # type: ignore[arg-type]


@given(st.integers(min_value=0, max_value=10**15), st.integers(min_value=0, max_value=18))
def test_usd_text_matches_fraction(digits, places):
    text = f"{digits // 10**places}.{digits % 10**places:0{places}d}" if places else str(digits)
    exact = Fraction(digits, 10**places) * 10**12
    got = m.usd_text_to_pico(text)
    assert got >= exact and got - exact < 1


def test_json_number_reads_bytes_not_floats():
    raw = b'{"usage":{"prompt_tokens":3,"cost":0.1},"x":1}'
    assert m.json_number_to_pico(raw) == 10**11  # 0.1 exactly, not 0.1000000000000000055...
    assert m.json_number_to_pico(b'{"usage":{}}') is None
    assert m.json_number_to_pico(b'{"cost": null}') is None


def test_json_number_takes_last_occurrence():
    raw = b'data: {"cost":0.5}\n\ndata: {"usage":{"cost":0.25}}\n\n'
    assert m.json_number_to_pico(raw) == 25 * 10**10


@given(amounts)
def test_charge_never_rounds_down(pico):
    micro = m.pico_to_micro_charge(pico)
    assert micro * m.PICO_PER_MICRO >= pico
    assert (micro - 1) * m.PICO_PER_MICRO < pico or micro == 0


@given(amounts)
def test_earning_never_rounds_up(pico):
    nano = m.pico_to_nano_earning(pico)
    assert nano * m.PICO_PER_NANO <= pico < (nano + 1) * m.PICO_PER_NANO


@given(rates, rates, tokens, tokens, st.data())
def test_price_is_exact(rin, rout, tin, tout, data):
    cached = data.draw(st.integers(min_value=0, max_value=tin))
    crate = data.draw(st.none() | rates)
    row = m.PriceRow(rin, rout, crate)
    got = m.price(row, m.Usage(tin, tout, cached))
    assert got == (tin - cached) * rin + cached * (rin if crate is None else crate) + tout * rout


@given(rates, rates, st.integers(min_value=0, max_value=9990), tokens, tokens)
def test_miner_earning_never_exceeds_retail(rin, rout, bp, tin, tout):
    retail = m.PriceRow(rin, rout)
    usage = m.Usage(tin, tout)
    earn = m.price(retail.discounted(bp), usage)
    assert earn <= m.price(retail, usage)
    # and the buyer charge at any markup, capped at retail, never falls below the earning
    charge = min(m.price(retail, usage), m.apply_markup(earn, 500))
    assert charge >= earn


@given(amounts, st.integers(min_value=0, max_value=20_000))
def test_markup_rounds_up(pico, bp):
    got = m.apply_markup(pico, bp)
    assert got * m.BP >= pico * (m.BP + bp)
    assert got >= pico


@given(amounts)
def test_margin_matches_old_server_rule(pico):
    assert m.apply_margin(pico, 1400) * 1000 >= pico * 1400
    assert m.apply_margin(pico, 1000) == pico


@pytest.mark.parametrize("bad", [True, 1.0, "1", None, -1])
def test_amounts_must_be_non_negative_ints(bad):
    with pytest.raises(m.MoneyError):
        m.pico_to_micro_charge(bad)  # type: ignore[arg-type]


def test_cached_tokens_cannot_exceed_input():
    with pytest.raises(m.MoneyError):
        m.Usage(input_tokens=1, cached_tokens=2)


def test_discount_bounds():
    row = m.PriceRow(100, 200, 50)
    assert row.discounted(0) == row
    assert row.discounted(1000) == m.PriceRow(90, 180, 45)
    for bad in (-1, 9991, True, 1.5):
        with pytest.raises(m.MoneyError):
            row.discounted(bad)  # type: ignore[arg-type]


def test_usd_text_display():
    assert m.pico_to_usd_text(412_000_000, places=6) == "0.000412"
    assert m.pico_to_usd_text(10**12 + 1) == "1.000000000001"
