"""What the gateway reads from the chain, behind one interface.

The real implementation (substrate RPC through the bittensor SDK) lives in the control
process's venv and is written with the finalizer. Everything else depends only on this
protocol; tests use ``tests/fakes/chain.py``.

Every read is pinned to a block: pass the block you got from ``finalized_head`` so that
all values in one decision come from the same state.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

FINNEY_GENESIS = "0x2f0555cc76fc2840a25a6ea3b9637146806f1f44b090c175ffde2a7e5ab36c03"


@dataclass(frozen=True)
class Head:
    block: int
    block_hash: str  # 0x-prefixed hex


@dataclass(frozen=True)
class PoolInputs:
    """The mechanism-1 pool inputs at one block. Units as in the epoch_summary schema."""

    emission_alpha_rao: int  # subnet alpha emitted over the epoch that ends at this block
    miner_share_ppb: int  # miners' share of emission, parts per billion
    mech_split_u16: int  # mechanism 1's share of the subnet's emission, of 65535
    alpha_price_tao_ppb: int  # TAO per alpha, times 1e9
    tao_usd_micro: int  # microdollars per TAO
    # The two prices ``alpha_price_tao_ppb`` was chosen from (the pool takes the larger),
    # when the reader knows them. The stake allowance prices alpha at the SMALLER of the
    # two (``credits.grants.grant_alpha_price_ppb``), so a trade that pushes the spot
    # price up at the snapshot cannot raise anyone's allowance. Not compared: two readings
    # of the same pool are equal whatever their readers knew of its parts.
    alpha_price_spot_ppb: int | None = field(default=None, compare=False)
    alpha_price_moving_ppb: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class SubnetLockState:
    """Conviction locks on one subnet at one block (``ChainReader.subnet_lock_state``).

    ``total_alpha_staked_rao`` is ``TotalAlphaStaked[netuid]``: alpha staked on the subnet
    by everyone (not ``SubnetAlphaOut``, which still counts burned alpha). ``owner_locks``
    holds every coldkey whose lock points at the subnet owner's hotkey and its locked
    amount rolled forward to ``block``; ``total_owner_hotkey_locked_rao`` is their sum."""

    block: int
    subnet_owner_coldkey: str
    subnet_owner_hotkey: str
    total_alpha_staked_rao: int
    total_owner_hotkey_locked_rao: int
    owner_locks: Mapping[str, int] = field(default_factory=dict)

    def owner_locked(self, coldkey: str) -> int:
        """The coldkey's lock pointed at the owner hotkey, 0 if it has none."""
        return self.owner_locks.get(coldkey, 0)


@dataclass(frozen=True)
class SubnetTao:
    """The subnet's TAO side at one block (``ChainReader.subnet_tao``), amounts in rao
    (1e-9 TAO).

    ``pool_tao_rao`` is ``SubnetTAO[netuid]``, the TAO in the subnet's pool;
    ``tao_in_emission_rao`` is ``SubnetTaoInEmission[netuid]``, the TAO injected into the
    pool on that block at the pool's price; ``tao_excess_rao`` is ``SubnetExcessTao[netuid]``,
    the TAO the chain swapped for alpha on that block (one block's amounts, not totals).
    ``recycle_or_burn`` is ``RecycleOrBurn[netuid]`` as ``"burn"`` or ``"recycle"``: what
    happens to the miner emission sent to the subnet owner's (burn) UID."""

    block: int
    pool_tao_rao: int
    tao_in_emission_rao: int
    tao_excess_rao: int = 0
    recycle_or_burn: str = "burn"


class ChainReader(Protocol):
    def genesis_hash(self) -> str:
        """Identifies the network. Mock attestation is refused when this is finney."""

    def finalized_head(self) -> Head: ...

    def block_hash(self, block: int) -> str: ...

    def uid_of(self, netuid: int, hotkey: str, block: int) -> int | None:
        """The hotkey's UID on the subnet at that block, or None if not registered."""

    def stake_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        """Total alpha the coldkey has staked on the subnet, in rao."""

    def locked_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        """The part of that stake under a conviction lock, in rao, WHATEVER hotkey the
        lock points at. Not for the stake allowance: use ``owner_locked_alpha_rao``."""

    def owner_locked_alpha_rao(
        self, netuid: int, coldkey: str, owner_hotkey: str, block: int
    ) -> int:
        """The coldkey's conviction lock on the subnet, in rao, rolled forward to the
        block, when it points at ``owner_hotkey``; 0 when the coldkey has no lock or its
        lock points at another hotkey."""

    def subnet_lock_state(self, netuid: int, block: int) -> SubnetLockState:
        """The subnet's owner keys, ``TotalAlphaStaked`` and every lock pointed at the
        owner hotkey, all at one block. Fails (rather than answering a wrong number) while
        the chain's ``TotalAlphaStaked`` backfill is still running."""

    def subnet_tao(self, netuid: int, block: int) -> SubnetTao:
        """``SubnetTAO``, ``SubnetTaoInEmission``, ``SubnetExcessTao`` and ``RecycleOrBurn``
        of the subnet at one block. Read only by the public tokenomics feed
        (``credits.feed``)."""

    def gamma_spent(
        self, netuid: int, service_hotkey: str, customer_hotkey: str, block: int
    ) -> int:
        """Running total of gamma the customer hotkey has spent at the service hotkey,
        in the chain's smallest gamma unit."""

    def pool_inputs(self, netuid: int, mechid: int, block: int) -> PoolInputs: ...
