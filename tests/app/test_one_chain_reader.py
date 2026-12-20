"""There is one chain reader. ``control.connect_chain`` is the only function that
constructs the real one, for miner supply and for the credit features alike; stage 3's
``FUGAL_GATEWAY_CHAIN_READER`` hook is gone; and no test constructs the real reader."""

import pathlib
import re

import pytest

from fugal_gateway import cli, control
from fugal_gateway.chain import substrate
from fugal_gateway.config import (
    CREDITS_ENV,
    GATEWAY_ENV,
    MINER_ENV,
    PROCESS_CONTROL,
    PROCESS_SERVE,
    RETIRED_ENV,
    SEALED_ENV,
    ConfigError,
    CreditsConfig,
    MinerConfig,
)
from fugal_gateway.finalizer import FakeEpochClock
from fugal_gateway.handlers import credits as credit_wiring
from fugal_gateway.handlers.credits import ChainNotConnected, LazyChain, load_chain
from tests.fakes.chain import FakeChain
from tests.integration.world import BLOCKS_PER_EPOCH, START_BLOCK, write_files

from .test_cli import Out
from .test_credits_support import HOTKEY_ENV, SERVICE
from .test_miners_cli import set_terms

PACKAGE = pathlib.Path(control.__file__).parent
NETWORK = "ws://127.0.0.1:9944"


# ------------------------------------------------------------------ one constructor


def test_only_control_constructs_the_real_reader_and_the_hook_is_not_read():
    """A second way to reach the chain would have to name the reader class or the old
    variable somewhere in the package. Neither appears outside the places listed."""
    builds, hook = set(), set()
    for path in PACKAGE.rglob("*.py"):
        code = path.read_text(encoding="utf-8")
        name = str(path.relative_to(PACKAGE))
        if re.search(r"SubstrateChainReader\s*(\.connect)?\(", code):
            builds.add(name)
        if "FUGAL_GATEWAY_CHAIN_READER" in code:
            hook.add(name)
    # substrate.py defines the class (its ``connect`` builds ``cls(...)``, not by name).
    assert builds == {"control.py"}
    assert hook == {"config.py"}  # only to refuse a start that still sets it
    assert not hasattr(CreditsConfig().chain, "resolve")  # the module:function loader


def test_a_reader_without_an_epoch_clock_reads_everything_but_the_pool(monkeypatch):
    """What the serving process, and a control process with miner supply off, get from
    the one function. The connect here is a stand-in; the real one needs the SDK."""
    asked = []
    local = FakeChain()

    def connect(network="finney", **kwargs):
        asked.append((network, kwargs))
        return local

    monkeypatch.setattr(substrate.SubstrateChainReader, "connect", staticmethod(connect))
    miners = MinerConfig.from_env({"FUGAL_GATEWAY_CHAIN_NETWORK": NETWORK})
    reader = control.connect_chain(miners, None)
    assert isinstance(reader, control.GuardedChainReader)
    assert [network for network, _ in asked] == [NETWORK]
    head = reader.finalized_head()
    assert head.block == local.finalized_head().block
    assert reader.gamma_spent(70, SERVICE.ss58, SERVICE.ss58, head.block) == 0
    assert reader.stake_alpha_rao(70, SERVICE.ss58, head.block) == 0
    with pytest.raises(RuntimeError, match="reads no pool inputs"):
        reader.pool_inputs(70, 1, head.block)
    assert not [c for c in local.calls if c[0] == "pool_inputs"]  # refused before the chain
    assert reader.reconnects == 0  # and the refusal is not a connection failure
    # With an epoch length (the miner side) the pool is read as before.
    assert control.connect_chain(miners, 360)._pool is True


# ------------------------------------------------------------------ built on first use


def test_load_chain_connects_through_connect_chain_at_the_first_read(monkeypatch):
    calls = []
    local = FakeChain()

    def connect(miners, blocks_per_epoch):
        calls.append((miners.chain_network, blocks_per_epoch))
        return local

    monkeypatch.setattr(control, "connect_chain", connect)
    chain = load_chain({"FUGAL_GATEWAY_CHAIN_NETWORK": NETWORK})
    assert calls == [] and chain.connected is False
    assert chain.finalized_head().block == local.finalized_head().block
    chain.genesis_hash()
    assert calls == [(NETWORK, None)] and chain.connected is True  # once, for every read
    # The miner block's settings are parsed at start-up, not at the first read.
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_CHAIN must be substrate or fake"):
        load_chain({"FUGAL_GATEWAY_CHAIN": "rpc"})


