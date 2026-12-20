"""The real chain reader against a stub substrate with recorded-shape responses.

Nothing here talks to a node. The shapes (a plain int for balances, a list for bounded
vectors, ``{"bits": n}`` for fixed point, a dict for a struct) are what the SDK decodes;
the finney numbers are the ones the validator lane read once by hand at block 9,594,577.
"""

from __future__ import annotations

import hashlib
import sys

import pytest

from fugal_gateway.chain import substrate as S
from fugal_gateway.chain.reader import Head, PoolInputs
from fugal_gateway.chain.substrate import (
    ChainDataUnavailable,
    ChainReadError,
    SourcedPoolInputs,
    SubstrateChainReader,
)
from fugal_gateway.finalizer.artifact import pool_alpha_rao, pool_ndollars

NETUID = 70
BLOCK = 9_594_577
ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
BOB = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"

FINNEY_WEIGHTS = [0, 0, 3320329489486196244, 7563207292111677685, 7563207292111677686]


class Val:
    """What the SDK hands back: an object whose ``.value`` is the decoded value."""

    def __init__(self, value):
        self.value = value


def hash_of(block: int) -> str:
    return "0x" + hashlib.sha256(f"block:{block}".encode()).hexdigest()


class StubSubstrate:
    def __init__(self, head: int = BLOCK + 20):
        self.head = head
        self.storage: dict[tuple, object] = {}
        self.runtime: dict[tuple, object] = {}
        self.calls: list[tuple] = []
        self.raise_on: str | None = None
        self.maps: dict[tuple, list] = {}
        self.raw: dict[str, object] = {}

    # test controls ---------------------------------------------------------
    def set(self, item: str, params: list, value, block: int | None = None):
        self.storage[(block, item, tuple(params))] = value

    def set_runtime(self, api: str, method: str, value, block: int | None = None):
        self.runtime[(block, api, method)] = value

    def _block(self, block_hash: str) -> int:
        for n in range(self.head, -1, -1):
            if hash_of(n) == block_hash:
                return n
            if self.head - n > 200 and n > 0:
                return 0 if block_hash == hash_of(0) else -1
        return -1

    def _maybe_raise(self, name: str):
        if self.raise_on == name:
            raise ConnectionError("wss://node.example.test:443 closed; token=never-show-this")

    # the SDK surface ---------------------------------------------------------
    def get_chain_finalised_head(self) -> str:
        self._maybe_raise("head")
        self.calls.append(("head",))
        return hash_of(self.head)

    def get_block_number(self, block_hash: str) -> int:
        return self._block(block_hash)

    def get_block_hash(self, block_id: int):
        self._maybe_raise("hash")
        self.calls.append(("hash", block_id))
        return hash_of(block_id) if block_id <= self.head else None

    def query(self, module, storage_function, params=None, *, block_hash):
        self._maybe_raise("query")
        self.calls.append(("query", module, storage_function, tuple(params or ()), block_hash))
        block = self._block(block_hash)
        key = (storage_function, tuple(params or ()))
        value = self.storage.get((block, *key), self.storage.get((None, *key)))
        return Val(value)

    def query_map(self, module, storage_function, params=None, *, block_hash, page_size=100):
        self._maybe_raise("query_map")
        self.calls.append(("query_map", module, storage_function, tuple(params or ()), block_hash))
        block = self._block(block_hash)
        key = (storage_function, tuple(params or ()))
        entries = self.maps.get((block, *key), self.maps.get((None, *key), []))
        return iter([(Val(k), Val(v)) for k, v in entries])

    def rpc_request(self, method, params):
        self._maybe_raise("rpc")
        self.calls.append(("rpc", method, tuple(params)))
        return {"jsonrpc": "2.0", "result": self.raw.get(params[0]), "id": 1}

    def runtime_call(self, api, method, params, block_hash):
        self._maybe_raise("runtime")
        self.calls.append(("runtime", api, method, params, block_hash))
        block = self._block(block_hash)
        value = self.runtime.get((block, api, method), self.runtime.get((None, api, method)))
        return Val(value(params) if callable(value) else value)


def finney() -> StubSubstrate:
    """Netuid 70 as the validator lane read it at block 9,594,577."""
    s = StubSubstrate()
    s.set("SubnetEmissionWeights", [NETUID], list(FINNEY_WEIGHTS))
    s.set("MechanismCountCurrent", [NETUID], 2)
    s.set("MechanismEmissionSplit", [NETUID], [52428, 13107])
    s.set("SubnetAlphaOutEmission", [NETUID], 1_000_000_000)
    s.set("SubnetMovingPrice", [NETUID], {"bits": 11_436_084})
    s.set(
        "TaoUsdPrice",
        [],
        {"accepted": 183_265_960_521, "feed": 183_265_960_521, "fed_at": BLOCK - 40},
    )
    s.set_runtime("SwapRuntimeApi", "current_alpha_price", 2_338_957)
    return s


def reader(s: StubSubstrate, bpe: int = 360) -> SubstrateChainReader:
    return SubstrateChainReader(s, blocks_per_epoch=bpe)


# ------------------------------------------------------------------- import hygiene


def test_the_module_loads_without_the_sdk():
    assert "bittensor" not in sys.modules
    assert "fugal_gateway.chain.substrate" in sys.modules


def test_connect_without_the_sdk_says_so(monkeypatch):
    monkeypatch.setitem(sys.modules, "bittensor", None)  # makes `import bittensor` fail
    with pytest.raises(ChainReadError, match="not installed"):
        SubstrateChainReader.connect("finney", blocks_per_epoch=360)


