"""The miner relay supplier serving an Anthropic-shaped upstream, end to end through the fake
relay (strict header allowlist, the key injected as ``x-api-key``) and a fake Anthropic
upstream speaking the DOCUMENTED Messages format (hand-written, not captured). Nothing
leaves the process."""

from __future__ import annotations

import json
import pathlib
import time

import httpx
import pytest

from fugal_gateway.contracts import relay as contract
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import CostSource, DeltaKind, UpstreamRequest
from fugal_gateway.registry.probes import ProbePlan
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.suppliers.base import MSG_UPSTREAM_ERROR, StreamAccount
from fugal_gateway.suppliers.miner_relay import F_RECEIPT, MinerRelaySupplier, ReceiptVerdict
from tests.fakes.upstream import FakeAnthropicUpstream
from tests.suppliers.test_miner_relay_helpers import (
    PRODUCT,
    TD_HEX,
    Clock,
    Net,
    collect,
    make_relay,
    receipt_headers,
    route_doc,
    worker_doc,
    write,
)

CLAUDE = "claude-example-1"
CLAUDE_PRODUCT = "anthropic/claude-example-1"
FIX = pathlib.Path(__file__).parent.parent / "fixtures" / "outbound"

# The relay image's upstreams.json, hosts replaced (same shape as the real file).
UPSTREAMS = {
    "schema": "fugal.inference.upstreams/1",
    "upstreams": [
        {
            "provider": "anthropic",
            "class": "maker",
            "host": "api.anthropic.example",
            "paths": ["/v1/messages"],
            "auth": "x-api-key",
            "wire": "anthropic",
        },
        {
            "provider": "openai",
            "class": "maker",
            "host": "api.openai.example",
            "paths": ["/v1/chat/completions", "/v1/responses"],
            "auth": "bearer",
            "wire": "openai",
        },
    ],
}


class World:
    def __init__(self, tmp_path):
        self.relay = make_relay(1, providers=("openai", "anthropic"))
        self.upstream = FakeAnthropicUpstream()
        self.relay.upstreams["anthropic"] = self.upstream
        self.relay.auth_styles = {"anthropic": "x-api-key"}
        self.relay.wires = {"anthropic": "anthropic"}
        self.relay.strict_headers = True
        self.net = Net(self.relay)
        self.path = tmp_path / "snap.json"
        claude = route_doc("wk_1", provider="anthropic", product=CLAUDE_PRODUCT)
        claude["upstream_model"] = CLAUDE
        write(self.path, [worker_doc(self.relay, "wk_1", [route_doc("wk_1"), claude])])
        self.calls = []
        self.health = HealthRegistry(failure_threshold=1, clock=lambda: 0.0)
        self.supplier = MinerRelaySupplier(
            self.path,
            plan=ProbePlan.from_upstreams(UPSTREAMS),
            health=self.health,
            transport_factory=self.net.factory,
            clock=Clock(),
            td_keys={"wk_1": TD_HEX}.get,
            on_call=self.calls.append,
        )

    def route(self):
        (r,) = [r for r in self.supplier.routes() if r.product_id == CLAUDE_PRODUCT]
        return r


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def request(stream=True, **kw) -> UpstreamRequest:
    kw.setdefault("messages", [{"role": "user", "content": "hello"}])
    return UpstreamRequest(model=CLAUDE, max_tokens=64, stream=stream, **kw)


def account(deltas) -> StreamAccount:
    acct = StreamAccount()
    for d in deltas:
        acct.observe(d)
    return acct


def test_anthropic_routes_are_served(world):
    ids = sorted(r.route_id for r in world.supplier.routes())
    assert ids == [f"miner:wk_1:anthropic:{CLAUDE_PRODUCT}", f"miner:wk_1:openai:{PRODUCT}"]
    r = world.route()
    assert r.upstream_model == CLAUDE and r.cost_source is CostSource.PRICED


