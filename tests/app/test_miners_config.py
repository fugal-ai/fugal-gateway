"""The miner configuration: what is read, what is refused, and the rule that no
configuration reaches mock attestation on mainnet."""

import itertools

import pytest

from fugal_gateway import control
from fugal_gateway.chain.reader import FINNEY_GENESIS
from fugal_gateway.config import (
    MINER_ENV,
    MINER_SECRET_ENV,
    ConfigError,
    MinerConfig,
    names_mainnet,
)
from fugal_gateway.registry import MockAttestationVerifier, TdxAttestationVerifier
from tests.fakes.chain import LOCALNET_GENESIS, FakeChain

LOCAL = "ws://127.0.0.1:9944"


def test_defaults():
    m = MinerConfig.from_env({})
    assert m.enabled is False and m.attestation == "real" and m.chain == "substrate"
    assert (m.chain_network, m.netuid) == ("finney", 70)
    assert (m.registry_host, m.registry_port) == ("127.0.0.1", 8091)  # loopback, own port
    assert (m.snapshot_interval_s, m.snapshot_max_age_s) == (30, 120)
    assert m.allow_private is False and m.finalizer_first_epoch is None
    assert (m.finalizer_interval_s, m.finalizer_cutoff_blocks) == (60.0, 60)


def test_only_declared_variables_are_read_and_no_secret_is_kept():
    class Spy(dict):
        asked: set = set()

        def get(self, key, default=None):
            self.asked.add(key)
            return super().get(key, default)

    secrets = {name: "CANARY-" + name for name in MINER_SECRET_ENV}
    spy = Spy({"FUGAL_GATEWAY_MINERS": "1", **secrets})
    m = MinerConfig.from_env(spy)
    assert spy.asked <= set(MINER_ENV)
    assert set(MINER_ENV) - set(MINER_SECRET_ENV) <= spy.asked
    assert not spy.asked & set(MINER_SECRET_ENV)  # read where they are used, not here
    assert "CANARY" not in repr(m)


def test_paths_live_under_the_state_directory():
    m = MinerConfig.from_env({"FUGAL_GATEWAY_MINERS_DIR": "/var/lib/fugal/miners"})
    assert m.registry_db == "/var/lib/fugal/miners/registry.sqlite"
    assert m.snapshot_path == "/var/lib/fugal/miners/registry_snapshot.json"
    assert m.finalizer_state_dir == "/var/lib/fugal/miners/finalizer"
    assert m.terms_pointer == "/var/lib/fugal/miners/terms.json"
    assert m.feedback_path == "/var/lib/fugal/miners/served_feedback.json"


@pytest.mark.parametrize(
    "bad",
    [
        {"FUGAL_GATEWAY_MINERS": "maybe"},
        {"FUGAL_GATEWAY_ATTESTATION": "none"},
        {"FUGAL_GATEWAY_ATTESTATION": "mocked"},
        {"FUGAL_GATEWAY_CHAIN": "real"},
        {"FUGAL_GATEWAY_REGISTRY_PORT": "0"},
        {"FUGAL_GATEWAY_REGISTRY_PORT": "eighty"},
        {"FUGAL_GATEWAY_NETUID": "-1"},
        {"FUGAL_GATEWAY_PROBE_HEALTH_S": "0"},
        {"FUGAL_GATEWAY_FINALIZER_S": "nan"},
        {"FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH": "soon"},
        {"FUGAL_GATEWAY_LEDGER_S3_PREFIX": "ledger"},
        {"FUGAL_GATEWAY_ATTEST_S": "7200", "FUGAL_GATEWAY_ATTEST_MAX_AGE_S": "7200"},
        # The serving side's age limit must stay above the control side's interval.
        {"FUGAL_GATEWAY_MINERS_SNAPSHOT_S": "60", "FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S": "60"},
        {"FUGAL_GATEWAY_MINERS_SNAPSHOT_S": "61"},
        {"FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S": "59"},
    ],
)
def test_refusals(bad):
    with pytest.raises(ConfigError):
        MinerConfig.from_env(bad)


def test_the_snapshot_age_limit_is_at_least_twice_the_write_interval():
    ok = MinerConfig.from_env(
        {"FUGAL_GATEWAY_MINERS_SNAPSHOT_S": "10", "FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S": "20"}
    )
    assert ok.snapshot_max_age_s >= 2 * ok.snapshot_interval_s
    with pytest.raises(ConfigError, match="at least twice"):
        MinerConfig(snapshot_interval_s=10, snapshot_max_age_s=19)


def test_private_relay_addresses_need_mock_attestation():
    with pytest.raises(ConfigError, match="refused unless"):
        MinerConfig.from_env({"FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE": "1"})
    with pytest.raises(ConfigError, match="mainnet"):  # and mock needs a chain that is not mainnet
        MinerConfig.from_env(
            {"FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE": "1", "FUGAL_GATEWAY_ATTESTATION": "mock"}
        )
    m = MinerConfig.from_env(
        {
            "FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE": "1",
            "FUGAL_GATEWAY_ATTESTATION": "MOCK",
            "FUGAL_GATEWAY_CHAIN_NETWORK": LOCAL,
        }
    )
    assert m.allow_private and m.mock_attestation


