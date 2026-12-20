"""The whole gateway-side miner loop, in one process, from fakes.

Two "processes" share one journal file and one miner state directory, exactly as the real
ones do: the serving gateway (``cli.build_gateway`` + ``app.build_app``) and the control
process (``cli.build_control``), each with its own journal connection. Around them: a fake
relay with a fake provider behind it, a fake chain, a fake Supabase, a fake router. The
operator's steps go through the real ``fugal-gateway miners`` subcommands; the miner's go
through the registry's HTTP API with signed bodies. Nothing leaves the process and nothing
here is a real key, hotkey, price or user.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from fugal_gateway import cli, control
from fugal_gateway.app import Gateway, build_app
from fugal_gateway.config import GatewayConfig, MinerConfig
from fugal_gateway.finalizer import FakeEpochClock
from tests.app import world as W
from tests.fakes.chain import FakeChain
from tests.fakes.relay import FakeRelay, FakeRelayNet, TestMiner
from tests.fakes.supabase import ANON_KEY, BASE_URL, SERVICE_KEY, FakeSupabase
from tests.finalizer.helpers import POOL, TEST_SEED
from tests.registry.conftest import Clock, FakeResolver
from tests.registry.status_auth import status_headers
from tests.suppliers.test_miner_relay_helpers import Net

NETUID = 70
BLOCKS_PER_EPOCH = 360
START_BLOCK = 1000  # inside epoch 2 (blocks 720 to 1079)
TERMS_VERSION = "2026-11"
TERMS_TEXT = "Example miner terms. Integration test text only.\n"
MODEL = W.MODEL  # the named model the miner offers and the buyer asks for
PROVIDER = "openai"
DISCOUNT_BP = 2000
PROBE_ROUNDS = 3  # ProbeConfig.restore_threshold: checks in a row before a worker serves


class Out:
    def __init__(self) -> None:
        self.text = ""

    def write(self, s: str) -> None:
        self.text += s


class Upstreams:
    """One transport for the non-miner suppliers the gateway builds, by host."""

    def __init__(self) -> None:
        self.by_host = {
            "openrouter.ai": W.answering(cost_text="0.000412"),
            "cheaper.test": W.answering(cost_text=None),
            "host.test": W.answering(cost_text=None),
        }

    async def handler(self, request: httpx.Request) -> httpx.Response:
        return await self.by_host[request.url.host].handler(request)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


@dataclass
class Loop:
    """Everything the integration tests touch."""

    tmp: Path
    env: dict[str, str]
    config: GatewayConfig
    miners: MinerConfig
    clock: Clock
    chain: FakeChain
    sb: FakeSupabase
    upstreams: Upstreams
    miner: TestMiner
    relay: FakeRelay
    relay_net: FakeRelayNet  # how the control process reaches relays
    serve_net: Net  # how the serving process reaches relays
    gw: Gateway
    app: Any
    ctx: cli.ControlContext
    clients: list[httpx.AsyncClient] = field(default_factory=list)

    # ---- the operator (the real subcommands)

    def cli(self, *argv: str) -> tuple[int, str]:
        out = Out()
        return cli.main(list(argv), dict(self.env), out), out.text

    # ---- the miner (signed bodies through the registry API)

    async def registry_call(self, method: str, path: str, body: Any = None) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.ctx.miners.app, client=("203.0.113.9", 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://registry.test") as c:
            return await c.request(method, path, json=body)

    async def register(
        self, relay: FakeRelay | None = None, miner: TestMiner | None = None
    ) -> httpx.Response:
        relay, miner = relay or self.relay, miner or self.miner
        self.clock.advance(1)
        body = relay.registration(terms_version=TERMS_VERSION, timestamp=self.clock.t)
        return await self.registry_call("POST", "/registry/v1/workers", miner.sign(body))

    async def offer(
        self, discount_bp: int = DISCOUNT_BP, miner: TestMiner | None = None, model: str = MODEL
    ) -> httpx.Response:
        miner = miner or self.miner
        self.clock.advance(1)
        body = {
            "schema": "fugal.inference.offer/1",
            "hotkey": miner.address,
            "provider": PROVIDER,
            "model": model,
            "discount_bp": discount_bp,
            "timestamp": self.clock.t,
        }
        return await self.registry_call("POST", "/registry/v1/offers", miner.sign(body))

    async def status(self, miner: TestMiner | None = None) -> dict[str, Any]:
        """The miner's detailed status view: a GET signed by its hotkey."""
        miner = miner or self.miner
        headers = status_headers(miner, timestamp=int(self.clock.t))
        transport = httpx.ASGITransport(app=self.ctx.miners.app, client=("203.0.113.9", 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://registry.test") as c:
            r = await c.get(f"/registry/v1/miners/{miner.address}", headers=headers)
        assert r.status_code == 200, r.text
        return r.json()

    # ---- the control process's jobs, one pass at a time

    async def job(self, name: str) -> bool:
        return await self.ctx.jobs.run_once(name)

    async def probes(self, rounds: int = PROBE_ROUNDS) -> None:
        for _ in range(rounds):
            self.clock.advance(self.miners.probe_proving_s)
            assert await self.job(control.JOB_PROBE)

    async def snapshot(self) -> None:
        self.clock.advance(1)
        assert await self.job(control.JOB_SNAPSHOT)

    async def make_active(self, discount_bp: int = DISCOUNT_BP) -> str:
        """Invite (CLI), register and offer (signed API), pass the checks, write the
        snapshot. Returns the worker id."""
        code, _ = self.cli("miners", "invite", self.miner.address)
        assert code == 0
        registered = await self.register()
        assert registered.status_code == 200, registered.text
        offered = await self.offer(discount_bp)
        assert offered.status_code == 200, offered.text
        await self.probes()
        await self.snapshot()
        return registered.json()["worker"]["worker_id"]

    async def control_health(self) -> dict[str, Any]:
        r = await self.registry_call("GET", "/health")
        assert r.status_code == 200, r.text
        return r.json()

    # ---- the buyer (the real app)

    def paid(self, user: str = W.USER, credit_micro: int = 5_000_000) -> None:
        self.sb.set_usage(user, 1000, 0)
        self.sb.set_credit(user, credit_micro)

    async def ask(self, model: str = MODEL, headers: Mapping[str, str] | None = None):
        transport = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.post(
                "/v1/chat/completions",
                # A named model gets an explicit budget: these tests pin the miner bounds at
                # 4096 output tokens (the named default until 2026-12-13, now the model's
                # whole ceiling). A router request keeps sending none.
                json=W.chat(model=model)
                if model == "fugal/auto"
                else W.chat(model=model, max_tokens=4096),
                headers={"authorization": "Bearer " + W.TOKEN, **(headers or {})},
            )
        assert await self.gw.drain(10.0)
        return r

    async def serve_health(self, *, public: bool = False) -> dict[str, Any]:
        """The serving process's /health: asked from the box itself (the operator view, the
        default: since 2026-12-05 the public answer carries only status, router, limits and
        served), or through the proxy (``public``)."""
        transport = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 50000))
        headers = {"x-forwarded-for": "203.0.113.9"} if public else {}
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            return (await c.get("/health", headers=headers)).json()

    def relay_calls(self) -> int:
        """Requests the relay forwarded to its provider (probes included)."""
        return len(self.relay.forwarded)

    def row(self, request_id: str) -> dict[str, Any]:
        row = self.gw.journal.get(request_id)
        assert row is not None
        return dict(row)

    async def aclose(self) -> None:
        await self.gw.drain(5.0)
        await self.gw.aclose()
        await self.ctx.aclose()
        for c in self.clients:
            await c.aclose()