def test_a_failed_connection_is_not_retried_by_every_read():
    """Reads run in worker threads and a connection attempt can take seconds: while the
    chain is down, reads fail at once instead of queueing up to connect."""
    now = [100.0]
    attempts = []
    local = FakeChain()

    def build():
        attempts.append(now[0])
        if len(attempts) < 3:
            raise ConnectionError("down")
        return local

    chain = LazyChain(build, retry_after_s=5.0, clock=lambda: now[0])
    with pytest.raises(ConnectionError):
        chain.finalized_head()
    for _ in range(10):
        with pytest.raises(ChainNotConnected):
            chain.finalized_head()
    assert attempts == [100.0]
    now[0] += 5.0
    with pytest.raises(ConnectionError):  # the wait is over: one more attempt
        chain.finalized_head()
    assert attempts == [100.0, 105.0]
    now[0] += 5.0
    assert chain.finalized_head().block == local.finalized_head().block
    assert chain.connected and len(attempts) == 3
    with pytest.raises(AttributeError):
        chain._private  # noqa: B018


# ------------------------------------------------------------------ control, miners on


@pytest.fixture
def miners_env(tmp_path):
    env = {
        **write_files(tmp_path),
        "FUGAL_GATEWAY_CHAIN": "substrate",
        "FUGAL_GATEWAY_CHAIN_NETWORK": NETWORK,
        "FUGAL_EPOCH_INTERVAL": "4320",
    }
    assert set_terms(env, tmp_path)[0] == 0
    return env


@pytest.fixture
def chain_seam(monkeypatch):
    """What the command line would connect to, replaced: a clock and a local chain."""
    chain = FakeChain(head=START_BLOCK)
    calls = []

    def connect(miners, blocks_per_epoch):
        calls.append((miners.chain_network, blocks_per_epoch))
        return control.GuardedChainReader(lambda: chain)

    monkeypatch.setattr(control, "subnet_epoch_clock", lambda m: FakeEpochClock(BLOCKS_PER_EPOCH))
    monkeypatch.setattr(control, "connect_chain", connect)
    return calls


CREDIT_JOBS = {
    "FUGAL_SERVICE_HOTKEY": SERVICE.ss58,
    "FUGAL_GATEWAY_GAMMA_READER": "1",
    "FUGAL_GATEWAY_STAKE_GRANTS": "1",
    "FUGAL_OWNER_COLDKEYS": SERVICE.ss58,
}


def test_control_check_with_miners_and_credit_jobs_connects_once(miners_env, chain_seam):
    out = Out()
    assert cli.main(["control", "--check"], {**miners_env, **CREDIT_JOBS}, out) == 0, out.text
    assert "gamma-credit, stake-grants" in out.text
    assert "the credit jobs read the chain through the miner side's reader" in out.text
    assert "registry API on http://127.0.0.1:8091" in out.text
    # One connection for the whole process: the miner side's, with the epoch length.
    assert chain_seam == [(NETWORK, BLOCKS_PER_EPOCH)]
    # The network may be left at miner supply's default: the credit jobs build nothing.
    defaulted = {**miners_env, **CREDIT_JOBS}
    del defaulted["FUGAL_GATEWAY_CHAIN_NETWORK"]
    assert CreditsConfig.from_env(defaulted).check(PROCESS_CONTROL, shared_chain=True)


def test_the_command_line_cannot_run_a_fake_chain_for_the_credit_jobs_either(
    miners_env, chain_seam, capsys
):
    fake = {**miners_env, **CREDIT_JOBS, "FUGAL_GATEWAY_CHAIN": "fake"}
    assert cli.main(["control", "--check"], fake, Out()) == 2
    assert "FUGAL_GATEWAY_CHAIN=fake is for tests" in capsys.readouterr().err
    off = {**fake, "FUGAL_GATEWAY_MINERS": "0"}
    assert cli.main(["control", "--check"], off, Out()) == 2
    err = capsys.readouterr().err
    assert "FUGAL_GATEWAY_CHAIN=fake is for tests" in err
    assert "FUGAL_GATEWAY_STAKE_GRANTS needs miner supply on" in err
    assert chain_seam == []


# ------------------------------------------------------------------ env, and the notes