def test_connect_uses_the_sdks_substrate(monkeypatch):
    import types

    stub = finney()
    seen = {}

    class Subtensor:
        def __init__(self, network):
            seen["network"] = network
            self.substrate = stub

    fake = types.ModuleType("bittensor")
    fake.Subtensor = Subtensor
    monkeypatch.setitem(sys.modules, "bittensor", fake)
    r = SubstrateChainReader.connect("test", blocks_per_epoch=360)
    assert seen == {"network": "test"}
    assert r.finalized_head() == Head(stub.head, hash_of(stub.head))


@pytest.mark.parametrize("bad", [0, -1, True, 360.0, None])
def test_blocks_per_epoch_must_be_a_positive_integer(bad):
    with pytest.raises(ValueError):
        SubstrateChainReader(finney(), blocks_per_epoch=bad)


# ------------------------------------------------------------------ heads and hashes


def test_finalized_head_and_hashes():
    s = finney()
    r = reader(s)
    assert r.finalized_head() == Head(BLOCK + 20, hash_of(BLOCK + 20))
    assert r.block_hash(BLOCK) == hash_of(BLOCK)
    assert r.genesis_hash() == hash_of(0)
    r.genesis_hash()
    assert s.calls.count(("hash", 0)) == 1  # the genesis hash never changes: read once
    assert [c for c in s.calls if c[0] not in ("head", "hash")] == []


def test_a_block_the_node_does_not_have_is_an_error():
    r = reader(finney())
    with pytest.raises(ChainReadError, match="not a block hash"):
        r.block_hash(BLOCK + 10_000)
    with pytest.raises(ChainReadError):
        r.block_hash(-1)
    with pytest.raises(ChainReadError):
        r.block_hash(True)


def test_hashes_are_lower_cased_and_checked():
    s = finney()
    s.get_block_hash = lambda block_id: hash_of(block_id).upper().replace("0X", "0x")
    assert reader(s).block_hash(5) == hash_of(5)
    s.get_block_hash = lambda block_id: "deadbeef"
    with pytest.raises(ChainReadError):
        reader(s).block_hash(5)


# --------------------------------------------------------------- pinning every read


def test_every_read_is_pinned_to_the_given_block():
    s = finney()
    s.set("Uids", [NETUID, ALICE], 7)
    s.set("GammaSpent", [NETUID, ALICE, BOB], 5)
    s.set_runtime("StakeInfoRuntimeApi", "get_stake_availability_for_coldkeys", {})
    r = reader(s)
    r.uid_of(NETUID, ALICE, BLOCK)
    r.stake_alpha_rao(NETUID, ALICE, BLOCK)
    r.locked_alpha_rao(NETUID, ALICE, BLOCK)
    r.gamma_spent(NETUID, ALICE, BOB, BLOCK)
    r.pool_inputs(NETUID, 1, BLOCK)
    reads = [c for c in s.calls if c[0] in ("query", "runtime")]
    assert len(reads) == 11
    assert {c[-1] for c in reads} == {hash_of(BLOCK)}
    # ... and never the head's state.
    assert ("head",) not in s.calls


def test_values_come_from_the_block_asked_for():
    s = finney()
    s.set("Uids", [NETUID, ALICE], None)
    s.set("Uids", [NETUID, ALICE], 12, block=BLOCK)
    s.set("GammaSpent", [NETUID, ALICE, BOB], 100)
    s.set("GammaSpent", [NETUID, ALICE, BOB], 250, block=BLOCK)
    r = reader(s)
    assert r.uid_of(NETUID, ALICE, BLOCK - 1) is None
    assert r.uid_of(NETUID, ALICE, BLOCK) == 12
    assert r.gamma_spent(NETUID, ALICE, BOB, BLOCK - 1) == 100
    assert r.gamma_spent(NETUID, ALICE, BOB, BLOCK) == 250


# ------------------------------------------------------------------------ small reads


def test_uid_of_reads_the_uids_map():
    s = finney()
    s.set("Uids", [NETUID, ALICE], 0)
    r = reader(s)
    assert r.uid_of(NETUID, ALICE, BLOCK) == 0  # uid 0 is a uid, not "absent"
    assert r.uid_of(NETUID, BOB, BLOCK) is None
    assert ("query", "SubtensorModule", "Uids", (NETUID, ALICE), hash_of(BLOCK)) in s.calls


def test_gamma_spent_is_keyed_netuid_service_customer():
    s = finney()
    s.set("GammaSpent", [NETUID, ALICE, BOB], 1_500_000_000)  # 1.5 gamma = $1.50
    r = reader(s)
    assert (
        r.gamma_spent(NETUID, service_hotkey=ALICE, customer_hotkey=BOB, block=BLOCK)
        == 1_500_000_000
    )
    assert r.gamma_spent(NETUID, service_hotkey=BOB, customer_hotkey=ALICE, block=BLOCK) == 0
    assert (
        "query",
        "SubtensorModule",
        "GammaSpent",
        (NETUID, ALICE, BOB),
        hash_of(BLOCK),
    ) in s.calls


AVAILABILITY = {"total": 12_000_000_000, "locked": 5_000_000_000, "available": 7_000_000_000}


