"""The stream relay, end to end over real adapters and the fake upstream."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import CostSource, Delta, DeltaKind, UpstreamRequest
from fugal_gateway.stream import Relay, StreamResult, estimate_usage, model_matches, relay
from fugal_gateway.suppliers import (
    MSG_UNAVAILABLE,
    MockScript,
    MockSupplier,
    OpenRouterSupplier,
    RouteSpec,
)
from tests.fakes.upstream import FakeUpstream

MODEL = "openai/gpt-test"
ROW = PriceRow(in_pico=1_000, out_pico=4_000)


@pytest.fixture
def key_env(monkeypatch):
    monkeypatch.setenv("G6_RELAY_KEY", "sk-test-relay-not-real")
    return "G6_RELAY_KEY"


def openrouter(up, key_env, price=ROW, *, send_max_price=True):
    sup = OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL, price=price)],
        key_env=key_env,
        transport=up.transport(),
        rand=lambda: 0.0,
        send_max_price=send_max_price,
    )
    return sup, sup.routes()[0]


def req(**kw):
    base = {"model": MODEL, "messages": [{"role": "user", "content": "hello there"}]}
    base.update({"max_tokens": 64, **kw})
    return UpstreamRequest(**base)


class Buyer:
    """A buyer connection: records what reached it; can drop after N deltas."""

    def __init__(self, drop_after: int | None = None):
        self.got: list[Delta] = []
        self.drop_after = drop_after

    async def __call__(self, d: Delta) -> None:
        if self.drop_after is not None and len(self.got) >= self.drop_after:
            raise ConnectionResetError("buyer went away")
        self.got.append(d)


async def test_text_stream_end_to_end(key_env):
    up = FakeUpstream(chunks=["Hello", ", ", "world"], cost_text="0.1")
    sup, route = openrouter(up, key_env)
    buyer = Buyer()
    res = await relay(sup, route, req(), request_id="r1", send=buyer)
    assert "".join(d.text for d in buyer.got) == "Hello, world"
    assert all(d.kind is DeltaKind.TEXT for d in buyer.got)
    assert res.usage == Usage(12, 5, 0)
    assert res.cost.pico == 100_000_000_000 and res.cost.source is CostSource.REPORTED
    assert res.raw_cost == "0.100000000000"
    assert res.first_byte_sent and res.completed and not res.estimated and res.error is None
    assert res.chars_relayed == res.chars_received == len("Hello, world")
    assert res.model_echo == MODEL and not res.model_mismatch
    assert res.finish_reason == "stop" and not res.client_disconnected


async def test_deltas_are_forwarded_as_they_arrive(key_env):
    up = FakeUpstream(chunks=["a", "b", "c"], delay_s=0.05)
    sup, route = openrouter(up, key_env)
    stamps = []

    async def send(d):
        stamps.append(time.monotonic())

    await relay(sup, route, req(), request_id="r", send=send)
    assert len(stamps) == 3 and stamps[-1] - stamps[0] >= 0.08  # not buffered to the end


async def test_tool_call_stream_end_to_end(key_env):
    calls = [
        {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": '{"q": "x"}'}},
        {"id": "c2", "type": "function", "function": {"name": "add", "arguments": '{"a": 1}'}},
    ]
    up = FakeUpstream(chunks=["thinking "], tool_calls=calls)
    sup, route = openrouter(up, key_env)
    buyer = Buyer()
    res = await relay(sup, route, req(), request_id="r", send=buyer)
    kinds = [d.kind for d in buyer.got]
    assert kinds[0] is DeltaKind.TEXT and kinds.count(DeltaKind.TOOL_CALL) == 6
    assert res.tool_calls == calls
    assert res.finish_reason == "tool_calls"


async def test_wrong_model_echo_is_flagged(key_env):
    up = FakeUpstream(model_echo="cheap/substitute-model")
    sup, route = openrouter(up, key_env)
    res = await relay(sup, route, req(), request_id="r", send=Buyer())
    assert res.model_mismatch and res.model_echo == "cheap/substitute-model"
    assert res.expected_model == MODEL


def test_model_matches():
    assert model_matches("openai/gpt-x", "openai/gpt-x")
    assert model_matches("openai/gpt-x", "OpenAI/GPT-X")
    assert model_matches("openai/gpt-x", "gpt-x")
    assert model_matches("gpt-x", "gpt-x-2026-05-01")
    assert model_matches("openai/gpt-x", "gpt-x-20260501")
    assert not model_matches("openai/gpt-x", "openai/gpt-x-mini")
    assert not model_matches("openai/gpt-x", "other/gpt-x")
    assert not model_matches("gpt-x", "gpt-y")


def test_model_matches_tolerates_spelling_that_cannot_name_another_model():
    # Case, a vendor prefix on either side, a date or version stamp on either side.
    for asked, echo in [
        ("openai/gpt-x", "OPENAI/GPT-X"),
        ("gpt-x", "openai/gpt-x"),
        ("openai/gpt-x-2026-05-01", "gpt-x"),
        ("openai/gpt-x", "openai/gpt-x-0613"),
        ("google/gemini-x-pro", "gemini-x-pro-001"),
        ("anthropic/claude-x", "claude-x@20260514"),
        ("anthropic/claude-x-20260514", "anthropic/claude-x"),
        ("mistral/large", "mistral/large-latest"),
        (" openai/gpt-x ", "gpt-x"),
    ]:
        assert model_matches(asked, echo), (asked, echo)
    # Two different stamps, two vendors, or any other change in the name: a mismatch.
    for asked, echo in [
        ("openai/gpt-x-2026-05-01", "openai/gpt-x-2026-06-01"),
        ("mistral/large-2407", "mistral/large-2501"),
        ("openai/gpt-x", "azure/gpt-x"),
        ("openai/gpt-x", "openai/gpt-x-mini-2026-05-01"),
        ("openai/gpt-x", "openai/gpt-xl"),
        ("meta/llama-4", "meta/llama-4-70b"),
        ("deepseek/chat", "deepseek/chat-v3"),
        ("openai/gpt-x", ""),
    ]:
        assert not model_matches(asked, echo), (asked, echo)


async def test_reasoning_counts_as_work_but_is_never_relayed(key_env):
    up = FakeUpstream(reasoning=["mulling it over " * 10], chunks=["a"], cut_after=0)
    sup, route = openrouter(up, key_env)
    buyer = Buyer()
    res = await relay(sup, route, req(), request_id="r", send=buyer)
    assert buyer.got == []  # nothing reached the buyer
    assert res.accepted and res.chars_received == len("mulling it over " * 10)
    assert res.usage is not None and res.usage.output_tokens == 40 and res.estimated
    assert res.retryable and not res.first_byte_sent  # another route may still be tried


async def test_accepted_then_cut_before_anything_still_has_a_prompt_cost(key_env):
    up = FakeUpstream(chunks=["a"], cut_after=0)
    sup, route = openrouter(up, key_env)
    res = await relay(sup, route, req(), request_id="r", send=Buyer())
    assert res.accepted and res.usage is not None and res.usage.output_tokens == 0
    assert res.usage.input_tokens > 0 and res.cost is not None and res.cost.pico > 0
    up = FakeUpstream(statuses=[503] * 5)
    sup, route = openrouter(up, key_env)
    res = await relay(sup, route, req(), request_id="r", send=Buyer())
    assert not res.accepted and res.usage is None


async def test_disconnect_with_late_usage_is_charged_exactly(key_env):
    up = FakeUpstream(chunks=["a", "b", "c", "d"], delay_s=0.02, usage_delay_s=0.3)
    sup, route = openrouter(up, key_env)
    buyer = Buyer(drop_after=1)
    res = await relay(sup, route, req(), request_id="r", send=buyer, grace_s=5)
    assert len(buyer.got) == 1 and res.client_disconnected
    assert res.chars_relayed == 1 and res.chars_received == 4
    assert res.usage == Usage(12, 5, 0) and not res.estimated
    assert res.cost.pico == 100_000_000_000 and res.cost.source is CostSource.REPORTED


async def test_disconnect_with_usage_never_arriving_is_estimated(key_env):
    up = FakeUpstream(chunks=["abcd"] * 50, delay_s=0.1)
    sup, route = openrouter(up, key_env)
    buyer = Buyer(drop_after=1)
    t0 = time.monotonic()
    res = await relay(sup, route, req(), request_id="r", send=buyer, grace_s=0.3)
    assert time.monotonic() - t0 < 2.0  # bounded by the grace, not the whole answer
    assert res.client_disconnected and res.estimated and not res.completed
    assert res.cost.source is CostSource.ESTIMATED
    est = estimate_usage(req(), res.chars_received)
    assert res.usage == est and est.output_tokens >= 1 and est.input_tokens >= 1
    assert res.cost.pico == est.input_tokens * 1_000 + est.output_tokens * 4_000


async def test_done_without_usage_is_estimated(key_env):
    up = FakeUpstream(send_usage=False)
    sup, route = openrouter(up, key_env)
    res = await relay(sup, route, req(), request_id="r", send=Buyer())
    assert res.completed and res.estimated and res.cost.source is CostSource.ESTIMATED


async def test_error_before_first_byte(key_env):
    up = FakeUpstream(statuses=[401])
    sup, route = openrouter(up, key_env)
    buyer = Buyer()
    res = await relay(sup, route, req(), request_id="r", send=buyer)
    assert buyer.got == [] and not res.first_byte_sent
    assert res.error == MSG_UNAVAILABLE and res.retryable
    assert res.usage is None and res.cost is None and not res.estimated


async def test_mid_stream_cut_is_not_retryable_and_is_estimated(key_env):
    up = FakeUpstream(chunks=["abc", "def"], cut_after=1)
    sup, route = openrouter(up, key_env)
    res = await relay(sup, route, req(), request_id="r", send=Buyer())
    assert res.first_byte_sent and res.error and not res.retryable
    assert res.estimated and res.usage.output_tokens == 1


async def test_unpriced_route_reports_unpriced(key_env):
    up = FakeUpstream(send_usage=False)
    sup, route = openrouter(up, key_env, price=None, send_max_price=False)
    res = await relay(sup, route, req(), request_id="r", send=Buyer())
    assert res.cost is None and res.error == "unpriced" and res.estimated


async def test_generator_closed_keeps_usage(key_env):
    up = FakeUpstream(chunks=["a", "b", "c"], delay_s=0.02, usage_delay_s=0.2)
    sup, route = openrouter(up, key_env)
    seen: list[StreamResult] = []

    async def on_result(r):
        seen.append(r)

    rel = Relay(sup, route, req(), request_id="r", on_result=on_result)
    gen = rel.deltas()
    first = await gen.__anext__()
    assert first.text == "a"
    await gen.aclose()  # what a server does to the response generator on disconnect
    res = await rel.result()
    assert res.client_disconnected and not res.estimated
    assert res.usage == Usage(12, 5, 0) and res.cost.pico == 100_000_000_000
    assert seen == [res]


async def test_cancelled_buyer_task_keeps_usage(key_env):
    up = FakeUpstream(chunks=["a", "b", "c"], delay_s=0.05, usage_delay_s=0.2)
    sup, route = openrouter(up, key_env)
    done: asyncio.Future[StreamResult] = asyncio.get_running_loop().create_future()

    async def on_result(r):
        done.set_result(r)

    started = asyncio.Event()

    async def send(d):
        started.set()

    task = asyncio.create_task(
        relay(sup, route, req(), request_id="r", send=send, on_result=on_result)
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    res = await asyncio.wait_for(done, 5)
    assert res.client_disconnected and not res.estimated
    assert res.usage == Usage(12, 5, 0) and res.cost.source is CostSource.REPORTED


async def test_relay_with_mock_supplier_and_priced_cost():
    sup = MockSupplier(
        routes=[RouteSpec(product_id="p", upstream_model="m", price=PriceRow(10, 20))],
        scripts=[MockScript(chunks=["x", "y"], usage=Usage(100, 3, 40))],
    )
    route = sup.routes()[0]
    buyer = Buyer()
    res = await relay(sup, route, req(model="m"), request_id="r", send=buyer)
    assert [d.text for d in buyer.got] == ["x", "y"]
    assert res.cost.pico == 100 * 10 + 3 * 20 and res.cost.source is CostSource.PRICED


async def test_on_result_failure_does_not_break_relay():
    sup = MockSupplier(routes=[RouteSpec(product_id="p", price=PriceRow(1, 1))])

    async def bad(r):
        raise RuntimeError("journal down")

    res = await relay(sup, sup.routes()[0], req(), request_id="r", send=Buyer(), on_result=bad)
    assert res.completed


async def test_fake_upstream_as_asgi_app(key_env):
    up = FakeUpstream(chunks=["via", " asgi"], cost_text="0.1")
    sup = OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL, price=ROW)],
        key_env=key_env,
        transport=httpx.ASGITransport(app=up.asgi_app()),
    )
    buyer = Buyer()
    res = await relay(sup, sup.routes()[0], req(), request_id="r", send=buyer)
    assert "".join(d.text for d in buyer.got) == "via asgi"
    assert res.cost.pico == 100_000_000_000


async def test_cancel_before_consumer_takes_end_still_accounts_once(key_env):
    """Review 8, finding 8: a relay task cancelled after upstream [DONE] while waiting for its
    consumer to read _END still resolves result() and runs on_result once."""
    up = FakeUpstream(chunks=["ok"], cost_text="0.01")
    sup, route = openrouter(up, key_env)
    seen: list[StreamResult] = []

    async def on_result(r: StreamResult) -> None:
        seen.append(r)

    rel = Relay(sup, route, req(), request_id="c-residual", on_result=on_result)
    rel.start()
    for _ in range(100):
        await asyncio.sleep(0.01)
        if rel._queue.qsize() and rel._timeout is None:
            break
    assert rel._task is not None
    rel._task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await rel._task
    assert len(seen) == 1 and seen[0].completed
    res = await asyncio.wait_for(rel.result(), 1.0)
    assert res.completed and res == seen[0]


def test_the_estimate_counts_the_tools_json():
    """Review 6, X09: a request's tools reach the model as text, so the usage-less estimate
    counts their JSON at four characters a token on top of the messages' text."""
    import json

    tools = [
        {
            "type": "function",
            "function": {
                "name": "lookup_weather",
                "description": "The weather in a city, today and the next three days.",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }
    ]
    plain = estimate_usage(req(), 0)
    with_tools = estimate_usage(req(tools=tools), 0)
    chars = len("hello there") + len(json.dumps(tools, ensure_ascii=False))
    assert with_tools.input_tokens == -(-chars // 4)
    assert with_tools.input_tokens > plain.input_tokens + 30
