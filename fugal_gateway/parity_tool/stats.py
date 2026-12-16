"""The equivalence test: two one-sided tests (TOST) on a PAIRED difference in accuracy.

Both arms answer the same questions, so each question gives a pair (pinned right?,
candidate right?). Only the discordant pairs carry information about the difference:

    b = questions the pinned arm got right and the candidate got wrong
    c = questions the candidate got right and the pinned arm got wrong
    difference = (c - b) / n          (candidate accuracy minus pinned accuracy)

Method: the Agresti-Min adjusted Wald interval for a difference of paired proportions
(Agresti and Min, Biometrics 2005): add one half to each of the four cells of the 2x2
table, so n becomes n + 2, then

    p_b = (b + 0.5) / (n + 2),   p_c = (c + 0.5) / (n + 2)
    d   = p_c - p_b
    se  = sqrt((p_b + p_c - d^2) / (n + 2))

The adjustment matters at the edges: a plain Wald interval has zero width when there are
no discordant pairs, which would let eight questions "prove" equivalence. This one never
has zero width.

TOST at level alpha with margin m: H0_low "d <= -m" and H0_high "d >= m" are each tested
one-sided with the normal approximation,

    p_low  = 1 - Phi((d + m) / se),   p_high = 1 - Phi((m - d) / se)

and the test passes only when BOTH are below alpha. That is the same as the (1 - 2 alpha)
interval d +/- z(1 - alpha) * se lying strictly inside (-m, m).

Floats are used for the statistic only (it is stored as text). No money passes here.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import NormalDist

from fugal_gateway.contracts.money import BP

METHOD = "paired-tost/agresti-min-wald"


class StatsError(ValueError):
    pass


@dataclass(frozen=True)
class TostResult:
    n: int
    both_right: int
    pinned_only: int  # b: pinned right, candidate wrong
    candidate_only: int  # c: candidate right, pinned wrong
    both_wrong: int
    margin_bp: int
    alpha_bp: int
    diff: float  # adjusted d (candidate minus pinned)
    se: float
    lower: float  # the (1 - 2 alpha) interval
    upper: float
    p_low: float
    p_high: float
    passed: bool

    @property
    def raw_diff(self) -> float:
        """The unadjusted difference (c - b) / n, for display."""
        return (self.candidate_only - self.pinned_only) / self.n

    def text(self) -> str:
        """The statistic as the record stores it: plain ``key=value`` words."""
        level = BP - 2 * self.alpha_bp
        return (
            f"{METHOD} n={self.n} both_right={self.both_right} "
            f"pinned_only={self.pinned_only} candidate_only={self.candidate_only} "
            f"both_wrong={self.both_wrong} diff={self.raw_diff:+.6f} adj_diff={self.diff:+.6f} "
            f"se={self.se:.6f} ci{level / 100:g}=[{self.lower:+.6f},{self.upper:+.6f}] "
            f"margin={self.margin_bp}bp alpha={self.alpha_bp}bp "
            f"p_low={self.p_low:.6g} p_high={self.p_high:.6g}"
        )


def _check_bp(value: int, what: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise StatsError(f"{what} must be an integer number of basis points in [{lo}, {hi}]")
    return value


def paired_tost(
    pairs: Iterable[tuple[bool, bool]], *, margin_bp: int = 200, alpha_bp: int = 500
) -> TostResult:
    """TOST on ``pairs`` of (pinned correct, candidate correct), one per question."""
    _check_bp(margin_bp, "margin", 1, BP)
    _check_bp(alpha_bp, "alpha", 1, BP // 2 - 1)
    both = b = c = neither = 0
    for pinned_ok, cand_ok in pairs:
        if pinned_ok and cand_ok:
            both += 1
        elif pinned_ok:
            b += 1
        elif cand_ok:
            c += 1
        else:
            neither += 1
    n = both + b + c + neither
    if n < 1:
        raise StatsError("the test needs at least one answered question")

    m = margin_bp / BP
    alpha = alpha_bp / BP
    z = NormalDist().inv_cdf(1 - alpha)
    n2 = n + 2
    p_b = (b + 0.5) / n2
    p_c = (c + 0.5) / n2
    d = p_c - p_b
    se = math.sqrt((p_b + p_c - d * d) / n2)
    phi = NormalDist().cdf
    p_low = 1.0 - phi((d + m) / se)
    p_high = 1.0 - phi((m - d) / se)
    return TostResult(
        n=n,
        both_right=both,
        pinned_only=b,
        candidate_only=c,
        both_wrong=neither,
        margin_bp=margin_bp,
        alpha_bp=alpha_bp,
        diff=d,
        se=se,
        lower=d - z * se,
        upper=d + z * se,
        p_low=p_low,
        p_high=p_high,
        passed=p_low < alpha and p_high < alpha,
    )


def questions_needed(
    discordance_bp: int,
    *,
    margin_bp: int = 200,
    alpha_bp: int = 500,
    power_bp: int = 8000,
    true_diff_bp: int = 0,
) -> int:
    """Roughly how many questions a TOST needs to pass with the given power, when the two
    arms disagree on ``discordance_bp`` of questions and really differ by
    ``true_diff_bp``. Normal approximation (docs/PARITY.md shows the arithmetic)::

        n = (z(1 - alpha) + z_power)^2 * discordance / (margin - |true_diff|)^2

    with ``z_power = z(1 - (1 - power) / 2)`` when the true difference is zero and
    ``z(power)`` otherwise.
    """
    gap = margin_bp - abs(true_diff_bp)
    if gap <= 0:
        raise StatsError("a true difference at or past the margin can never pass")
    nd = NormalDist()
    beta = 1 - power_bp / BP
    z_a = nd.inv_cdf(1 - alpha_bp / BP)
    z_b = nd.inv_cdf(1 - beta / 2) if true_diff_bp == 0 else nd.inv_cdf(1 - beta)
    return math.ceil((z_a + z_b) ** 2 * (discordance_bp / BP) / (gap / BP) ** 2)
