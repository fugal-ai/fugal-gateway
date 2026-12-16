"""The read-on after a supplier's end marker (review 7, findings 3, 4 and 8).

The relay reads the rest of a complete answer's response body (at most ``DRAIN_S``, 64 KiB)
so the connection is reused. It did that BEFORE delivering the result, so every answer from
a supplier that keeps its body open after ``[DONE]`` ended up to 0.5 s late, holding its
running slot and admission ticket meanwhile (3), and a cancellation in that window skipped
the accounts of a complete answer (4). Now the result is delivered first (the buyer's end,
``on_result``: settlement, the slot, the ticket), then the body is read on and closed; nothing
that happens during the read-on can touch the result. And nothing after the end marker is
parsed (8). A real local server and real httpx pools."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
import uvicorn

from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import SupplierClass, UpstreamRequest
from fugal_gateway.stream import Relay
from fugal_gateway.stream.relay import DRAIN_S
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec

MODEL = "org/model-test"
ROW = PriceRow(in_pico=1_000, out_pico=4_000)
TAIL_S = 3.0  # the supplier holds the body open this long after [DONE]


def _sse(obj) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


FRAMES = [
    {"model": MODEL, "choices": [{"index": 0, "delta": {"content": "hi"}}]},
    {"model": MODEL, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    {"model": MODEL, "choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}},
]
# What a supplier might send after [DONE] in the same chunk: a larger usage frame, an error,
# more text. None of it may be read.
AFTER_DONE = (
    _sse({"model": MODEL, "choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 900}})
    + _sse({"error": {"message": "late"}})
    + _sse({"model": "other/model", "choices": [{"index": 0, "delta": {"content": "late"}}]})
)


@pytest.fixture
async def slow_tail_server():
    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        while (await receive()).get("more_body"):
            pass
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        for f in FRAMES:
            await send({"type": "http.response.body", "body": _sse(f), "more_body": True})
        tail = AFTER_DONE if scope["path"].endswith("/after-done/chat/completions") else b""
        await send(
            {"type": "http.response.body", "body": b"data: [DONE]\n\n" + tail, "more_body": True}
        )
        await asyncio.sleep(TAIL_S)  # e.g. a keep-alive comment loop, or a slow terminator
        await send({"type": "http.response.body", "body": b""})

    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.01)
    port = srv.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    srv.force_exit = True
    await task


def _supplier(base: str, monkeypatch) -> OpenAICompatSupplier:
    monkeypatch.setenv("READ_ON_TEST_KEY", "sk-test-not-real")
    return OpenAICompatSupplier(
        supplier_id="read-on",
        cls=SupplierClass.RESELLER,
        base_url=base,
        key_env="READ_ON_TEST_KEY",
        routes=[RouteSpec(product_id=MODEL, upstream_model=MODEL, price=ROW)],
        max_retries=0,
    )


@pytest.fixture
def supplier(slow_tail_server, monkeypatch):
    return _supplier(slow_tail_server + "/v1", monkeypatch)


def _req() -> UpstreamRequest:
    return UpstreamRequest(
        model=MODEL, messages=[{"role": "user", "content": "hello"}], max_tokens=8, stream=True
    )


async def test_the_result_does_not_wait_for_the_body_tail(supplier):
    """Finding 3: the buyer's end (built from the result) and ``on_result`` (settlement, the
    running slot, the admission ticket) came DRAIN_S late. Now at once."""
    route = supplier.routes()[0]
    seen: list[float] = []

    async def on_result(res):
        seen.append(time.monotonic())

    r = Relay(supplier, route, _req(), request_id="t1", on_result=on_result)
    try:
        async for _ in r.deltas():
            pass
        t_end_of_text = time.monotonic()
        res = await r.result()
        took = time.monotonic() - t_end_of_text
        assert res.completed and res.usage == Usage(input_tokens=3, output_tokens=1)
        assert took < DRAIN_S / 2, took
        await asyncio.sleep(0.05)
        assert len(seen) == 1 and seen[0] - t_end_of_text < DRAIN_S / 2
    finally:
        await supplier.aclose()


async def test_a_cancel_during_the_read_on_keeps_the_accounts_of_a_complete_answer(supplier):
    """Finding 4: a cancellation that landed in the read-on window left ``_drive`` before
    ``on_result`` and ``set_result``: a complete, delivered answer never accounted, and
    ``result()`` never resolved. Now the accounts are written before the read-on starts."""
    route = supplier.routes()[0]
    calls: list = []

    async def on_result(res):
        calls.append(res)

    r = Relay(supplier, route, _req(), request_id="t2", on_result=on_result)
    try:
        async for _ in r.deltas():
            pass
        await asyncio.sleep(0.1)  # inside the read-on window now
        assert r._task is not None and not r._task.done()  # still reading the tail
        r._task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await r._task
        assert len(calls) == 1 and calls[0].completed and calls[0].error is None
        assert calls[0].usage == Usage(input_tokens=3, output_tokens=1)
        res = await asyncio.wait_for(r.result(), 1.0)
        assert res is calls[0]
    finally:
        await supplier.aclose()


async def test_an_exception_during_the_read_on_does_not_touch_the_result(supplier, monkeypatch):
    route = supplier.routes()[0]
    calls: list = []

    async def on_result(res):
        calls.append(res)

    async def broken(self, agen):
        raise RuntimeError("read-on failed")

    monkeypatch.setattr(Relay, "_drain", broken)
    r = Relay(supplier, route, _req(), request_id="t3", on_result=on_result)
    try:
        async for _ in r.deltas():
            pass
        res = await asyncio.wait_for(r.result(), 1.0)
        assert res.completed and res.error is None
        await asyncio.wait_for(asyncio.shield(r._task), 2.0)  # ends; the error is logged
        assert calls == [res]
    finally:
        await supplier.aclose()


async def test_nothing_after_the_end_marker_is_parsed(slow_tail_server, monkeypatch):
    """Finding 8: frames after ``[DONE]`` in the same chunk (a larger usage, an error, text
    from another model) are never parsed: they cannot change the bill, and the adapter's
    per-frame side effects (receipts, a zero-retention refutation) cannot run."""
    sup = _supplier(slow_tail_server + "/after-done", monkeypatch)
    parsed: list[bytes] = []
    real_event = OpenAICompatSupplier._event

    def spy(self, data, st):
        parsed.append(bytes(data))
        return real_event(self, data, st)

    monkeypatch.setattr(OpenAICompatSupplier, "_event", spy)
    route = sup.routes()[0]
    r = Relay(sup, route, _req(), request_id="t4")
    try:
        async for _ in r.deltas():
            pass
        res = await r.result()
        await asyncio.wait_for(asyncio.shield(r._task), 2.0)  # the read-on is over
    finally:
        await sup.aclose()
    assert res.completed and res.error is None and not res.model_mismatch
    assert res.usage == Usage(input_tokens=3, output_tokens=1)
    assert parsed[-1].strip() == b"[DONE]" and len(parsed) == len(FRAMES) + 1
