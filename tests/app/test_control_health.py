"""The control process's own listener, whatever is switched on: ``GET /health`` always,
the registry API only with miner supply on, the credit jobs beside the miner jobs, and the
buyer listener's Host rule in front of all of it."""

import asyncio
import json
import pathlib
import socket

import httpx
import pytest

from fugal_gateway import cli, control
from fugal_gateway.config import ConfigError, GatewayConfig
from fugal_gateway.handlers import credits as credit_wiring
from fugal_gateway.handlers.credits import JOB_GAMMA, JOB_GRANTS
from tests.fakes.chain import FakeChain
from tests.fakes.supabase import ANON_KEY, BASE_URL, SERVICE_KEY, FakeSupabase
from tests.integration.world import build_loop

from .test_cli import Out
from .test_credits_support import CUSTOMER, GAMMA, NETUID, SERVICE

NETWORK = "ws://chain.invalid:9944"


@pytest.fixture
def env(tmp_path):
    """What a control process with every feature off is given: no catalog, no miners."""
    return {
        "FUGAL_GATEWAY_JOURNAL": str(tmp_path / "journal.sqlite"),
        "FUGAL_GATEWAY_RECONCILE_S": "0.1",
        "FUGAL_SUPABASE_URL": BASE_URL,
        "FUGAL_SUPABASE_ANON_KEY": ANON_KEY,
        "FUGAL_SUPABASE_SERVICE_KEY": SERVICE_KEY,
    }


CREDIT_JOBS = {
    "FUGAL_SERVICE_HOTKEY": SERVICE.ss58,
    "FUGAL_GATEWAY_GAMMA_READER": "1",
    "FUGAL_GATEWAY_STAKE_GRANTS": "1",
    "FUGAL_STAKE_BUDGET_DAY_USD": "10",
    "FUGAL_GATEWAY_CHAIN_NETWORK": NETWORK,
}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def call(app, method: str, path: str, host: str = "127.0.0.1") -> httpx.Response:
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 40000))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as c:
        return await c.request(method, path)


