"""Credit configuration: one section per feature, all off by default, every variable
declared, and the start-up checks of ``serve --check`` and ``control --check``."""

import pytest

from fugal_gateway import cli, control
from fugal_gateway.config import (
    CREDITS_ENV,
    GATEWAY_ENV,
    MINER_ENV,
    PROCESS_CONTROL,
    PROCESS_SERVE,
    ConfigError,
    CreditsConfig,
)
from fugal_gateway.credits.grants import RETIRED_STAKE_ENV
from fugal_gateway.handlers import credits as credit_wiring
from tests.fakes.supabase import ANON_KEY, SERVICE_KEY

from . import world as W
from .test_cli import Out
from .test_credits_support import HOTKEY_ENV, SERVICE, STAKE_ENV

NETWORK = "ws://chain.invalid:9944"
# The two variables that choose the gateway's one chain reader. They are declared with
# miner supply (``MINER_ENV``), which reads them too.
CHAIN_ENV = {"FUGAL_GATEWAY_CHAIN", "FUGAL_GATEWAY_CHAIN_NETWORK"}
HOOK = "FUGAL_GATEWAY_CHAIN_READER"  # stage 3's first way to name a reader: gone
MINERS = "FUGAL_GATEWAY_MINERS"


@pytest.fixture
def connects(monkeypatch):
    """Every call that would construct the real chain reader. None may happen here."""
    calls: list[tuple] = []

    def connect(miners, blocks_per_epoch):
        calls.append((miners.chain_network, blocks_per_epoch))
        raise AssertionError("the real chain reader was asked for in a test")

    monkeypatch.setattr(control, "connect_chain", connect)
    return calls


@pytest.fixture
def genv(tmp_path):
    """The gateway environment ``tests/app/test_cli.py`` starts from."""
    import json

    from fugal_gateway.selection.parity import public_key_bytes
    from tests.fakes.supabase import BASE_URL
    from tests.selection.helpers import TRUSTED, TRUSTED_ID

    (tmp_path / "catalog.json").write_text(json.dumps(W.catalog_doc()))
    (tmp_path / "suppliers.json").write_text(json.dumps(W.SUPPLIERS_DOC))
    (tmp_path / "parity").mkdir()
    return {
        "FUGAL_GATEWAY_JOURNAL": str(tmp_path / "journal.sqlite"),
        "FUGAL_GATEWAY_CATALOG": str(tmp_path / "catalog.json"),
        "FUGAL_GATEWAY_SUPPLIERS": str(tmp_path / "suppliers.json"),
        "FUGAL_GATEWAY_PARITY_DIR": str(tmp_path / "parity"),
        "FUGAL_GATEWAY_PARITY_KEYS": f"{TRUSTED_ID}={public_key_bytes(TRUSTED.public_key()).hex()}",
        "FUGAL_SUPABASE_URL": BASE_URL,
        "FUGAL_SUPABASE_ANON_KEY": ANON_KEY,
        "FUGAL_SUPABASE_SERVICE_KEY": SERVICE_KEY,
        "FUGAL_PRICING_POLICY": "aggregator=market",  # serve needs the price cap
    }


EVERYTHING = {
    **HOTKEY_ENV,
    **STAKE_ENV,
    "FUGAL_GATEWAY_GAMMA_READER": "1",
    "FUGAL_GATEWAY_CHAIN_NETWORK": NETWORK,
}
# The lock grant job (tokenomics v8) needs miner supply on, so the control checks here,
# which run without it, leave it off; tests/app/test_one_chain_reader.py runs it with.
GRANTS = {
    "FUGAL_GATEWAY_STAKE_GRANTS": "1",
    "FUGAL_OWNER_COLDKEYS": SERVICE.ss58,
    "FUGAL_GATEWAY_MINERS": "1",
}


def test_every_feature_is_off_by_default():
    cfg = CreditsConfig.from_env({})
    assert not cfg.any_enabled and not cfg.chain.configured
    assert cfg.check(PROCESS_SERVE) is cfg and cfg.check(PROCESS_CONTROL) is cfg
    assert cfg.hotkey.gamma is None and cfg.stake.rules is None  # nothing else parsed


