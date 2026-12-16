"""Stake allowance (capped pilot): a holder who stakes the subnet's alpha gets a small
daily dollar allowance, usable only through the gateway, use-it-or-lose-it and not
transferable. It is spent after the free tier and before paid credit.

Modules:

- ``grants``: config (``StakeConfig.from_env``), the 7-day eligible-stake rule (snapshot
  outages skipped, at least 4 valid days, one stake kind per window) and the integer
  grant formula. Pure.
- ``stake``: wallet link (``issue_challenge``, ``verify_response``, ``WalletLinker``),
  the daily snapshot (``snapshot_day``) and the daily grant job (``run_grant_job``).
- ``rpc``: every Supabase call, in one place, so argument changes by the database lane
  touch one file.

Spending lives in billing: ``billing.allowance.decide`` returns ``PayTier.STAKE`` while
the user has allowance left today, and ``SupabaseBilling(stake=True).settle`` splits a
stake-tier charge into an allowance part and a paid-credit part (see
``SupabaseBilling._settle_stake`` for the concurrent-shortfall rule).

Settlement replays: the database treats a stake-tier replay as the same settlement
when user, cost, tier and the TOTAL (``p_stake_micro + p_bill_micro``) match, so a retry
from a restarted process that computes a different split is accepted and charged once.
"""

from .grants import RULE_VERSION, WINDOW_DAYS, GrantInputs, StakeConfig, compute_grants
from .stake import (
    GrantJobResult,
    LinkError,
    NonceStore,
    WalletLinker,
    issue_challenge,
    run_grant_job,
    snapshot_day,
    verify_response,
)

__all__ = [
    "RULE_VERSION",
    "WINDOW_DAYS",
    "GrantInputs",
    "GrantJobResult",
    "LinkError",
    "NonceStore",
    "StakeConfig",
    "WalletLinker",
    "compute_grants",
    "issue_challenge",
    "run_grant_job",
    "snapshot_day",
    "verify_response",
]