UPSTREAMS_DOC = {
    "schema": "fugal.inference.upstreams/1",
    "upstreams": [
        {
            "provider": "openai",
            "class": "maker",
            "host": "api.openai.com",
            "paths": ["/v1/chat/completions", "/v1/models"],
            "auth": "bearer",
            "wire": "openai",
        }
    ],
}


def write_files(tmp: Path) -> dict[str, str]:
    """The files a deployment has, and the environment that names them."""
    (tmp / "catalog.json").write_text(json.dumps(W.catalog_doc()))
    (tmp / "suppliers.json").write_text(json.dumps(W.SUPPLIERS_DOC))
    (tmp / "miners").mkdir()
    (tmp / "ledger").mkdir()
    (tmp / "terms.txt").write_text(TERMS_TEXT)
    # The approved relay upstream list: the fake relay's one provider is a maker, so its
    # routes are "direct" (a provider missing from this list would be judged a reseller).
    (tmp / "upstreams.json").write_text(json.dumps(UPSTREAMS_DOC))
    key = tmp / "ledger.key"
    key.write_bytes(TEST_SEED)
    key.chmod(0o600)
    return {
        "FUGAL_GATEWAY_JOURNAL": str(tmp / "journal.sqlite"),
        "FUGAL_GATEWAY_CATALOG": str(tmp / "catalog.json"),
        "FUGAL_GATEWAY_SUPPLIERS": str(tmp / "suppliers.json"),
        "FUGAL_GATEWAY_RATE_LIMIT": "0",
        "FUGAL_GATEWAY_RECONCILE_S": "0.1",
        "FUGAL_GATEWAY_RECONCILE_IN_SERVE": "0",
        "FUGAL_SUPABASE_URL": BASE_URL,
        "FUGAL_SUPABASE_ANON_KEY": ANON_KEY,
        "FUGAL_SUPABASE_SERVICE_KEY": SERVICE_KEY,
        "FUGAL_FREE_DAILY_REQS": "10",
        "FUGAL_FREE_DAILY_USD": "0.02",
        "FUGAL_PRICING_POLICY": "aggregator=market",  # serve needs the price cap
        "FUGAL_GATEWAY_MINERS": "1",
        "FUGAL_GATEWAY_MINERS_DIR": str(tmp / "miners"),
        "FUGAL_GATEWAY_MINERS_SNAPSHOT_S": "1",
        "FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S": "30",
        "FUGAL_GATEWAY_MINERS_FEEDBACK_S": "0.05",
        "FUGAL_GATEWAY_REGISTRY_TICK_S": "0.05",
        "FUGAL_GATEWAY_ATTESTATION": "mock",
        "FUGAL_GATEWAY_CHAIN": "fake",
        "FUGAL_GATEWAY_PROBE_HEALTH_S": "5",
        "FUGAL_GATEWAY_PROBE_PROVING_S": "5",
        "FUGAL_GATEWAY_PROBE_CAPABILITY_S": "50",
        "FUGAL_GATEWAY_LEDGER_KEY_FILE": str(key),
        "FUGAL_GATEWAY_LEDGER_DIR": str(tmp / "ledger"),
        "FUGAL_GATEWAY_FINALIZER_S": "0.05",
        "FUGAL_GATEWAY_RELAY_UPSTREAMS": str(tmp / "upstreams.json"),
    }