def test_a_bad_value_for_a_feature_that_is_off_cannot_stop_a_start():
    junk = {
        "FUGAL_SERVICE_HOTKEY": "not-an-address",
        "FUGAL_STAKE_BUDGET_DAY_USD": "lots",
        "FUGAL_BTAUTH_MAX_AGE_S": "-1",
    }
    assert not CreditsConfig.from_env(junk).check(PROCESS_SERVE).any_enabled


def test_credit_variables_are_declared_and_apart_from_the_gateway_ones():
    class Spy(dict):
        asked: set = set()

        def get(self, key, default=None):
            self.asked.add(key)
            return super().get(key, default)

    spy = Spy(
        {
            **EVERYTHING,
            **GRANTS,
            "FUGAL_GATEWAY_GAMMA_REFRESH_PER_MIN": "5",
            "FUGAL_GATEWAY_DEMAND_FEE": "1",  # rule 2: its window is read only when on
        }
    )
    cfg = CreditsConfig.from_env(spy)
    assert cfg.hotkey.enabled and cfg.gamma_reader.enabled and cfg.stake.enabled
    assert cfg.grants.enabled and cfg.hotkey.refresh_per_min == 5
    # Its own variables, the two shared chain variables, miner supply's switch (the grant
    # job needs it), the retired hook, the pilot's removed stake settings (looked at
    # only to refuse them) and the billing's pricing settings (read with the stake tier on,
    # to refuse an aggregator price above the official one; they are not credit settings).
    retired = set(RETIRED_STAKE_ENV)
    pricing = {
        "FUGAL_PRICING_POLICY",
        "FUGAL_BILL_MARGIN",
        "FUGAL_BILL_MARKUP_BP",
        "FUGAL_BILL_MARKUP_BP_BY_CLASS",
        # rule 2's pricing settings (PricingConfig.from_env reads them too)
        "FUGAL_FEE_CEILING_BPS",
        "FUGAL_CARD_FEE_BPS",
    }
    # (and the miner state directory, where the demand fee's file is)
    dirs = {"FUGAL_GATEWAY_MINERS_DIR"}
    assert spy.asked == (
        set(CREDITS_ENV) | CHAIN_ENV | {MINERS} | {HOOK} | retired | pricing | dirs
    )
    assert not pricing & set(CREDITS_ENV)
    assert dirs <= set(MINER_ENV)
    assert CHAIN_ENV | {MINERS} <= set(MINER_ENV)
    assert HOOK not in {*CREDITS_ENV, *MINER_ENV, *GATEWAY_ENV}
    assert not retired & {*CREDITS_ENV, *MINER_ENV, *GATEWAY_ENV}
    assert not set(CREDITS_ENV) & set(GATEWAY_ENV)
    assert not set(CREDITS_ENV) & set(MINER_ENV)


def test_values_are_read():
    cfg = CreditsConfig.from_env(
        {
            **EVERYTHING,
            **GRANTS,
            "FUGAL_GATEWAY_PUBLIC_URL": "https://fugalai.com/",
            "FUGAL_GATEWAY_GAMMA_INTERVAL_S": "30",
            "FUGAL_GATEWAY_STAKE_GRANT_CHECK_S": "120",
        }
    )
    assert cfg.hotkey.public_url == "https://fugalai.com"
    assert cfg.hotkey.gamma.service_hotkey == SERVICE.ss58
    assert cfg.gamma_reader.interval_s == 30.0 and cfg.grants.check_interval_s == 120.0
    assert cfg.grants.rules.owner_coldkeys == (SERVICE.ss58,) and cfg.grants.miner_supply
    assert "link-secret" not in repr(cfg)
    # The grant check runs every minute by default, so the snapshot lands near midnight.
    assert CreditsConfig.from_env({**EVERYTHING, **GRANTS}).grants.check_interval_s == 60.0


