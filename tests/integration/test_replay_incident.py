"""Item 0 and the sweep's findings, replayed through the whole gateway with the captured
OpenRouter frame shapes (walkthrough/run2/sweep/frames-direct, 2026-11-29): a named model,
reasoning effort high, the buyer non-streamed, a miner route whose upstream the relay list
marks as a verdict route (as in the incident request 01M8J5VHS0PVPN3HBZ8P3YP8BW).

The same replay against the build that produced the zero-token row (87ef1d4, run from a
``git archive`` of it) settles at the provider's counts too: the captured shapes do not
reproduce the incident (see the pull request)."""

from __future__ import annotations

import copy
import pathlib

import httpx

from tests.app import world as W

from . import world as LW

FIX = pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "outbound"


def _loop(tmp_path, monkeypatch):
    doc = copy.deepcopy(LW.UPSTREAMS_DOC)
    doc["upstreams"][0]["refuse_own_key_replies"] = ["usage.is_byok"]
    doc["upstreams"][0]["reasoning"] = {"reasoning_effort": ["low", "medium", "high"]}
    monkeypatch.setattr(LW, "UPSTREAMS_DOC", doc)
    return LW.build_loop(tmp_path)


def _serve_raw(loop, route, raw: bytes):
    up = loop.relay.upstreams["openai"]
    for echo in (b"openai/gpt-6-luna", b"deepseek/deepseek-v4-flash"):
        raw = raw.replace(
            b'"model": "' + echo + b'"', b'"model": "' + route.upstream_model.encode() + b'"'
        )

    async def handler(request):
        up.requests.append(request)
        return httpx.Response(200, content=raw, headers={"content-type": "text/event-stream"})

    up.handler = handler


async def _ask(loop, max_tokens):
    transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        r = await c.post(
            "/v1/chat/completions",
            json={
                "model": LW.MODEL,
                "max_tokens": max_tokens,
                "stream": False,
                "reasoning": {"effort": "high"},
                "messages": [{"role": "user", "content": "Is 91 prime? One word."}],
            },
            headers={"authorization": "Bearer " + W.TOKEN, "x-fugal-providers": "miner"},
        )
    assert await loop.gw.drain(10.0)
    return r


def _last(loop, route):
    return dict(
        loop.gw.journal._conn.execute(
            "SELECT * FROM requests WHERE route_id = ? ORDER BY opened_at_ms DESC LIMIT 1",
            (route.route_id,),
        ).fetchone()
    )


async def test_the_captured_reasoning_length_stream_settles_at_the_providers_counts(
    tmp_path, monkeypatch
):
    loop = _loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        _serve_raw(loop, route, (FIX / "captured_luna_length_stream.sse").read_bytes())
        r = await _ask(loop, 20)
        assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "length"
        row = _last(loop, route)
        assert (row["input_tokens"], row["output_tokens"], row["estimated"]) == (159, 16, 0)
        assert row["bill_pico"] > 0 and row["miner_earn_pico"] > 0
    finally:
        await loop.aclose()


async def test_reasoning_above_completion_bills_completion_and_keeps_the_worker(
    tmp_path, monkeypatch, caplog
):
    """Finding 3 and 4 (sweep row cap16:deepseek, cap 16): reasoning 19, completion 16.
    Billed 16 (what the provider bills), recorded as inconsistent, no fault, no anomaly
    count; and the next request is served by the same worker (no route taken out)."""
    import json
    import logging

    caplog.set_level(logging.INFO)
    loop = _loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        _serve_raw(
            loop, route, (FIX / "captured_deepseek_reasoning_above_completion.sse").read_bytes()
        )
        r = await _ask(loop, 16)
        assert r.status_code == 200
        row = _last(loop, route)
        assert (row["input_tokens"], row["output_tokens"]) == (156, 16)
        call = loop.gw.miners.call_result(row["request_id"])
        assert call.fault is None and call.accounting is None
        lines = [
            json.loads(rec.getMessage().split(" ", 1)[1])
            for rec in caplog.records
            if rec.name == "fugal_gateway.request"
        ]
        assert lines[-1]["usage_details_inconsistent"] is True
        assert "miner_usage_capped" not in lines[-1]
        assert loop.gw.health.healthy(route.route_id)
        again = await _ask(loop, 16)
        assert again.status_code == 200 and again.json()["fugal"]["supplier"] == "miner"
    finally:
        await loop.aclose()


