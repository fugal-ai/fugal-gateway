"""The chain fallback (chain/fallback.py): OpenTensor's archive lagged hours on 2026-12-10/11;
the reader then takes the head and failed pinned reads from OnFinality's public node."""

from __future__ import annotations

import pytest

from fugal_gateway.chain.fallback import ONFINALITY_FINNEY, FallbackChainReader
from fugal_gateway.chain.substrate import ChainDataUnavailable
from fugal_gateway.config import ConfigError, MinerConfig
from tests.fakes.chain import FakeChain


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def reader(primary: FakeChain, fallback: FakeChain, clock: Clock | None = None, **kw):
    return FallbackChainReader(
        primary,
        [("wss://fallback.example", lambda: fallback)],
        keep=(ChainDataUnavailable,),
        clock=clock or Clock(),
        **kw,
    )


def test_a_lagging_primary_head_is_replaced_by_the_fallbacks():
    primary, fallback = FakeChain(head=1000), FakeChain(head=1000)
    fallback.advance(500)  # the archive is 500 blocks behind
    r = reader(primary, fallback)
    head = r.finalized_head()
    assert head.block == 1500 and head.block_hash == fallback.block_hash(1500)
    assert r.status()["fallback_heads"] == 1 and r.status()["last_lag_blocks"] == 500


def test_a_small_lag_keeps_the_primary_and_the_fallback_is_asked_at_most_once_a_minute():
    primary, fallback = FakeChain(head=1000), FakeChain(head=1005)
    clock = Clock()
    r = reader(primary, fallback, clock, max_lag_blocks=10)
    assert r.finalized_head().block == 1000
    n = len(fallback.calls)
    for _ in range(5):
        assert r.finalized_head().block == 1000
    assert len(fallback.calls) == n  # not asked again inside the check interval
    clock.t = 61
    r.finalized_head()
    assert len(fallback.calls) == n + 1


def test_a_failed_primary_head_or_read_is_answered_by_the_fallback():
    primary, fallback = FakeChain(), FakeChain()
    fallback.register(70, "hk", 7, block=900)
    primary.register(70, "hk", 7, block=900)
    r = reader(primary, fallback)
    primary.fail("finalized_head")
    assert r.finalized_head().block == 1000
    primary.fail("uid_of")
    assert r.uid_of(70, "hk", 1000) == 7
    assert r.status()["fallback_reads"] == 1


def test_no_value_at_that_block_is_not_retried_elsewhere():
    """Every node says the same about a block with no data: nothing to fall back for."""

    class NoPool(FakeChain):
        def pool_inputs(self, netuid, mechid, block):
            raise ChainDataUnavailable("no TAO/USD price")

    fallback = FakeChain()
    r = reader(NoPool(), fallback)
    with pytest.raises(ChainDataUnavailable):
        r.pool_inputs(70, 1, 1000)
    assert not [c for c in fallback.calls if c[0] == "pool_inputs"]


def test_a_fallback_on_another_network_is_never_used():
    primary = FakeChain()
    other = FakeChain(genesis="0x" + "22" * 32, head=5000)
    r = reader(primary, other)
    assert r.finalized_head().block == 1000  # the other network's later head is ignored
    primary.fail("uid_of")
    with pytest.raises(Exception, match="genesis"):
        r.uid_of(70, "hk", 1000)


def test_a_fallback_that_is_down_does_not_stop_the_primary():
    primary = FakeChain()

    def down():
        raise OSError("handshake timeout")

    r = FallbackChainReader(primary, [("wss://down.example", down)], clock=Clock())
    assert r.finalized_head().block == 1000
    primary.fail("uid_of")
    with pytest.raises(OSError):
        r.uid_of(70, "hk", 1000)


def test_settings_default_to_onfinality_on_mainnet_only():
    assert MinerConfig.from_env({}).chain_fallbacks() == (ONFINALITY_FINNEY,)
    archive = MinerConfig.from_env(
        {"FUGAL_GATEWAY_CHAIN_NETWORK": "wss://archive.chain.opentensor.ai:443"}
    )
    assert archive.chain_fallbacks() == (ONFINALITY_FINNEY,)
    assert MinerConfig.from_env({"FUGAL_GATEWAY_CHAIN_NETWORK": "test"}).chain_fallbacks() == ()
    on = MinerConfig.from_env({"FUGAL_GATEWAY_CHAIN_NETWORK": ONFINALITY_FINNEY})
    assert on.chain_fallbacks() == ()  # not its own fallback
    off = MinerConfig.from_env({"FUGAL_GATEWAY_CHAIN_FALLBACK": "none"})
    assert off.chain_fallbacks() == ()
    two = MinerConfig.from_env(
        {"FUGAL_GATEWAY_CHAIN_FALLBACK": "wss://a.example, wss://b.example,wss://a.example"}
    )
    assert two.chain_fallbacks() == ("wss://a.example", "wss://b.example")
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_CHAIN_FALLBACK"):
        MinerConfig.from_env({"FUGAL_GATEWAY_CHAIN_FALLBACK": "https://a.example"})
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_CHAIN_FALLBACK"):
        MinerConfig.from_env({"FUGAL_GATEWAY_CHAIN_FALLBACK": "wss://user:pw@a.example"})
    assert MinerConfig.from_env({}).chain_max_lag_blocks == 10
