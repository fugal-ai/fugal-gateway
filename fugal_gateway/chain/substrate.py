"""The real ``ChainReader``: subtensor state through the ``bittensor`` SDK.

The control process pins ``bittensor==10.5.0``. It is imported lazily, in ``connect``,
so this module (and everything that imports it) loads without the SDK. All chain access
goes through seven methods of the SDK's ``subtensor.substrate`` object
(``async_substrate_interface.SubstrateInterface``):

    get_chain_finalised_head() -> hash          get_block_number(hash) -> int
    get_block_hash(number) -> hash
    query(module, storage_function, params, block_hash=...) -> object with .value
    runtime_call(api, method, params, block_hash) -> object with .value (or the value)
    query_map(module, storage_function, params, block_hash=..., page_size=...)
        -> iterable of (key, value), paged by the SDK
    rpc_request("state_getStorage", [raw key, hash]) -> {"result": hex or None}

Every read takes a block NUMBER, resolves it to that block's hash once, and passes the
hash to every query, so all values in one answer come from one state.

Written from the runtime source and tested against a stub with recorded-SHAPE responses
(``tests/chain/test_substrate.py``). The lock reads and the stake-availability call were
read from finney on 2026-12-19 (see "Conviction locks"); the rest is listed under
"Unverified" at the end.

The pool inputs: the rules shared with the validator
====================================================
A validator recomputes the five pool inputs at the summary's pinned block and requires
them to EQUAL the summary. These are the rules the lead fixed for both sides (the
validator's copy is ``fugal_subnet/inference/pool.py``). Runtime source: subtensor tag
``v493`` (commit 8b407e40988e); paths are relative to ``pallets/subtensor/src/`` unless
they start with ``runtime/`` or ``pallets/``. The pallet's metadata name is
``SubtensorModule``.

Background (``coinbase/run_coinbase.rs``, ``emit_to_subnets``, from line 265): every
block, ``alpha_out_i`` alpha is created for the subnet and stored in
``SubnetAlphaOutEmission`` (line 295). The emission weight vector
``[burn, recycle, owner, validator, miner]`` divides it; the miner slot (line 336) is
added to ``PendingServerEmission`` (line 355) and paid out at the subnet's epoch, where
``subnets/mechanism.rs`` ``epoch_with_mechanism_budgets`` (line 399) splits it between
mechanisms with ``split_emissions`` (line 332): ``alpha * split[mechid] / 65535``,
truncated, the remainder going to mechanism 0. The pool is that slot for one epoch's
worth of blocks at the pinned block's values: a rate, not a receipt.

1. ``emission_alpha_rao`` = ``SubnetAlphaOutEmission[netuid]`` x ``blocks_per_epoch``.
   ``StorageMap<Identity, NetUid, AlphaBalance>``, ValueQuery, default 0 (``lib.rs`` line
   2085); ``AlphaBalance`` is a ``u64`` newtype in rao. It is the alpha created in THAT
   block. ``blocks_per_epoch`` is the subnet's epoch length (the constructor argument;
   take it from the epoch clock), not the chain's ``Tempo``.

2. ``miner_share_ppb`` = ``SubnetEmissionWeights[netuid][4] * 10**9 // (2**64 - 1)``.
   ``StorageMap<Identity, NetUid, BoundedVec<u64, 5>>``, ValueQuery with the canonical
   default (``lib.rs`` line 2553); slot 4 is the miners' (``subnets/emission_weights.rs``
   line 162), in parts of ``EMISSION_WEIGHT_ONE = u64::MAX`` (line 51). Rounded DOWN.
   A slot the vector does not have reads as 0, as the runtime reads it; an EMPTY vector
   is refused (a live subnet never has one; a node that pruned the block can answer so).

3. ``mech_split_u16`` = ``MechanismEmissionSplit[netuid][mechid]``
   (``StorageMap<Twox64Concat, NetUid, Vec<u16>>``, OptionQuery, ``lib.rs`` line 3919)
   when a split with one entry per mechanism is set; otherwise
   ``65535 // MechanismCountCurrent[netuid]`` (``MechId``, a ``u8`` newtype, default 1,
   ``lib.rs`` lines 3877 and 3914). With no split the chain divides evenly
   (``alpha / count``), which no u16 states exactly; this is below it by at most one part
   in 65535. A ``mechid`` at or above the count has no pool.

4. ``alpha_price_tao_ppb`` = ``max(spot, moving)``, rule ``max_spot_moving/1``.
   - spot: runtime API ``SwapRuntimeApi.current_alpha_price(netuid)``, a ``u64`` equal to
     the pool's spot price (TAO per alpha) x 1e9, truncated by the chain
     (``runtime/src/lib.rs`` line 2874).
   - moving: ``SubnetMovingPrice[netuid]``, ``StorageMap<Identity, NetUid, I96F32>``
     (``lib.rs`` line 2036): a signed fixed point with 32 fractional bits, decoded as
     its raw ``bits``. Brought to x 1e9 rounding UP: ``ceil(bits * 10**9 / 2**32)``.
   A smaller pool pays miners a larger share, and one block's spot price can be pushed
   down by a trade in that block; the moving price cannot. Both parts and the rule go
   into the summary's ``sources`` as ``price_alpha_spot_ppb``, ``price_alpha_moving_ppb``
   (decimal strings) and ``price_alpha_rule``; the validator requires all three.

5. ``tao_usd_micro`` = the runtime's accepted TAO/USD price AT the pinned block,
   ``// 1000``. Storage ``TaoUsdPrice``: ``StorageValue<TaoUsdPriceState>``, OptionQuery
   (``lib.rs`` line 4094); ``TaoUsdPriceState { accepted: u64, feed: u64, fed_at: u64 }``
   (``lib.rs`` line 715), in 10^-9 US dollars per TAO (``macros/dispatches.rs`` line
   3144). ``accepted`` is the price at block ``fed_at``; at a later block the runtime
   uses ``tao_usd_price_at`` (``subnets/tao_usd_price.rs`` lines 11-18):
   ``min(accepted + ceil(accepted * 66_000 / 10**9) * (block - fed_at), feed)``
   (``TAO_USD_PRICE_MAX_STEP``, ``lib.rs`` line 291). That value, divided by 1000 and
   rounded down, is ``tao_usd_micro``. A feed more than ``TAO_USD_PRICE_MAX_AGE = 300``
   blocks old at the pinned block (``lib.rs`` line 288), or no feed at all, is not a
   price: ``ChainDataUnavailable``. There is then no pool; the finalizer cannot build the
   epoch, it goes late and its rows carry.

``tests/chain/test_substrate.py`` holds worked examples copied from the validator lane's
tests, so the two implementations cannot drift apart unnoticed.

Other reads
===========
``gamma_spent``    ``GammaSpent[(netuid, service, hotkey)]``: ``StorageNMap`` with keys
                   (Identity NetUid, Blake2_128Concat AccountId, Blake2_128Concat
                   AccountId) to ``GammaBalance`` (a ``u64`` newtype), ValueQuery, default
                   0 (``lib.rs`` line 4040). A running total, only ever increased
                   (``subnets/gamma.rs`` line 553), in gamma units (10^9 per US dollar).
``uid_of``         ``Uids[(netuid, hotkey)]``: ``StorageDoubleMap`` to ``u16``,
                   OptionQuery (``lib.rs`` line 3146).
``stake_alpha_rao``, ``locked_alpha_rao``
                   runtime API ``StakeInfoRuntimeApi.get_stake_availability_for_coldkeys(
                   [coldkey], Some([netuid]))`` (``rpc_info/stake_info.rs`` line 160),
                   which returns ``{coldkey: {netuid: StakeAvailability{total, locked,
                   available}}}`` (compact ``AlphaBalance``). ``total`` is all the alpha
                   the coldkey has staked on the subnet; ``locked`` is the conviction
                   lock rolled forward to that block (``staking/lock.rs`` line 663). A
                   subnet with no stake and no lock is left out of the answer: both are 0.

Conviction locks (the stake allowance, tokenomics v8)
=====================================================
Runtime source: subtensor ``origin/mainnet`` (2ef149c0960e); ``pallets/subtensor/src/``.

``subnet_lock_state``
    ``SubnetOwner[netuid]`` and ``SubnetOwnerHotkey[netuid]`` (``StorageMap<Identity,
    NetUid, AccountId>``, ValueQuery, ``lib.rs``); ``TotalAlphaStaked[netuid]``
    (``StorageMap<Identity, NetUid, AlphaBalance>``, ValueQuery, ``lib.rs``), all alpha
    staked on the subnet, NOT ``SubnetAlphaOut`` (which still counts burned alpha). While
    the chain's paged backfill of ``TotalAlphaStaked`` runs, its cursor
    ``TotalAlphaStakedMigration`` (a ``#[storage_alias]`` StorageValue, so it is not in the
    metadata: read by its raw key, ``TOTAL_ALPHA_STAKED_MIGRATION_KEY``) exists and the
    total is not final (``migrations/migrate_total_alpha_staked.rs``): the read fails with
    ``ChainDataUnavailable`` rather than give a wrong number.
    The locks pointed at the owner hotkey: ``LockingColdkeys`` (``StorageNMap`` keyed
    (Identity NetUid, Blake2_128Concat hotkey, Blake2_128Concat coldkey) to ``()``, the
    reverse index the runtime keeps beside ``Lock`` in ``staking/lock.rs``
    ``insert_lock_state``) iterated with the prefix (netuid, owner hotkey), then the
    stake-availability runtime call for those coldkeys, in batches of
    ``AVAILABILITY_BATCH``, at the same block hash; ``locked`` is each lock rolled forward
    to that block. A coldkey has at most one lock per subnet (``do_lock_stake`` refuses a
    second hotkey: ``LockHotkeyMismatch``), so a coldkey in that index has its whole
    ``locked`` pointed at the owner hotkey.

``owner_locked_alpha_rao``
    0 unless ``Lock[(coldkey, netuid, owner_hotkey)]`` exists (``StorageNMap`` keyed
    (Blake2_128Concat coldkey, Identity NetUid, Blake2_128Concat hotkey) to
    ``LockState``, OptionQuery); then the runtime's ``locked`` for the coldkey.

Read from finney (read-only) at block 9,756,167 on 2026-12-19: the shapes recorded in
``tests/chain/test_substrate.py`` (``FINNEY_LOCKS``). ``query_map`` with a two-key prefix
yields the remaining key (the coldkey) as an SS58 string; the runtime call answers a dict
keyed by SS58 coldkey, then by integer netuid; the migration cursor read as absent.

The subnet's TAO (the public tokenomics feed)
=============================================
Runtime source: subtensor ``origin/mainnet`` (2ef149c0960e), ``pallets/subtensor/src/lib.rs``.

``subnet_tao``
    ``SubnetTAO[netuid]`` (the TAO in the subnet's pool), ``SubnetTaoInEmission[netuid]``
    (the TAO injected into the pool on the last block, at the pool's price) and
    ``SubnetExcessTao[netuid]`` (the TAO the chain swapped for alpha on the last block), all
    ``StorageMap<Identity, NetUid, TaoBalance>``, ValueQuery, default 0; ``TaoBalance`` is a
    u64 count of rao (1e-9 TAO). And ``RecycleOrBurn[netuid]`` (``RecycleOrBurnEnum``,
    ValueQuery, default ``Burn``): whether miner emission sent to the owner's UID is burned
    or recycled. All read at one block hash. A missing value is refused (a ValueQuery always
    answers), never read as 0. Read from finney (read-only) at block 9,756,693 on
    2026-12-19: the three amounts decode as a plain ``int`` (``SubnetTAO[70]`` =
    265,861,768,852; ``SubnetTaoInEmission[70]`` = 59,814; ``SubnetExcessTao[70]`` = 0, and
    493,987 for netuid 1) and ``RecycleOrBurn[70]`` as the text ``"Burn"``; recorded in
    ``tests/chain/test_substrate.py`` (``FINNEY_SUBNET_TAO``).

Unverified (needs a live node)
==============================
- ``GammaSpent`` and ``Uids`` decoding as a plain ``int``;
- the pool-input shapes are the ones the validator lane reports confirming with a
  read-only storage query; nothing in THIS package has read them from a node;
- that a non-archive node still has the pinned block's state when asked. A node that has
  pruned it may answer storage defaults instead of failing. Only the empty emission
  weight vector is caught here; point the control process at an archive node.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import keys
from .reader import Head, PoolInputs, SubnetLockState, SubnetTao

PALLET = "SubtensorModule"
EMISSION_WEIGHT_ONE = 2**64 - 1
EMISSION_WEIGHT_SLOTS = 5
MINER_SLOT = 4
MOVING_PRICE_FRACTION_BITS = 32
TAO_USD_PRICE_MAX_AGE = 300
TAO_USD_PRICE_MAX_STEP_PPB = 66_000
_U64_MAX = 2**64 - 1
# twox128("SubtensorModule") ++ twox128("TotalAlphaStakedMigration"): the raw storage key of
# the TotalAlphaStaked backfill cursor (a storage alias, absent from the metadata).
TOTAL_ALPHA_STAKED_MIGRATION_KEY = (
    "0x658faa385070e074c85bf6b568cf05555d7c12a3d71359f242a5e404830b1aee"
)
AVAILABILITY_BATCH = 128  # coldkeys per stake-availability runtime call
LOCKING_PAGE = 500  # keys per page when iterating LockingColdkeys

# Keys the validator requires in epoch_summary.sources, and the rule's name.
SOURCE_SPOT = "price_alpha_spot_ppb"
SOURCE_MOVING = "price_alpha_moving_ppb"
SOURCE_RULE = "price_alpha_rule"
PRICE_RULE = "max_spot_moving/1"


class ChainReadError(RuntimeError):
    """The node could not be read, or answered in a shape this code does not know."""


class ChainDataUnavailable(ChainReadError):
    """The chain was read, and at that block there is no value to give: no such
    mechanism, no TAO/USD price, or a price that is too old."""


@dataclass(frozen=True)
class SourcedPoolInputs(PoolInputs):
    """``PoolInputs`` plus what the summary's ``sources`` map must say about them. The
    finalizer copies ``sources`` into the summary."""

    sources: Mapping[str, str] = field(default_factory=dict)


class Substrate(Protocol):
    """The part of the SDK's substrate interface this reader uses."""

    def get_chain_finalised_head(self) -> str: ...

    def get_block_number(self, block_hash: str) -> int: ...

    def get_block_hash(self, block_id: int) -> str | None: ...

    def query(
        self, module: str, storage_function: str, params: list | None = None, *, block_hash: str
    ) -> Any: ...

    def runtime_call(self, api: str, method: str, params: list, block_hash: str) -> Any: ...

    def query_map(
        self,
        module: str,
        storage_function: str,
        params: list | None = None,
        *,
        block_hash: str,
        page_size: int = 100,
    ) -> Iterable[tuple[Any, Any]]:
        """Every (remaining key, value) under the prefix ``params``, paged by the SDK."""
        ...

    def rpc_request(self, method: str, params: list) -> Any: ...


