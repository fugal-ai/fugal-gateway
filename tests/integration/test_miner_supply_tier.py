"""A miner route is labelled by the class of the upstream its relay calls for the route's
provider, from the approved upstream list. Until 2026-12-14 that class also decided whether a
"Direct only" buyer could be served by it; presets were removed (launch gate 11), so a buyer
now keeps a miner off only by leaving the miners' supplier id (``miner``) off its key's
supplier list (tests/app/test_key_suppliers.py)."""

from __future__ import annotations

import copy
import json

import pytest

from fugal_gateway.contracts.types import TrustTier, tier_needed

from .world import MODEL, UPSTREAMS_DOC, build_loop


def _reselling_upstreams(tmp_path):
    doc = copy.deepcopy(UPSTREAMS_DOC)
    doc["upstreams"][0]["class"] = "reseller"  # the fake relay's one provider
    path = tmp_path / "upstreams-reseller.json"
    path.write_text(json.dumps(doc))
    return {"FUGAL_GATEWAY_RELAY_UPSTREAMS": str(path)}


async def test_a_miner_reselling_another_account_is_labelled_so(tmp_path):
    loop = build_loop(tmp_path, env=_reselling_upstreams(tmp_path))
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        assert route.upstream_class.value == "reseller"
        assert tier_needed(route) is TrustTier.ALL  # the internal tier still reads it
        loop.paid()
        answer = await loop.ask(MODEL, {"x-fugal-providers": "miner"})
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["supplier"] == "miner" and meta["upstream_class"] == "reseller"
        assert "supply_tier" not in meta and "supplier_class" not in meta
        assert loop.row(meta["request_id"])["upstream_class"] == "reseller"
    finally:
        await loop.aclose()


async def test_a_miner_calling_a_maker_is_labelled_so(loop):
    await loop.make_active()
    loop.paid()
    answer = await loop.ask(MODEL, {"x-fugal-providers": "miner"})
    assert answer.status_code == 200, answer.text
    meta = answer.json()["fugal"]
    assert (meta["supplier"], meta["upstream_class"]) == ("miner", "maker")
    # The buyer's "Served by": the operator and what it resells, never its hotkey or worker.
    assert meta["served_by"] == "Independent operator (TEE) via OpenAI"
    (route,) = loop.gw.miners.routes()
    assert route.miner_hotkey not in meta["served_by"] and route.route_id not in json.dumps(meta)
    assert loop.row(meta["request_id"])["upstream_class"] == "maker"


async def test_a_stream_without_done_on_an_ordinary_miner_route_is_paid_as_before(loop):
    await loop.make_active()
    (route,) = loop.gw.miners.routes()
    loop.paid()
    loop.relay.upstreams["openai"].send_done = False  # finish reason and usage, no [DONE]
    await loop.ask(MODEL, {"x-fugal-providers": "miner"})
    last = _last(loop, route)
    assert last["miner_earn_pico"] > 0 and last["pricing_policy"] != "stream_cut"
    assert loop.gw.miners.call_result(last["request_id"]).fault is None


async def _ask_streamed(loop):
    import httpx

    from tests.app import world as W

    transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        r = await c.post(
            "/v1/chat/completions",
            json=W.chat(model=MODEL, stream=True),
            headers={"authorization": "Bearer " + W.TOKEN, "x-fugal-providers": "miner"},
        )
    assert await loop.gw.drain(10.0)
    return r


def _last(loop, route):
    return loop.gw.journal._conn.execute(
        "SELECT * FROM requests WHERE route_id = ? ORDER BY opened_at_ms DESC LIMIT 1",
        (route.route_id,),
    ).fetchone()


def _verdict_loop(tmp_path, monkeypatch, env=None):
    import copy

    from . import world as LW

    doc = copy.deepcopy(LW.UPSTREAMS_DOC)
    doc["upstreams"][0]["refuse_own_key_replies"] = ["usage.is_byok"]
    monkeypatch.setattr(LW, "UPSTREAMS_DOC", doc)
    return LW.build_loop(tmp_path, env=env)


CUT_EVENT = b'event: fugal_relay_cut\ndata: {"reason": "own_key_unverified"}\n\n'