def test_env_lists_every_variable_of_both_stages_exactly_once():
    out = Out()
    assert cli.main(["env"], {}, out) == 0
    blocks = (GATEWAY_ENV, cli.INHERITED_ENV, MINER_ENV, CREDITS_ENV, SEALED_ENV, RETIRED_ENV)
    names = [name for block in blocks for name in block]
    assert len(names) == len(set(names)), "a variable is declared in two blocks"
    lines = out.text.splitlines()
    for name in names:
        entries = [ln for ln in lines if ln.startswith(f"  {name}: ")]
        assert len(entries) == 1, (name, entries)
    # Every entry line is a declared variable: nothing is listed that nothing reads.
    listed = [ln.split(":", 1)[0].strip() for ln in lines if ln.startswith("  ")]
    assert sorted(listed) == sorted(names)
    assert "FUGAL_GATEWAY_CHAIN_READER" not in out.text
    # The chain variables are described for both of their readers.
    chain_line = next(ln for ln in lines if ln.startswith("  FUGAL_GATEWAY_CHAIN_NETWORK: "))
    assert "serve, control" in chain_line and "credit features" in chain_line
    assert "docs/MINERS_OPERATIONS.md" in out.text and "docs/CREDITS_OPERATIONS.md" in out.text
    for name in cli.CONTROL_LISTENER_ENV:
        assert name in {*MINER_ENV, *GATEWAY_ENV}


def test_features_that_name_different_subnets_are_said_out_loud():
    miners = MinerConfig.from_env({"FUGAL_GATEWAY_MINERS": "1", "FUGAL_GATEWAY_NETUID": "552"})
    env = {
        **HOTKEY_ENV,
        "FUGAL_GATEWAY_GAMMA_READER": "1",
        "FUGAL_GATEWAY_STAKE_GRANTS": "1",
        "FUGAL_OWNER_COLDKEYS": SERVICE.ss58,
    }
    credits = CreditsConfig.from_env(env)
    (note,) = cli.netuid_notes(miners, credits, PROCESS_CONTROL)
    assert "DIFFERENT subnets" in note and "FUGAL_GATEWAY_NETUID (miner supply)=552" in note
    assert "FUGAL_NETUID (gamma)=70" in note and "FUGAL_STAKE_NETUID (stake grants)=70" in note
    (note,) = cli.netuid_notes(miners, credits, PROCESS_SERVE)
    assert "FUGAL_STAKE_NETUID" not in note  # serve grants nothing
    same = CreditsConfig.from_env({**env, "FUGAL_NETUID": "552", "FUGAL_STAKE_NETUID": "552"})
    assert cli.netuid_notes(miners, same, PROCESS_CONTROL) == []
    assert cli.netuid_notes(None, credits, PROCESS_CONTROL) == []  # gamma and stake agree
    assert cli.netuid_notes(miners, CreditsConfig(), PROCESS_SERVE) == []
    assert cli.netuid_notes(MinerConfig(), CreditsConfig(), PROCESS_CONTROL) == []


# ------------------------------------------------------------------ the two guides


def test_the_two_operations_guides_agree_on_what_they_share():
    """The chain reader's variables, the control port and its ``/health`` are described
    in both guides; each must name the same variables, port and jobs."""
    docs = PACKAGE.parent / "docs"
    credits = (docs / "CREDITS_OPERATIONS.md").read_text()
    miners = (docs / "MINERS_OPERATIONS.md").read_text()
    for name in CREDITS_ENV:
        assert f"`{name}`" in credits, name
    shared = (
        "FUGAL_GATEWAY_CHAIN",
        "FUGAL_GATEWAY_CHAIN_NETWORK",
        "FUGAL_GATEWAY_REGISTRY_HOST",
        "FUGAL_GATEWAY_REGISTRY_PORT",
        "FUGAL_GATEWAY_ALLOW_HOSTS",
    )
    for guide in (credits, miners):
        for name in shared:
            assert f"`{name}`" in guide, name
        assert "127.0.0.1:8091/health" in guide
        assert f"`{credit_wiring.JOB_GAMMA}`" in guide and f"`{credit_wiring.JOB_GRANTS}`" in guide
        assert "bittensor==10.5.0" in guide and "403" in guide
    assert str(MinerConfig().registry_port) == "8091"
    # The retired hook: unknown to the miner guide, and only "gone" in the credit guide.
    assert "FUGAL_GATEWAY_CHAIN_READER" not in miners
    assert credits.count("FUGAL_GATEWAY_CHAIN_READER") == 2 and "is gone" in credits
    contract = (docs / "WEB_CONTRACT.md").read_text()
    assert "`X-Fugal-Error-Code: <reason>`" in contract
