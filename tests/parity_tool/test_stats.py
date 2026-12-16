"""The paired TOST on hand-checked cases.

Arithmetic for the cases below (Agresti-Min: add 0.5 to each cell, n -> n + 2;
z(0.95) = 1.644854):

- n=8, all agree: p_b = p_c = 0.5/10 = 0.05; d = 0; se = sqrt(0.10/10) = 0.1;
  90% interval +/-0.164485; p_low = 1 - Phi(0.02/0.1) = 1 - Phi(0.2) = 0.420740. FAIL.
- n=2000, b=c=100: p = 100.5/2002 = 0.050200; se = sqrt(0.100400/2002) = 0.0070816;
  half-width 1.644854 * 0.0070816 = 0.011648 < 0.02. PASS at 200 bp, FAIL at 100 bp.
- n=10000, b=c=500: se = sqrt(0.100080/10002) = 0.0031632; half-width 0.005203. PASS.
- n=10000, b=400, c=700: d = 300/10002 = 0.029994 > 0.02 already. FAIL.
"""

import math

import pytest

from fugal_gateway.parity_tool.stats import (
    METHOD,
    StatsError,
    paired_tost,
    questions_needed,
)


def pairs(n: int, b: int, c: int, neither: int = 0):
    """n questions: b pinned-only right, c candidate-only right, ``neither`` both wrong,
    the rest both right."""
    return (
        [(True, True)] * (n - b - c - neither)
        + [(True, False)] * b
        + [(False, True)] * c
        + [(False, False)] * neither
    )


def test_eight_agreeing_questions_prove_nothing():
    r = paired_tost(pairs(8, 0, 0))
    assert (r.n, r.both_right, r.pinned_only, r.candidate_only) == (8, 8, 0, 0)
    assert r.diff == 0.0
    assert r.se == pytest.approx(0.1)
    assert r.upper == pytest.approx(0.164485, abs=1e-6)
    assert r.lower == pytest.approx(-0.164485, abs=1e-6)
    assert r.p_low == pytest.approx(0.420740, abs=1e-6)
    assert not r.passed


def test_two_thousand_questions_ten_percent_discordant():
    r = paired_tost(pairs(2000, 100, 100))
    assert r.se == pytest.approx(0.0070816, abs=1e-7)
    assert r.upper == pytest.approx(0.011648, abs=1e-6)
    assert r.passed
    assert not paired_tost(pairs(2000, 100, 100), margin_bp=100).passed


def test_ten_thousand_balanced_passes_and_shifted_fails():
    ok = paired_tost(pairs(10000, 500, 500))
    assert ok.se == pytest.approx(0.0031632, abs=1e-7)
    assert ok.upper == pytest.approx(0.005203, abs=1e-6)
    assert ok.passed
    shifted = paired_tost(pairs(10000, 400, 700))
    assert shifted.diff == pytest.approx(300 / 10002)
    assert not shifted.passed
    assert shifted.p_high > 0.05


def test_p_values_match_the_formula_and_the_interval():
    from statistics import NormalDist

    r = paired_tost(pairs(500, 20, 31, neither=60), margin_bp=500)
    n2 = 502
    p_b, p_c = 20.5 / n2, 31.5 / n2
    d = p_c - p_b
    se = math.sqrt((p_b + p_c - d * d) / n2)
    assert r.diff == pytest.approx(d) and r.se == pytest.approx(se)
    assert r.p_low == pytest.approx(1 - NormalDist().cdf((d + 0.05) / se))
    assert r.p_high == pytest.approx(1 - NormalDist().cdf((0.05 - d) / se))
    # Pass by p-values iff the 90% interval sits inside the margin.
    assert r.passed == (r.lower > -0.05 and r.upper < 0.05)
    assert r.both_wrong == 60


def test_pairing_matters_not_just_the_totals():
    # Same accuracies (90% each) on 1000 questions. Paired-identical answers pass; the
    # same totals with the misses on DIFFERENT questions are 20% discordant and fail.
    same = paired_tost(pairs(1000, 0, 0, neither=100))
    apart = paired_tost(pairs(1000, 100, 100))
    assert same.passed and not apart.passed


def test_direction_is_candidate_minus_pinned_and_symmetric():
    a = paired_tost(pairs(1000, 10, 40))
    b = paired_tost(pairs(1000, 40, 10))
    assert a.diff > 0 and b.diff == pytest.approx(-a.diff)
    assert a.p_low == pytest.approx(b.p_high)


def test_never_zero_width():
    r = paired_tost(pairs(1, 0, 0))
    assert r.se > 0 and not r.passed


def test_statistic_text_is_plain_words():
    t = paired_tost(pairs(2000, 100, 100)).text()
    assert t.startswith(METHOD)
    assert "n=2000" in t and "pinned_only=100" in t and "ci90=" in t and "margin=200bp" in t


@pytest.mark.parametrize(
    "kw",
    [{"margin_bp": 0}, {"alpha_bp": 0}, {"alpha_bp": 5000}, {"margin_bp": 2.0}, {"alpha_bp": True}],
)
def test_bad_options_are_refused(kw):
    with pytest.raises(StatsError):
        paired_tost(pairs(10, 0, 0), **kw)


def test_no_questions_is_an_error():
    with pytest.raises(StatsError):
        paired_tost([])


def test_questions_needed_matches_the_document():
    # docs/PARITY.md: (1.6449 + 1.2816)^2 / 0.02^2 = 21,411 per unit of discordance.
    assert [questions_needed(d) for d in (500, 1000, 2000, 3000)] == [1071, 2141, 4282, 6423]
    assert questions_needed(1000, true_diff_bp=50) == 2748
    with pytest.raises(StatsError):
        questions_needed(1000, true_diff_bp=200)


def test_the_planned_size_does_pass_at_its_design_point():
    # 2141 questions at 10% discordance with no true difference: an exactly balanced
    # outcome passes, as the sample-size formula promises at its centre.
    n = questions_needed(1000)
    disc = round(n * 0.10) // 2
    assert paired_tost(pairs(n, disc, disc)).passed