@pytest.mark.parametrize(
    "shape",
    [
        {ALICE: {NETUID: AVAILABILITY}},
        [(ALICE, [(NETUID, AVAILABILITY)])],
        [[ALICE, [[NETUID, AVAILABILITY], [3, {"total": 1, "locked": 1, "available": 0}]]]],
        ((tuple(range(32)), ((Val(NETUID), {k: Val(v) for k, v in AVAILABILITY.items()}),)),),
    ],
)
def test_stake_and_lock_from_the_availability_call(shape):
    s = finney()
    s.set_runtime("StakeInfoRuntimeApi", "get_stake_availability_for_coldkeys", shape)
    r = reader(s)
    assert r.stake_alpha_rao(NETUID, ALICE, BLOCK) == 12_000_000_000
    assert r.locked_alpha_rao(NETUID, ALICE, BLOCK) == 5_000_000_000
    call = [c for c in s.calls if c[0] == "runtime"][0]
    assert call[1:4] == (
        "StakeInfoRuntimeApi",
        "get_stake_availability_for_coldkeys",
        [[ALICE], [NETUID]],
    )


@pytest.mark.parametrize("shape", [{}, [], {ALICE: {}}, [(ALICE, [])], {ALICE: {3: AVAILABILITY}}])
def test_no_stake_and_no_lock_is_left_out_by_the_runtime_and_reads_as_zero(shape):
    s = finney()
    s.set_runtime("StakeInfoRuntimeApi", "get_stake_availability_for_coldkeys", shape)
    assert reader(s).stake_alpha_rao(NETUID, ALICE, BLOCK) == 0
    assert reader(s).locked_alpha_rao(NETUID, ALICE, BLOCK) == 0


@pytest.mark.parametrize(
    "shape",
    [
        None,
        7,
        "x",
        {ALICE: {NETUID: 5}},
        {ALICE: {NETUID: {"total": 1.0, "locked": 0}}},
        {ALICE: {NETUID: {"total": True, "locked": 0}}},
        {ALICE: {NETUID: {"locked": 0}}},
        {ALICE: {NETUID: AVAILABILITY}, BOB: {NETUID: AVAILABILITY}},
    ],
)
def test_an_availability_answer_of_another_shape_is_an_error_not_a_guess(shape):
    s = finney()
    s.set_runtime("StakeInfoRuntimeApi", "get_stake_availability_for_coldkeys", shape)
    with pytest.raises(ChainReadError):
        reader(s).stake_alpha_rao(NETUID, ALICE, BLOCK)


# ----------------------------------------------------------------------- pool inputs


def test_pool_inputs_on_finneys_numbers():
    s = finney()
    got = reader(s).pool_inputs(NETUID, 1, BLOCK)
    assert got == SourcedPoolInputs(
        emission_alpha_rao=360_000_000_000,  # 1 alpha a block x 360 blocks
        miner_share_ppb=410_002_288,
        mech_split_u16=13_107,
        alpha_price_tao_ppb=2_662_671,  # the moving price: above the spot price
        tao_usd_micro=183_265_960,
        sources={
            "price_alpha_spot_ppb": "2338957",
            "price_alpha_moving_ppb": "2662671",
            "price_alpha_rule": "max_spot_moving/1",
        },
    )
    assert isinstance(got, PoolInputs)
    assert all(type(getattr(got, f)) is int for f in PoolInputs.__dataclass_fields__)
    read = {c[2] for c in s.calls if c[0] == "query"} | {c[2] for c in s.calls if c[0] == "runtime"}
    assert read == {
        "SubnetEmissionWeights",
        "MechanismCountCurrent",
        "MechanismEmissionSplit",
        "SubnetAlphaOutEmission",
        "SubnetMovingPrice",
        "TaoUsdPrice",
        "current_alpha_price",
    }


def test_emission_is_the_block_rate_times_the_subnets_epoch_length_not_the_tempo():
    s = finney()
    s.set("Tempo", [NETUID], 99)  # never read
    assert reader(s, bpe=360).pool_inputs(NETUID, 1, BLOCK).emission_alpha_rao == 360 * 10**9
    assert reader(s, bpe=100).pool_inputs(NETUID, 1, BLOCK).emission_alpha_rao == 100 * 10**9
    assert not [c for c in s.calls if c[0] == "query" and c[2] == "Tempo"]


def test_the_spot_price_wins_when_it_is_the_larger():
    s = finney()
    s.set_runtime("SwapRuntimeApi", "current_alpha_price", 3_000_000)
    got = reader(s).pool_inputs(NETUID, 1, BLOCK)
    assert got.alpha_price_tao_ppb == 3_000_000
    assert got.sources["price_alpha_spot_ppb"] == "3000000"
    assert got.sources["price_alpha_moving_ppb"] == "2662671"


def test_a_spot_price_pushed_down_in_the_pinned_block_does_not_shrink_the_pool():
    s = finney()
    s.set_runtime("SwapRuntimeApi", "current_alpha_price", 23_389)
    assert reader(s).pool_inputs(NETUID, 1, BLOCK).alpha_price_tao_ppb == 2_662_671


def test_an_unset_split_is_the_even_share_rounded_down():
    s = finney()
    s.set("MechanismEmissionSplit", [NETUID], None)
    assert reader(s).pool_inputs(NETUID, 1, BLOCK).mech_split_u16 == 32_767
    s.set("MechanismEmissionSplit", [NETUID], [65_535])  # wrong length: ignored, as on chain
    assert reader(s).pool_inputs(NETUID, 1, BLOCK).mech_split_u16 == 32_767