async def test_the_relays_cut_marker_pays_nobody_faults_and_counts_toward_suspension(
    tmp_path, monkeypatch
):
    """A verdict route (the list marks the upstream with ``refuse_own_key_replies``): the
    relay writes its fugal_relay_cut event and closes. Buyer 0, miner 0, fault relay_cut
    with the reason, and the control process counts it; three in a row suspend."""
    from fugal_gateway import control
    from fugal_gateway.registry.store import STREAM_CUT_SUSPEND

    loop = _verdict_loop(tmp_path, monkeypatch)
    try:
        wid = await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        up = loop.relay.upstreams["openai"]
        up.send_done, up.tail = False, CUT_EVENT
        r = await _ask_streamed(loop)
        assert b"fugal_relay_cut" not in r.content  # never forwarded to the buyer
        last = _last(loop, route)
        assert (last["bill_pico"], last["miner_earn_pico"]) == (0, 0)
        assert last["pricing_policy"] == "relay_cut"
        call = loop.gw.miners.call_result(last["request_id"])
        assert (call.fault, call.cut_reason) == ("relay_cut", "own_key_unverified")
        store = loop.ctx.miners.store
        feedback = control.ServedFeedback(loop.gw.journal, store, tmp_path / "fb.json")
        feedback.run_once()  # one cut counted
        for n in range(STREAM_CUT_SUSPEND - 1):
            assert store.record_stream_cut(wid, 1) is (n == STREAM_CUT_SUSPEND - 2)
        assert store.worker(wid).health_state == "suspended"
    finally:
        await loop.aclose()


async def test_a_break_on_a_verdict_route_pays_nobody_and_never_counts_toward_suspension(
    tmp_path, monkeypatch
):
    """Neither [DONE] nor the marker (a network break, a timeout): not complete, so
    nobody is paid, but an ordinary failure: the circuit, never the suspension count."""
    from fugal_gateway import control

    loop = _verdict_loop(tmp_path, monkeypatch)
    try:
        wid = await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        up = loop.relay.upstreams["openai"]
        up.send_done = False
        store = loop.ctx.miners.store
        feedback = control.ServedFeedback(loop.gw.journal, store, tmp_path / "fb.json")
        for _ in range(4):
            loop.gw.health.mark_success(route.route_id)  # keep it eligible between asks
            await _ask_streamed(loop)
            last = _last(loop, route)
            assert (last["bill_pico"], last["miner_earn_pico"]) == (0, 0)
            assert last["pricing_policy"] == "stream_cut"
            assert loop.gw.miners.call_result(last["request_id"]).fault is None
            feedback.run_once()
        assert store.worker(wid).health_state != "suspended"
        cut_streak = store._conn.execute(
            "SELECT cut_streak FROM workers WHERE worker_id = ?", (wid,)
        ).fetchone()[0]
        assert cut_streak == 0
        # A marker on a route that is not a verdict route is ignored: paid as before.
    finally:
        await loop.aclose()


async def test_a_marker_on_an_ordinary_miner_route_is_ignored(loop):
    await loop.make_active()
    (route,) = loop.gw.miners.routes()
    loop.paid()
    loop.relay.upstreams["openai"].tail = CUT_EVENT  # an upstream forging the marker
    r = await _ask_streamed(loop)
    assert b"fugal_relay_cut" not in r.content
    last = _last(loop, route)
    assert last["miner_earn_pico"] > 0 and last["pricing_policy"] not in ("relay_cut", "stream_cut")


@pytest.mark.parametrize("ending", ["done", "cut_marker", "break", "deadline"])
async def test_a_buyer_who_leaves_a_verdict_route_waits_for_the_verdict(
    tmp_path, monkeypatch, ending
):
    """The buyer hangs up after the first text. On a verdict route the gateway reads on
    past the short grace (0.1 s here) to the verdict, holding the buyer's running slot and
    reservation until the decision: [DONE] is charged once and the miner earns; the
    relay's cut marker pays nobody (relay_cut); a break or the deadline pays nobody and is
    no worker fault. Never an estimate from counted tokens."""
    import asyncio

    from tests.app import world as W
    from tests.app.helpers import RawCall

    loop = _verdict_loop(tmp_path, monkeypatch, env={"FUGAL_GATEWAY_GRACE_S": "0.1"})
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        up = loop.relay.upstreams["openai"]
        up.chunks = ["Hello", " there", " friend"]
        up.delay_s, up.usage_delay_s = 0.05, 0.6  # the end comes well after the grace
        if ending == "cut_marker":
            up.send_done, up.tail = False, CUT_EVENT
        elif ending == "break":
            up.cut_after = 2
        elif ending == "deadline":
            up.usage_delay_s = 30.0
            loop.gw.attempt_cap_s = 1.0
        call = RawCall(
            loop.app,
            "/v1/chat/completions",
            W.chat(model=MODEL, stream=True),
            {"authorization": "Bearer " + W.TOKEN, "x-fugal-providers": "miner"},
        ).start()
        await call.until(lambda c: b"Hello" in c.body)
        await call.hang_up()
        if ending != "break":
            # Still waiting for the verdict: the buyer's slot and reservation are held.
            assert loop.gw.exposure.running(W.USER) == 1
            assert loop.gw.exposure.reserved_pico(W.USER) > 0
        started = asyncio.get_running_loop().time()
        assert await loop.gw.drain(10.0)
        for _ in range(100):  # the accounts run in the relay's task
            if loop.gw.exposure.running(W.USER) == 0:
                break
            await asyncio.sleep(0.05)
        assert asyncio.get_running_loop().time() - started < 5.0
        assert loop.gw.exposure.running(W.USER) == 0
        assert loop.gw.exposure.reserved_pico(W.USER) == 0
        last = _last(loop, route)
        result = loop.gw.miners.call_result(last["request_id"])
        if ending == "done":
            assert last["state"] == "settled" and last["estimated"] == 0
            assert last["bill_pico"] > 0 and last["miner_earn_pico"] > 0
        elif ending == "cut_marker":
            assert last["pricing_policy"] == "relay_cut"
            assert (last["bill_pico"], last["miner_earn_pico"]) == (0, 0)
            assert result.fault == "relay_cut"
        else:
            assert (last["bill_pico"] or 0, last["miner_earn_pico"] or 0) == (0, 0)
            assert last["pricing_policy"] in ("stream_cut", None)
            assert result is None or result.fault is None
    finally:
        await loop.aclose()