async def test_streamed_call_headers_body_and_echo(world):
    deltas = await collect(world.supplier, world.route(), request(), request_id="01JANTHROPIC")
    (sent,) = [r for r in world.relay.requests if r.method == "POST"]
    assert sent.path == "/v1/messages"
    h = sent.headers
    assert h["anthropic-version"] == "2023-06-01"
    assert h["accept"] == "text/event-stream" and h["content-type"] == "application/json"
    assert h[contract.H_PROVIDER] == "anthropic" and h[contract.H_UPSTREAM_MODEL] == CLAUDE
    assert h[contract.H_REQUEST_ID] == "01JANTHROPIC"
    assert h[contract.H_SLOT] in world.relay.slots("anthropic")
    assert "authorization" not in h and "x-api-key" not in h
    # What reached the provider, after the relay's allowlist: the version header survived.
    up = world.upstream.requests[0]
    assert up.headers["anthropic-version"] == "2023-06-01"
    assert up.headers["x-api-key"].startswith("sk-test-not-a-real-key-1-anthropic-")
    assert "authorization" not in up.headers
    assert not any(k.startswith("x-fugal-") for k in up.headers)
    assert up.json == {
        "model": CLAUDE,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    assert "".join(d.text for d in deltas if d.kind is DeltaKind.TEXT) == "Hello, world"
    assert deltas[-1].kind is DeltaKind.DONE and deltas[-1].model_echo == CLAUDE
    assert deltas[-1].finish_reason == "stop"
    call = world.supplier.call_result("01JANTHROPIC")
    assert (call.status, call.completed, call.model_echo) == (200, True, CLAUDE)
    assert call.usage == Usage(input_tokens=12, output_tokens=5)
    assert call.receipt is ReceiptVerdict.ABSENT  # a stream never has one


async def test_tools_system_and_tool_results_in_history(world):
    world.upstream.text_blocks = [["Checking."]]
    world.upstream.tool_uses = [
        {"id": "toolu_1", "name": "get_weather", "input": {"city": "Paris"}},
        {"id": "toolu_2", "name": "get_time", "input": {"tz": "CET"}},
    ]
    history = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "weather?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "toolu_0", "type": "function", "function": {"name": "ls", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_0", "content": "a.txt"},
    ]
    tools = [
        {"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}
    ]
    deltas = await collect(
        world.supplier, world.route(), request(messages=history, tools=tools, tool_choice="auto")
    )
    body = world.upstream.requests[0].json
    assert body["system"] == "be brief"
    assert body["messages"][-1] == {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "toolu_0", "content": "a.txt"}],
    }
    assert body["tools"] == [{"name": "get_weather", "input_schema": {"type": "object"}}]
    assert body["tool_choice"] == {"type": "auto"}
    calls = account(deltas).tool_calls()
    assert [
        (c["id"], c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls
    ] == [
        ("toolu_1", "get_weather", {"city": "Paris"}),
        ("toolu_2", "get_time", {"tz": "CET"}),
    ]
    assert deltas[-1].finish_reason == "tool_calls"


async def test_cache_usage_and_cost_is_the_price_row(world):
    world.upstream.usage = {
        "input_tokens": 20,
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 300,
        "output_tokens": 9,
    }
    route = world.route()
    deltas = await collect(world.supplier, route, request())
    usage = account(deltas).usage
    assert usage == Usage(
        input_tokens=420, output_tokens=9, cached_tokens=300, cache_write_tokens=100
    )
    cost = world.supplier.cost(route, usage, None)
    assert cost.pico == price(route.price, usage) and cost.source is CostSource.PRICED


async def test_mid_stream_error(world):
    world.upstream.text_blocks = [["one", "two", "three"]]
    world.upstream.error_after = 1
    deltas = await collect(world.supplier, world.route(), request(), request_id="rq-err")
    assert [d.kind for d in deltas] == [DeltaKind.TEXT, DeltaKind.ERROR]
    assert deltas[-1].text == MSG_UPSTREAM_ERROR and deltas[-1].retryable is False
    call = world.supplier.call_result("rq-err")
    assert call.completed is False and call.fault is None


async def test_empty_reply(world):
    world.upstream.text_blocks = []
    deltas = await collect(world.supplier, world.route(), request())
    assert [d.kind for d in deltas] == [DeltaKind.USAGE, DeltaKind.DONE]


async def test_model_echo_is_surfaced(world):
    world.upstream.model_echo = "claude-something-else"
    deltas = await collect(world.supplier, world.route(), request())
    assert deltas[-1].model_echo == "claude-something-else"


def _receipt(
    req: httpx.Request, input_tokens: int, output_tokens: int, created: int = 0, read: int = 0
):
    return receipt_headers(
        {
            "request_id": req.headers[contract.H_REQUEST_ID],
            "provider": "anthropic",
            "upstream_host": "api.anthropic.example",
            "model_echo": CLAUDE,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_input_tokens": created,
            "cache_read_input_tokens": read,
            "ts": int(time.time()),
        }
    )


@pytest.mark.parametrize(
    ("signed", "verdict"),
    [
        ((420, 9, 100, 300), ReceiptVerdict.VALID),  # the whole input, cache counts beside
        ((20, 9, 100, 300), ReceiptVerdict.INVALID),  # the old rule: input without cache
        ((420, 9, 0, 0), ReceiptVerdict.INVALID),  # cache counts not what was reported
    ],
)
async def test_whole_reply_and_receipt_on_anthropic_raw_counts(world, signed, verdict):
    """The relay (relay/clouds) signs the whole input (input + cache creation + cache
    read), the internal usage's own rule, and the two cache counts beside it."""
    world.upstream.usage = {
        "input_tokens": 20,
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 300,
        "output_tokens": 9,
    }
    world.net.on_response = lambda req, resp: resp.headers.update(_receipt(req, *signed))
    deltas = await collect(world.supplier, world.route(), request(stream=False), request_id="rq")
    assert [d.kind for d in deltas] == [DeltaKind.TEXT, DeltaKind.USAGE, DeltaKind.DONE]
    assert deltas[0].text == "Hello, world"
    assert world.upstream.requests[0].json.get("stream") is None
    assert world.relay.requests[-1].headers["accept"] == "application/json"
    call = world.supplier.call_result("rq")
    assert call.usage == Usage(
        input_tokens=420, output_tokens=9, cached_tokens=300, cache_write_tokens=100
    )
    assert call.receipt is verdict
    assert call.fault == (F_RECEIPT if verdict is ReceiptVerdict.INVALID else None)


async def test_documented_vector_replayed_through_the_relay(world):
    world.upstream.sse_body = (FIX / "anthropic_stream_tools.sse").read_bytes()
    deltas = await collect(world.supplier, world.route(), request())
    acct = account(deltas)
    assert [c["function"]["name"] for c in acct.tool_calls()] == ["get_weather", "get_time"]
    assert acct.usage == Usage(input_tokens=50, output_tokens=42)
    assert deltas[-1].finish_reason == "tool_calls"


async def test_upstream_status_is_masked_and_retryable(world):
    world.upstream.statuses = [529]
    deltas = await collect(world.supplier, world.route(), request())
    assert [(d.kind, d.retryable) for d in deltas] == [(DeltaKind.ERROR, True)]
    assert "overloaded" not in deltas[0].text.lower()