def test_a_mechanism_the_subnet_does_not_run_has_no_pool():
    s = finney()
    s.set("MechanismCountCurrent", [NETUID], 1)
    s.set("MechanismEmissionSplit", [NETUID], None)
    with pytest.raises(ChainDataUnavailable, match="no mechanism 1"):
        reader(s).pool_inputs(NETUID, 1, BLOCK)
    assert reader(s).pool_inputs(NETUID, 0, BLOCK).mech_split_u16 == 65_535


def test_tao_usd_rises_toward_the_feed_and_goes_stale():
    s = finney()
    r = reader(s)

    def at(block, fed_at, accepted=100_000_000_001, feed=200_000_000_000):
        s.set("TaoUsdPrice", [], {"accepted": accepted, "feed": feed, "fed_at": fed_at})
        return r.pool_inputs(NETUID, 1, block).tao_usd_micro

    # 66 parts per million of 100_000_000_001, rounded up, is 6_600_001 a block.
    assert at(BLOCK, BLOCK) == 100_000_000
    assert at(BLOCK, BLOCK - 7) == (100_000_000_001 + 7 * 6_600_001) // 1000 == 100_046_200
    assert at(BLOCK, BLOCK - 300) == (100_000_000_001 + 300 * 6_600_001) // 1000 == 101_980_000
    # never above the feed
    assert at(BLOCK, BLOCK - 300, feed=100_000_500_000) == 100_000_500
    with pytest.raises(ChainDataUnavailable, match="301 blocks old"):
        at(BLOCK, BLOCK - 301)
    s.set("TaoUsdPrice", [], None)
    with pytest.raises(ChainDataUnavailable, match="no TAO/USD price"):
        r.pool_inputs(NETUID, 1, BLOCK)
    with pytest.raises(ChainReadError, match="fed after"):
        at(BLOCK, BLOCK + 1)


def test_a_pruned_block_answering_an_empty_weight_vector_is_not_a_zero_share():
    s = finney()
    for empty in ([], None):
        s.set("SubnetEmissionWeights", [NETUID], empty)
        with pytest.raises(ChainDataUnavailable, match="pruned"):
            reader(s).pool_inputs(NETUID, 1, BLOCK)


@pytest.mark.parametrize(
    ("item", "bad"),
    [
        ("SubnetAlphaOutEmission", 1e9),
        ("SubnetAlphaOutEmission", True),
        ("SubnetAlphaOutEmission", None),
        ("SubnetAlphaOutEmission", -1),
        ("SubnetAlphaOutEmission", "1000000000"),
        ("SubnetEmissionWeights", [0, 0, 0, 0, 0.5]),
        ("SubnetEmissionWeights", [0, 0, 0, 0, True]),
        ("SubnetEmissionWeights", [0, 0, 0, 0, 2**64]),
        ("SubnetEmissionWeights", [0, 0, 0, 0, 0, 1]),
        ("MechanismCountCurrent", 2.0),
        ("MechanismEmissionSplit", [0, 65_536]),
        ("MechanismEmissionSplit", [0, 1.5]),
        ("MechanismEmissionSplit", "x"),
        ("SubnetMovingPrice", {"bits": -1}),
        ("SubnetMovingPrice", {"bits": 1.5}),
        ("SubnetMovingPrice", 0.0026),
        ("SubnetMovingPrice", None),
        ("TaoUsdPrice", [1, 2, 3]),
        ("TaoUsdPrice", {"accepted": 1.0, "feed": 1, "fed_at": 1}),
        ("TaoUsdPrice", {"accepted": 1, "feed": 1}),
    ],
)
def test_a_value_of_the_wrong_type_is_an_error_never_a_number(item, bad):
    s = finney()
    s.set(item, [] if item == "TaoUsdPrice" else [NETUID], bad)
    with pytest.raises(ChainReadError):
        reader(s).pool_inputs(NETUID, 1, BLOCK)


@pytest.mark.parametrize("bad", [2_338_957.0, True, None, -1, "2338957"])
def test_a_spot_price_of_the_wrong_type_is_an_error(bad):
    s = finney()
    s.set_runtime("SwapRuntimeApi", "current_alpha_price", bad)
    with pytest.raises(ChainReadError):
        reader(s).pool_inputs(NETUID, 1, BLOCK)


@pytest.mark.parametrize("where", ["head", "hash", "query", "runtime"])
def test_a_node_failure_is_a_chain_read_error_that_names_only_the_exception(where):
    s = finney()
    s.raise_on = where
    r = reader(s)
    with pytest.raises(ChainReadError) as err:
        if where == "head":
            r.finalized_head()
        else:
            r.pool_inputs(NETUID, 1, BLOCK)
    assert "ConnectionError" in str(err.value)
    assert "never-show-this" not in str(err.value) and "node.example.test" not in str(err.value)


# ------------------------------------------- the validator's reference numbers
#
# Copied (as constants, not imported) from the validator lane's
# tests/test_inference_scorer_pool.py. The validator recomputes the pool inputs and
# requires them to equal the summary, so these must give the same results here.