def _nothing_used_raw() -> bytes:
    """The incident's frames with what reports work done taken out: no reasoning chunks
    (only the encrypted detail, which carries no text) and reasoning 0 in the usage frame.
    Only usage 0 / 0, cost 0 and no content remain: the explicit zero the rule settles."""
    raw = (FIX / "captured_incident_zero_usage_stream.sse").read_bytes()
    kept = [ln for ln in raw.split(b"\n\n") if b'"reasoning": "think ' not in ln]
    out = b"\n\n".join(kept)
    assert out.count(b'"reasoning_tokens": 107') == 1
    return out.replace(b'"reasoning_tokens": 107', b'"reasoning_tokens": 0')


async def test_regression_the_incidents_real_frame_streamed_reasoning_so_is_estimated(
    tmp_path, monkeypatch, caplog
):
    """The incident's real reply (walkthrough/run2/incident, 2026-11-29): reasoning text
    streamed (``reasoning_text`` true on every zero reply recorded), then the ONLY usage
    frame, prompt 0 / completion 0 with reasoning 107 and cost 0. Reasoning was produced
    and the frame reports a reasoning count, so it is not an explicit zero report (review
    of 2026-11-29): estimated from what was counted and marked ``usage_not_credible``,
    as before the rule. (OpenRouter's generation records for two such replies showed
    native 0 / 0 and ``total_cost`` 0: this estimate bills what the supplier did not
    charge; changing that is the owner's decision, see the pull request.)"""
    import json
    import logging

    caplog.set_level(logging.INFO)
    loop = _loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        _serve_raw(loop, route, (FIX / "captured_incident_zero_usage_stream.sse").read_bytes())
        r = await _ask(loop, 20)
        lines = [rec.getMessage() for rec in caplog.records if rec.name == "fugal_gateway.request"]
        assert r.status_code == 200
        choice = r.json()["choices"][0]
        assert choice["finish_reason"] == "length" and not choice["message"]["content"]
        row = _last(loop, route)
        assert row["state"] == "settled"
        assert row["pricing_policy"] not in (
            "supplier_reported_nothing_used",
            "supplier_zero_with_content",
        )
        assert row["estimated"] == 1 and row["input_tokens"] > 0 and row["output_tokens"] == 20
        assert row["bill_pico"] > 0 and row["miner_earn_pico"] > 0
        last = json.loads(lines[-1].split(" ", 1)[1])
        assert last["usage_not_credible"] is True and "settled_zero" not in last
    finally:
        await loop.aclose()


async def test_an_explicit_zero_report_with_nothing_else_settles_at_zero(
    tmp_path, monkeypatch, caplog
):
    """The rule (docs/CONTRACTS.md section 4): the incident's frames with no reasoning
    streamed and none counted, usage 0 / 0 and cost 0, no content. OpenRouter's own
    generation record for such a reply (reasoning 0) shows 0 / 0 and a total cost of 0:
    nobody paid. The row settles at zero: no charge, no earning, no anomaly, no fault,
    policy ``supplier_reported_nothing_used``; the buyer sees the provider's finish reason
    and an empty answer."""
    import json
    import logging

    from fugal_gateway.control import served_outcome

    caplog.set_level(logging.INFO)
    loop = _loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        _serve_raw(loop, route, _nothing_used_raw())
        r = await _ask(loop, 20)
        lines = [rec.getMessage() for rec in caplog.records if rec.name == "fugal_gateway.request"]
        assert r.status_code == 200
        choice = r.json()["choices"][0]
        assert choice["finish_reason"] == "length" and not choice["message"]["content"]
        row = _last(loop, route)
        assert row["state"] == "settled"
        assert row["pricing_policy"] == "supplier_reported_nothing_used"
        assert (row["input_tokens"], row["output_tokens"], row["estimated"]) == (0, 0, 0)
        assert row["bill_pico"] == 0 and row["miner_earn_pico"] == 0
        assert served_outcome(row) is None
        call = loop.gw.miners.call_result(row["request_id"])
        assert call.fault is None and call.accounting is None
        last = json.loads(lines[-1].split(" ", 1)[1])
        assert last["settled_zero"] == "supplier_reported_nothing_used"
        assert "usage_not_credible" not in last and "zero_with_content" not in last
        assert loop.gw.health.healthy(route.route_id)
    finally:
        await loop.aclose()


