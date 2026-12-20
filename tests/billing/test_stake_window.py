"""The stake allowance's midnight window (``billing.stake_window``)."""

from __future__ import annotations

from fugal_gateway.billing.stake_window import (
    MIN_CUTOFF_S,
    in_stake_cutoff,
    seconds_to_midnight,
    stake_cutoff_s,
)

MIDNIGHT = 1_766_188_800  # 2025-12-20 00:00:00 UTC


def test_seconds_to_midnight():
    assert seconds_to_midnight(MIDNIGHT - 1) == 1
    assert seconds_to_midnight(MIDNIGHT - 0.5) == 1
    assert seconds_to_midnight(MIDNIGHT) == 86_400
    assert seconds_to_midnight(MIDNIGHT + 1) == 86_399


def test_the_window_edges():
    assert not in_stake_cutoff(MIDNIGHT - 746, 745)
    assert in_stake_cutoff(MIDNIGHT - 745, 745)
    assert in_stake_cutoff(MIDNIGHT - 1, 745)
    assert not in_stake_cutoff(MIDNIGHT, 745)


def test_the_length_is_derived_and_floored():
    assert stake_cutoff_s(named_timeout_s=180, grace_s=10, attempts=4, settle_timeout_s=15) == 745
    assert stake_cutoff_s(named_timeout_s=0.5, grace_s=0, attempts=1, settle_timeout_s=0) == (
        MIN_CUTOFF_S
    )
    got = stake_cutoff_s(named_timeout_s=100.25, grace_s=0, attempts=4, settle_timeout_s=0)
    assert got == 401  # rounded up
