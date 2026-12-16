"""``serve`` and ``control`` as the sealed gateway (config.SEALED_ENV): every switch is off
by default, the secrets come from the bundle, suppliers from the baked list, and the
timers' work runs in-process."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from fugal_gateway import baked, cli, httpclient, sealed_bundle
from fugal_gateway.config import (
    CREDITS_ENV,
    GATEWAY_ENV,
    MINER_ENV,
    SEALED_ENV,
    ConfigError,
    GatewayConfig,
    SealedConfig,
)
from fugal_gateway.selection import CorePicker
from tests.fakes.supabase import ANON_KEY, BASE_URL, SERVICE_KEY  # noqa: F401
from tests.selection.test_router_pick import StubFugal, compose

from . import world as W
from .test_cli import Out

OPS_TOKEN = "operator-token-" + "e" * 40
APPROVED = str(Path(__file__).resolve().parents[2] / "deploy/saygm-attestation.production.json")


@pytest.fixture
def base_env(tmp_path):
    """test_cli's environment: catalog, suppliers file, journal, fake Supabase settings."""
    (tmp_path / "catalog.json").write_text(json.dumps(W.catalog_doc()))
    (tmp_path / "suppliers.json").write_text(json.dumps(W.SUPPLIERS_DOC))
    return {
        "FUGAL_GATEWAY_JOURNAL": str(tmp_path / "journal.sqlite"),
        "FUGAL_GATEWAY_CATALOG": str(tmp_path / "catalog.json"),
        "FUGAL_GATEWAY_SUPPLIERS": str(tmp_path / "suppliers.json"),
        "FUGAL_GATEWAY_RATE_LIMIT": "0",
        "FUGAL_SUPABASE_URL": BASE_URL,
        "FUGAL_SUPABASE_ANON_KEY": ANON_KEY,
        "FUGAL_SUPABASE_SERVICE_KEY": SERVICE_KEY,
        "FUGAL_PRICING_POLICY": "aggregator=market",
    }


@pytest.fixture(autouse=True)
def clean():
    sealed_bundle.uninstall()
    httpclient.restrict_supplier_egress(None)
    yield
    sealed_bundle.uninstall()
    httpclient.restrict_supplier_egress(None)


@pytest.fixture
def bundle_env(base_env, tmp_path):
    """The CLI test environment with its secrets moved into a bundle file."""
    path = tmp_path / "bundle.json"
    doc = {
        "supabase_service_key": SERVICE_KEY,
        "supplier_keys": {
            "openrouter": W.OPENROUTER_KEY,
            "cheaper": W.RESELLER_KEY,
            "host": "host-key-value-0001",
        },
        "operator_token": OPS_TOKEN,
    }
    path.write_text(json.dumps(doc))
    os.chmod(path, 0o600)
    env = {
        k: v
        for k, v in base_env.items()
        if k != "FUGAL_SUPABASE_SERVICE_KEY"  # the anon key is public: it stays in the compose
    }
    env["FUGAL_GATEWAY_SEALED_BUNDLE"] = str(path)
    return env