VALIDATOR_MINER_SHARE = [
    (FINNEY_WEIGHTS, 410_002_288),
    ([0, 0, 0, 0, 2**64 - 1], 10**9),
    ([0, 0, 0, 2**64 - 1, 0], 0),
    ([1, 2, 3, 4], 0),  # a short vector: absent slots read as zero
]
VALIDATOR_SPLIT = [
    # (split, mechanism count, mechid, expected)
    ([52428, 13107], 2, 1, 13107),
    ([52428, 13107], 2, 0, 52428),
    (None, 2, 1, 32767),
    (None, 3, 1, 21845),
    (None, 16, 1, 4095),
    ([65535], 2, 1, 32767),
    ([1, 2, 65532], 2, 1, 32767),
]
VALIDATOR_MOVING = [
    # (bits, expected ppb)
    (0, 0),
    (2**32, 10**9),
    (2**31, 500_000_000),
    (1, 1),
    (4, 1),
    (5, 2),
    (11_436_084, 2_662_671),
]
VALIDATOR_TAO_USD = [
    # (accepted, feed, fed_at, block, expected in 1e-9 USD per TAO)
    (183_265_960_521, 183_265_960_521, 1000, 1000, 183_265_960_521),
    (183_265_960_521, 183_265_960_521, 1000, 1300, 183_265_960_521),
    (100_000_000_001, 200_000_000_000, 1000, 1000, 100_000_000_001),
    (100_000_000_001, 200_000_000_000, 1000, 1007, 100_000_000_001 + 7 * 6_600_001),
    (100_000_000_001, 200_000_000_000, 1000, 1300, 100_000_000_001 + 300 * 6_600_001),
]
# "One alpha a block for 360 blocks, a 41% miner slot, a fifth of it to mechanism 1,
# alpha at 0.002338957 TAO, TAO at $183.26596."
VALIDATOR_POOL = dict(
    emission_alpha_rao=360 * 10**9,
    miner_share_ppb=410_002_288,
    mech_split_u16=13_107,
    alpha_price_tao_ppb=2_338_957,
    tao_usd_micro=183_265_960,
    pool_alpha_rao=29_520_164_736,
    pool_ndollars=12_653_854_038,
)
# What the validator's own chain read returns for the finney state above.
VALIDATOR_READ = dict(
    emission_alpha_rao=360 * 10**9,
    miner_share_ppb=410_002_288,
    mech_split_u16=13_107,
    alpha_price_tao_ppb=2_662_671,
    tao_usd_micro=183_265_960,
    spot_ppb=2_338_957,
    moving_ppb=2_662_671,
)


@pytest.mark.parametrize(("weights", "expected"), VALIDATOR_MINER_SHARE)
def test_same_miner_share_as_the_validator(weights, expected):
    assert S.miner_share_ppb(weights) == expected
    s = finney()
    s.set("SubnetEmissionWeights", [NETUID], weights)
    assert reader(s).pool_inputs(NETUID, 1, BLOCK).miner_share_ppb == expected


@pytest.mark.parametrize(("split", "count", "mechid", "expected"), VALIDATOR_SPLIT)
def test_same_mechanism_split_as_the_validator(split, count, mechid, expected):
    assert S.mech_split_u16(split, count, mechid) == expected
    s = finney()
    s.set("MechanismCountCurrent", [NETUID], count)
    s.set("MechanismEmissionSplit", [NETUID], split)
    assert reader(s).pool_inputs(NETUID, mechid, BLOCK).mech_split_u16 == expected


@pytest.mark.parametrize(("bits", "expected"), VALIDATOR_MOVING)
def test_same_moving_price_as_the_validator(bits, expected):
    assert S.moving_price_ppb({"bits": bits}) == expected
    assert S.moving_price_ppb(bits) == expected
    s = finney()
    s.set("SubnetMovingPrice", [NETUID], {"bits": bits})
    s.set_runtime("SwapRuntimeApi", "current_alpha_price", 0)
    got = reader(s).pool_inputs(NETUID, 1, BLOCK)
    assert got.alpha_price_tao_ppb == expected
    assert got.sources["price_alpha_moving_ppb"] == str(expected)


@pytest.mark.parametrize(("accepted", "feed", "fed_at", "block", "expected"), VALIDATOR_TAO_USD)
def test_same_tao_usd_price_as_the_validator(accepted, feed, fed_at, block, expected):
    assert S.tao_usd_price_at(accepted, feed, fed_at, block) == expected
    s = StubSubstrate(head=block + 5)
    for key, value in finney().storage.items():
        s.storage[key] = value
    s.set_runtime("SwapRuntimeApi", "current_alpha_price", 2_338_957)
    s.set("TaoUsdPrice", [], {"accepted": accepted, "feed": feed, "fed_at": fed_at})
    assert reader(s).pool_inputs(NETUID, 1, block).tao_usd_micro == expected // 1000


def test_same_stale_and_missing_price_rule_as_the_validator():
    # The validator: 301 blocks old is "no pool"; 300 is still a price.
    s = StubSubstrate(head=1400)
    for key, value in finney().storage.items():
        s.storage[key] = value
    s.set_runtime("SwapRuntimeApi", "current_alpha_price", 2_338_957)
    s.set("TaoUsdPrice", [], {"accepted": 100_000_000_001, "feed": 200_000_000_000, "fed_at": 1000})
    reader(s).pool_inputs(NETUID, 1, 1300)
    with pytest.raises(ChainDataUnavailable):
        reader(s).pool_inputs(NETUID, 1, 1301)


def test_same_pool_as_the_validator_from_the_same_chain_values():
    got = reader(finney()).pool_inputs(NETUID, 1, BLOCK)
    for name in (
        "emission_alpha_rao",
        "miner_share_ppb",
        "mech_split_u16",
        "alpha_price_tao_ppb",
        "tao_usd_micro",
    ):
        assert getattr(got, name) == VALIDATOR_READ[name], name
    # Exact STRING equality is what the validator requires of the three sources.
    assert got.sources == {
        "price_alpha_spot_ppb": str(VALIDATOR_READ["spot_ppb"]),
        "price_alpha_moving_ppb": str(VALIDATOR_READ["moving_ppb"]),
        "price_alpha_rule": "max_spot_moving/1",
    }


