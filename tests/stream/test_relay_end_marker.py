"""Review 3 (2026-12-06): two relay defects, inverted from the reviewer's probes.

1. ``client_gone()`` after the upstream finished but before the consumer read the end
   marker dropped the marker with the undelivered text: ``Run._call`` then waited forever
   and the run kept its running slot and its reservation until a restart.
2. ``client_gone()`` before the relay started set an absolute deadline that the read took as
   a delay: no grace at all, the upstream was read to its end for a buyer who had left."""

from __future__ import annotations

import asyncio

from fugal_gateway.stream import Relay

from .test_relay import FakeUpstream, key_env, openrouter, req  # noqa: F401


async def test_a_late_disconnect_keeps_the_end_of_the_stream(key_env):  # noqa: F811
    up = FakeUpstream(chunks=["Hello", " world"], cost_text="0.000001")
    sup, route = openrouter(up, key_env)
    results = []

    async def on_result(r):
        results.append(r)

    relay = Relay(sup, route, req(stream=True), request_id="r1", grace_s=0.3, on_result=on_result)
    agen = relay.deltas()
    await agen.__anext__()  # the first text
    for _ in range(50):  # the upstream finishes; the rest and the end marker wait
        await asyncio.sleep(0.01)
    assert relay._queue.qsize() >= 1
    relay.client_gone()  # the buyer leaves now

    async def drain():
        return [d async for d in agen]

    rest = await asyncio.wait_for(drain(), 2.0)  # ends: the end marker was kept
    assert rest == []  # the undelivered text is dropped, not sent
    await asyncio.sleep(0.05)
    assert results and results[0].completed


async def test_a_buyer_gone_before_the_start_gets_only_the_grace(key_env):  # noqa: F811
    up = FakeUpstream(chunks=["x"] * 10, cost_text="0.000001", delay_s=0.2)
    sup, route = openrouter(up, key_env)
    relay = Relay(sup, route, req(stream=True), request_id="r2", grace_s=0.1)
    relay.client_gone()
    t = asyncio.get_running_loop().time()
    async for _ in relay.deltas():
        pass
    r = await relay.result()
    took = asyncio.get_running_loop().time() - t
    assert not r.completed and took < 1.0
