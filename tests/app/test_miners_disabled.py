"""Miner supply is off unless it is switched on, and switched off the application is the
one that existed before miners: the same suppliers, the same jobs, the same ``/health``,
and no registry or snapshot file is opened, read or even looked at.

(The other half of that claim is the rest of this directory: the stage 1 application
tests run unchanged against the same code.)"""

import builtins
import io
import json
import os
import sqlite3

import httpx
import pytest

from fugal_gateway import cli
from fugal_gateway.app import build_app
from fugal_gateway.config import GATEWAY_ENV, MINER_ENV, GatewayConfig, MinerConfig
from tests.app.test_contract import OPERATOR_ONLY
from tests.fakes.supabase import ANON_KEY, BASE_URL, SERVICE_KEY, FakeSupabase
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .test_cli import Out, Upstreams


@pytest.fixture
def env(tmp_path):
    (tmp_path / "catalog.json").write_text(json.dumps(W.catalog_doc()))
    (tmp_path / "suppliers.json").write_text(json.dumps(W.SUPPLIERS_DOC))
    return {
        "FUGAL_GATEWAY_JOURNAL": str(tmp_path / "journal.sqlite"),
        "FUGAL_GATEWAY_CATALOG": str(tmp_path / "catalog.json"),
        "FUGAL_GATEWAY_SUPPLIERS": str(tmp_path / "suppliers.json"),
        "FUGAL_GATEWAY_RATE_LIMIT": "0",
        # (FUGAL_GATEWAY_DEFAULT_PRESET=direct, the stage 1 default, was set here; retired
        # 2026-12-14: every supplier serves a request whose key does not list suppliers.)
        "FUGAL_SUPABASE_URL": BASE_URL,
        "FUGAL_SUPABASE_ANON_KEY": ANON_KEY,
        "FUGAL_SUPABASE_SERVICE_KEY": SERVICE_KEY,
        "FUGAL_FREE_DAILY_REQS": "10",
        "FUGAL_FREE_DAILY_USD": "0.02",
        "FUGAL_PRICING_POLICY": "aggregator=market",  # serve needs the price cap
    }


@pytest.fixture
def miner_files(tmp_path):
    """A miner state directory full of files that would break anything that read them."""
    d = tmp_path / "miners"
    d.mkdir()
    for name in ("registry.sqlite", "registry_snapshot.json", "terms.json", "served_feedback.json"):
        (d / name).write_bytes(b"\x00 this is not what the file should hold \xff")
    (d / "finalizer").mkdir()
    return d


@pytest.fixture
def watched(monkeypatch, miner_files):
    """Every path handed to open, stat or sqlite3.connect while the test runs."""
    seen: list[str] = []

    def note(path):
        if isinstance(path, str | bytes | os.PathLike):
            seen.append(os.fsdecode(path))

    def wrap(module, name):
        real = getattr(module, name)

        def spy(path, *args, **kwargs):
            note(path)
            return real(path, *args, **kwargs)

        monkeypatch.setattr(module, name, spy)

    for module, name in (
        (builtins, "open"),
        (io, "open"),
        (os, "open"),
        (os, "stat"),
        (os, "lstat"),
        (os, "scandir"),
        (os, "listdir"),
        (sqlite3, "connect"),
    ):
        wrap(module, name)

    def touched() -> list[str]:
        return [p for p in seen if str(miner_files) in p]

    touched.seen = seen
    return touched


@pytest.fixture
def poisoned(monkeypatch):
    """Constructing any miner part is a test failure."""

    def refuse(what):
        def boom(*a, **kw):
            raise AssertionError(f"{what} was built with miner supply off")

        return boom

    from fugal_gateway import control
    from fugal_gateway.registry import api, snapshot, store
    from fugal_gateway.suppliers import miner_relay

    monkeypatch.setattr(miner_relay.MinerRelaySupplier, "__init__", refuse("the miner supplier"))
    monkeypatch.setattr(store.RegistryStore, "__init__", refuse("the registry store"))
    monkeypatch.setattr(api.Registry, "__init__", refuse("the registry"))
    monkeypatch.setattr(snapshot, "load_snapshot", refuse("the snapshot loader"))
    monkeypatch.setattr(control, "build_miner_control", refuse("the miner control"))
    monkeypatch.setattr(control, "connect_chain", refuse("the chain reader"))
    monkeypatch.setattr(cli, "build_miner_supplier", refuse("the miner supplier"))


