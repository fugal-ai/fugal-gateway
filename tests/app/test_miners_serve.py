"""The serving process with miner supply on: the miner supplier is one of the selector's
suppliers, marks faults on the selector's own health registry, shows in ``/health`` and
is closed on shutdown."""

import httpx
import pytest

from fugal_gateway.app import build_app
from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.registry.probes import ProbePlan
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier
from tests.app.test_contract import OPERATOR_ONLY
from tests.integration.world import MODEL, build_loop
from tests.shape import assert_same_shape, load_fixture


@pytest.fixture
async def loop(tmp_path):
    w = build_loop(tmp_path)
    yield w
    await w.aclose()


async def test_the_miner_supplier_is_wired_into_the_selector_and_shares_its_health(loop):
    gw = loop.gw
    supplier = gw.miners
    assert isinstance(supplier, MinerRelaySupplier) and supplier.cls is SupplierClass.MINER
    assert gw.suppliers["miner"] is supplier
    assert supplier in gw.selector._suppliers
    # One health registry: the one the selector reads is the one the supplier marks.
    assert supplier.health is gw.health and gw.selector._health is gw.health
    assert supplier.snapshot_path == loop.miners.snapshot_path
    # Above the control process's write interval, as the supplier's notes require.
    assert supplier.max_age_s == loop.miners.snapshot_max_age_s
    assert supplier.max_age_s >= 2 * loop.ctx.miners.registry.config.snapshot_interval_s
    assert isinstance(supplier.plan, ProbePlan)


async def test_a_relay_fault_takes_the_worker_out_of_selection_through_the_shared_health(loop):
    await loop.make_active()
    loop.paid()
    assert (await loop.ask(MODEL)).json()["fugal"]["supplier"] == "miner"
    (route,) = loop.gw.miners.routes()

    loop.relay.wrong_node_key = True  # the relay now answers 401 to the gateway
    attempts = 0
    while loop.gw.health.healthy(route.route_id):
        # Each failed attempt falls back to another supplier and marks the worker's route
        # (the supplier marks a worker fault, and the run marks the failed call).
        answer = await loop.ask(MODEL)
        assert answer.status_code == 200
        assert answer.json()["fugal"]["supplier"] == "openrouter"
        attempts += 1
        assert attempts <= 3  # HealthRegistry's failure threshold
    # The circuit is open: the selector no longer offers the miner at all.
    before = len(loop.relay.requests)
    assert (await loop.ask(MODEL)).json()["fugal"]["supplier"] == "openrouter"
    assert len(loop.relay.requests) == before
    # Each failed attempt is its own journal row, abandoned, with the miner on it.
    rows = [
        dict(r)
        for r in loop.ctx.journal.unassigned_miner_rows(include_abandoned=True)
        if r["state"] == "abandoned"
    ]
    assert len(rows) == attempts >= 1
    assert {(r["worker_id"], r["miner_hotkey"]) for r in rows} == {
        (route.worker_id, loop.miner.address)
    }


async def test_health_gains_a_miners_block_and_nothing_else_changes(loop):
    health = await loop.serve_health()
    block = health.pop("miners")
    assert block == {
        "snapshot": "missing",
        "detail": "there is no registry snapshot",
        "workers": 0,
        "routes": 0,
        "catalog_sha256": loop.gw.catalog.sha256,
    }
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
    await loop.make_active()
    block = (await loop.serve_health())["miners"]
    assert block["snapshot"] == "ok" and (block["workers"], block["routes"]) == (1, 1)
    assert block["age_s"] == 0 and block["written_at"] == loop.clock.t
    # Nothing a relay could be reached or impersonated with.
    text = str(block)
    assert loop.relay.node_secret not in text and "relay-1.test" not in text


async def test_with_no_snapshot_buyers_are_served_by_the_other_suppliers(loop):
    loop.paid()
    answer = await loop.ask(MODEL)
    assert answer.status_code == 200 and answer.json()["fugal"]["supplier"] == "openrouter"
    assert loop.relay.requests == []


async def test_the_miner_supplier_is_closed_on_shutdown(tmp_path, monkeypatch):
    closed = []
    real = MinerRelaySupplier.aclose

    async def aclose(self):
        closed.append(self.supplier_id)
        await real(self)

    monkeypatch.setattr(MinerRelaySupplier, "aclose", aclose)
    loop = build_loop(tmp_path)
    await loop.make_active()
    loop.paid()
    assert (await loop.ask(MODEL)).json()["fugal"]["supplier"] == "miner"
    assert loop.gw.miners._clients  # a connection pool to the relay is open
    # The ASGI lifespan is what a real server runs on SIGTERM.
    app = build_app(loop.gw, run_jobs=False)

    async def receive():
        return events.pop(0)

    sent = []

    async def send(message):
        sent.append(message["type"])

    events = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert closed == ["miner"] and loop.gw.miners._clients == {}
    await loop.ctx.aclose()
    for c in loop.clients:
        await c.aclose()


async def test_the_gateway_never_sends_a_buyer_credential_or_its_own_key_to_a_relay(loop):
    await loop.make_active()
    loop.paid()
    await loop.ask(MODEL)
    request = next(r for r in reversed(loop.relay.requests) if r.method == "POST")
    assert "authorization" not in request.headers and "x-api-key" not in request.headers
    assert request.headers["x-fugal-provider"] == "openai"
    assert isinstance(httpx.Headers(request.headers).get("x-fugal-request-id"), str)


async def test_a_stopped_relay_falls_back_in_the_same_request_and_leaves_selection(loop):
    """Walkthrough 2026-11-28: a stopped relay kept getting traffic for minutes. The
    request that finds it stopped is served by the next route (the connection was refused
    before a byte reached the buyer), and the next request does not try
    the relay again until its circuit's cooldown ends."""
    await loop.make_active()
    loop.paid()
    first = await loop.ask(MODEL)
    assert first.json()["fugal"]["supplier"] == "miner"
    loop.relay.down = True
    second = await loop.ask(MODEL)
    assert second.status_code == 200, second.text
    assert second.json()["fugal"]["supplier"] == "openrouter"
    health = await loop.serve_health(public=False)
    assert health["routes_out"]["open"] and all(
        r.startswith("miner:") for r in health["routes_out"]["open"]
    )
    posts = sum(1 for r in loop.relay.requests if r.method == "POST")
    third = await loop.ask(MODEL)
    assert third.json()["fugal"]["supplier"] == "openrouter"
    assert sum(1 for r in loop.relay.requests if r.method == "POST") == posts
