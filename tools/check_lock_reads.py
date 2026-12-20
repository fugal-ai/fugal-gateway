"""check_lock_reads: print the lock allowance's chain reads at one block, read only, to
compare by eye with an explorer (tokenomics v8, rule 1). Sends no transaction, holds no key.

    python -m tools.check_lock_reads                          # finney, the finalized head
    python -m tools.check_lock_reads --block 9756167 --coldkey 5Gj9...
    python -m tools.check_lock_reads --network wss://archive.chain.opentensor.ai:443 \\
        --block 9700000 --owner-coldkeys 5Gj9...,5DDY...

It prints ``TotalAlphaStaked[netuid]``, the subnet owner's coldkey and hotkey, the total
alpha locked to the owner hotkey (every ``LockingColdkeys`` entry under it, rolled forward
to the block by the runtime), the number of locking coldkeys, the cross-check
``HotkeyLock + DecayingHotkeyLock`` for the owner hotkey (stored values, last updated at
some earlier block: the decaying part has not been rolled forward, so expect it close,
not equal), and with ``--coldkey`` that coldkey's lock pointed at the owner hotkey. With
``--owner-coldkeys`` (Fugal Labs' wallets; the subnet owner is always added) it also
prints the rule's ``H_pub``, ``l_pub`` and ``L``.

A block older than the node keeps needs an archive node (``--network``). Needs the
bittensor SDK (the control process's venv). The reader is the gateway's own
(``fugal_gateway/chain/substrate.py``), built here directly: this is a diagnostic outside
the package, never used by a running gateway.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from fugal_gateway.chain.substrate import PALLET, SubstrateChainReader
from fugal_gateway.credits.grants import excluded_set, parse_owner_coldkeys, public_shares

RAO = 10**9


def alpha(rao: int) -> str:
    return f"{rao // RAO:,}.{rao % RAO:09d} alpha ({rao} rao)"


def _locked_mass(v: Any) -> int:
    v = getattr(v, "value", v)
    return 0 if v is None else int(v["locked_mass"])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--network", default="finney", help="bittensor network name or ws(s):// URL")
    p.add_argument("--block", type=int, default=None, help="block number (default: finalized)")
    p.add_argument("--netuid", type=int, default=70)
    p.add_argument("--coldkey", default=None, help="print this coldkey's owner-pointed lock")
    p.add_argument("--owner-coldkeys", default="", help="FUGAL_OWNER_COLDKEYS, to print H_pub")
    a = p.parse_args(argv)
    try:
        import bittensor  # type: ignore[import-not-found]
    except ImportError:
        print("the bittensor SDK is not installed here (bittensor==10.5.0)", file=sys.stderr)
        return 1
    substrate = bittensor.Subtensor(network=a.network).substrate
    reader = SubstrateChainReader(substrate, blocks_per_epoch=1)  # no pool read here
    block = a.block if a.block is not None else reader.finalized_head().block
    at = reader.block_hash(block)
    st = reader.subnet_lock_state(a.netuid, block)  # fails while the backfill runs
    hot = _locked_mass(
        substrate.query(PALLET, "HotkeyLock", [a.netuid, st.subnet_owner_hotkey], block_hash=at)
    )
    dec = _locked_mass(
        substrate.query(
            PALLET, "DecayingHotkeyLock", [a.netuid, st.subnet_owner_hotkey], block_hash=at
        )
    )
    print(f"block                         {block} ({at})")
    print("TotalAlphaStakedMigration     absent (the backfill is finished)")
    print(f"TotalAlphaStaked[{a.netuid}]          {alpha(st.total_alpha_staked_rao)}")
    print(f"subnet owner coldkey          {st.subnet_owner_coldkey}")
    print(f"subnet owner hotkey           {st.subnet_owner_hotkey}")
    print(f"locked to the owner hotkey    {alpha(st.total_owner_hotkey_locked_rao)}")
    print(f"locking coldkeys              {len(st.owner_locks)}")
    print(f"cross-check HotkeyLock        {alpha(hot)}")
    print(f"cross-check DecayingHotkeyLock {alpha(dec)}")
    print(f"  difference (rolled - stored) {st.total_owner_hotkey_locked_rao - (hot + dec)} rao")
    if a.coldkey:
        v = reader.owner_locked_alpha_rao(a.netuid, a.coldkey, st.subnet_owner_hotkey, block)
        print(f"{a.coldkey} owner-pointed lock: {alpha(v)}")
    if a.owner_coldkeys or a.coldkey is None:
        e = excluded_set(parse_owner_coldkeys(a.owner_coldkeys), st.subnet_owner_coldkey)
        stake = sum(reader.stake_alpha_rao(a.netuid, c, block) for c in e)
        locked = sum(st.owner_locked(c) for c in e)
        h, lp = public_shares(
            st.total_alpha_staked_rao, stake, st.total_owner_hotkey_locked_rao, locked
        )
        print(f"excluded wallets (E)          {', '.join(e)}")
        print(f"  their stake                 {alpha(stake)}")
        print(f"  their owner-pointed lock    {alpha(locked)}")
        print(f"H_pub                         {alpha(h)}")
        print(f"l_pub                         {alpha(lp)}")
        ppm = f" = {lp * 10**6 // h} ppm" if h else ""
        print(f"L = l_pub / H_pub             {lp}/{h}{ppm}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
