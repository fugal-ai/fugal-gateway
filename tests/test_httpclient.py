"""The connection-pool lock-up of the load test (2026-12-07) and the clients that cannot have it
(``fugal_gateway/httpclient.py``). A real local HTTP server, real httpx pools: the bug lives in
httpcore's pool, so a mock transport would not show it."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
import uvicorn

from fugal_gateway import httpclient
from fugal_gateway.httpclient import GuardedClient, wait_without_cancelling


async def _app(scope, receive, send):
    if scope["type"] != "http":
        return
    kind, _, delay = scope["path"].strip("/").partition("/")
    if kind == "slow":
        await asyncio.sleep(float(delay or 0))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    else:  # stream: headers and a first chunk at once, the rest after the delay
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"a", "more_body": True})
        await asyncio.sleep(float(delay or 0))
        await send({"type": "http.response.body", "body": b"b"})


@pytest.fixture
async def server():
    srv = uvicorn.Server(uvicorn.Config(_app, host="127.0.0.1", port=0, log_level="error"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.01)
    port = srv.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    srv.force_exit = True  # do not wait for a held stream's handler to end
    await task


def _limits(n: int) -> httpx.Limits:
    return httpx.Limits(max_connections=n, max_keepalive_connections=n)


async def _burst_cancelled_from_outside(client: httpx.AsyncClient, url: str, n: int) -> None:
    """``n`` calls on a contended pool, each cancelled from outside before it can finish:
    what ``asyncio.wait_for`` around a Supabase call did under load."""

    async def one():
        try:
            await asyncio.wait_for(client.get(url, timeout=30), 0.15)
        except (TimeoutError, httpx.HTTPError):
            pass

    await asyncio.gather(*(one() for _ in range(n)))


async def _fresh_calls(client: httpx.AsyncClient, base: str, n: int = 3) -> list:
    out = []
    for _ in range(n):
        try:
            r = await client.get(base + "/slow/0", timeout=httpx.Timeout(5, pool=1))
            out.append(r.status_code)
        except httpx.HTTPError as e:
            out.append(type(e).__name__)
    return out


async def test_the_pinned_httpx_loses_pool_slots_when_calls_are_cancelled_from_outside(server):
    """The bug itself, kept reproduced: if this starts passing after an httpx/httpcore
    upgrade, the upstream fixed it (the guards stay: they cost nothing)."""
    async with httpx.AsyncClient(limits=_limits(4), trust_env=False) as plain:
        await _burst_cancelled_from_outside(plain, server + "/slow/0.3", 24)
        await asyncio.sleep(0.5)  # every call that was let through has ended
        assert await _fresh_calls(plain, server) == ["PoolTimeout"] * 3


async def test_a_shielded_client_is_not_locked_by_callers_cancelled_from_outside(server):
    def factory():
        return httpx.AsyncClient(limits=_limits(4), trust_env=False)

    client = GuardedClient("test", factory, shield=True)
    try:
        await _burst_cancelled_from_outside(client, server + "/slow/0.3", 24)
        while client._tasks:  # the orphaned calls end by themselves
            await asyncio.sleep(0.05)
        assert await _fresh_calls(client, server) == [200, 200, 200]
        assert client.rebuilds == 0
    finally:
        await client.aclose()


async def test_a_cancelled_callers_streamed_response_is_closed_not_leaked(server):
    def factory():
        return httpx.AsyncClient(limits=_limits(2), trust_env=False)

    client = GuardedClient("test", factory, shield=True)
    try:

        async def opened_then_cancelled():
            req = client.build_request("GET", server + "/slow/0.2")
            await client.send(req, stream=True)  # the caller never reads or closes it

        for _ in range(4):
            task = asyncio.ensure_future(opened_then_cancelled())
            await asyncio.sleep(0.05)
            task.cancel()
        await asyncio.sleep(0.6)
        assert client.orphans_closed == 4
        assert await _fresh_calls(client, server) == [200, 200, 200]
    finally:
        await client.aclose()


async def _hold_every_connection(
    client: httpx.AsyncClient, base: str, n: int
) -> list[httpx.Response]:
    """A locked pool by construction (not by racing a burst against the leak): ``n`` streamed
    responses opened and never read, so all ``n`` connections stay taken."""
    held = []
    for _ in range(n):
        held.append(
            await client.send(client.build_request("GET", base + "/stream/60"), stream=True)
        )
    return held


async def test_a_locked_pool_is_rebuilt_and_serves_again(server, caplog):
    """Self-healing, for a lock-up nothing foresaw: a client whose calls all fail for want
    of a connection is rebuilt; /health says degraded and names it. The pool is locked by
    holding every connection (review 7: a burst cancelled from outside locked it only 5
    times in 6 under uvloop, so the test was racy)."""
    clock = [0.0]

    def factory():
        return httpx.AsyncClient(limits=_limits(4), trust_env=False)

    client = GuardedClient(
        "test-heal", factory, shield=False, heal_after_s=10.0, clock=lambda: clock[0]
    )
    held: list[httpx.Response] = []
    try:
        held = await _hold_every_connection(client, server, 4)
        assert await _fresh_calls(client, server, 1) == ["PoolTimeout"]
        assert client.troubled() and httpclient.degraded()
        clock[0] = 11.0  # a second failure, more than heal_after_s after the first
        with caplog.at_level(logging.ERROR, logger="fugal_gateway.http"):
            assert await _fresh_calls(client, server, 1) == ["PoolTimeout"]
        assert client.rebuilds == 1
        assert "rebuilt with a fresh pool" in caplog.text
        assert await _fresh_calls(client, server) == [200, 200, 200]
        assert httpclient.degraded()  # for a while after a rebuild
        assert any("test-heal" in p and "rebuilt" in p for p in httpclient.problems())
        assert httpclient.status()["test-heal"]["rebuilds"] == 1
        clock[0] = 11.0 + httpclient.DEGRADED_AFTER_REBUILD_S + 1
        assert not client.troubled()
    finally:
        for r in held:
            await r.aclose()
        await client.aclose()
    assert "test-heal" not in httpclient.status()


async def test_a_supplier_client_on_an_injected_transport_gets_a_fresh_pool_when_rebuilt(server):
    """Review 7, finding 2: the attested supplier client was built on ONE transport object,
    and the pool lives in the transport, so a rebuild wrapped the same locked pool. A caller
    that injects a transport now passes a factory: every rebuild gets a new one."""
    made: list[httpx.AsyncHTTPTransport] = []

    def transport() -> httpx.AsyncHTTPTransport:
        made.append(httpx.AsyncHTTPTransport(limits=_limits(4)))
        return made[-1]

    clock = [0.0]
    client = httpclient.supplier_client("test-injected", transport)
    client._clock = lambda: clock[0]
    held: list[httpx.Response] = []
    try:
        old_inner = client._inner
        held = await _hold_every_connection(client, server, 4)
        assert await _fresh_calls(client, server, 1) == ["PoolTimeout"]
        clock[0] = 11.0
        assert await _fresh_calls(client, server, 1) == ["PoolTimeout"]
        assert client.rebuilds == 1
        assert client._inner is not old_inner
        assert client._inner._transport is not old_inner._transport
        assert len(made) == 2
        assert await _fresh_calls(client, server) == [200, 200, 200]  # healed
    finally:
        for r in held:
            await r.aclose()
        await client.aclose()


async def test_retiring_a_replaced_client_never_closes_a_transport_the_live_one_uses(server):
    """Review 7, finding 2: an hour after a rebuild, the old client's close closed the
    transport it shared with the new one, cutting every answer streaming on the new one. A
    transport the live client still uses is never closed with the old client."""
    clock = [0.0]
    shared = httpx.AsyncHTTPTransport(limits=_limits(8))
    client = httpclient.supplier_client("test-shared", shared)
    client._clock = lambda: clock[0]
    client._retire_after_s = 0.3  # production: SUPPLIER_RETIRE_AFTER_S = 3600
    try:
        client._rebuild(0.0)  # as after any rebuild
        assert client.rebuilds == 1
        # A streamed answer on the NEW inner client, its body still arriving while the old
        # client is retired:
        async with client.stream("GET", server + "/stream/1.0") as resp:
            body = b"".join([chunk async for chunk in resp.aiter_bytes()])
        assert body == b"ab"
        assert not client._retired  # the old one was retired meanwhile
        assert (await client.get(server + "/slow/0")).status_code == 200
    finally:
        await client.aclose()


async def test_one_call_that_got_a_connection_resets_the_failure_count(server):
    clock = [0.0]

    def factory():
        return httpx.AsyncClient(limits=_limits(1), trust_env=False)

    client = GuardedClient("test-reset", factory, shield=True, clock=lambda: clock[0])
    try:
        client._pool_timeout(client._inner)
        assert client.troubled()
        assert await _fresh_calls(client, server, 1) == [200]
        clock[0] = 100.0
        client._pool_timeout(client._inner)  # a new run of failures starts here
        assert client.rebuilds == 0
    finally:
        await client.aclose()


async def test_every_wait_for_a_connection_is_bounded(server, monkeypatch):
    """A call never waits longer than POOL_TIMEOUT_S for a slot, whatever timeout its
    caller gave it."""
    monkeypatch.setattr(httpclient, "POOL_TIMEOUT_S", 0.3)

    def factory():
        return httpx.AsyncClient(limits=_limits(1), trust_env=False)

    client = GuardedClient("test-pool", factory, shield=True)
    try:
        holder = asyncio.ensure_future(client.get(server + "/slow/1.5", timeout=60))
        await asyncio.sleep(0.2)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with pytest.raises(httpx.PoolTimeout):
            await client.get(server + "/slow/0", timeout=60)
        assert loop.time() - t0 <= 1.0
        assert (await holder).status_code == 200
    finally:
        await client.aclose()


async def test_wait_without_cancelling_leaves_the_work_running():
    done = asyncio.Event()

    async def slow():
        await asyncio.sleep(0.2)
        done.set()
        return 7

    with pytest.raises(TimeoutError):
        await wait_without_cancelling(slow(), 0.01)
    await asyncio.wait_for(done.wait(), 2)  # it finished on its own
    assert await wait_without_cancelling(slow(), 2) == 7


def test_pool_sizes_follow_the_admission_cap():
    assert httpclient.supplier_limits(128).max_connections == 256
    assert httpclient.supplier_limits(300).max_connections == 600
    assert httpclient.shared_limits(128).max_connections == 160
    assert httpclient.shared_limits(10).max_connections == 100
    t = httpclient.with_pool_timeout(httpx.Timeout(60))
    assert t.pool == 5.0 and t.read == 60
