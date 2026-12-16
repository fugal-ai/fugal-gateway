"""An upstream reply that ends in the upstream's own error with an explicit zero usage
report is an ordinary failed request (lead decision, 2026-12-15).

Found live: Google's RECITATION filter stops a Gemini answer part way. OpenRouter streams
the text it had, then a chunk with ``finish_reason: "error"`` (``native_finish_reason:
"RECITATION"``), then a usage frame with an explicit zero (prompt 0, completion 0, cost 0),
then ``[DONE]``; it bills nothing. The recorded stream is the fixture
``tests/fixtures/outbound/captured_openrouter_recitation_stream.sse``.

Such a reply is settled at zero (``supplier_reported_nothing_used``): the buyer pays 0,
nobody earns, it is not the supplier's anomaly (``supplier_zero_with_content``), and the
buyer is told ``error`` (chat) / ``refusal`` (messages), never a normal ``stop``. The guard
for content with a zero report that did NOT end in an upstream error is unchanged."""

from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass

import httpx
import pytest

from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import CostSource, UpstreamRequest
from fugal_gateway.stream import relay
from fugal_gateway.suppliers import OpenRouterSupplier, RouteSpec
from fugal_gateway.wire import anthropic as wire_a
from fugal_gateway.wire import openai as wire_o
from tests.fakes.upstream import FakeUpstream, RecordedRequest

from . import world as W

FIXTURE = (
    pathlib.Path(__file__).resolve().parents[1]
    / "fixtures"
    / "outbound"
    / "captured_openrouter_recitation_stream.sse"
)
RECORDED_MODEL = b'"model":"google/gemini-3.1-flash-lite"'


def recitation_raw(model: str) -> bytes:
    """The recorded stream, its model echo set to ``model`` (the echo check passes)."""
    raw = FIXTURE.read_bytes()
    assert raw.count(b'"finish_reason":"error"') == 2
    assert b'"native_finish_reason":"RECITATION"' in raw
    return raw.replace(RECORDED_MODEL, b'"model":' + json.dumps(model).encode())


def recitation_text() -> str:
    """The text the recorded stream delivered before the error."""
    out = []
    for line in FIXTURE.read_text().splitlines():
        if not line.startswith("data: {"):
            continue
        for c in json.loads(line[len("data: ") :]).get("choices") or []:
            out.append((c.get("delta") or {}).get("content") or "")
    return "".join(out)


@dataclass
class RawUpstream(FakeUpstream):
    """Answers every call with the recorded RECITATION stream."""

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.requests.append(
            RecordedRequest(request.method, str(request.url), dict(request.headers), body)
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=recitation_raw(body.get("model", "")),
        )


# ---- the relay's classification


@pytest.fixture
def key_env(monkeypatch):
    monkeypatch.setenv("G6_RECITATION_KEY", "sk-test-recitation-not-real")
    return "G6_RECITATION_KEY"


async def test_the_relay_settles_the_recorded_stream_at_zero_not_as_an_anomaly(key_env):
    up = RawUpstream()
    sup = OpenRouterSupplier(
        routes=[RouteSpec(product_id=W.MODEL, price=PriceRow(in_pico=1_000, out_pico=4_000))],
        key_env=key_env,
        transport=up.transport(),
        send_max_price=False,
    )
    (route,) = sup.routes()
    got = []

    async def send(d):
        got.append(d)

    req = UpstreamRequest(
        model=W.MODEL, messages=[{"role": "user", "content": "count"}], max_tokens=4096
    )
    res = await relay(sup, route, req, request_id="r-recitation", send=send)
    assert "".join(d.text for d in got) == recitation_text() != ""
    assert res.completed and res.error is None
    assert res.finish_reason == "error"
    assert res.upstream_error_finish and res.nothing_used
    assert not res.zero_with_content and not res.usage_not_credible and not res.estimated
    assert res.usage == Usage(0, 0)
    assert res.cost.pico == 0 and res.cost.source is CostSource.REPORTED


# ---- the buyer's finish reason


def test_the_buyer_is_told_error_never_stop():
    assert wire_o.chat_finish_reason(None, "error") == "error"
    assert wire_o.chat_finish_reason([{"id": "c"}], "error") == "error"
    assert wire_a.stop_reason(None, "error") == "refusal"
    assert wire_a.stop_reason([{"id": "c"}], "error") == "refusal"
    # Unchanged for every other reason.
    assert wire_o.chat_finish_reason(None, "stop") == "stop"
    assert wire_o.chat_finish_reason(None, None) == "stop"
    assert wire_a.stop_reason(None, "stop") == "end_turn"