async def test_a_model_mismatch_with_a_zero_frame_still_counts_against_the_miner(
    tmp_path, monkeypatch
):
    """The failure checks come before the zero rule: a wrong model echo with an explicit
    zero report is a model mismatch (not served), not "nothing used". Nobody pays."""
    from fugal_gateway.control import served_outcome

    loop = _loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        raw = _nothing_used_raw().replace(b'"openai/gpt-6-luna"', b'"openai/gpt-other"')
        _serve_raw(loop, route, raw)
        await _ask(loop, 20)
        row = _last(loop, route)
        assert row["state"] == "settled"
        assert row["pricing_policy"] == "model_mismatch"
        assert row["bill_pico"] == 0 and row["miner_earn_pico"] == 0 and row["cost_pico"] == 0
        assert served_outcome(row) is False
    finally:
        await loop.aclose()


async def test_content_with_an_explicit_zero_report_pays_nobody_and_faults_the_worker(
    tmp_path, monkeypatch
):
    """A supplier cannot use the rule to serve content for free claims: the same zero frame
    after a real answer is the worker's anomaly. The buyer is not charged, the worker earns
    nothing, its routes take a failure mark, and the row counts toward suspension."""
    from fugal_gateway.control import served_outcome

    loop = _loop(tmp_path, monkeypatch)
    try:
        wid = await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        raw = _nothing_used_raw()
        answer = (
            b'data: {"id": "gen-1764379848-INCIDENT", "object": "chat.completion.chunk", '
            b'"model": "openai/gpt-6-luna", "choices": [{"index": 0, "delta": '
            b'{"content": "No. 91 is 7 x 13."}, "finish_reason": null}]}\n\n'
        )
        at = raw.index(b"data: ")
        _serve_raw(loop, route, raw[:at] + answer + raw[at:])
        r = await _ask(loop, 20)
        assert r.status_code == 200
        assert r.json()["choices"][0]["message"]["content"] == "No. 91 is 7 x 13."
        row = _last(loop, route)
        assert row["pricing_policy"] == "supplier_zero_with_content"
        assert row["bill_pico"] == 0 and row["miner_earn_pico"] == 0
        # A miner's row keeps the rule's 0 in / 0 out (its cost is its earning: none).
        assert (row["input_tokens"], row["output_tokens"], row["cost_pico"]) == (0, 0, 0)
        assert served_outcome(row) is False
        call = loop.gw.miners.call_result(row["request_id"])
        assert call.fault == "zero_with_content"
        assert loop.gw.stats.anomalies.get("supplier_zero_with_content") == 1
        # Toward suspension: the control process counts the row; a run of them suspends
        # the worker with that reason.
        from fugal_gateway import control
        from fugal_gateway.registry.store import STREAM_CUT_SUSPEND

        store = loop.ctx.miners.store
        control.ServedFeedback(loop.gw.journal, store, tmp_path / "fb.json").run_once()
        assert store.worker(wid).health_state != "suspended"
        for _ in range(STREAM_CUT_SUSPEND - 1):
            store.record_stream_cut(wid, 1, reason="supplier_zero_with_content")
        w = store.worker(wid)
        assert (w.health_state, w.health_reason) == ("suspended", "supplier_zero_with_content")
    finally:
        await loop.aclose()