def build_loop(
    tmp: Path,
    *,
    chain: FakeChain | None = None,
    env: Mapping[str, str] | None = None,
    relay: FakeRelay | None = None,
    picker: Any = None,
) -> Loop:
    full = {**write_files(tmp), **(env or {})}
    out = Out()
    assert (
        cli.main(
            ["miners", "terms", "--version", TERMS_VERSION, "--file", str(tmp / "terms.txt")],
            dict(full),
            out,
        )
        == 0
    ), out.text

    clock = Clock()
    chain = chain or FakeChain(head=START_BLOCK)
    chain.set_pool_inputs(NETUID, 1, POOL, block=0)
    miner = TestMiner(seed=1)
    chain.register(NETUID, miner.address, uid=11)
    relay = relay or FakeRelay(hotkey=miner.address)
    relay_net, serve_net = FakeRelayNet(relay), Net(relay)

    sb = FakeSupabase()
    sb.add_user(W.TOKEN, W.USER)
    upstreams = Upstreams()
    config = GatewayConfig.from_env(full)
    miners = MinerConfig.from_env(full)
    serve_http, control_http = sb.client(), sb.client()

    ctx = cli.build_control(
        config,
        full,
        http=control_http,
        miners=miners,
        seams=control.Seams(
            chain=chain,
            epoch_clock=FakeEpochClock(BLOCKS_PER_EPOCH),
            relay_http=relay_net,
            resolver=FakeResolver(),
            clock=clock,
        ),
    )
    gw = cli.build_gateway(
        config,
        full,
        picker=picker or W.PricedPicker(always=W.ENTRY),
        http=serve_http,
        supplier_transport=upstreams.transport(),
        miners=miners,
        relay_seams=cli.RelaySeams(transport_factory=serve_net.factory, clock=clock),
    )
    # Written for the Direct-only default (before presets): the world's buyer leaves the
    # reseller out, now by its supplier list (tests/app/world.py ``WithoutReseller``).
    gw.authenticator = W.WithoutReseller(gw.authenticator, gw.suppliers)
    return Loop(
        tmp=tmp,
        env=full,
        config=config,
        miners=miners,
        clock=clock,
        chain=chain,
        sb=sb,
        upstreams=upstreams,
        miner=miner,
        relay=relay,
        relay_net=relay_net,
        serve_net=serve_net,
        gw=gw,
        app=build_app(gw, run_jobs=False),
        ctx=ctx,
        clients=[serve_http],
    )
