"""/health during the load test's lock-up (2026-12-07): it took 10 s and still said ok. Now
it answers at once whatever the HTTP pools are doing, and says degraded while one of them
is failing for want of connections or was just rebuilt (``fugal_gateway/httpclient.py``)."""

from __future__ import annotations

import asyncio
import time

import httpx

from fugal_gateway.contracts.types import PrincipalKind
from fugal_gateway.httpclient import GuardedClient


async def _health(app, peer: str) -> tuple[httpx.Response, float]:
    transport = httpx.ASGITransport(app=app, client=(peer, 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        t0 = time.monotonic()
        r = await c.get("/health")
        return r, time.monotonic() - t0


def _hang_budget(world, monkeypatch) -> list[str]:
    view = world.gw.billing.for_kind(PrincipalKind.SUPABASE)
    calls: list[str] = []

    async def hangs():
        calls.append("budget")
        await asyncio.sleep(30)

    monkeypatch.setattr(view, "budget_health", hangs)
    return calls


async def test_public_health_reads_nothing_over_the_network_and_answers_at_once(world, monkeypatch):
    calls = _hang_budget(world, monkeypatch)
    r, took = await _health(world.app, "203.0.113.9")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert took < 0.5 and calls == []


async def test_operator_health_waits_a_bounded_time_for_the_budget_reads(world, monkeypatch):
    calls = _hang_budget(world, monkeypatch)
    r, took = await _health(world.app, "127.0.0.1")
    assert r.status_code == 200 and calls == ["budget"]
    assert took < 1.5
    assert r.json()["budget"]["openrouter_balance_usd"] is None


async def test_health_says_degraded_while_a_pool_is_failing_and_after_a_rebuild(world):
    clock = [0.0]
    client = GuardedClient(
        "supabase-test", lambda: httpx.AsyncClient(), shield=True, clock=lambda: clock[0]
    )
    try:
        r, _ = await _health(world.app, "203.0.113.9")
        assert r.json()["status"] == "ok"

        client._pool_timeout(client._inner)  # calls find no free connection
        r, took = await _health(world.app, "203.0.113.9")
        assert r.json()["status"] == "degraded" and took < 0.5
        op, _ = await _health(world.app, "127.0.0.1")
        body = op.json()
        assert body["status"] == "degraded"
        assert body["http_clients"]["supabase-test"]["failing_in_a_row"] == 1
        assert any("supabase-test" in p and "no free connection" in p for p in body["problems"])

        clock[0] = 11.0
        client._pool_timeout(client._inner)  # 11 s of nothing but pool timeouts: rebuilt
        assert client.rebuilds == 1
        op, _ = await _health(world.app, "127.0.0.1")
        assert op.json()["status"] == "degraded"
        assert any("rebuilt 1 time" in p for p in op.json()["problems"])
    finally:
        await client.aclose()
    r, _ = await _health(world.app, "203.0.113.9")
    assert r.json()["status"] == "ok"
