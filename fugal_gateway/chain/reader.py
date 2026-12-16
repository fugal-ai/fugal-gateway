"""What the gateway reads from the chain, behind one interface.

The real implementation (substrate RPC through the bittensor SDK) lives in the control
process's venv and is written with the finalizer. Everything else depends only on this
protocol; tests use ``tests/fakes/chain.py``.

Every read is pinned to a block: pass the block you got from ``finalized_head`` so that
all values in one decision come from the same state.
"""

from __future__ import annotations

from dataclasses import dataclass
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
        """The part of that stake under a conviction lock, in rao."""

    def gamma_spent(
        self, netuid: int, service_hotkey: str, customer_hotkey: str, block: int
    ) -> int:
        """Running total of gamma the customer hotkey has spent at the service hotkey,
        in the chain's smallest gamma unit."""

    def pool_inputs(self, netuid: int, mechid: int, block: int) -> PoolInputs: ...