def test_same_pool_formulas_as_the_validator():
    v = VALIDATOR_POOL
    alpha = pool_alpha_rao(v["emission_alpha_rao"], v["miner_share_ppb"], v["mech_split_u16"])
    assert alpha == v["pool_alpha_rao"]
    assert pool_ndollars(alpha, v["alpha_price_tao_ppb"], v["tao_usd_micro"]) == v["pool_ndollars"]


# ------------------------------------------------------------- conviction locks (v8)

# Read from finney, read-only, at block 9,756,167 (hash 0xc4ef87f2...e186) on 2026-12-19,
# with async-substrate-interface 2.2.1 (bittensor 10.5.0's). Public chain data. At that
# block one coldkey (the subnet owner's) locks to the owner hotkey: a perpetual lock, so
# HotkeyLock equals its Lock exactly and DecayingHotkeyLock is absent; the
# TotalAlphaStaked backfill cursor is absent (finished).
FINNEY_LOCK_BLOCK = 9_756_167
OWNER_COLDKEY = "5Gj9WtHRjdLFrG7bP46rUtdW3K64PkHy8CWzoAAniHrr4zr6"
OWNER_HOTKEY = "5E4x811vM4DLkrTwMhrMX1deUp9zPt3GJLinxZneBvAMTL5U"
FINNEY_LOCKS = {
    "TotalAlphaStaked": 225_883_794_452_026,
    "SubnetAlphaOut": 287_365_417_039_431,  # includes burned alpha: NOT the total staked
    "LockingColdkeys": [[OWNER_COLDKEY, ()]],  # query_map(prefix [70, owner hotkey])
    "availability": {
        OWNER_COLDKEY: {
            70: {
                "total": 25_190_919_774_350,
                "locked": 24_700_949_194_104,
                "available": 489_970_580_246,
            }
        }
    },
    "Lock": {
        "locked_mass": 24_700_949_194_104,
        "conviction": {"bits": 455652088161338686963002390872064},
        "last_update": 9_755_913,
    },
    "HotkeyLock": {
        "locked_mass": 24_700_949_194_104,
        "conviction": {"bits": 455652088161338686963002390872064},
        "last_update": 9_755_913,
    },
    "DecayingHotkeyLock": None,
    "migration_raw": None,
}


def finney_locks(head: int = FINNEY_LOCK_BLOCK + 5) -> StubSubstrate:
    s = StubSubstrate(head=head)
    s.set("SubnetOwner", [NETUID], OWNER_COLDKEY)
    s.set("SubnetOwnerHotkey", [NETUID], OWNER_HOTKEY)
    s.set("TotalAlphaStaked", [NETUID], FINNEY_LOCKS["TotalAlphaStaked"])
    s.set("Lock", [OWNER_COLDKEY, NETUID, OWNER_HOTKEY], FINNEY_LOCKS["Lock"])
    s.maps[(None, "LockingColdkeys", (NETUID, OWNER_HOTKEY))] = FINNEY_LOCKS["LockingColdkeys"]
    s.set_runtime(
        "StakeInfoRuntimeApi", "get_stake_availability_for_coldkeys", FINNEY_LOCKS["availability"]
    )
    return s


def test_the_migration_key_is_the_storage_alias_key():
    # twox128("SubtensorModule") is the pallet prefix every SubtensorModule key starts with.
    assert S.TOTAL_ALPHA_STAKED_MIGRATION_KEY.startswith("0x658faa385070e074c85bf6b568cf0555")
    assert len(S.TOTAL_ALPHA_STAKED_MIGRATION_KEY) == 2 + 64


def test_subnet_lock_state_on_finneys_answers():
    s = finney_locks()
    st = reader(s).subnet_lock_state(NETUID, FINNEY_LOCK_BLOCK)
    assert st.block == FINNEY_LOCK_BLOCK
    assert st.subnet_owner_coldkey == OWNER_COLDKEY
    assert st.subnet_owner_hotkey == OWNER_HOTKEY
    assert st.total_alpha_staked_rao == 225_883_794_452_026
    assert st.total_owner_hotkey_locked_rao == 24_700_949_194_104
    assert dict(st.owner_locks) == {OWNER_COLDKEY: 24_700_949_194_104}
    # The cross-check: HotkeyLock + DecayingHotkeyLock for the owner hotkey (equal here: the
    # lock is perpetual, so nothing decays between its last update and the read).
    hot = FINNEY_LOCKS["HotkeyLock"]["locked_mass"]
    assert st.total_owner_hotkey_locked_rao == hot + 0
    # every read at one block hash, the map with the (netuid, owner hotkey) prefix, and the
    # runtime call with every locking coldkey and only this netuid
    at = hash_of(FINNEY_LOCK_BLOCK)
    reads = [c for c in s.calls if c[0] in ("query", "runtime", "query_map")]
    assert all(c[-1] == at for c in reads)
    assert ("rpc", "state_getStorage", (S.TOTAL_ALPHA_STAKED_MIGRATION_KEY, at)) in s.calls
    assert (
        "query_map",
        "SubtensorModule",
        "LockingColdkeys",
        (NETUID, OWNER_HOTKEY),
        at,
    ) in s.calls
    runtime = [c for c in s.calls if c[0] == "runtime"]
    assert runtime == [
        (
            "runtime",
            "StakeInfoRuntimeApi",
            "get_stake_availability_for_coldkeys",
            [[OWNER_COLDKEY], [NETUID]],
            at,
        )
    ]


