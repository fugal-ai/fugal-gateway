"""An in-memory ``ChainReader`` for tests and the offline rehearsal's unit level.

    chain = FakeChain()
    chain.register(netuid=70, hotkey=addr, uid=5)
    chain.set_stake(70, coldkey, 1_000 * RAO)
    chain.advance(10)            # move the finalized head forward
    chain.fail("stake_alpha_rao")  # the next call to that method raises ChainDown
    chain.set_subnet_owner(70, coldkey=owner_ck, hotkey=owner_hk)
    chain.set_total_alpha_staked(70, 10_000 * RAO)
    chain.set_lock(70, coldkey, hotkey=owner_hk, rao=500 * RAO)  # a conviction lock
    chain.set_subnet_tao(70, pool_rao=265 * RAO, in_emission_rao=59_996)

State is a plain dict per block number: a read at block B returns the latest value set at
or before B, so tests can check that callers really pin their reads.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict

from fugal_gateway.chain.reader import Head, PoolInputs, SubnetLockState, SubnetTao

RAO = 10**9
LOCALNET_GENESIS = "0x" + "11" * 32


class ChainDown(RuntimeError):
    pass


class FakeChain:
    def __init__(self, *, genesis: str = LOCALNET_GENESIS, head: int = 1000) -> None:
        self._genesis = genesis
        self._head = head
        self._values: dict[tuple, list[tuple[int, object]]] = defaultdict(list)
        self._fail: dict[str, int] = {}
        self._lock_keys: dict[int, set[str]] = {}
        self.calls: list[tuple] = []

    # ---- test controls
    def advance(self, blocks: int = 1) -> int:
        self._head += blocks
        return self._head

    def fail(self, method: str, times: int = 1) -> None:
        self._fail[method] = times

    def _set(self, key: tuple, value: object, block: int | None) -> None:
        self._values[key].append((self._head if block is None else block, value))
        self._values[key].sort(key=lambda bv: bv[0])

    def _get(self, key: tuple, block: int, default: object) -> object:
        out = default
        for b, v in self._values.get(key, []):
            if b <= block:
                out = v
        return out

    def register(self, netuid: int, hotkey: str, uid: int | None, block: int | None = None):
        self._set(("uid", netuid, hotkey), uid, block)

    def set_stake(self, netuid: int, coldkey: str, rao: int, block: int | None = None):
        self._set(("stake", netuid, coldkey), rao, block)

    def set_locked(self, netuid: int, coldkey: str, rao: int, block: int | None = None):
        self._set(("locked", netuid, coldkey), rao, block)

    def set_gamma_spent(self, netuid, service, customer, total: int, block: int | None = None):
        self._set(("gamma", netuid, service, customer), total, block)

    def set_pool_inputs(self, netuid: int, mechid: int, inputs: PoolInputs, block=None):
        self._set(("pool", netuid, mechid), inputs, block)

    def set_subnet_owner(self, netuid: int, *, coldkey: str, hotkey: str, block=None):
        self._set(("owner", netuid), (coldkey, hotkey), block)

    def set_total_alpha_staked(self, netuid: int, rao: int, block: int | None = None):
        self._set(("total_staked", netuid), rao, block)

    def set_migration_running(self, running: bool, block: int | None = None):
        """``TotalAlphaStakedMigration`` present (the total is not final) or not."""
        self._set(("migration",), running, block)

    def set_subnet_tao(
        self,
        netuid: int,
        *,
        pool_rao: int,
        in_emission_rao: int,
        excess_rao: int = 0,
        fate: str = "burn",
        block=None,
    ):
        """``SubnetTAO``, ``SubnetTaoInEmission``, ``SubnetExcessTao`` and ``RecycleOrBurn``
        (``fate``: "burn" or "recycle")."""
        self._set(("subnet_tao", netuid), (pool_rao, in_emission_rao, excess_rao, fate), block)

    def set_lock(self, netuid: int, coldkey: str, *, hotkey: str | None, rao: int, block=None):
        """The coldkey's one conviction lock on the subnet: ``rao`` (rolled forward)
        pointed at ``hotkey``; ``hotkey=None`` removes it. ``locked_alpha_rao`` reports it
        whatever the hotkey, as the runtime does."""
        self._set(("lock", netuid, coldkey), None if hotkey is None else (hotkey, rao), block)
        self._set(("locked", netuid, coldkey), 0 if hotkey is None else rao, block)
        keys = self._lock_keys.setdefault(netuid, set())
        keys.add(coldkey)

    def _lockers(self, netuid: int, block: int) -> dict[str, tuple[str, int]]:
        out = {}
        for ck in sorted(self._lock_keys.get(netuid, ())):
            v = self._get(("lock", netuid, ck), block, None)
            if v is not None:
                out[ck] = v
        return out

    # ---- ChainReader
    def _enter(self, method: str, *args) -> None:
        self.calls.append((method, *args))
        if self._fail.get(method, 0) > 0:
            self._fail[method] -= 1
            raise ChainDown(method)

    def genesis_hash(self) -> str:
        self._enter("genesis_hash")
        return self._genesis

    def finalized_head(self) -> Head:
        self._enter("finalized_head")
        return Head(self._head, self.block_hash(self._head))

    def block_hash(self, block: int) -> str:
        return "0x" + hashlib.sha256(f"{self._genesis}:{block}".encode()).hexdigest()

    def uid_of(self, netuid: int, hotkey: str, block: int) -> int | None:
        self._enter("uid_of", netuid, hotkey, block)
        return self._get(("uid", netuid, hotkey), block, None)  # type: ignore[return-value]

    def stake_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        self._enter("stake_alpha_rao", netuid, coldkey, block)
        return self._get(("stake", netuid, coldkey), block, 0)  # type: ignore[return-value]

    def locked_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        self._enter("locked_alpha_rao", netuid, coldkey, block)
        return self._get(("locked", netuid, coldkey), block, 0)  # type: ignore[return-value]

    def gamma_spent(self, netuid, service_hotkey, customer_hotkey, block: int) -> int:
        self._enter("gamma_spent", netuid, service_hotkey, customer_hotkey, block)
        return self._get(("gamma", netuid, service_hotkey, customer_hotkey), block, 0)  # type: ignore[return-value]

    def pool_inputs(self, netuid: int, mechid: int, block: int) -> PoolInputs:
        self._enter("pool_inputs", netuid, mechid, block)
        v = self._get(("pool", netuid, mechid), block, None)
        if v is None:
            raise ChainDown("no pool inputs set")
        return v  # type: ignore[return-value]

    def owner_locked_alpha_rao(
        self, netuid: int, coldkey: str, owner_hotkey: str, block: int
    ) -> int:
        self._enter("owner_locked_alpha_rao", netuid, coldkey, owner_hotkey, block)
        v = self._get(("lock", netuid, coldkey), block, None)
        return v[1] if v is not None and v[0] == owner_hotkey else 0  # type: ignore[index]

    def subnet_lock_state(self, netuid: int, block: int) -> SubnetLockState:
        self._enter("subnet_lock_state", netuid, block)
        if self._get(("migration",), block, False):
            raise ChainDown("TotalAlphaStaked backfill still running")
        owner = self._get(("owner", netuid), block, None)
        if owner is None:
            raise ChainDown("no subnet owner set")
        coldkey, hotkey = owner  # type: ignore[misc]
        locks = {ck: rao for ck, (hk, rao) in self._lockers(netuid, block).items() if hk == hotkey}
        return SubnetLockState(
            block=block,
            subnet_owner_coldkey=coldkey,
            subnet_owner_hotkey=hotkey,
            total_alpha_staked_rao=self._get(("total_staked", netuid), block, 0),  # type: ignore[arg-type]
            total_owner_hotkey_locked_rao=sum(locks.values()),
            owner_locks=locks,
        )

    def subnet_tao(self, netuid: int, block: int) -> SubnetTao:
        self._enter("subnet_tao", netuid, block)
        v = self._get(("subnet_tao", netuid), block, None)
        if v is None:
            raise ChainDown("no subnet TAO set")
        pool, emission, excess, fate = v  # type: ignore[misc]
        return SubnetTao(
            block=block,
            pool_tao_rao=pool,
            tao_in_emission_rao=emission,
            tao_excess_rao=excess,
            recycle_or_burn=fate,
        )