def _value(obj: Any) -> Any:
    return getattr(obj, "value", obj)


def _uint(v: Any, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ChainReadError(f"{what}: expected an unsigned integer, got {type(v).__name__}")
    return v


def _hash(h: Any, what: str) -> str:
    if not isinstance(h, str) or not h.startswith("0x") or len(h) != 66:
        raise ChainReadError(f"{what}: not a block hash")
    return h.lower()


def _pairs(v: Any, what: str) -> Iterable[tuple[Any, Any]]:
    """A decoded map as (key, value) pairs, whether the SDK gave a dict or a list."""
    if isinstance(v, Mapping):
        return list(v.items())
    if isinstance(v, list | tuple) and all(isinstance(p, list | tuple) and len(p) == 2 for p in v):
        return [(p[0], p[1]) for p in v]
    raise ChainReadError(f"{what}: expected a map, got {type(v).__name__}")


def _account(v: Any, what: str) -> str:
    """An AccountId the SDK decoded: an SS58 address (checksum and prefix checked)."""
    if not isinstance(v, str):
        raise ChainReadError(f"{what}: expected an SS58 address, got {type(v).__name__}")
    try:
        keys.ss58_decode(v)
    except keys.KeyError_:
        raise ChainReadError(f"{what}: not an SS58 address") from None
    return v


def _coldkey_key(k: Any) -> str:
    """A coldkey as a map key in a runtime answer: an SS58 address, or its 32 bytes."""
    k = _value(k)
    if isinstance(k, list | tuple) and len(k) == 32 and all(isinstance(b, int) for b in k):
        k = bytes(k)
    if isinstance(k, bytes | bytearray) and len(k) == 32:
        return keys.ss58_encode(bytes(k))
    return _account(k, "stake availability coldkey")


def _map_key(k: Any) -> str:
    """The remaining key of a one-key-left ``query_map`` entry: the SDK yields it bare or
    as a one-item list."""
    if isinstance(k, list | tuple) and len(k) == 1:
        k = _value(k[0])
    return _account(k, "LockingColdkeys key")


def recycle_or_burn(v: Any) -> str:
    """``RecycleOrBurnEnum`` as the SDK decodes a unit enum (``"Burn"``, or a one-key map
    ``{"Burn": None}``): ``"burn"`` or ``"recycle"``. Anything else is an error."""
    if isinstance(v, Mapping) and len(v) == 1:
        (v,) = v.keys()
    if v == "Burn":
        return "burn"
    if v == "Recycle":
        return "recycle"
    raise ChainReadError("RecycleOrBurn: expected Burn or Recycle")


def miner_share_ppb(weights: Any) -> int:
    """Rule 2: the miner slot of a ``SubnetEmissionWeights`` vector, parts per billion,
    rounded down."""
    if not isinstance(weights, list | tuple) or not weights:
        raise ChainDataUnavailable(
            "SubnetEmissionWeights read as empty: the node may have pruned that block"
        )
    slots = [_uint(_value(w), "emission weight") for w in weights]
    if len(slots) > EMISSION_WEIGHT_SLOTS or any(w > EMISSION_WEIGHT_ONE for w in slots):
        raise ChainReadError("SubnetEmissionWeights: not an emission weight vector")
    miner = slots[MINER_SLOT] if len(slots) > MINER_SLOT else 0
    return miner * 10**9 // EMISSION_WEIGHT_ONE


def mech_split_u16(split: Any, count: int, mechid: int) -> int:
    """Rule 3: the mechanism's share of the miner budget, of 65535."""
    if count < 1 or mechid >= count:
        raise ChainDataUnavailable(f"the subnet runs {count} mechanism(s): no mechanism {mechid}")
    if split is not None and not isinstance(split, list | tuple):
        raise ChainReadError("MechanismEmissionSplit: expected a list")
    if split is not None and len(split) == count:
        share = _uint(_value(split[mechid]), "mechanism split")
        if share > 65535:
            raise ChainReadError("mechanism split is above 65535")
        return share
    return 65535 // count


def moving_price_ppb(value: Any) -> int:
    """Rule 4: a ``SubnetMovingPrice`` value (I96F32, read as its raw bits) as TAO per
    alpha x 1e9, rounded UP."""
    bits = value.get("bits") if isinstance(value, Mapping) else value
    if isinstance(bits, bool) or not isinstance(bits, int) or bits < 0:
        raise ChainReadError("SubnetMovingPrice: expected non-negative fixed-point bits")
    return -(-bits * 10**9 // 2**MOVING_PRICE_FRACTION_BITS)


def tao_usd_price_at(accepted: int, feed: int, fed_at: int, block: int) -> int:
    """The runtime's ``Pallet::tao_usd_price_at``: the accepted price climbs toward the
    feed by at most ``ceil(accepted * 66_000 / 1e9)`` per block and never passes it.
    10^-9 dollars per TAO (rule 5)."""
    blocks = max(0, block - fed_at)
    step = -(-accepted * TAO_USD_PRICE_MAX_STEP_PPB // 10**9)
    return min(min(accepted + min(step * blocks, _U64_MAX), _U64_MAX), feed)


class SubstrateChainReader:
    """``ChainReader`` over a substrate connection. See the module docstring for where
    every value comes from and for what has not been checked on a live chain.

    ``blocks_per_epoch`` is the subnet's epoch length in blocks (rule 1); pass the epoch
    clock's value so the reader and the finalizer cannot disagree.
    """

    def __init__(self, substrate: Substrate, *, blocks_per_epoch: int) -> None:
        if isinstance(blocks_per_epoch, bool) or not isinstance(blocks_per_epoch, int):
            raise ValueError("blocks_per_epoch must be an integer")
        if blocks_per_epoch < 1:
            raise ValueError("blocks_per_epoch must be at least 1")
        self._s = substrate
        self._bpe = blocks_per_epoch
        self._genesis: str | None = None

    @classmethod
    def connect(cls, network: str = "finney", **kwargs: Any) -> SubstrateChainReader:
        """Open a connection with the bittensor SDK (imported here, not at module load)."""
        try:
            import bittensor  # type: ignore[import-not-found]
        except ImportError as e:
            raise ChainReadError(
                "the bittensor SDK is not installed; the chain reader runs in the control process"
            ) from e
        return cls(bittensor.Subtensor(network=network).substrate, **kwargs)

    # --------------------------------------------------------------------- plumbing

    def _call(self, what: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ChainReadError:
            raise
        except Exception as e:
            raise ChainReadError(f"{what} failed: {type(e).__name__}") from e

    def _query(self, item: str, params: list, block_hash: str) -> Any:
        return _value(
            self._call(
                f"{PALLET}.{item}", self._s.query, PALLET, item, params, block_hash=block_hash
            )
        )

    def _runtime(self, api: str, method: str, params: list, block_hash: str) -> Any:
        return _value(
            self._call(f"{api}.{method}", self._s.runtime_call, api, method, params, block_hash)
        )

    # ------------------------------------------------------------------ ChainReader

    def genesis_hash(self) -> str:
        if self._genesis is None:
            self._genesis = self.block_hash(0)
        return self._genesis

    def finalized_head(self) -> Head:
        h = _hash(self._call("finalized head", self._s.get_chain_finalised_head), "finalized head")
        number = _uint(self._call("block number", self._s.get_block_number, h), "block number")
        return Head(number, h)

    def block_hash(self, block: int) -> str:
        _uint(block, "block")
        return _hash(self._call("block hash", self._s.get_block_hash, block), f"block {block}")

    def uid_of(self, netuid: int, hotkey: str, block: int) -> int | None:
        v = self._query("Uids", [netuid, hotkey], self.block_hash(block))
        return None if v is None else _uint(v, "Uids")

    def _query_map(self, item: str, params: list, block_hash: str) -> list[tuple[Any, Any]]:
        def fetch() -> list[tuple[Any, Any]]:
            return [
                (_value(k), _value(v))
                for k, v in self._s.query_map(
                    PALLET, item, params, block_hash=block_hash, page_size=LOCKING_PAGE
                )
            ]

        return self._call(f"{PALLET}.{item} (map)", fetch)

    def _storage_exists(self, key: str, block_hash: str, what: str) -> bool:
        """Whether a raw storage key holds a value at the block."""
        out = self._call(what, self._s.rpc_request, "state_getStorage", [key, block_hash])
        if isinstance(out, Mapping):
            if out.get("error") is not None:
                raise ChainReadError(f"{what}: the node refused the read")
            out = out.get("result")
        if out is None:
            return False
        if isinstance(out, str) and out.startswith("0x"):
            return True
        raise ChainReadError(f"{what}: expected hex storage or nothing")

    def _availability_many(
        self, netuid: int, coldkeys: list[str], block_hash: str
    ) -> dict[str, tuple[int, int]]:
        """(total, locked) on the subnet for each coldkey, from the stake-availability
        runtime call in batches, all at one block hash. A coldkey the runtime leaves out
        (no stake and no lock on the subnet) reads (0, 0)."""
        out = {ck: (0, 0) for ck in coldkeys}
        for start in range(0, len(coldkeys), AVAILABILITY_BATCH):
            batch = coldkeys[start : start + AVAILABILITY_BATCH]
            v = self._runtime(
                "StakeInfoRuntimeApi",
                "get_stake_availability_for_coldkeys",
                [list(batch), [netuid]],
                block_hash,
            )
            asked = set(batch)
            answers = list(_pairs(v, "stake availability"))
            if len(batch) == 1 and len(answers) > 1:
                raise ChainReadError("stake availability: asked for one coldkey, got several")
            for coldkey, per_subnet in answers:
                # One coldkey asked: the one answer is its (the SDK may give the key as an
                # address or as raw bytes). Several: each answer must name one asked for.
                ck = batch[0] if len(batch) == 1 else _coldkey_key(coldkey)
                if ck not in asked:
                    raise ChainReadError(
                        "stake availability: an answer for a coldkey not asked for"
                    )
                for key, entry in _pairs(per_subnet, "stake availability"):
                    if _uint(_value(key), "stake availability netuid") == netuid:
                        if not isinstance(entry, Mapping):
                            raise ChainReadError("stake availability: entry is not a struct")
                        out[ck] = (
                            _uint(_value(entry.get("total")), "stake total"),
                            _uint(_value(entry.get("locked")), "stake locked"),
                        )
        return out

    def _availability(self, netuid: int, coldkey: str, block: int) -> tuple[int, int]:
        return self._availability_many(netuid, [coldkey], self.block_hash(block))[coldkey]

    def stake_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        return self._availability(netuid, coldkey, block)[0]

    def locked_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        return self._availability(netuid, coldkey, block)[1]

    def owner_locked_alpha_rao(
        self, netuid: int, coldkey: str, owner_hotkey: str, block: int
    ) -> int:
        at = self.block_hash(block)
        if self._query("Lock", [coldkey, netuid, owner_hotkey], at) is None:
            return 0  # no lock on the subnet, or one pointed at another hotkey
        return self._availability_many(netuid, [coldkey], at)[coldkey][1]

    def subnet_lock_state(self, netuid: int, block: int) -> SubnetLockState:
        at = self.block_hash(block)
        if self._storage_exists(TOTAL_ALPHA_STAKED_MIGRATION_KEY, at, "TotalAlphaStakedMigration"):
            raise ChainDataUnavailable(
                f"the chain's TotalAlphaStaked backfill is still running at block {block}: "
                "the total is not final"
            )
        owner = _account(self._query("SubnetOwner", [netuid], at), "SubnetOwner")
        hotkey = _account(self._query("SubnetOwnerHotkey", [netuid], at), "SubnetOwnerHotkey")
        total = _uint(self._query("TotalAlphaStaked", [netuid], at), "TotalAlphaStaked")
        coldkeys = sorted(
            {_map_key(k) for k, _ in self._query_map("LockingColdkeys", [netuid, hotkey], at)}
        )
        avail = self._availability_many(netuid, coldkeys, at)
        locks = {ck: avail[ck][1] for ck in coldkeys}
        return SubnetLockState(
            block=block,
            subnet_owner_coldkey=owner,
            subnet_owner_hotkey=hotkey,
            total_alpha_staked_rao=total,
            total_owner_hotkey_locked_rao=sum(locks.values()),
            owner_locks=locks,
        )

    def subnet_tao(self, netuid: int, block: int) -> SubnetTao:
        at = self.block_hash(block)
        values = {}
        for item in ("SubnetTAO", "SubnetTaoInEmission", "SubnetExcessTao"):
            v = self._query(item, [netuid], at)
            if v is None:
                raise ChainReadError(f"{item}: no value (a ValueQuery always answers)")
            values[item] = _uint(v, item)
        return SubnetTao(
            block=block,
            pool_tao_rao=values["SubnetTAO"],
            tao_in_emission_rao=values["SubnetTaoInEmission"],
            tao_excess_rao=values["SubnetExcessTao"],
            recycle_or_burn=recycle_or_burn(self._query("RecycleOrBurn", [netuid], at)),
        )

    def gamma_spent(
        self, netuid: int, service_hotkey: str, customer_hotkey: str, block: int
    ) -> int:
        v = self._query(
            "GammaSpent", [netuid, service_hotkey, customer_hotkey], self.block_hash(block)
        )
        return 0 if v is None else _uint(v, "GammaSpent")

    def _tao_usd(self, at: str, block: int) -> int:
        """Rule 5, in the chain's unit (10^-9 dollars per TAO)."""
        usd = self._query("TaoUsdPrice", [], at)
        if usd is None:
            raise ChainDataUnavailable("no TAO/USD price has been fed to the chain")
        if not isinstance(usd, Mapping):
            raise ChainReadError("TaoUsdPrice: expected a struct")
        accepted = _uint(_value(usd.get("accepted")), "TaoUsdPrice.accepted")
        feed = _uint(_value(usd.get("feed")), "TaoUsdPrice.feed")
        fed_at = _uint(_value(usd.get("fed_at")), "TaoUsdPrice.fed_at")
        if fed_at > block:
            raise ChainReadError("TaoUsdPrice was fed after the block it was read at")
        if block - fed_at > TAO_USD_PRICE_MAX_AGE:
            raise ChainDataUnavailable(
                f"the TAO/USD feed is {block - fed_at} blocks old at block {block} "
                f"(limit {TAO_USD_PRICE_MAX_AGE}): no valid pool"
            )
        return tao_usd_price_at(accepted, feed, fed_at, block)

    def pool_inputs(self, netuid: int, mechid: int, block: int) -> SourcedPoolInputs:
        _uint(mechid, "mechid")
        at = self.block_hash(block)

        share = miner_share_ppb(self._query("SubnetEmissionWeights", [netuid], at))
        # The storage default is 1; a node answering 0 or nothing is read the same way.
        count = _uint(self._query("MechanismCountCurrent", [netuid], at) or 1, "mechanism count")
        split = mech_split_u16(self._query("MechanismEmissionSplit", [netuid], at), count, mechid)
        per_block = _uint(self._query("SubnetAlphaOutEmission", [netuid], at), "alpha out")
        spot = _uint(
            self._runtime("SwapRuntimeApi", "current_alpha_price", [netuid], at), "alpha price"
        )
        moving = moving_price_ppb(self._query("SubnetMovingPrice", [netuid], at))
        tao_usd = self._tao_usd(at, block)

        return SourcedPoolInputs(
            emission_alpha_rao=per_block * self._bpe,
            miner_share_ppb=share,
            mech_split_u16=split,
            alpha_price_tao_ppb=max(spot, moving),
            tao_usd_micro=tao_usd // 1000,
            alpha_price_spot_ppb=spot,
            alpha_price_moving_ppb=moving,
            sources={
                SOURCE_SPOT: str(spot),
                SOURCE_MOVING: str(moving),
                SOURCE_RULE: PRICE_RULE,
            },
        )