@pytest.mark.parametrize(
    ("env", "process", "message"),
    [
        (
            {"FUGAL_GATEWAY_HOTKEY_REQUESTS": "1", "FUGAL_GATEWAY_PUBLIC_URL": "https://g.test"},
            PROCESS_SERVE,
            "FUGAL_SERVICE_HOTKEY is not set",
        ),
        (
            {"FUGAL_GATEWAY_HOTKEY_REQUESTS": "1", "FUGAL_SERVICE_HOTKEY": SERVICE.ss58},
            PROCESS_SERVE,
            "FUGAL_GATEWAY_PUBLIC_URL is not set",
        ),
        ({"FUGAL_GATEWAY_GAMMA_READER": "1"}, PROCESS_CONTROL, "FUGAL_SERVICE_HOTKEY"),
        (
            {"FUGAL_GATEWAY_GAMMA_READER": "1", "FUGAL_SERVICE_HOTKEY": SERVICE.ss58},
            PROCESS_CONTROL,
            "gamma reader .* read the chain: set FUGAL_GATEWAY_CHAIN_NETWORK",
        ),
        (
            {**GRANTS, "FUGAL_OWNER_COLDKEYS": "", "FUGAL_GATEWAY_CHAIN_NETWORK": NETWORK},
            PROCESS_CONTROL,
            "FUGAL_OWNER_COLDKEYS is not set",
        ),
        (
            {**GRANTS, "FUGAL_GATEWAY_MINERS": "0", "FUGAL_GATEWAY_CHAIN_NETWORK": NETWORK},
            PROCESS_CONTROL,
            "needs miner supply on",
        ),
        # The pilot's settings are gone: set, they are named, not silently ignored.
        (
            {**GRANTS, "FUGAL_STAKE_BUDGET_DAY_USD": "10", "FUGAL_GATEWAY_CHAIN_NETWORK": NETWORK},
            PROCESS_CONTROL,
            "FUGAL_STAKE_BUDGET_DAY_USD is set but no longer read",
        ),
        (
            {**STAKE_ENV, "FUGAL_STAKE_PER_USER_CAP_USD": "1"},
            PROCESS_SERVE,
            "FUGAL_STAKE_PER_USER_CAP_USD is set but no longer read",
        ),
        (
            {**STAKE_ENV, "FUGAL_STAKE_LOCKED_ONLY": "1"},
            PROCESS_CONTROL,
            "FUGAL_STAKE_LOCKED_ONLY is set but no longer read",
        ),
        # The stake tier with an aggregator margin above the official price (the default
        # legacy_margin, cost x 1.4): the cheapest-route guard would let any miner at or
        # below list through (second review of PR 88).
        (
            {**STAKE_ENV, "FUGAL_PRICING_POLICY": ""},
            PROCESS_SERVE,
            "aggregator routes are priced by 'legacy_margin', not 'market'",
        ),
        (
            {**STAKE_ENV, "FUGAL_PRICING_POLICY": "aggregator=legacy_margin"},
            PROCESS_SERVE,
            "FUGAL_PRICING_POLICY=aggregator=market",
        ),
        # Hotkey requests on with no chain network configured: a first-time payer could
        # never be discovered, so the serving process refuses to start.
        (
            {**HOTKEY_ENV, "FUGAL_GATEWAY_CHAIN_NETWORK": ""},
            PROCESS_SERVE,
            "hotkey requests .serve.* set FUGAL_GATEWAY_CHAIN_NETWORK",
        ),
        ({**EVERYTHING, "FUGAL_GATEWAY_CHAIN": "fake"}, PROCESS_SERVE, "fake is for tests"),
        ({**EVERYTHING, "FUGAL_GATEWAY_CHAIN": "fake"}, PROCESS_CONTROL, "fake is for tests"),
        ({**EVERYTHING, "FUGAL_GATEWAY_CHAIN": "rpc"}, PROCESS_CONTROL, "substrate or fake"),
        # The retired hook is refused wherever it is set, even beside a valid network: it
        # must not look like a second way to choose a reader.
        ({**EVERYTHING, HOOK: "some.module:reader"}, PROCESS_SERVE, f"{HOOK} is set and is no"),
        ({HOOK: "some.module:reader"}, PROCESS_CONTROL, f"{HOOK} is set and is no"),
    ],
)
def test_start_up_refusals(env, process, message):
    with pytest.raises(ConfigError, match=message):
        CreditsConfig.from_env(env).check(process)