def test_subnet_lock_state_refuses_while_the_backfill_runs():
    s = finney_locks()
    s.raw[S.TOTAL_ALPHA_STAKED_MIGRATION_KEY] = "0x00"  # an empty cursor: still running
    with pytest.raises(ChainDataUnavailable, match="backfill"):
        reader(s).subnet_lock_state(NETUID, FINNEY_LOCK_BLOCK)
    assert not [c for c in s.calls if c[0] == "runtime"]


def test_subnet_lock_state_with_no_locks_makes_no_runtime_call():
    s = finney_locks()
    s.maps.clear()
    st = reader(s).subnet_lock_state(NETUID, FINNEY_LOCK_BLOCK)
    assert st.total_owner_hotkey_locked_rao == 0 and dict(st.owner_locks) == {}
    assert not [c for c in s.calls if c[0] == "runtime"]


def test_many_locking_coldkeys_go_in_batches_at_one_block():
    s = finney_locks()
    import hashlib as _h

    from fugal_gateway.chain.keys import ss58_encode

    cks = sorted(ss58_encode(_h.sha256(i.to_bytes(2, "big")).digest()) for i in range(300))
    s.maps[(None, "LockingColdkeys", (NETUID, OWNER_HOTKEY))] = [[[ck], ()] for ck in cks]

    def answer(params):
        return {ck: {NETUID: {"total": 9, "locked": 7, "available": 2}} for ck in params[0]}

    s.set_runtime("StakeInfoRuntimeApi", "get_stake_availability_for_coldkeys", answer)
    st = reader(s).subnet_lock_state(NETUID, FINNEY_LOCK_BLOCK)
    assert st.total_owner_hotkey_locked_rao == 7 * 300
    runtime = [c for c in s.calls if c[0] == "runtime"]
    assert [len(c[3][0]) for c in runtime] == [128, 128, 44]


def test_an_answer_for_a_coldkey_not_asked_for_is_an_error():
    s = finney_locks()
    s.maps[(None, "LockingColdkeys", (NETUID, OWNER_HOTKEY))] = [[OWNER_COLDKEY, ()], [ALICE, ()]]
    s.set_runtime(
        "StakeInfoRuntimeApi",
        "get_stake_availability_for_coldkeys",
        {BOB: {NETUID: {"total": 1, "locked": 1, "available": 0}}},
    )
    with pytest.raises(ChainReadError, match="not asked for"):
        reader(s).subnet_lock_state(NETUID, FINNEY_LOCK_BLOCK)


def test_a_map_key_that_is_not_an_address_is_an_error():
    s = finney_locks()
    s.maps[(None, "LockingColdkeys", (NETUID, OWNER_HOTKEY))] = [["0xdeadbeef", ()]]
    with pytest.raises(ChainReadError, match="SS58"):
        reader(s).subnet_lock_state(NETUID, FINNEY_LOCK_BLOCK)


def test_owner_locked_is_the_runtimes_locked_only_when_the_lock_points_at_the_owner():
    s = finney_locks()
    r = reader(s)
    assert r.owner_locked_alpha_rao(NETUID, OWNER_COLDKEY, OWNER_HOTKEY, FINNEY_LOCK_BLOCK) == (
        24_700_949_194_104
    )
    # The same coldkey asked about another hotkey: no Lock entry under that key, so 0, even
    # though the runtime's locked (what locked_alpha_rao returns) is not 0.
    assert r.owner_locked_alpha_rao(NETUID, OWNER_COLDKEY, BOB, FINNEY_LOCK_BLOCK) == 0
    assert r.locked_alpha_rao(NETUID, OWNER_COLDKEY, FINNEY_LOCK_BLOCK) == 24_700_949_194_104
    assert (
        "query",
        "SubtensorModule",
        "Lock",
        (OWNER_COLDKEY, NETUID, BOB),
        hash_of(FINNEY_LOCK_BLOCK),
    ) in s.calls


def test_pool_inputs_carry_both_prices_without_changing_equality():
    got = reader(finney()).pool_inputs(NETUID, 1, BLOCK)
    assert got.alpha_price_spot_ppb == 2_338_957
    assert got.alpha_price_moving_ppb == got.alpha_price_tao_ppb  # moving is the larger here
    plain = PoolInputs(
        got.emission_alpha_rao,
        got.miner_share_ppb,
        got.mech_split_u16,
        got.alpha_price_tao_ppb,
        got.tao_usd_micro,
    )
    assert plain == PoolInputs(
        *[
            getattr(got, f)
            for f in (
                "emission_alpha_rao",
                "miner_share_ppb",
                "mech_split_u16",
                "alpha_price_tao_ppb",
                "tao_usd_micro",
            )
        ],
        alpha_price_spot_ppb=1,
    )


