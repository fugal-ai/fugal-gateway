"""The app under a real server: the ASGI lifespan, and a real socket closed in the
middle of a stream. Everything else in this directory drives the app in process; these
check that what the tests assume about a server (how a disconnect is reported, when
start-up and shutdown hooks run) holds for uvicorn, which is what ``serve`` runs."""

import asyncio
import socket

import httpx
import uvicorn

from fugal_gateway.app import build_app
from fugal_gateway.handlers.jobs import JobRunner, PeriodicJob

from . import world as W
from .helpers import chat_frames


async def lifespan(app, body):
    """Drive the ASGI lifespan protocol around ``body``."""
    inbox: asyncio.Queue = asyncio.Queue()
    outbox: asyncio.Queue = asyncio.Queue()
    task = asyncio.create_task(
        app({"type": "lifespan", "asgi": {"version": "3.0"}}, inbox.get, outbox.put)
    )
    await inbox.put({"type": "lifespan.startup"})
    assert (await asyncio.wait_for(outbox.get(), 5))["type"] == "lifespan.startup.complete"
    try:
        await body()
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        assert (await asyncio.wait_for(outbox.get(), 10))["type"] == "lifespan.shutdown.complete"
        await task


async def test_lifespan_runs_the_reconciler_and_shutdown_drains_and_closes(tmp_path):
    world = W.build_world(tmp_path, openrouter=W.answering(cost_text="0.000412", delay_s=0.05))
    world.paid()
    gw = world.gw
    gw.jobs = JobRunner([PeriodicJob("reconcile", 0.05, gw.reconciler.run_once)])
    app = build_app(gw)
    closed = []

    async def note_closed():
        closed.append(True)

    gw.closers.append(note_closed)

    async def body():
        await asyncio.sleep(0.15)
        assert gw.jobs.status()["reconcile"]["runs"] >= 1  # started with the app
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.post(
                "/v1/chat/completions",
                json=W.chat(),
                headers={"authorization": "Bearer " + W.TOKEN},
            )
        assert r.status_code == 200
        # Shutdown begins right after the answer: its settlement is still in flight.

    await lifespan(app, body)
    # Shutdown waited for the settlement, stopped the jobs and closed the parts.
    assert len(world.settlements()) == 1 and closed == [True]
    assert gw.in_flight == 0 and gw.jobs._tasks == []
    await world.http.aclose()


async def serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", lifespan="off", access_log=False)
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    return server, task, port


async def test_under_uvicorn_a_stream_arrives_as_it_is_sent_and_a_closed_socket_is_still_charged(
    tmp_path,
):
    chunks = ["ANSWER-CANARY one ", "two ", "three ", "four ", "five"]
    world = W.build_world(
        tmp_path,
        openrouter=W.answering(
            chunks=chunks, cost_text="0.000412", delay_s=0.08, usage_delay_s=0.1
        ),
    )
    world.gw.config = world.gw.config.__class__(
        rate_limit_per_min=0, grace_s=2.0, journal_path="unused"
    )
    world.paid()
    server, task, port = await serve(world.app)
    auth = {"authorization": "Bearer " + W.TOKEN}
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as c:
            # 1. A whole stream, over a real socket: frames arrive spread over time.
            arrivals = []
            loop = asyncio.get_running_loop()
            async with c.stream(
                "POST", "/v1/chat/completions", json=W.chat(stream=True), headers=auth
            ) as r:
                assert r.status_code == 200
                body = b""
                async for piece in r.aiter_bytes():
                    arrivals.append(loop.time())
                    body += piece
            frames = chat_frames(body)
            texts = [f["choices"][0]["delta"].get("content") for f in frames]
            assert [t for t in texts if t] == chunks
            assert arrivals[-1] - arrivals[0] > 0.25  # not buffered into one write
            await world.settle()
            assert [row["state"] for row in world.rows()] == ["settled"]

            # 2. The client closes the socket after the first words of the answer.
            async with c.stream(
                "POST", "/v1/chat/completions", json=W.chat(stream=True), headers=auth
            ) as r:
                seen = b""
                async for piece in r.aiter_bytes():
                    seen += piece
                    if b"ANSWER-CANARY one" in seen:
                        break
            assert b"[DONE]" not in seen
        await world.settle()
        first, second = world.rows()
        assert second["state"] == "settled" and second["estimated"] == 0
        assert (second["cost_pico"], second["bill_pico"]) == (412_000_000, 576_800_000)
        assert len(world.settlements()) == 2
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        await world.aclose()