def test_the_aggregator_policy_is_checked_only_with_the_stake_tier_on_in_serve():
    off = {"FUGAL_PRICING_POLICY": ""}
    assert CreditsConfig.from_env(off).check(PROCESS_SERVE) is not None
    assert CreditsConfig.from_env({**STAKE_ENV}).check(PROCESS_SERVE) is not None
    # Control runs no guard: the same setting does not stop it.
    legacy = {**STAKE_ENV, "FUGAL_PRICING_POLICY": ""}
    assert CreditsConfig.from_env(legacy).check(PROCESS_CONTROL) is not None


def test_a_reader_the_process_already_has_needs_no_network_setting():
    """Control with miner supply on (the credit jobs take the miner side's reader), or a
    test that passes one in: nothing about the chain is left for the credit side to ask."""
    env = {k: v for k, v in EVERYTHING.items() if k != "FUGAL_GATEWAY_CHAIN_NETWORK"}
    cfg = CreditsConfig.from_env({**env, "FUGAL_GATEWAY_CHAIN": "fake"})
    for process in (PROCESS_SERVE, PROCESS_CONTROL):
        assert cfg.check(process, shared_chain=True) is cfg
        with pytest.raises(ConfigError):
            cfg.check(process)
    # A feature that reads no chain in this process asks for none: control only settles
    # hotkey rows, and serve only spends stake allowances.
    quiet = {**HOTKEY_ENV, "FUGAL_GATEWAY_CHAIN_NETWORK": ""}
    CreditsConfig.from_env(quiet).check(PROCESS_CONTROL)
    CreditsConfig.from_env(STAKE_ENV).check(PROCESS_SERVE)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({**HOTKEY_ENV, "FUGAL_SERVICE_HOTKEY": "5NotAnAddress"}, "FUGAL_SERVICE_HOTKEY"),
        ({**HOTKEY_ENV, "FUGAL_GATEWAY_PUBLIC_URL": "gw.test"}, "FUGAL_GATEWAY_PUBLIC_URL"),
        ({**HOTKEY_ENV, "FUGAL_BTAUTH_MAX_AGE_S": "x"}, "FUGAL_BTAUTH"),
        ({**STAKE_ENV, "FUGAL_OWNER_COLDKEYS": "5NotAnAddress"}, "FUGAL_OWNER_COLDKEYS"),
        ({**STAKE_ENV, "FUGAL_STAKE_MIN_ALPHA": "x"}, "FUGAL_STAKE"),
        ({**STAKE_ENV, "FUGAL_GATEWAY_STAKE_ALLOWANCE": "2"}, "0 or 1"),
    ],
)
def test_bad_values_of_an_enabled_feature_are_refused(env, message):
    with pytest.raises(ConfigError, match=message):
        CreditsConfig.from_env(env)


def test_the_control_process_needs_no_public_url_to_settle_hotkey_rows():
    env = {"FUGAL_GATEWAY_HOTKEY_REQUESTS": "1"}
    CreditsConfig.from_env(env).check(PROCESS_CONTROL)
    with pytest.raises(ConfigError):
        CreditsConfig.from_env(env).check(PROCESS_SERVE)


# --------------------------------------------------------------------------- the CLI


def test_env_lists_every_credit_variable():
    out = Out()
    assert cli.main(["env"], {}, out) == 0
    for name in CREDITS_ENV:
        assert name in out.text


def test_serve_check_refuses_hotkey_requests_without_a_service_hotkey_before_the_router(
    genv, monkeypatch, capsys
):
    def no_router(e):
        raise AssertionError("the router must not be loaded for a configuration error")

    monkeypatch.setattr(cli, "load_router", no_router)
    bad = {**genv, "FUGAL_GATEWAY_HOTKEY_REQUESTS": "1", "FUGAL_GATEWAY_PUBLIC_URL": "https://g.t"}
    assert cli.main(["serve", "--check"], bad, Out()) == 2
    assert "FUGAL_SERVICE_HOTKEY is not set" in capsys.readouterr().err