def test_locking_coldkeys_are_read_page_by_page_and_every_page_counts():
    """The SDK's query_map fetches a page at a time while it is iterated. Every page is
    read (1,200 keys over three pages of 500), the page size asked for is
    ``LOCKING_PAGE``, and the 1,200 coldkeys go to the runtime in batches of 128 at the
    same block hash."""
    import hashlib as _h

    from fugal_gateway.chain.keys import ss58_encode

    s = finney_locks()
    cks = sorted(ss58_encode(_h.sha256(b"p" + i.to_bytes(2, "big")).digest()) for i in range(1200))
    pages: list[int] = []

    def paged(module, storage_function, params=None, *, block_hash, page_size=100):
        s.calls.append(("query_map", module, storage_function, tuple(params or ()), block_hash))
        pages.append(page_size)

        def gen():
            for start in range(0, len(cks), page_size):
                pages.append(start)  # one fetch per page, as the SDK does
                for ck in cks[start : start + page_size]:
                    yield Val(ck), Val(())

        return gen()

    s.query_map = paged

    def answer(params):
        return {ck: {NETUID: {"total": 3, "locked": 2, "available": 1}} for ck in params[0]}

    s.set_runtime("StakeInfoRuntimeApi", "get_stake_availability_for_coldkeys", answer)
    st = reader(s).subnet_lock_state(NETUID, FINNEY_LOCK_BLOCK)
    assert pages == [S.LOCKING_PAGE, 0, 500, 1000]
    assert len(st.owner_locks) == 1200 and st.total_owner_hotkey_locked_rao == 2400
    runtime = [c for c in s.calls if c[0] == "runtime"]
    assert [len(c[3][0]) for c in runtime] == [128] * 9 + [48]
    assert {c[-1] for c in runtime} == {hash_of(FINNEY_LOCK_BLOCK)}
    assert sorted(ck for c in runtime for ck in c[3][0]) == cks  # each coldkey once


def test_a_batch_answer_that_leaves_a_coldkey_out_reads_it_as_zero():
    s = finney_locks()
    s.maps[(None, "LockingColdkeys", (NETUID, OWNER_HOTKEY))] = [[OWNER_COLDKEY, ()], [ALICE, ()]]
    st = reader(s).subnet_lock_state(NETUID, FINNEY_LOCK_BLOCK)  # ALICE not in the answer
    assert dict(st.owner_locks) == {ALICE: 0, OWNER_COLDKEY: 24_700_949_194_104}


# ------------------------------------------------- the subnet's TAO (tokenomics feed)

# Read from finney (read-only, free) at block 9,756,693 on 2026-12-19: the amounts decode
# as a plain int, in rao; RecycleOrBurn as the text "Burn".
FINNEY_SUBNET_TAO_BLOCK = 9_756_693
FINNEY_SUBNET_TAO = {
    "SubnetTAO": 265_861_768_852,
    "SubnetTaoInEmission": 59_814,
    "SubnetExcessTao": 0,
    "RecycleOrBurn": "Burn",
}


def finney_subnet_tao() -> StubSubstrate:
    s = StubSubstrate(head=FINNEY_SUBNET_TAO_BLOCK + 3)
    for item, value in FINNEY_SUBNET_TAO.items():
        s.set(item, [NETUID], value)
    return s


def test_subnet_tao_on_finneys_answers_at_one_block_hash():
    s = finney_subnet_tao()
    got = reader(s).subnet_tao(NETUID, FINNEY_SUBNET_TAO_BLOCK)
    assert got.block == FINNEY_SUBNET_TAO_BLOCK
    assert got.pool_tao_rao == 265_861_768_852
    assert got.tao_in_emission_rao == 59_814
    assert got.tao_excess_rao == 0
    assert got.recycle_or_burn == "burn"
    at = hash_of(FINNEY_SUBNET_TAO_BLOCK)
    queries = [c for c in s.calls if c[0] == "query"]
    assert [(c[2], c[3]) for c in queries] == [
        ("SubnetTAO", (NETUID,)),
        ("SubnetTaoInEmission", (NETUID,)),
        ("SubnetExcessTao", (NETUID,)),
        ("RecycleOrBurn", (NETUID,)),
    ]
    assert all(c[-1] == at for c in queries)


@pytest.mark.parametrize(
    ("value", "fate"), [("Burn", "burn"), ("Recycle", "recycle"), ({"Recycle": None}, "recycle")]
)
def test_recycle_or_burn_decodes_both_variants(value, fate):
    s = finney_subnet_tao()
    s.set("RecycleOrBurn", [NETUID], value)
    s.set("SubnetExcessTao", [NETUID], 493_987)
    got = reader(s).subnet_tao(NETUID, FINNEY_SUBNET_TAO_BLOCK)
    assert (got.recycle_or_burn, got.tao_excess_rao) == (fate, 493_987)


@pytest.mark.parametrize("bad", [None, "burn", "Other", 0, {"Burn": None, "Recycle": None}])
def test_recycle_or_burn_of_another_shape_is_an_error(bad):
    s = finney_subnet_tao()
    s.set("RecycleOrBurn", [NETUID], bad)
    with pytest.raises(ChainReadError):
        reader(s).subnet_tao(NETUID, FINNEY_SUBNET_TAO_BLOCK)


@pytest.mark.parametrize("item", ["SubnetTAO", "SubnetTaoInEmission", "SubnetExcessTao"])
@pytest.mark.parametrize("bad", [None, -1, True, "265859470940", 1.5, {"bits": 1}])
def test_subnet_tao_of_a_wrong_shape_is_an_error_never_a_number(item, bad):
    s = finney_subnet_tao()
    s.set(item, [NETUID], bad)
    with pytest.raises(ChainReadError):
        reader(s).subnet_tao(NETUID, FINNEY_SUBNET_TAO_BLOCK)
