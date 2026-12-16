"""A reply that says, explicitly and with a zero cost, that it used nothing bills nothing
(docs/CONTRACTS.md section 4, rule of 2026-11-29). Detection is narrow: both token counts
given as 0 AND a cost given as exactly 0; a missing count or a missing cost keeps the
estimate-and-mark rule. Content with such a report pays nobody and is an anomaly."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.suppliers.base import (
    USAGE_INCONSISTENT,
    USAGE_ZERO_REPORTED,
    explicit_zero_report,
    usage_marker,
)
from tests.fakes.upstream import FakeUpstream

from . import world as W


def _frame(usage: dict, cost: str | None) -> tuple[dict, bytes]:
    text = json.dumps(usage)
    if cost is not None:
        text = text[:-1] + (", " if usage else "") + f'"cost": {cost}}}'
    raw = ('{"id": "gen-x", "choices": [], "usage": ' + text + "}").encode()
    return json.loads(raw), raw


@pytest.mark.parametrize(
    ("usage", "cost", "zero"),
    [
        ({"prompt_tokens": 0, "completion_tokens": 0}, "0", True),
        ({"prompt_tokens": 0, "completion_tokens": 0}, "0.000", True),
        ({"input_tokens": 0, "output_tokens": 0}, "0", True),  # Responses API names
        (
            {"prompt_tokens": 0, "completion_tokens": 0, "completion_tokens_details": {}},
            "0",
            True,
        ),
        ({"prompt_tokens": 0, "completion_tokens": 0}, None, False),  # no cost reported
        ({"prompt_tokens": 0, "completion_tokens": 0}, "0.0001", False),
        ({"prompt_tokens": 0}, "0", False),  # output count missing
        ({"completion_tokens": 0}, "0", False),  # input count missing
        ({"prompt_tokens": 0, "completion_tokens": 3}, "0", False),
        ({"prompt_tokens": 12, "completion_tokens": 0}, "0", False),
        # A quoted decimal is read as the cost reader reads it everywhere (exact decimal).
        ({"prompt_tokens": 0, "completion_tokens": 0}, '"0"', True),
        ({"prompt_tokens": 0, "completion_tokens": 0}, '"zero"', False),
        # Nothing else may be reported: a total or a reasoning count, when given, is 0.
        ({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, "0", True),
        ({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 500}, "0", False),
        (
            {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "completion_tokens_details": {"reasoning_tokens": 0},
            },
            "0",
            True,
        ),
        (
            {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "completion_tokens_details": {"reasoning_tokens": 107},
            },
            "0",
            False,
        ),
        (
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "output_tokens_details": {"reasoning_tokens": 5},
            },
            "0",
            False,
        ),
    ],
)
def test_only_an_explicit_zero_with_an_explicit_zero_cost_qualifies(usage, cost, zero):
    obj, raw = _frame(usage, cost)
    assert explicit_zero_report(obj, raw) is zero


_Z = {"prompt_tokens": 0, "completion_tokens": 0}


@pytest.mark.parametrize(
    ("usage", "zero"),
    [
        # Every numeric usage or cost field present must be zero.
        ({**_Z, "prompt_tokens_details": {"cached_tokens": 5}}, False),
        ({**_Z, "prompt_tokens_details": {"cache_write_tokens": 4}}, False),
        ({**_Z, "cache_read_input_tokens": 3}, False),
        ({**_Z, "cache_creation_input_tokens": 2}, False),
        ({**_Z, "prompt_cache_hit_tokens": 6}, False),
        ({**_Z, "completion_tokens_details": {"image_tokens": 4}}, False),
        ({**_Z, "prompt_tokens_details": {"audio_tokens": 1}}, False),
        ({**_Z, "completion_tokens_details": {"audio_tokens": 1}}, False),
        ({**_Z, "cost_details": {"upstream_inference_completions_cost": 0.0003}}, False),
        ({**_Z, "cost_details": {"upstream_inference_prompt_cost": "0.001"}}, False),
        ({**_Z, "cost_details": {"upstream_inference_cost": None}}, True),
        # Two aliases that disagree: every alias is read, not the first one present.
        ({"prompt_tokens": 0, "input_tokens": 7, "completion_tokens": 0}, False),
        ({"prompt_tokens": 0, "completion_tokens": 0, "output_tokens": 3}, False),
        ({"prompt_tokens": 0, "input_tokens": 0, "completion_tokens": 0}, True),
        # The incident's full frame shape with every count and cost at zero still counts.
        (
            {
                **_Z,
                "total_tokens": 0,
                "is_byok": False,
                "prompt_tokens_details": {
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "audio_tokens": 0,
                    "video_tokens": 0,
                },
                "cost_details": {
                    "upstream_inference_cost": 0,
                    "upstream_inference_prompt_cost": 0,
                    "upstream_inference_completions_cost": 0,
                },
                "completion_tokens_details": {
                    "reasoning_tokens": 0,
                    "image_tokens": 0,
                    "audio_tokens": 0,
                },
            },
            True,
        ),
    ],
)
def test_every_count_and_cost_in_the_frame_must_be_zero(usage, zero):
    obj, raw = _frame(usage, "0")
    assert explicit_zero_report(obj, raw) is zero


def test_a_byok_frame_with_an_upstream_cost_is_not_an_explicit_zero():
    """BYOK: OpenRouter's own ``cost`` is 0 but the provider charged the buyer's key
    (``cost_details.upstream_inference_cost`` 0.0021): not a reply that cost nothing."""
    usage = {**_Z, "is_byok": True, "cost_details": {"upstream_inference_cost": 0.0021}}
    obj, raw = _frame(usage, "0")
    assert explicit_zero_report(obj, raw) is False
    usage["cost_details"]["upstream_inference_cost"] = 0
    obj, raw = _frame(usage, "0")
    assert explicit_zero_report(obj, raw) is True


def test_a_cost_field_outside_the_usage_object_must_be_zero_too():
    usage = json.dumps({**_Z, "cost": 0})
    for extra, zero in (('"total_cost": 0.5', False), ('"total_cost": 0', True)):
        raw = ('{"id": "gen-x", "choices": [], ' + extra + ', "usage": ' + usage + "}").encode()
        assert explicit_zero_report(json.loads(raw), raw) is zero


def test_a_reasoning_count_is_not_an_explicit_zero():
    """The incident's frame: completion 0 with reasoning 107 and cost 0. The real reply
    streamed reasoning text (walkthrough/run2/incident: ``reasoning_text`` true), so the
    frame reports work done: not an explicit zero, with or without its cost."""
    usage = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "completion_tokens_details": {"reasoning_tokens": 107},
    }
    obj, raw = _frame(usage, "0")
    assert usage_marker(obj, raw) == USAGE_INCONSISTENT
    obj, raw = _frame(usage, None)
    assert usage_marker(obj, raw) == USAGE_INCONSISTENT
    obj, raw = _frame({**usage, "completion_tokens_details": {"reasoning_tokens": 0}}, "0")
    assert usage_marker(obj, raw) == USAGE_ZERO_REPORTED


def _zero(**kw) -> FakeUpstream:
    kw.setdefault("chunks", [])
    return FakeUpstream(
        usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        cost_text="0",
        finish_reason="length",
        **kw,
    )


def _row(world, request_id):
    return world.row(request_id)


async def test_an_aggregator_reply_that_reports_nothing_settles_at_zero(tmp_path):
    world = W.build_world(tmp_path, openrouter=_zero())
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["choices"][0]["finish_reason"] == "length"
        assert not body["choices"][0]["message"]["content"]
        (row,) = world.rows()
        assert row["state"] == "settled"
        assert row["pricing_policy"] == "supplier_reported_nothing_used"
        assert (row["input_tokens"], row["output_tokens"], row["estimated"]) == (0, 0, 0)
        assert (row["cost_pico"], row["bill_pico"]) == (0, 0)
        assert not world.gw.stats.anomalies
    finally:
        await world.aclose()


# ---- nothing used makes no health mark (review of 2026-11-29): neither a success that
# clears the route's failure streak nor a failure. A route that keeps answering empty
# must not stay in selection on the strength of those replies.


def _openrouter_route(world) -> str:
    (route,) = world.gw.suppliers["openrouter"].routes()
    return route.route_id


async def _ask(world) -> dict:
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
    assert r.status_code == 200, r.text
    assert await world.gw.drain(5.0)
    return world.rows()[-1]


async def test_a_nothing_used_reply_does_not_reset_the_failure_streak(tmp_path):
    world = W.build_world(tmp_path, openrouter=_zero())
    try:
        world.paid()
        rid = _openrouter_route(world)
        health = world.gw.health
        health.mark_failure(rid)
        health.mark_failure(rid)  # one short of the threshold (3)
        row = await _ask(world)
        assert row["route_id"] == rid
        assert row["pricing_policy"] == "supplier_reported_nothing_used"
        # The streak still stands: one more failure opens the circuit.
        health.mark_failure(rid)
        assert not health.healthy(rid)
    finally:
        await world.aclose()


async def test_repeated_nothing_used_replies_do_not_keep_the_route_healthy(tmp_path):
    """Empty replies between failures: before the fix each one cleared the streak, so the
    circuit never opened however often the route failed."""
    world = W.build_world(tmp_path, openrouter=_zero())
    try:
        world.paid()
        rid = _openrouter_route(world)
        health = world.gw.health
        for _ in range(3):
            assert health.healthy(rid)
            row = await _ask(world)
            assert row["route_id"] == rid
            assert row["pricing_policy"] == "supplier_reported_nothing_used"
            health.mark_failure(rid)
        assert not health.healthy(rid)
        assert rid in health.marks()["open"]
    finally:
        await world.aclose()


async def test_a_served_reply_still_marks_success(tmp_path):
    world = W.build_world(tmp_path)  # the default upstream answers with content
    try:
        world.paid()
        rid = _openrouter_route(world)
        health = world.gw.health
        health.mark_failure(rid)
        health.mark_failure(rid)
        row = await _ask(world)
        assert row["route_id"] == rid
        assert row["pricing_policy"] != "supplier_reported_nothing_used"
        assert row["bill_pico"] > 0
        # The answer cleared the streak: one more failure does not open the circuit.
        health.mark_failure(rid)
        assert health.healthy(rid)
    finally:
        await world.aclose()


async def test_an_aggregator_reply_with_content_and_a_zero_report_is_not_charged(tmp_path):
    world = W.build_world(tmp_path, openrouter=_zero(chunks=["Paris."]))
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
        assert r.status_code == 200, r.text
        assert r.json()["choices"][0]["message"]["content"] == "Paris."
        (row,) = world.rows()
        assert row["pricing_policy"] == "supplier_zero_with_content"
        assert row["bill_pico"] == 0
        assert world.gw.stats.anomalies.get("supplier_zero_with_content") == 1
    finally:
        await world.aclose()


async def test_a_zero_frame_without_a_cost_is_still_estimated(tmp_path):
    up = _zero()
    up.cost_text = None
    world = W.build_world(tmp_path, openrouter=up)
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
        assert r.status_code == 200, r.text
        (row,) = world.rows()
        assert row["pricing_policy"] != "supplier_reported_nothing_used"
        assert row["estimated"] == 1 and row["input_tokens"] > 0
        assert world.gw.stats.anomalies.get("usage_not_credible") == 1
    finally:
        await world.aclose()


# ---- what counts as "nothing else reported or delivered" (review of 2026-11-29)


async def test_a_zero_frame_with_a_total_is_estimated_not_settled_at_zero(tmp_path):
    """``total_tokens: 500`` beside zero counts and a zero cost reports something: the
    frame is not an explicit zero; estimated and marked, as any frame that is not credible."""
    up = _zero()
    up.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 500}
    world = W.build_world(tmp_path, openrouter=up)
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
        assert r.status_code == 200, r.text
        (row,) = world.rows()
        assert row["pricing_policy"] != "supplier_reported_nothing_used"
        assert row["estimated"] == 1 and row["input_tokens"] > 0
        assert world.gw.stats.anomalies.get("usage_not_credible") == 1
    finally:
        await world.aclose()


def _post_args(endpoint: str, stream: bool) -> tuple[str, dict]:
    if endpoint == "chat":
        return "/v1/chat/completions", W.chat(model=W.MODEL, stream=stream)
    return "/v1/messages", W.messages(model=W.MODEL, stream=stream)


def _assert_zero_with_content_estimated(world) -> None:
    """Buyer billed 0; what the supplier may charge us is the estimate, kept and marked;
    the anomaly kept."""
    (row,) = world.rows()
    assert row["state"] == "settled"
    assert row["pricing_policy"] == "supplier_zero_with_content"
    assert row["bill_pico"] == 0 and row["miner_earn_pico"] == 0
    assert row["estimated"] == 1 and row["cost_source"] == "estimated"
    assert row["input_tokens"] > 0 and row["output_tokens"] > 0
    assert row["cost_pico"] > 0
    assert world.gw.stats.anomalies.get("supplier_zero_with_content") == 1
    assert world.gw.stats.anomalies.get("usage_not_credible") == 1


@pytest.mark.parametrize("endpoint", ["chat", "messages"])
@pytest.mark.parametrize("stream", [False, True])
async def test_streamed_reasoning_then_a_zero_frame_is_content(tmp_path, endpoint, stream):
    """Reasoning the upstream streamed is work done, so a zero frame after it cannot be
    true: not settled as nothing used. The buyer pays nothing and the cost is estimated."""
    world = W.build_world(tmp_path, openrouter=_zero(reasoning=["Let me think. " * 20]))
    try:
        world.paid()
        path, body = _post_args(endpoint, stream)
        r = await world.post(path, body)
        assert r.status_code == 200, r.text
        _assert_zero_with_content_estimated(world)
    finally:
        await world.aclose()


@pytest.mark.parametrize("stream", [False, True])
async def test_content_with_a_zero_frame_on_an_aggregator_keeps_the_estimated_cost(
    tmp_path, stream
):
    """A non-miner route: the buyer is billed 0, and Fugal's cost to the supplier is the
    estimate (estimated, not the reported zero), so the ledger shows what we may owe."""
    world = W.build_world(tmp_path, openrouter=_zero(chunks=["Paris."]))
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, stream=stream))
        assert r.status_code == 200, r.text
        assert "Paris." in r.text
        _assert_zero_with_content_estimated(world)
    finally:
        await world.aclose()


async def test_a_zero_frame_followed_by_an_error_is_not_delivered_at_the_estimate(tmp_path):
    """An error after the zero frame: the rule does not apply. As before it: the buyer gets
    the error and is not billed; the cost is estimated and kept (``not_delivered``)."""
    up = _zero(tail=b'data: {"error": {"message": "upstream went away"}}\n\n', send_done=False)
    world = W.build_world(tmp_path, openrouter=up)
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
        assert r.status_code == 503, r.text
        (row,) = world.rows()
        assert row["pricing_policy"] == "not_delivered"
        assert row["bill_pico"] == 0
        assert row["estimated"] == 1 and row["input_tokens"] > 0 and row["cost_pico"] > 0
    finally:
        await world.aclose()


async def test_content_then_a_zero_frame_then_an_error_bills_nothing_keeps_the_estimate(tmp_path):
    """A non-miner route, streamed: text reached the buyer, then the zero frame, then an
    upstream error. The buyer pays 0 (before the rule, at 124f1aa, they paid an estimate);
    the estimated cost is kept as what we may owe the supplier."""
    up = _zero(
        chunks=["Paris."],
        tail=b'data: {"error": {"message": "upstream went away"}}\n\n',
        send_done=False,
    )
    world = W.build_world(tmp_path, openrouter=up)
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, stream=True))
        assert r.status_code == 200 and "Paris." in r.text
        (row,) = world.rows()
        assert row["pricing_policy"] == "supplier_zero_with_content"
        assert row["bill_pico"] == 0
        assert row["estimated"] == 1 and row["cost_source"] == "estimated"
        assert row["input_tokens"] > 0 and row["cost_pico"] > 0
    finally:
        await world.aclose()