def test_serve_check_with_every_feature_on_builds_and_prints_no_secret(genv, monkeypatch, connects):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    out = Out()
    assert cli.main(["serve", "--check"], {**genv, **EVERYTHING}, out) == 0
    text = out.text
    assert f"hotkey requests: on; receiver {SERVICE.ss58}" in text
    assert "https://gw.test/services.json" in text and "on-demand gamma read on" in text
    assert "stake allowance: on; wallet-link secret set" in text
    assert f"gamma is read on netuid 70 of chain network {NETWORK}" in text
    assert ("the bittensor SDK is NOT installed" in text) is (not credit_wiring.sdk_installed())
    for secret in (SERVICE_KEY, ANON_KEY, "link-secret", "CANARY"):
        assert secret not in text
    assert connects == []  # the chain reader is connected at the first read, not at a check


def test_serve_check_refuses_hotkey_requests_with_no_chain_network_before_the_router(
    genv, monkeypatch, capsys, connects
):
    def no_router(e):
        raise AssertionError("the router must not be loaded for a configuration error")

    monkeypatch.setattr(cli, "load_router", no_router)
    bad = {**genv, **EVERYTHING, "FUGAL_GATEWAY_CHAIN_NETWORK": ""}
    assert cli.main(["serve", "--check"], bad, Out()) == 2
    assert "set FUGAL_GATEWAY_CHAIN_NETWORK" in capsys.readouterr().err
    hooked = {**genv, **EVERYTHING, HOOK: "tests.app.test_credits_config:anything"}
    assert cli.main(["serve", "--check"], hooked, Out()) == 2
    assert f"{HOOK} is set and is no longer read" in capsys.readouterr().err
    assert connects == []


def test_serve_check_with_every_feature_off_prints_nothing_about_credits(genv, monkeypatch):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    out = Out()
    assert cli.main(["serve", "--check"], genv, out) == 0
    assert "hotkey requests" not in out.text and "stake allowance" not in out.text


def test_control_check_validates_and_lists_the_credit_jobs(genv, capsys, connects, monkeypatch):
    monkeypatch.setattr(credit_wiring, "sdk_installed", lambda: False)
    slim = {k: v for k, v in genv.items() if k in cli.CONTROL_ENV}
    out = Out()
    assert cli.main(["control", "--check"], slim, out) == 0
    assert "jobs: reconcile\n" in out.text and "credits: off" in out.text

    no_chain = {**slim, **EVERYTHING, "FUGAL_GATEWAY_CHAIN_NETWORK": ""}
    assert cli.main(["control", "--check"], no_chain, Out()) == 2
    assert "set FUGAL_GATEWAY_CHAIN_NETWORK" in capsys.readouterr().err
    assert cli.main(["control", "--check"], {**slim, **EVERYTHING, HOOK: "a.b:c"}, Out()) == 2
    assert f"{HOOK} is set and is no longer read" in capsys.readouterr().err

    out = Out()
    assert cli.main(["control", "--check"], {**slim, **EVERYTHING}, out) == 0
    assert "jobs: reconcile, gamma-credit\n" in out.text
    assert "credits: hotkey settlement, stake settlement, gamma reader\n" in out.text
    assert f"the credit jobs read chain network {NETWORK}, connected at the first read" in out.text
    # Without the bittensor SDK the check says so, instead of leaving every later chain
    # read to fail quietly; with it, it says nothing.
    assert "the bittensor SDK is NOT installed" in out.text
    assert "control /health on http://127.0.0.1:8091" in out.text
    assert connects == [] and "link-secret" not in out.text
    monkeypatch.setattr(credit_wiring, "sdk_installed", lambda: True)
    out = Out()
    assert cli.main(["control", "--check"], {**slim, **EVERYTHING}, out) == 0
    assert "bittensor SDK" not in out.text and connects == []
