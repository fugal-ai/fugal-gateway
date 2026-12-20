"""Lock allowance (tokenomics v8, rule 1): a holder who locks the subnet's alpha to the
owner hotkey gets a daily dollar allowance, a share of the day's miner pool, usable only
through the gateway, use-it-or-lose-it and not transferable. It is spent after the free
tier and before paid credit.

Modules:

- ``grants``: config (``StakeConfig.from_env``), the day record and the integer grant
  formula with its bound. Pure.
- ``lockstore``: control's local store of day records and per-epoch records.
- ``stake``: wallet link (``issue_challenge``, ``verify_response``, ``WalletLinker``) and
  the daily snapshot and grant job (``run_grant_job``).
- ``rpc``: every Supabase call, in one place, so argument changes by the database lane
  touch one file.

Spending lives in billing: ``billing.allowance.decide`` returns ``PayTier.STAKE`` while
the user has allowance left today, and ``SupabaseBilling(stake=True).settle`` splits a
stake-tier charge into an allowance part and a paid-credit part (see
``SupabaseBilling._settle_stake`` for the concurrent-shortfall rule).

Settlement replays: the database (fugal-web PR #107) treats a stake-tier replay as the
same settlement when user, cost, tier and key match, so a retry from a restarted process
that computes a different split is accepted and charged once.
"""

from .grants import RULE_VERSION, WINDOW_DAYS, DayRecord, StakeConfig, compute_allowances
from .lockstore import LockStore
from .stake import (
    GrantJobResult,
    LinkError,
    NonceStore,
    WalletLinker,
    issue_challenge,
    run_grant_job,
    verify_response,
)

__all__ = [
    "RULE_VERSION",
    "WINDOW_DAYS",
    "DayRecord",
    "GrantJobResult",
    "LinkError",
    "LockStore",
    "NonceStore",
    "StakeConfig",
    "WalletLinker",
    "compute_allowances",
    "issue_challenge",
    "run_grant_job",
    "verify_response",
]