class Connects:
    """Stands where ``control.connect_chain`` is: records each call, answers with a
    guarded reader over a fake chain."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.chain = FakeChain()

    def __call__(self, miners, blocks_per_epoch):
        self.calls.append((miners.chain_network, blocks_per_epoch))
        return control.GuardedChainReader(lambda: self.chain, pool=blocks_per_epoch is not None)


@pytest.fixture
def connects(monkeypatch):
    seam = Connects()
    monkeypatch.setattr(control, "connect_chain", seam)
    return seam


# ------------------------------------------------------------------ /health, always


async def test_with_everything_off_health_is_the_jobs_and_the_journal_and_nothing_else(env):
    sb = FakeSupabase()
    ctx = cli.build_control(GatewayConfig.from_env(env), env, http=sb.client())
    try:
        assert ctx.miners is None and ctx.credits is None and ctx.chain is None
        assert (ctx.listen_host, ctx.listen_port) == ("127.0.0.1", 8091)
        assert await ctx.jobs.run_once("reconcile")
        r = await call(ctx.app, "GET", "/health")
        assert r.status_code == 200
        health = r.json()
        assert set(health) == {"status", "jobs", "journal"}
        assert health["status"] == "ok" and set(health["jobs"]) == {"reconcile"}
        job = health["jobs"]["reconcile"]
        assert job["runs"] == 1 and job["last_error"] is None and job["last_run_at"] is not None
        assert health["journal"]["open"] == 0
        # No registry is mounted with miner supply off, and there is still no admin route.
        for path in ("/registry/v1/terms", "/registry/v1/workers", "/", "/admin"):
            for method in ("GET", "POST"):
                refused = await call(ctx.app, method, path)
                assert refused.status_code in (404, 405), (method, path)
                assert set(refused.json()["error"]) == {"message", "type"}
    finally:
        await ctx.aclose()


async def test_with_miner_supply_off_the_credit_jobs_report_in_health(env, connects):
    """The credit jobs' last run and last error, where an operator reads the miner jobs'.
    Their reader is built through ``control.connect_chain``, once, at the first read."""
    sb = FakeSupabase()
    sb.set_wallet_credit(CUSTOMER.ss58, 0)  # a known customer
    connects.chain.set_gamma_spent(NETUID, SERVICE.ss58, CUSTOMER.ss58, 3 * GAMMA)
    e = {**env, **CREDIT_JOBS}
    ctx = cli.build_control(GatewayConfig.from_env(e), e, http=sb.client())
    try:
        assert [j.name for j in ctx.jobs.jobs] == ["reconcile", JOB_GAMMA, JOB_GRANTS]
        assert ctx.miners is None and ctx.chain is None and connects.calls == []
        before = (await call(ctx.app, "GET", "/health")).json()
        assert set(before) == {"status", "jobs", "journal", "credits"}
        assert before["credits"] == {
            "chain": {"shared": False, "network": NETWORK, "connected": False},
            "gamma_reader": None,
            "stake_grants": {"done_day": None, "last": None},
        }
        assert before["jobs"][JOB_GAMMA]["last_run_at"] is None

        # One run fails (the chain is down for one read), the next credits.
        connects.chain.fail("gamma_spent")
        assert await ctx.jobs.run_once(JOB_GAMMA) is False
        failed = (await call(ctx.app, "GET", "/health")).json()
        assert failed["status"] == "degraded"
        assert failed["jobs"][JOB_GAMMA]["last_error"] == "CreditJobSkipped"
        assert failed["jobs"][JOB_GAMMA]["last_run_at"] is not None
        assert failed["credits"]["gamma_reader"]["skipped"] == "chain unavailable"

        assert await ctx.jobs.run_once(JOB_GAMMA) and await ctx.jobs.run_once(JOB_GRANTS)
        after = (await call(ctx.app, "GET", "/health")).json()
        assert after["status"] == "ok"
        for name in (JOB_GAMMA, JOB_GRANTS):
            assert after["jobs"][name]["last_error"] is None
            assert after["jobs"][name]["last_run_age_s"] is not None
        assert after["credits"]["chain"]["connected"] is True
        gamma = after["credits"]["gamma_reader"]
        assert (gamma["customers_read"], gamma["credited"], gamma["credited_micro"]) == (
            1,
            1,
            3_000_000,
        )
        assert gamma["block"] == connects.chain.finalized_head().block
        grants = after["credits"]["stake_grants"]
        assert grants["done_day"] == sb.today.isoformat() and grants["last"]["granted"] == 0
        assert sb.wallet_balance(CUSTOMER.ss58) == 3_000_000
        # Both jobs read through ONE reader, built by the one function, with no epoch
        # length (this process has no epoch clock).
        assert connects.calls == [(NETWORK, None)]
        assert ctx.credits.gamma.reader.chain is ctx.credits.grants.chain
        # Every field of the block is explained in the operations guide.
        guide = (pathlib.Path(__file__).parents[2] / "docs" / "CREDITS_OPERATIONS.md").read_text()

        def keys(node):
            for key, value in node.items() if isinstance(node, dict) else ():
                yield key
                yield from keys(value)

        for key in ("credits", *keys(after["credits"])):
            assert f"`{key}`" in guide or f".{key}`" in guide or f".{key}." in guide, key
        # Nothing that identifies a customer, and no key, in the answer.
        text = json.dumps(after)
        assert CUSTOMER.ss58 not in text and SERVICE.ss58 not in text and SERVICE_KEY not in text
    finally:
        await ctx.aclose()


async def test_a_reader_that_cannot_connect_is_a_failed_run_not_a_failed_start(env, monkeypatch):
    """The chain down when the control process starts: the reconciler still runs, each
    credit job reports the failure, and nothing is credited."""

    def down(miners, blocks_per_epoch):
        raise ConfigError("cannot read the chain at FUGAL_GATEWAY_CHAIN_NETWORK")

    monkeypatch.setattr(control, "connect_chain", down)
    sb = FakeSupabase()
    sb.set_wallet_credit(CUSTOMER.ss58, 0)
    e = {**env, **CREDIT_JOBS}
    ctx = cli.build_control(GatewayConfig.from_env(e), e, http=sb.client())
    try:
        assert await ctx.jobs.run_once("reconcile")
        assert await ctx.jobs.run_once(JOB_GAMMA) is False
        health = (await call(ctx.app, "GET", "/health")).json()
        assert health["status"] == "degraded"
        assert health["jobs"][JOB_GAMMA]["last_error"] == "CreditJobSkipped"
        assert health["jobs"]["reconcile"]["last_error"] is None
        assert health["credits"]["chain"]["connected"] is False
        assert sb.wallet_balance(CUSTOMER.ss58) == 0
    finally:
        await ctx.aclose()


# ------------------------------------------------------------------ the Host rule


async def test_the_host_rule_is_the_buyer_listeners(env):
    """On a loopback bind the Host header must name loopback or an allowed host; a bind
    to another address has no check. ``wire.middleware.browser_defences`` on both."""
    sb = FakeSupabase()
    ctx = cli.build_control(GatewayConfig.from_env(env), env, http=sb.client())
    try:
        guarded = control.guard_hosts(ctx.app, "127.0.0.1")
        for host in ("127.0.0.1", "localhost", "127.0.0.1:8091", "[::1]:8091"):
            assert (await call(guarded, "GET", "/health", host)).status_code == 200, host
        refused = await call(guarded, "GET", "/health", "rebind.example")
        assert refused.status_code == 403
        assert refused.json()["error"]["type"] == "permission_error"
        assert "status" not in refused.json()  # nothing of /health in the refusal
        allowed = control.guard_hosts(ctx.app, "127.0.0.1", ["gw.example"])
        assert (await call(allowed, "GET", "/health", "gw.example")).status_code == 200
        assert (await call(allowed, "GET", "/health", "other.example")).status_code == 403
        public = control.guard_hosts(ctx.app, "0.0.0.0")
        assert (await call(public, "GET", "/health", "anything.example")).status_code == 200
        # No origin is allowed to script this listener.
        preflight = httpx.ASGITransport(app=guarded, client=("127.0.0.1", 40000))
        async with httpx.AsyncClient(transport=preflight, base_url="http://127.0.0.1") as c:
            r = await c.options("/health", headers={"origin": "https://fugalai.com"})
        assert r.status_code == 403
    finally:
        await ctx.aclose()


async def test_the_registry_api_is_behind_the_same_rule_when_it_is_listening(tmp_path):
    loop = build_loop(tmp_path, env={"FUGAL_GATEWAY_ALLOW_HOSTS": "registry.example"})
    try:
        listener = control.ControlListener(
            loop.ctx.app,
            loop.ctx.listen_host,
            loop.ctx.listen_port,
            allow_hosts=loop.ctx.config.allow_hosts,
        )
        ok = await call(listener.app, "GET", "/registry/v1/terms", "registry.example")
        assert ok.status_code == 200 and ok.json()["version"] == "2026-11"
        assert (await call(listener.app, "GET", "/registry/v1/terms")).status_code == 200
        refused = await call(listener.app, "GET", "/registry/v1/terms", "rebind.example")
        assert refused.status_code == 403
        assert (await call(listener.app, "GET", "/health", "rebind.example")).status_code == 403
    finally:
        await loop.aclose()


# ------------------------------------------------------------------ the listener


async def test_run_control_serves_health_on_the_control_port_with_miner_supply_off(env):
    """A real socket: loopback, an ephemeral port, this process only."""
    port = free_port()
    e = {**env, "FUGAL_GATEWAY_REGISTRY_PORT": str(port), "FUGAL_GATEWAY_ALLOW_HOSTS": "box.test"}
    sb = FakeSupabase()
    ctx = cli.build_control(GatewayConfig.from_env(e), e, http=sb.client())
    stop = asyncio.Event()
    task = asyncio.create_task(cli.run_control(ctx, stop, listen=True))
    try:
        for _ in range(300):
            await asyncio.sleep(0.01)
            if ctx.listener is not None and getattr(ctx.listener._server, "started", False):
                break
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
            for _ in range(100):
                health = (await c.get("/health")).json()
                if health["jobs"]["reconcile"]["runs"] >= 1:
                    break
                await asyncio.sleep(0.02)
            assert health["status"] == "ok" and set(health) == {"status", "jobs", "journal"}
            assert (await c.get("/registry/v1/terms")).status_code == 404
            assert (await c.get("/health", headers={"host": "box.test"})).status_code == 200
            rebound = await c.get("/health", headers={"host": "rebind.example"})
            assert rebound.status_code == 403 and "jobs" not in rebound.json()

        taken = control.ControlListener(ctx.app, "127.0.0.1", port, what="the control /health")
        with pytest.raises(ConfigError, match="cannot bind the control /health to 127.0.0.1"):
            await taken.start(asyncio.Event())
    finally:
        stop.set()
        await asyncio.wait_for(task, 10.0)
    with pytest.raises(httpx.TransportError):
        async with httpx.AsyncClient(trust_env=False) as c:
            await c.get(f"http://127.0.0.1:{port}/health")


async def test_code_that_drives_the_jobs_directly_opens_no_socket(env):
    """``run_control`` without ``listen`` and with miner supply off: the jobs, no
    listener. (Only the command binds the control port; see the next test.)"""
    sb = FakeSupabase()
    ctx = cli.build_control(GatewayConfig.from_env(env), env, http=sb.client())
    stop = asyncio.Event()
    task = asyncio.create_task(cli.run_control(ctx, stop))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if ctx.jobs.state["reconcile"].runs:
            break
    stop.set()
    await asyncio.wait_for(task, 5.0)
    assert ctx.listener is None and ctx.jobs.state["reconcile"].runs >= 1


def test_the_command_always_listens_and_says_where(env, monkeypatch):
    seen = {}

    async def fake_run(ctx, stop=None, *, listen=None):
        seen.update(listen=listen, app=ctx.app, port=ctx.listen_port)
        await ctx.aclose()

    monkeypatch.setattr(cli, "run_control", fake_run)
    out = Out()
    assert cli.main(["control"], dict(env), out) == 0
    assert seen["listen"] is True and seen["app"] is not None and seen["port"] == 8091
    assert "control /health on http://127.0.0.1:8091" in out.text
    assert "not loopback" not in out.text

    out = Out()
    wide = {**env, "FUGAL_GATEWAY_REGISTRY_HOST": "0.0.0.0", "FUGAL_GATEWAY_REGISTRY_PORT": "9000"}
    assert cli.main(["control", "--check"], wide, out) == 0
    assert "control /health on http://0.0.0.0:9000" in out.text
    assert "bound to 0.0.0.0, not loopback" in out.text and "Host check is off" in out.text


def test_the_control_port_must_not_be_the_buyer_port_whatever_is_on(env, capsys):
    clash = {**env, "FUGAL_GATEWAY_PORT": "8091"}
    assert cli.main(["control", "--check"], clash, Out()) == 2
    assert "needs a listener of its own" in capsys.readouterr().err
    assert (
        cli.main(["control", "--check"], {**clash, "FUGAL_GATEWAY_REGISTRY_PORT": "8092"}, Out())
        == 0
    )


def test_control_health_blocks_only_exist_for_what_is_on():
    class Ctx:
        credits = None

    assert credit_wiring.control_health(Ctx()) == {}