def test_network_names_that_mean_mainnet():
    for name in (
        "finney",
        "Finney",
        "",
        "mainnet",
        "archive",
        "wss://entrypoint-finney.opentensor.ai",
    ):
        assert names_mainnet(name), name
    for name in (
        "test",
        "local",
        LOCAL,
        "ws://subtensor.internal:9944",
        # bittensor's "test" endpoint: "finney" in the host name, but the test network
        "wss://test.finney.opentensor.ai:443",
    ):
        assert not names_mainnet(name), name


# ------------------------------------------------------------------ mock never on mainnet


def test_no_configuration_reaches_mock_attestation_on_mainnet(tmp_path):
    """Every combination of the switches that bear on it, against a chain whose genesis
    is mainnet's and one whose genesis is not. Whatever is configured, a verifier built
    for a mainnet chain is never the mock one."""
    approved = tmp_path / "approved.txt"
    approved.write_text("ab" * 32 + ":" + "cd" * 32 + "\n")
    networks = ["finney", "", "archive", "test", "local", LOCAL]
    reached_mock_off_mainnet = 0
    for attestation, chain_kind, network, private, genesis in itertools.product(
        ["real", "mock", "MOCK", "Real"],
        ["substrate", "fake"],
        networks,
        ["0", "1"],
        [FINNEY_GENESIS, FINNEY_GENESIS[2:].upper(), LOCALNET_GENESIS],
    ):
        env = {
            "FUGAL_GATEWAY_MINERS": "1",
            "FUGAL_GATEWAY_ATTESTATION": attestation,
            "FUGAL_GATEWAY_CHAIN": chain_kind,
            "FUGAL_GATEWAY_CHAIN_NETWORK": network,
            "FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE": private,
            "FUGAL_GATEWAY_RELAY_APPROVED": str(approved),
        }
        mainnet = genesis != LOCALNET_GENESIS
        try:
            miners = MinerConfig.from_env(env)
            verifier = control.build_verifier(miners, FakeChain(genesis=genesis))
        except ConfigError:
            continue  # refused: nothing was built
        assert not (mainnet and getattr(verifier, "mock", False)), env
        assert isinstance(verifier, MockAttestationVerifier) == miners.mock_attestation
        if verifier.mock:
            assert not mainnet
            # With the real reader, the network setting did not name mainnet either.
            assert chain_kind == "fake" or not names_mainnet(network)
            reached_mock_off_mainnet += 1
    assert reached_mock_off_mainnet > 0  # the mock IS reachable where it is allowed


def test_the_real_verifier_says_clearly_when_the_subnet_package_is_missing(tmp_path):
    """This environment has no ``fugal_subnet``: exactly the case the message is for."""
    approved = tmp_path / "approved.txt"
    approved.write_text("# relay image 2026.11\n" + "ab" * 32 + ":" + "cd" * 32 + "\n\n")
    miners = MinerConfig.from_env({"FUGAL_GATEWAY_RELAY_APPROVED": str(approved)})
    with pytest.raises(ConfigError) as e:
        control.build_verifier(miners, FakeChain(genesis=FINNEY_GENESIS))
    message = str(e.value)
    assert message.startswith("attestation (real):")
    assert "real attestation needs the subnet package (fugal_subnet.tee)" in message
    # Without the approved list it does not get that far, and says which variable.
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_RELAY_APPROVED is not set"):
        control.build_verifier(MinerConfig(), FakeChain())
    with pytest.raises(ConfigError, match="cannot read FUGAL_GATEWAY_RELAY_APPROVED"):
        control.build_verifier(MinerConfig(approved_path=str(tmp_path / "nope.txt")), FakeChain())


def test_the_real_verifier_is_built_ready_from_the_approved_file(tmp_path, monkeypatch):
    """With the subnet's building blocks present (stand-ins here), ``real`` gives the TDX
    verifier, already loaded, with the file's entries and never the mock."""
    seen = {}

    def ensure_ready(self):
        seen["entries"] = list(self._entries)
        seen["pccs"] = self._pccs_url

    monkeypatch.setattr(TdxAttestationVerifier, "ensure_ready", ensure_ready)
    approved = tmp_path / "approved.txt"
    entry = "ab" * 32 + ":" + "cd" * 32
    approved.write_text(f"# comment\n\n{entry}  # the November image\n")
    miners = MinerConfig.from_env(
        {
            "FUGAL_GATEWAY_RELAY_APPROVED": str(approved),
            "FUGAL_GATEWAY_PCCS_URL": "https://pccs.example.test",
        }
    )
    verifier = control.build_verifier(miners, FakeChain(genesis=FINNEY_GENESIS))
    assert isinstance(verifier, TdxAttestationVerifier) and verifier.mock is False
    assert seen == {"entries": [entry], "pccs": "https://pccs.example.test"}