def test_miner_supply_is_off_by_default():
    assert MinerConfig().enabled is False
    assert MinerConfig.from_env({}).enabled is False
    assert MinerConfig.from_env({"FUGAL_GATEWAY_MINERS": "0"}).enabled is False
    assert MinerConfig.from_env({"FUGAL_GATEWAY_MINERS": "1"}).enabled is True
    # The gateway's own configuration does not know the miner variables at all.
    assert not set(GATEWAY_ENV) & set(MINER_ENV)


@pytest.mark.parametrize("off", [{}, {"FUGAL_GATEWAY_MINERS": "0"}])
async def test_switched_off_the_gateway_is_the_stage_1_gateway_and_reads_no_miner_file(
    env, off, miner_files, watched, poisoned
):
    # The directory is even configured: switched off, it is still left alone.
    full = {**env, **off, "FUGAL_GATEWAY_MINERS_DIR": str(miner_files)}
    sb, ups = FakeSupabase(), Upstreams()
    sb.add_user(W.TOKEN, W.USER)
    sb.set_usage(W.USER, 1000, 0)
    sb.set_credit(W.USER, 5_000_000)  # a paying buyer: the one a miner could serve
    http = sb.client()
    config = GatewayConfig.from_env(full)
    gw = cli.build_gateway(
        config,
        full,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
        miners=MinerConfig.from_env(full),
    )
    ctx = cli.build_control(config, full, http=sb.client())
    try:
        assert gw.miners is None and ctx.miners is None
        assert sorted(gw.suppliers) == ["cheaper", "host", "openrouter"]
        # The key check is a free read of OpenRouter's key endpoint, not a miner job.
        assert [j.name for j in gw.jobs.jobs] == [
            "reconcile",
            "supplier-key-check",
            "exposure-unsettled",
        ]
        assert [j.name for j in ctx.jobs.jobs] == ["reconcile"]

        app = build_app(gw, run_jobs=False)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            auth = {"authorization": "Bearer " + W.TOKEN}
            named = await c.post("/v1/chat/completions", json=W.chat(model=W.MODEL), headers=auth)
            auto = await c.post("/v1/chat/completions", json=W.chat(), headers=auth)
            health = (await c.get("/health")).json()  # the operator view, from the box
        assert await gw.drain(5.0)
        assert named.json()["fugal"]["supplier"] == "cheaper"  # the cheapest, no list
        assert_same_shape(auto.json(), load_fixture("chat_nonstream"), "chat")
        # /health is the contract's, key for key: no miners block.
        assert "miners" not in health
        assert_same_shape(
            {
                **{k: v for k, v in health.items() if k not in OPERATOR_ONLY},
                "router": {},
                "budget": {},
                "journal": None,
            },
            {**load_fixture("health"), "budget": {}, "journal": None},
            "health",
        )
        await ctx.jobs.run_once("reconcile")
    finally:
        await gw.aclose()
        await ctx.aclose()
        await http.aclose()
    assert watched() == [], "a miner file was touched with miner supply off"
    # The watch itself works: it saw the files a gateway does read, however they are opened.
    for name in ("journal.sqlite", "catalog.json", "suppliers.json"):
        assert any(name in p for p in watched.seen), name
    # Nothing was written there either.
    assert sorted(p.name for p in miner_files.iterdir()) == [
        "finalizer",
        "registry.sqlite",
        "registry_snapshot.json",
        "served_feedback.json",
        "terms.json",
    ]


def test_the_commands_start_as_before_and_say_nothing_about_miners(env, monkeypatch, poisoned):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    serve, ctl = Out(), Out()
    assert (
        cli.main(["serve", "--check"], {**env, "OPENROUTER_API_KEY": W.OPENROUTER_KEY}, serve) == 0
    )
    assert cli.main(["control", "--check"], dict(env), ctl) == 0
    assert "miner" not in serve.text.lower() and "registry" not in ctl.text.lower()
    assert "jobs: reconcile\n" in ctl.text
