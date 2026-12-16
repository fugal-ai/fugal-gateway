from __future__ import annotations

import pathlib
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from fugal_gateway.catalog import Catalog, load_catalog
from fugal_gateway.registry import (
    MockAttestationVerifier,
    OfferPolicy,
    ProbeConfig,
    Registry,
    RegistryConfig,
    RegistryStore,
    Terms,
    registry_routes,
)
from tests.fakes.chain import FakeChain
from tests.fakes.relay import FakeRelay, FakeRelayNet, TestMiner

NETUID = 70
T0 = 1_800_000_000
TERMS = Terms.from_text("2026-11", "Example miner terms. Test text only.\n")
CATALOG_PATH = pathlib.Path(__file__).parents[2] / "data" / "catalog.example.json"
PRODUCT = "example/open-8b"  # retail 100000 in / 200000 out picodollars per token
N_FAIL, M_OK = 3, 2
INCREASE_DELAY = 3600


class Clock:
    def __init__(self, t: int = T0) -> None:
        self.t = t

    def __call__(self) -> float:
        return float(self.t)

    def advance(self, seconds: int) -> int:
        self.t += seconds
        return self.t


PUBLIC_ADDRESS = "93.184.215.14"  # a public address; nothing ever connects to it


class FakeResolver:
    """The registry's DNS resolver in tests: every name resolves to ``PUBLIC_ADDRESS``
    unless ``answers`` says otherwise. Nothing is looked up for real."""

    def __init__(self) -> None:
        self.answers: dict[str, list[str]] = {}
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append((host, port))
        answer = self.answers.get(host, [PUBLIC_ADDRESS])
        if not answer:
            raise OSError("name does not resolve")
        return list(answer)


@dataclass
class World:
    registry: Registry
    store: RegistryStore
    chain: FakeChain
    net: FakeRelayNet
    clock: Clock
    catalog: Catalog
    miner: TestMiner
    relay: FakeRelay
    snapshot_path: pathlib.Path
    responses: list[httpx.Response] = field(default_factory=list)
    resolver: FakeResolver = field(default_factory=FakeResolver)

    async def call(self, method: str, path: str, body: Any = None, **kw: Any) -> httpx.Response:
        app = Starlette(routes=registry_routes(self.registry))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as c:
            if body is not None and "content" not in kw:
                kw["json"] = body
            resp = await c.request(method, path, **kw)
        self.responses.append(resp)
        return resp

    def registration(self, relay: FakeRelay | None = None, *, ts: int | None = None) -> dict:
        relay = relay or self.relay
        return relay.registration(
            terms_version=self.registry.terms.version,
            timestamp=self.clock.t if ts is None else ts,
        )

    async def register(
        self,
        relay: FakeRelay | None = None,
        miner: TestMiner | None = None,
        *,
        ts: int | None = None,
        mutate=None,
    ) -> httpx.Response:
        self.clock.advance(1)
        body = self.registration(relay, ts=ts)
        if mutate is not None:
            mutate(body)
        return await self.call("POST", "/registry/v1/workers", (miner or self.miner).sign(body))

    def offer_body(self, provider: str, model: str, discount_bp: int, *, hotkey=None, ts=None):
        return {
            "schema": "fugal.inference.offer/1",
            "hotkey": hotkey or self.miner.address,
            "provider": provider,
            "model": model,
            "discount_bp": discount_bp,
            "timestamp": self.clock.t if ts is None else ts,
        }

    async def offer(
        self, discount_bp: int, *, provider="openai", model=PRODUCT, miner=None
    ) -> httpx.Response:
        self.clock.advance(1)
        miner = miner or self.miner
        body = self.offer_body(provider, model, discount_bp, hotkey=miner.address)
        return await self.call("POST", "/registry/v1/offers", miner.sign(body))

    async def withdraw(self, *, provider="openai", model=PRODUCT, miner=None) -> httpx.Response:
        self.clock.advance(1)
        miner = miner or self.miner
        body = {
            "schema": "fugal.inference.offer_withdrawal/1",
            "hotkey": miner.address,
            "provider": provider,
            "model": model,
            "timestamp": self.clock.t,
        }
        return await self.call(
            "DELETE", f"/registry/v1/offers/{provider}/{model}", miner.sign(body)
        )

    async def probes(self, rounds: int = 1) -> None:
        """Run ``rounds`` probe rounds, each far enough apart for every check to be due."""
        for _ in range(rounds):
            self.clock.advance(self.registry.prober.config.proving_interval_s)
            await self.registry.probe(self.clock.t)

    async def make_active(
        self, relay: FakeRelay | None = None, miner: TestMiner | None = None, *, discount_bp=1000
    ) -> str:
        """Register, offer the test product, and pass M checks. Returns the worker id."""
        resp = await self.register(relay, miner)
        assert resp.status_code == 200, resp.text
        offered = await self.offer(discount_bp, miner=miner)
        assert offered.status_code == 200, offered.text
        await self.probes(M_OK)
        return resp.json()["worker"]["worker_id"]

    def status(self, miner: TestMiner | None = None) -> dict:
        return self.registry.miner_status((miner or self.miner).address)

    def worker(self, miner: TestMiner | None = None, index: int = 0) -> dict:
        return self.status(miner)["workers"][index]

    def the_offer(self, miner: TestMiner | None = None, index: int = 0) -> dict:
        return self.status(miner)["offers"][index]


def build_world(
    tmp_path: pathlib.Path, *, verifier=None, config: dict | None = None, probe_plan=None
) -> World:
    clock = Clock()
    chain = FakeChain()
    miner = TestMiner(seed=1)
    chain.register(NETUID, miner.address, uid=11)
    relay = FakeRelay(hotkey=miner.address)
    net = FakeRelayNet(relay)
    store = RegistryStore(tmp_path / "registry.sqlite")
    catalog = load_catalog(CATALOG_PATH)
    snapshot_path = tmp_path / "registry_snapshot.json"
    cfg = {
        "netuid": NETUID,
        "allow_private_endpoints": False,
        "snapshot_path": str(snapshot_path),
        "attest_interval_s": 600,
        "attest_max_age_s": 1500,
        "chain_interval_s": 600,
        "chain_max_age_s": 1500,
    }
    cfg.update(config or {})
    resolver = FakeResolver()
    registry = Registry(
        store=store,
        chain=chain,
        verifier=verifier or MockAttestationVerifier(chain),
        terms=TERMS,
        catalog=catalog,
        http=net,
        config=RegistryConfig(**cfg),
        offer_policy=OfferPolicy(
            increase_delay_s=INCREASE_DELAY,
            # The catalog id the gateway sends for the test product at each test provider.
            upstream_models={(p, PRODUCT): PRODUCT for p in ("openai", "anthropic", "google")},
        ),
        probe_config=ProbeConfig(
            health_interval_s=10,
            proving_interval_s=10,
            capability_interval_s=100,
            fail_threshold=N_FAIL,
            restore_threshold=M_OK,
        ),
        clock=clock,
        resolver=resolver,
        probe_plan=probe_plan,
    )
    registry.invite(miner.address)
    return World(
        registry, store, chain, net, clock, catalog, miner, relay, snapshot_path, resolver=resolver
    )


@pytest.fixture
def world(tmp_path):
    w = build_world(tmp_path)
    yield w
    w.store.close()