@pytest.mark.parametrize("verdict", [False, True])
async def test_a_miner_reply_with_no_content_is_charged_and_keeps_length(
    tmp_path, monkeypatch, verdict
):
    """The walk run's case on a miner route (openai wire; OpenRouter-like verdict route
    too): no content, finish length, usage 23 in / 20 out. Billed, the miner earns, and
    the buyer is told ``length``."""
    loop = _verdict_loop(tmp_path, monkeypatch) if verdict else build_loop(tmp_path)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        up = loop.relay.upstreams["openai"]
        up.chunks, up.finish_reason = [], "length"
        up.usage = {"prompt_tokens": 23, "completion_tokens": 20, "total_tokens": 43}
        r = await loop.ask(MODEL, {"x-fugal-providers": "miner"})
        assert r.json()["choices"][0]["finish_reason"] == "length"
        last = _last(loop, route)
        assert (last["input_tokens"], last["output_tokens"]) == (23, 20)
        assert last["bill_pico"] > 0 and last["miner_earn_pico"] > 0
    finally:
        await loop.aclose()


async def test_a_relay_cut_after_content_ends_clearly_not_completed(tmp_path, monkeypatch):
    """Content streamed, then the relay's cut marker: the buyer's stream ends with an error
    event (never a normal final chunk with finish ``stop``), and the journal row is 0 in /
    0 out, policy relay_cut, no charge, no earning, the reason on the log line."""
    from tests.app.helpers import chat_frames

    loop = _verdict_loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        up = loop.relay.upstreams["openai"]
        up.chunks = ["Partial ", "answer"]
        up.send_done, up.tail = False, CUT_EVENT
        r = await _ask_streamed(loop)
        frames = chat_frames(r.content)
        assert "".join(
            f["choices"][0]["delta"].get("content") or "" for f in frames if f.get("choices")
        ).startswith("Partial")
        assert "error" in frames[-1]
        assert not any(f.get("choices") and f["choices"][0].get("finish_reason") for f in frames)
        last = _last(loop, route)
        assert last["pricing_policy"] == "relay_cut"
        assert (last["input_tokens"], last["output_tokens"]) == (0, 0)
        assert (last["bill_pico"], last["miner_earn_pico"]) == (0, 0)
        assert loop.gw.miners.call_result(last["request_id"]).cut_reason == "own_key_unverified"
    finally:
        await loop.aclose()


ZERO_FRAME = (
    b'data: {"id": "gen-fake", "object": "chat.completion.chunk", "choices": [], '
    b'"usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}\n\n'
)


async def test_the_testnet_row_a_real_frame_then_a_zero_frame_last(tmp_path, monkeypatch):
    """Request 01M8J5VHS0PVPN3HBZ8P3YP8BW's shape as the journal row shows it: a verdict
    route (the relay releases the held tail), no content, a real 23/20 usage frame and
    then a usage frame of zeros last, then [DONE]. "The last frame wins" settled it at
    0/0; the last credible frame, whole, bills 23/20 and pays the miner."""
    loop = _verdict_loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        up = loop.relay.upstreams["openai"]
        up.chunks, up.finish_reason = [], "length"
        up.usage = {"prompt_tokens": 23, "completion_tokens": 20, "total_tokens": 43}
        up.tail = ZERO_FRAME
        r = await loop.ask(MODEL, {"x-fugal-providers": "miner"})
        assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "length"
        last = _last(loop, route)
        assert (last["input_tokens"], last["output_tokens"]) == (23, 20)
        assert last["estimated"] == 0 and last["pricing_policy"] == "market"
        assert last["bill_pico"] > 0 and last["miner_earn_pico"] > 0
    finally:
        await loop.aclose()