@pytest.fixture
def no_env_keys(monkeypatch):
    # The app conftest puts supplier keys in the process environment; a sealed process
    # takes none from there.
    for name in ("OPENROUTER_API_KEY", "CHEAPER_API_KEY", "HOST_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_bundle_lands_where_each_secret_belongs(monkeypatch):
    # (unit) the openrouter adapter reads the bundle's key, not the environment's
    from fugal_gateway.suppliers import OpenRouterSupplier

    monkeypatch.setenv("OPENROUTER_API_KEY", "env-key-not-used-0000")
    s = OpenRouterSupplier(routes=[], key_env="OPENROUTER_API_KEY")
    assert s.read_key() == "env-key-not-used-0000"
    sealed_bundle.install(
        sealed_bundle.validate(
            {
                "operator_token": "o" * 40,
                "supabase_service_key": "service-key-value-0002",
                "supplier_keys": {"openrouter": "bundle-key-value-0003"},
            }
        ),
        {},
    )
    assert s.read_key() == "bundle-key-value-0003"


# --------------------------------------------------------------------------- config


def test_every_sealed_switch_is_off_by_default_and_declared_apart():
    cfg = SealedConfig.from_env({})
    assert cfg == SealedConfig() and not cfg.sealed and not cfg.bundle
    assert cfg.head_reload_s == 0 and cfg.saygm_attest_s == 0

    class Spy(dict):
        asked: set = set()

        def get(self, key, default=None):
            self.asked.add(key)
            return super().get(key, default)

    spy = Spy()
    SealedConfig.from_env(spy)
    assert spy.asked == set(SEALED_ENV)
    for other in (GATEWAY_ENV, MINER_ENV, CREDITS_ENV):
        assert not set(SEALED_ENV) & set(other)


@pytest.mark.parametrize(
    "env, words",
    [
        ({"FUGAL_GATEWAY_SEALED": "1"}, "needs FUGAL_GATEWAY_SEALED_BUNDLE"),
        ({"FUGAL_GATEWAY_SEALED_BUNDLE": "rel/b.json"}, "absolute"),
        ({"FUGAL_GATEWAY_SERVE_LIVE_DIR": "live"}, "absolute"),
        ({"FUGAL_GATEWAY_HEAD_RELOAD_S": "5"}, "FUGAL_GATEWAY_HEAD_RELOAD_S"),
        ({"FUGAL_GATEWAY_HEAD_RELOAD_S": "inf"}, "FUGAL_GATEWAY_HEAD_RELOAD_S"),
        ({"FUGAL_GATEWAY_SAYGM_ATTEST_S": "300"}, "FUGAL_GATEWAY_SAYGM_APPROVED"),
        ({"FUGAL_GATEWAY_SAYGM_ATTEST_S": "10"}, "FUGAL_GATEWAY_SAYGM_ATTEST_S"),
        ({"FUGAL_GATEWAY_OPS_CONTROL_URL": "control:8191"}, "OPS_CONTROL_URL"),
        ({"FUGAL_GATEWAY_OPS_TOKEN_SHA256": "nothex"}, "FUGAL_GATEWAY_OPS_TOKEN_SHA256"),
        ({"FUGAL_GATEWAY_SEALED": "maybe"}, "FUGAL_GATEWAY_SEALED"),
    ],
)
def test_sealed_settings_are_refused_with_a_sentence(env, words):
    with pytest.raises(ConfigError, match=words):
        SealedConfig.from_env(env)


def test_env_command_lists_the_sealed_variables():
    out = Out()
    assert cli.main(["env"], {}, out) == 0
    for name in SEALED_ENV:
        assert name in out.text


# --------------------------------------------------------------------------- serve


def test_serve_takes_its_secrets_from_the_bundle(bundle_env, monkeypatch, no_env_keys):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    out = Out()
    env = dict(bundle_env)
    assert cli.main(["serve", "--check"], env, out) == 0, out.text
    assert f"sealed bundle: from {bundle_env['FUGAL_GATEWAY_SEALED_BUNDLE']}" in out.text
    assert "OpenRouter key from the sealed bundle: set" in out.text
    assert "suppliers: cheaper, host, openrouter" in out.text
    assert env["FUGAL_SUPABASE_SERVICE_KEY"] == SERVICE_KEY  # given to the readers
    assert "operator view /ops/v1 (token)" in out.text
    for secret in (SERVICE_KEY, W.OPENROUTER_KEY, W.RESELLER_KEY, OPS_TOKEN):
        assert secret not in out.text


def test_a_secret_also_in_the_environment_stops_the_start(bundle_env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    env = {**bundle_env, "FUGAL_SUPABASE_SERVICE_KEY": SERVICE_KEY}
    assert cli.main(["serve", "--check"], env, Out()) == 2
    err = capsys.readouterr().err
    assert "FUGAL_SUPABASE_SERVICE_KEY" in err and SERVICE_KEY not in err
    env = {**bundle_env, "FUGAL_GATEWAY_OPS_TOKEN_SHA256": "a" * 64}
    assert cli.main(["serve", "--check"], env, Out()) == 2
    assert "in one place" in capsys.readouterr().err


def test_without_a_pushed_bundle_serve_refuses(bundle_env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_router", lambda e: pytest.fail("loaded the router"))
    os.unlink(bundle_env["FUGAL_GATEWAY_SEALED_BUNDLE"])
    assert cli.main(["serve", "--check"], dict(bundle_env), Out()) == 2
    assert "push the secrets first" in capsys.readouterr().err


def test_sealed_serve_refuses_suppliers_the_baked_list_lacks(
    bundle_env, monkeypatch, capsys, no_env_keys
):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    monkeypatch.setattr(sealed_bundle, "memory_problem", lambda path: None)
    env = {**bundle_env, "FUGAL_GATEWAY_SEALED": "1"}
    # The shipped list (Venice, SayGM, OpenRouter) does not name the test's suppliers: the
    # bundle's keys for them are refused first.
    assert cli.main(["serve", "--check"], dict(env), Out()) == 2
    assert "baked supplier list" in capsys.readouterr().err


def test_sealed_serve_with_a_list_that_names_its_suppliers(
    bundle_env, monkeypatch, capsys, no_env_keys
):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    monkeypatch.setattr(sealed_bundle, "memory_problem", lambda path: None)
    listed = baked.parse(
        {
            "schema": baked.SCHEMA,
            "suppliers": [
                {"supplier_id": "openrouter", "hosts": ["openrouter.ai"], "attestation": "none"},
                {"supplier_id": "cheaper", "hosts": ["cheaper.test"], "attestation": "none"},
                {"supplier_id": "host", "hosts": ["host.test"], "attestation": "none"},
            ],
            "miners": {"allowed": False},
        }
    )
    monkeypatch.setattr(baked, "load", lambda: listed)
    out = Out()
    env = {**bundle_env, "FUGAL_GATEWAY_SEALED": "1"}
    assert cli.main(["serve", "--check"], dict(env), out) == 0, capsys.readouterr().err
    assert "sealed gateway: suppliers only from the baked list (cheaper, host, openrouter)" in (
        out.text
    )
    assert httpclient.supplier_egress() == {
        "openrouter": {"openrouter.ai"},
        "cheaper": {"cheaper.test"},
        "host": {"host.test"},
    }
    # A connection that moves to another host is refused at start.
    doc = json.loads(open(env["FUGAL_GATEWAY_SUPPLIERS"]).read())
    doc["suppliers"][1]["base_url"] = "https://host.elsewhere.test/v1"
    open(env["FUGAL_GATEWAY_SUPPLIERS"], "w").write(json.dumps(doc))
    assert cli.main(["serve", "--check"], dict(env), Out()) == 2
    assert "base_url host 'host.elsewhere.test'" in capsys.readouterr().err


def test_serve_with_the_sealed_parts_on(base_env, monkeypatch, tmp_path):
    # With the head reload on, serve loads through the fallback loader (last good head).
    monkeypatch.setattr(cli, "load_router", lambda e: pytest.fail("not the fallback loader"))
    monkeypatch.setattr(
        cli,
        "load_router_with_fallback",
        lambda e, p: (CorePicker(StubFugal(), compose_system=compose), None),
    )
    (tmp_path / "live").mkdir()
    (tmp_path / "logs").mkdir()
    env = {
        **base_env,
        "FUGAL_GATEWAY_SERVE_LIVE_DIR": str(tmp_path / "live"),
        "FUGAL_GATEWAY_OPS_TOKEN_SHA256": "b" * 64,
        "FUGAL_GATEWAY_OPS_LOG_DIR": str(tmp_path / "logs"),
        "FUGAL_GATEWAY_HEAD_RELOAD_S": "30",
        "FUGAL_HEAD_POINTER": str(tmp_path / "heads" / "current.json"),
    }
    out = Out()
    import logging

    before = list(logging.getLogger().handlers)
    try:
        assert cli.main(["serve", "--check"], env, out) == 0
    finally:
        for h in logging.getLogger().handlers:
            if h not in before:
                logging.getLogger().removeHandler(h)
                h.close()
    assert "sealed parts: serves /live; operator view /ops/v1 (token); head reload every 30 s" in (
        out.text
    )
    assert (tmp_path / "logs" / "gateway.log").exists()


@pytest.mark.parametrize(
    "change, words",
    [
        ({"FUGAL_HEAD_POINTER": ""}, "set FUGAL_HEAD_POINTER"),
        ({"FUGAL_CORE_HEAD": "/x/head.npz"}, "FUGAL_CORE_HEAD"),
        ({"FUGAL_MENU": "/x/menu.json"}, "FUGAL_MENU"),
    ],
)
def test_head_reload_refuses_a_router_set_up_another_way(
    base_env,
    monkeypatch,
    capsys,
    change,
    words,
):
    monkeypatch.setattr(cli, "load_router", lambda e: pytest.fail("loaded the router"))
    monkeypatch.setattr(
        cli, "load_router_with_fallback", lambda e, p: pytest.fail("loaded the router")
    )
    env = {
        **base_env,
        "FUGAL_GATEWAY_HEAD_RELOAD_S": "30",
        "FUGAL_HEAD_POINTER": "/heads/current.json",
        **change,
    }
    assert cli.main(["serve", "--check"], env, Out()) == 2
    assert words in capsys.readouterr().err


def test_head_reload_needs_a_router_that_can_swap(base_env, monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "load_router_with_fallback", lambda e, p: (W.PricedPicker(always=W.ENTRY), None)
    )
    env = {**base_env, "FUGAL_GATEWAY_HEAD_RELOAD_S": "30", "FUGAL_HEAD_POINTER": "/h/c.json"}
    assert cli.main(["serve", "--check"], env, Out()) == 2
    assert "replace its router" in capsys.readouterr().err


def test_nothing_sealed_is_built_by_default(base_env, monkeypatch):
    built = {}

    def spy(gw, *a, **k):
        built["sealed"] = cli.build_sealed_serving.__wrapped__(gw, *a, **k)
        return built["sealed"]

    spy.__wrapped__ = cli.build_sealed_serving
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    monkeypatch.setattr(cli, "build_sealed_serving", spy)
    assert cli.main(["serve", "--check"], dict(base_env), Out()) == 0
    assert built["sealed"] is None and httpclient.supplier_egress() is None
    assert sealed_bundle.active() is None


# --------------------------------------------------------------------------- control


def test_control_takes_its_secrets_from_the_bundle(bundle_env):
    out = Out()
    slim = {k: v for k, v in bundle_env.items() if k in cli.CONTROL_ENV}
    slim["FUGAL_GATEWAY_SEALED_BUNDLE"] = bundle_env["FUGAL_GATEWAY_SEALED_BUNDLE"]
    assert cli.main(["control", "--check"], slim, out) == 0
    assert (
        f"sealed bundle: from {bundle_env['FUGAL_GATEWAY_SEALED_BUNDLE']}" in out.text
        and SERVICE_KEY not in out.text
    )


def test_sealed_control_checks_the_suppliers_its_price_refresh_reads(
    bundle_env, monkeypatch, capsys
):
    monkeypatch.setattr(sealed_bundle, "memory_problem", lambda path: None)
    env = {**bundle_env, "FUGAL_GATEWAY_SEALED": "1"}
    doc = json.loads(open(env["FUGAL_GATEWAY_SEALED_BUNDLE"]).read())
    doc["supplier_keys"] = {"openrouter": W.OPENROUTER_KEY}
    open(env["FUGAL_GATEWAY_SEALED_BUNDLE"], "w").write(json.dumps(doc))
    assert cli.main(["control", "--check"], env, Out()) == 2
    assert "not on the baked supplier list" in capsys.readouterr().err


def test_the_ledger_key_comes_from_the_bundle_in_memory():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from fugal_gateway import control

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    miners = SimpleNamespace(ledger_key_file="")
    with pytest.raises(ConfigError, match="LEDGER_KEY_FILE"):
        control.build_signer(miners)
    sealed_bundle.install(
        sealed_bundle.validate(
            {"supabase_service_key": "service-key-0009", "operator_token": "o" * 40}
        ),
        {},
    )
    with pytest.raises(ConfigError, match="no ledger_signing_key"):
        control.build_signer(miners)
    sealed_bundle.install(
        sealed_bundle.validate(
            {
                "operator_token": "o" * 40,
                "supabase_service_key": "service-key-0009",
                "ledger_signing_key": pem,
            }
        ),
        {},
    )
    signer = control.build_signer(SimpleNamespace(ledger_key_file="/never/read.key"))
    assert signer.public_key == key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


def test_saygm_attestation_job_needs_its_status_file(base_env, tmp_path, capsys):
    approved = os.path.join(
        os.path.dirname(__file__), "../../deploy/saygm-attestation.production.json"
    )
    env = {
        **{k: v for k, v in base_env.items() if k in cli.CONTROL_ENV},
        "FUGAL_GATEWAY_SAYGM_ATTEST_S": "300",
        "FUGAL_GATEWAY_SAYGM_APPROVED": approved,
    }
    assert cli.main(["control", "--check"], env, Out()) == 2
    assert "FUGAL_GATEWAY_SUPPLIER_ATTESTATION" in capsys.readouterr().err


async def test_saygm_attestation_runs_as_a_control_job(base_env, tmp_path):
    approved = os.path.join(
        os.path.dirname(__file__), "../../deploy/saygm-attestation.production.json"
    )
    status = tmp_path / "saygm_attestation.json"
    cfg = GatewayConfig.from_env({**base_env, "FUGAL_GATEWAY_SUPPLIER_ATTESTATION": str(status)})
    scfg = SealedConfig.from_env(
        {"FUGAL_GATEWAY_SAYGM_ATTEST_S": "300", "FUGAL_GATEWAY_SAYGM_APPROVED": approved}
    )
    calls = []

    def unreachable(request):
        calls.append(request.url.host)
        raise httpx.ConnectError("no network in tests", request=request)

    client = httpx.AsyncClient(
        base_url="https://api.saygm.com", transport=httpx.MockTransport(unreachable)
    )
    try:
        job = cli.saygm_attest_job(
            cfg, scfg, blocks=object(), pccs_url="https://pccs.test", client=client
        )
        assert job.name == "saygm-attest" and job.interval_s == 300 and job.run_at_start
        with pytest.raises(cli.AttestationNotVerified):
            await job.run()
    finally:
        await client.aclose()
    assert calls == ["api.saygm.com"]  # one public GET; no key
    doc = json.loads(status.read_text())  # the file serve reads, as the timer wrote it
    assert (doc["host"], doc["last_ok"], doc["verified_at"]) == ("api.saygm.com", False, None)
    assert cli.saygm_attest_job(cfg, SealedConfig()) is None
