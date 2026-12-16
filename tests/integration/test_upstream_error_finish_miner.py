"""The recorded RECITATION stream (Google's filter stopped a Gemini answer part way;
OpenRouter sent the text it had, ``finish_reason: "error"``, an explicit zero usage frame
and ``[DONE]``) served through a miner's relay, on a verdict route as OpenRouter routes
are (2026-12-15, found live).

Before the fix the gateway called it ``supplier_zero_with_content``: a worker fault that
counts toward suspension, so any buyer could suspend a miner for free with such prompts,
and the buyer got ``stop`` and the partial text for $0. Now it is an ordinary failed
request: no fault, no strike toward suspension, nothing billed, nothing earned, and the
buyer is told ``error``."""

from __future__ import annotations

import copy
import json

import httpx
import pytest

from fugal_gateway import control
from fugal_gateway.control import served_outcome
from fugal_gateway.registry.store import STREAM_CUT_SUSPEND
from tests.app import world as W
from tests.app.test_upstream_error_finish import recitation_raw, recitation_text

from . import world as LW


def _loop(tmp_path, monkeypatch):
    doc = copy.deepcopy(LW.UPSTREAMS_DOC)
    doc["upstreams"][0]["refuse_own_key_replies"] = ["usage.is_byok"]
    monkeypatch.setattr(LW, "UPSTREAMS_DOC", doc)
    return LW.build_loop(tmp_path)


def _serve_recitation(loop, route) -> None:
    up = loop.relay.upstreams["openai"]
    raw = recitation_raw(route.upstream_model)

    async def handler(request):
        up.requests.append(request)
        return httpx.Response(200, content=raw, headers={"content-type": "text/event-stream"})

    up.handler = handler


async def _ask(loop, *, stream: bool) -> httpx.Response:
    transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        r = await c.post(
            "/v1/chat/completions",
            json=W.chat(model=LW.MODEL, max_tokens=4096, stream=stream),
            headers={"authorization": "Bearer " + W.TOKEN, "x-fugal-providers": "miner"},
        )
    assert await loop.gw.drain(10.0)
    return r


def _finish_and_text(r: httpx.Response, stream: bool) -> tuple[list[str], str]:
    if not stream:
        choice = r.json()["choices"][0]
        return [choice["finish_reason"]], choice["message"]["content"] or ""
    reasons, text = [], []
    for line in r.text.splitlines():
        if not line.startswith("data: {"):
            continue
        for c in json.loads(line[len("data: ") :]).get("choices") or []:
            text.append((c.get("delta") or {}).get("content") or "")
            if c.get("finish_reason"):
                reasons.append(c["finish_reason"])
    return reasons, "".join(text)


def _last(loop, route):
    return dict(
        loop.gw.journal._conn.execute(
            "SELECT * FROM requests WHERE route_id = ? ORDER BY opened_at_ms DESC LIMIT 1",
            (route.route_id,),
        ).fetchone()
    )


@pytest.mark.parametrize("stream", [False, True])
async def test_recitation_replies_never_fault_or_suspend_the_miner(tmp_path, monkeypatch, stream):
    loop = _loop(tmp_path, monkeypatch)
    try:
        wid = await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        _serve_recitation(loop, route)
        store = loop.ctx.miners.store
        feedback = control.ServedFeedback(loop.gw.journal, store, tmp_path / "fb.json")
        seen = set()
        for _ in range(STREAM_CUT_SUSPEND + 1):  # more than a suspending run
            r = await _ask(loop, stream=stream)
            assert r.status_code == 200, r.text
            reasons, text = _finish_and_text(r, stream)
            assert reasons == ["error"]
            assert text == recitation_text()
            row = _last(loop, route)
            assert row["request_id"] not in seen
            seen.add(row["request_id"])
            assert row["state"] == "settled"
            assert row["pricing_policy"] == "supplier_reported_nothing_used"
            assert (row["input_tokens"], row["output_tokens"], row["estimated"]) == (0, 0, 0)
            assert (row["bill_pico"], row["miner_earn_pico"], row["cost_pico"]) == (0, 0, 0)
            assert served_outcome(row) is None
            call = loop.gw.miners.call_result(row["request_id"])
            assert call.fault is None and call.accounting is None
            assert loop.gw.health.healthy(route.route_id)
            feedback.run_once()
        assert not loop.gw.stats.anomalies.get("supplier_zero_with_content")
        w = store.worker(wid)
        assert w.health_state != "suspended"
        cut_streak = store._conn.execute(
            "SELECT cut_streak FROM workers WHERE worker_id = ?", (wid,)
        ).fetchone()[0]
        assert cut_streak == 0
    finally:
        await loop.aclose()


async def test_content_with_a_zero_report_without_an_upstream_error_still_faults(
    tmp_path, monkeypatch
):
    """The guard is unchanged for content with an explicit zero report that did NOT end in
    an upstream error: the same recorded stream with its finish reason ``stop`` is the
    worker's anomaly, as before."""
    loop = _loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        up = loop.relay.upstreams["openai"]
        raw = recitation_raw(route.upstream_model).replace(
            b'"finish_reason":"error"', b'"finish_reason":"stop"'
        )

        async def handler(request):
            up.requests.append(request)
            return httpx.Response(200, content=raw, headers={"content-type": "text/event-stream"})

        up.handler = handler
        r = await _ask(loop, stream=False)
        assert r.status_code == 200
        row = _last(loop, route)
        assert row["pricing_policy"] == "supplier_zero_with_content"
        assert (row["bill_pico"], row["miner_earn_pico"]) == (0, 0)
        assert served_outcome(row) is False
        assert loop.gw.miners.call_result(row["request_id"]).fault == "zero_with_content"
    finally:
        await loop.aclose()
