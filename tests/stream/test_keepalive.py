"""Supplier connections are reused (load test 2026-12-07: 1,509 new TLS connections for 1,503
calls). The cause: the relay closed each response as soon as [DONE] arrived, before the
body's last chunk marker was read, and httpcore cannot reuse a connection whose response was
not read to its end. Now the relay reads the rest (``Relay._drain``, bounded) after the
buyer has the end of the answer. A real local server, real httpx pools."""

from __future__ import annotations

import asyncio
import json

import pytest
import uvicorn

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import SupplierClass, UpstreamRequest
from fugal_gateway.stream import Relay
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec

MODEL = "org/model-test"
ROW = PriceRow(in_pico=1_000, out_pico=4_000)


def _sse(obj) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


@pytest.fixture
async def supplier_server():
    peers: list[tuple[str, int]] = []

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        peers.append(tuple(scope["client"]))
        while (await receive()).get("more_body"):
            pass
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        frames = [
            {"model": MODEL, "choices": [{"index": 0, "delta": {"content": "hi"}}]},
            {"model": MODEL, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"model": MODEL, "choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}},
        ]
        for f in frames:
            await send({"type": "http.response.body", "body": _sse(f), "more_body": True})
        await send({"type": "http.response.body", "body": b"data: [DONE]\n\n", "more_body": True})
        await asyncio.sleep(0.01)  # the chunk marker follows a moment later, as on a network
        await send({"type": "http.response.body", "body": b""})

    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.01)
    port = srv.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}/v1", peers
    srv.should_exit = True
    await task


@pytest.fixture
def supplier(supplier_server, monkeypatch):
    base_url, _ = supplier_server
    monkeypatch.setenv("KEEPALIVE_TEST_KEY", "sk-test-not-real")
    sup = OpenAICompatSupplier(
        supplier_id="keepalive",
        cls=SupplierClass.RESELLER,
        base_url=base_url,
        key_env="KEEPALIVE_TEST_KEY",
        routes=[RouteSpec(product_id=MODEL, upstream_model=MODEL, price=ROW)],
        max_retries=0,
    )
    yield sup


def _req() -> UpstreamRequest:
    return UpstreamRequest(
        model=MODEL, messages=[{"role": "user", "content": "hello"}], max_tokens=8, stream=True
    )


async def _calls(sup, n: int) -> None:
    """``n`` calls one after another, each started once the previous one's read-on is over:
    since review 7 the result comes first and the body's rest is read after it, so a call
    started at once would find that connection still busy and open another."""
    route = sup.routes()[0]
    for i in range(n):
        r = Relay(sup, route, _req(), request_id=f"r{i}")
        async for _ in r.deltas():
            pass
        res = await r.result()
        assert res.completed and res.error is None
        assert r._task is not None
        await asyncio.wait_for(asyncio.shield(r._task), 2.0)  # the read-on, then the pool


async def test_consecutive_calls_reuse_one_supplier_connection(supplier, supplier_server):
    _, peers = supplier_server
    try:
        await _calls(supplier, 5)
    finally:
        await supplier.aclose()
    assert len(peers) == 5 and len(set(peers)) == 1


async def test_without_reading_to_the_end_every_call_opened_a_new_connection(
    supplier, supplier_server, monkeypatch
):
    """The behaviour the load test measured, kept as the control of the test above."""

    async def no_drain(self, agen):
        return None

    monkeypatch.setattr(Relay, "_drain", no_drain)
    _, peers = supplier_server
    try:
        await _calls(supplier, 5)
    finally:
        await supplier.aclose()
    assert len(set(peers)) == 5
