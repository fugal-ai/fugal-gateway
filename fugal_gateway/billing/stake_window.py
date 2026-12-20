"""The stake (lock) allowance's midnight rule (tokenomics v8, 2026-12-19; review of PR 88).

The web database debits the allowance row of the UTC day in which the settlement's
transaction STARTS (``settle_request``, ``stake_allowance_daily``). A request admitted on
day D against D's remaining allowance and settled after 00:00 UTC finds D+1's row instead
(none yet, until the grant job has run, or the new day's grant). So an allowance-funded
request must be FINISHED, and settled, on the day it was admitted. On the gateway side,
with no database change:

(a) No admission on the stake tier in the last ``cutoff_s`` seconds before 00:00 UTC: the
    request takes the paid path (an account that has bought credit) or the path it would
    take with no allowance (an account that never has). ``cutoff_s`` is the least useful
    time a request needs, derived from the configuration, never typed in:

        MAX_ATTEMPTS x FUGAL_GATEWAY_NAMED_TIMEOUT_S   (a failed attempt waits up to the
                                                        upstream timeout before failover)
        + FUGAL_GATEWAY_GRACE_S + the settler's billing timeout

    with a floor of ``MIN_CUTOFF_S``: 745 s (about 12.5 minutes) with the defaults. The
    named timeout bounds each READ, not an attempt: an answer that keeps streaming can run
    for up to the attempt cap (the journal's OPEN deadline, an hour by default), hence (b).
(b) A request that IS admitted on the stake tier must end by ``stake_ends_by``: 00:00 UTC
    less ``settle_margin_s`` (the grace read after a cut, the run's watchdog margin, the
    settlement call and a few seconds' slack: 45 s by default). A relay that ignores the
    cut is abandoned by the run's watchdog (``handlers.run``) by 00:00 UTC less the
    settlement call and the slack; an ABANDONED journal row is never billed on any day
    (the customer is not charged, the miner earns nothing on it). Every attempt is cut at
    that instant at the latest, exactly as a stream that reaches its time cap is cut today
    (billed for what was delivered, on day D), and no attempt starts after it
    (``handlers.run.Plan.ends_by``).

What remains: a settlement that fails and is retried by the journal after midnight settles
against the later day. For an account that never bought credit that can leave one request
uncollected (the customer is not charged, the miner is not paid for it); never a charge to
credit (``SupabaseBilling._settle_stake``). The router (``fugal/auto``) never uses the
allowance.

The clock is the wall clock in UTC, the grant job's (``credits.stake.utc_today``).
"""

from __future__ import annotations

SECONDS_PER_DAY = 86_400
MIN_CUTOFF_S = 300
SETTLE_SLACK_S = 5


def stake_cutoff_s(
    *, named_timeout_s: float, grace_s: float, attempts: int, settle_timeout_s: float
) -> int:
    """How many seconds before 00:00 UTC the stake tier stops admitting (see the module
    docstring), rounded up to a whole second, never below ``MIN_CUTOFF_S``."""
    total = attempts * named_timeout_s + grace_s + settle_timeout_s
    whole = int(total) + (0 if total == int(total) else 1)
    return max(MIN_CUTOFF_S, whole)


def seconds_to_midnight(now: float) -> int:
    """Whole seconds from ``now`` (unix seconds) to the next 00:00 UTC, in 1..86400 (at
    exactly 00:00 it is a full day)."""
    return SECONDS_PER_DAY - int(now) % SECONDS_PER_DAY


def in_stake_cutoff(now: float, cutoff_s: int) -> bool:
    """Whether ``now`` is in the last ``cutoff_s`` seconds before 00:00 UTC (00:00 itself
    is the new day: outside)."""
    return seconds_to_midnight(now) <= cutoff_s


def settle_margin_s(*, grace_s: float, settle_timeout_s: float, watchdog_s: float) -> int:
    """Seconds before 00:00 UTC by which an allowance-funded request must have ended: the
    grace read after a cut, the run's watchdog margin (``handlers.run.WATCHDOG_MARGIN_S``:
    a relay that ignores the cut is abandoned that long after it at the latest) and the
    settlement call, rounded up, plus ``SETTLE_SLACK_S``. 45 s with the defaults
    (10 + 15 + 15 + 5)."""
    total = grace_s + watchdog_s + settle_timeout_s
    whole = int(total) + (0 if total == int(total) else 1)
    return whole + SETTLE_SLACK_S


def stake_ends_by(now: float, margin_s: int) -> float:
    """The instant (unix seconds) a request admitted at ``now`` on the stake tier must end
    by: the next 00:00 UTC less ``margin_s``."""
    return float((int(now) // SECONDS_PER_DAY + 1) * SECONDS_PER_DAY - margin_s)
