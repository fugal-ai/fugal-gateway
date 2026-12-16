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