async def test_a_zero_frame_without_a_cost_is_still_estimated_and_marked(tmp_path, monkeypatch):
    """No explicit zero cost (an upstream that reports none): the rule does not apply; the
    call is estimated from what was counted and marked, as before."""
    loop = _loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        raw = (FIX / "captured_incident_zero_usage_stream.sse").read_bytes()
        assert raw.count(b'"cost": 0, ') == 1
        _serve_raw(loop, route, raw.replace(b'"cost": 0, ', b""))
        r = await _ask(loop, 20)
        assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "length"
        row = _last(loop, route)
        assert row["pricing_policy"] != "supplier_reported_nothing_used"
        assert row["estimated"] == 1 and row["input_tokens"] > 0 and row["output_tokens"] == 20
        assert row["bill_pico"] > 0 and row["miner_earn_pico"] > 0
    finally:
        await loop.aclose()


async def test_streamed_reasoning_with_a_zero_report_does_not_fault_the_miner(
    tmp_path, monkeypatch
):
    """The incident's frames with reasoning 0 in the usage frame but the reasoning text
    still streamed (a shape also recorded, walkthrough/run2/incident reply 2): on a miner
    route reasoning alone with an explicit zero report is the upstream's glitch, not the
    worker's. Settled at zero as nothing used: neither served nor failed, no fault, no
    strike toward suspension, nobody paid."""
    from fugal_gateway import control
    from fugal_gateway.control import served_outcome

    loop = _loop(tmp_path, monkeypatch)
    try:
        wid = await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        raw = (FIX / "captured_incident_zero_usage_stream.sse").read_bytes()
        _serve_raw(loop, route, raw.replace(b'"reasoning_tokens": 107', b'"reasoning_tokens": 0'))
        r = await _ask(loop, 20)
        assert r.status_code == 200
        row = _last(loop, route)
        assert row["pricing_policy"] == "supplier_reported_nothing_used"
        assert (row["input_tokens"], row["output_tokens"], row["estimated"]) == (0, 0, 0)
        assert row["bill_pico"] == 0 and row["miner_earn_pico"] == 0
        assert served_outcome(row) is None
        call = loop.gw.miners.call_result(row["request_id"])
        assert call.fault is None and call.accounting is None
        assert loop.gw.health.healthy(route.route_id)
        assert not loop.gw.stats.anomalies.get("supplier_zero_with_content")
        store = loop.ctx.miners.store
        control.ServedFeedback(loop.gw.journal, store, tmp_path / "fb.json").run_once()
        # No strike: one short of a suspending run of cuts still leaves it unsuspended.
        from fugal_gateway.registry.store import STREAM_CUT_SUSPEND

        for _ in range(STREAM_CUT_SUSPEND - 1):
            store.record_stream_cut(wid, 1, reason="supplier_zero_with_content")
        assert store.worker(wid).health_state != "suspended"
    finally:
        await loop.aclose()


async def test_reasoning_only_with_a_zero_report_leaves_the_failure_streak_alone(
    tmp_path, monkeypatch
):
    """No health mark either way for the miner's nothing-used shape (docs/CONTRACTS.md
    section 4): it adds no failure, and it does not clear the route's failure streak, so a
    route that keeps sending it between failures still has its circuit opened."""
    loop = _loop(tmp_path, monkeypatch)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        loop.paid()
        raw = (FIX / "captured_incident_zero_usage_stream.sse").read_bytes()
        _serve_raw(loop, route, raw.replace(b'"reasoning_tokens": 107', b'"reasoning_tokens": 0'))
        health = loop.gw.health
        health.mark_failure(route.route_id)
        health.mark_failure(route.route_id)  # one short of the threshold (3)
        await _ask(loop, 20)
        row = _last(loop, route)
        assert row["pricing_policy"] == "supplier_reported_nothing_used"
        assert health.healthy(route.route_id)  # no failure added
        health.mark_failure(route.route_id)
        assert not health.healthy(route.route_id)  # and the streak was not cleared
    finally:
        await loop.aclose()