# ---- the whole gateway, on its own OpenRouter adapter


def _assert_settled_at_zero(world) -> None:
    (row,) = world.rows()
    assert row["state"] == "settled"
    assert row["pricing_policy"] == "supplier_reported_nothing_used"
    assert (row["input_tokens"], row["output_tokens"], row["estimated"]) == (0, 0, 0)
    assert (row["cost_pico"], row["bill_pico"], row["miner_earn_pico"]) == (0, 0, 0)
    assert not world.gw.stats.anomalies.get("supplier_zero_with_content")
    assert not world.gw.stats.anomalies.get("usage_not_credible")


async def test_chat_not_streamed_gets_the_text_and_error_for_nothing(tmp_path):
    world = W.build_world(tmp_path, openrouter=RawUpstream())
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=4096))
        assert r.status_code == 200, r.text
        choice = r.json()["choices"][0]
        assert choice["finish_reason"] == "error"
        assert choice["message"]["content"] == recitation_text()
        _assert_settled_at_zero(world)
    finally:
        await world.aclose()


async def test_chat_streamed_ends_with_error_for_nothing(tmp_path):
    world = W.build_world(tmp_path, openrouter=RawUpstream())
    try:
        world.paid()
        body = W.chat(model=W.MODEL, max_tokens=4096, stream=True)
        r = await world.post("/v1/chat/completions", body)
        assert r.status_code == 200, r.text
        reasons, text = [], []
        for line in r.text.splitlines():
            if not line.startswith("data: {"):
                continue
            for c in json.loads(line[len("data: ") :]).get("choices") or []:
                text.append((c.get("delta") or {}).get("content") or "")
                if c.get("finish_reason"):
                    reasons.append(c["finish_reason"])
        assert reasons == ["error"]
        assert "".join(text) == recitation_text()
        _assert_settled_at_zero(world)
    finally:
        await world.aclose()


@pytest.mark.parametrize("stream", [False, True])
async def test_messages_ends_with_refusal_for_nothing(tmp_path, stream):
    world = W.build_world(tmp_path, openrouter=RawUpstream())
    try:
        world.paid()
        r = await world.post(
            "/v1/messages", W.messages(model=W.MODEL, max_tokens=4096, stream=stream)
        )
        assert r.status_code == 200, r.text
        if stream:
            assert '"stop_reason": "refusal"' in r.text or '"stop_reason":"refusal"' in r.text
            assert "end_turn" not in r.text
        else:
            assert r.json()["stop_reason"] == "refusal"
        _assert_settled_at_zero(world)
    finally:
        await world.aclose()


async def test_content_with_a_zero_report_and_no_upstream_error_is_still_the_anomaly(tmp_path):
    """The guard stands for a reply that did NOT end in the upstream's error: content, a
    normal finish reason and an explicit zero report is the supplier's anomaly."""
    up = FakeUpstream(
        chunks=["Paris."],
        usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        cost_text="0",
        finish_reason="stop",
    )
    world = W.build_world(tmp_path, openrouter=up)
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
        assert r.status_code == 200, r.text
        assert r.json()["choices"][0]["finish_reason"] == "stop"
        (row,) = world.rows()
        assert row["pricing_policy"] == "supplier_zero_with_content"
        assert world.gw.stats.anomalies.get("supplier_zero_with_content") == 1
    finally:
        await world.aclose()


async def test_an_error_finish_with_real_usage_is_billed_and_told_error(tmp_path):
    """Only the explicit zero report settles at zero: an ``error`` finish whose frame
    reports real usage is billed on it as before; the buyer is still told ``error``."""
    up = FakeUpstream(chunks=["Par"], finish_reason="error", cost_text="0.000412")
    world = W.build_world(tmp_path, openrouter=up)
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
        assert r.status_code == 200, r.text
        assert r.json()["choices"][0]["finish_reason"] == "error"
        (row,) = world.rows()
        assert row["pricing_policy"] != "supplier_reported_nothing_used"
        assert row["bill_pico"] > 0
    finally:
        await world.aclose()
