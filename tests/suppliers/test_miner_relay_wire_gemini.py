"""The miner relay supplier serving a Gemini-shaped upstream, end to end through the fake
relay (the real relay's model-in-path rule, the ``alt`` query, strict header allowlist, the
key injected as ``x-goog-api-key``) and a fake Gemini upstream speaking the DOCUMENTED
format (hand-written, not captured). Nothing leaves the process."""

from __future__ import annotations

import json
import logging
import pathlib
import time

import httpx
import pytest

from fugal_gateway.contracts import relay as contract
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import CostSource, DeltaKind, UpstreamRequest
from fugal_gateway.registry.probes import ProbePlan
from fugal_gateway.suppliers.base import MSG_UPSTREAM_ERROR, StreamAccount
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier, ReceiptVerdict
from tests.fakes.upstream import FakeGeminiUpstream
from tests.suppliers.test_miner_relay_helpers import (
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

GEMINI = "gemini-example-1"
GEMINI_PRODUCT = "google/gemini-example-1"
FIX = pathlib.Path(__file__).parent.parent / "fixtures" / "outbound"

UPSTREAMS = {
    "schema": "fugal.inference.upstreams/1",
    "upstreams": [
        {
            "provider": "google",
            "class": "maker",
            "host": "generativelanguage.example",
            "paths": ["/v1beta/models"],
            "auth": "x-goog-api-key",
            "wire": "gemini",
        }
    ],
}


class World:
    def __init__(self, tmp_path, upstream_model: str = GEMINI):
        self.relay = make_relay(1, providers=("google",))
        self.upstream = FakeGeminiUpstream()
        self.relay.upstreams["google"] = self.upstream
        self.relay.auth_styles = {"google": "x-goog-api-key"}
        self.relay.wires = {"google": "gemini"}
        self.relay.strict_headers = True
        self.net = Net(self.relay)
        self.targets: list[bytes] = []  # raw request targets as they reached the relay
        self.receipt = None
        self.net.on_response = self._hook
        self.path = tmp_path / "snap.json"
        doc = route_doc("wk_1", provider="google", product=GEMINI_PRODUCT)
        doc["upstream_model"] = upstream_model
        write(self.path, [worker_doc(self.relay, "wk_1", [doc])])
        self.supplier = MinerRelaySupplier(
            self.path,
            plan=ProbePlan.from_upstreams(UPSTREAMS),
            transport_factory=self.net.factory,
            clock=Clock(),
            td_keys={"wk_1": TD_HEX}.get,
        )

    def _hook(self, req: httpx.Request, resp: httpx.Response) -> None:
        self.targets.append(req.url.raw_path)
        if self.receipt is not None and resp.status_code == 200:
            resp.headers.update(self.receipt(req))

    def route(self):
        (r,) = self.supplier.routes()
        return r


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def request(stream=True, **kw) -> UpstreamRequest:
    kw.setdefault("messages", [{"role": "user", "content": "hello"}])
    return UpstreamRequest(model=GEMINI, max_tokens=64, stream=stream, **kw)


def account(deltas) -> StreamAccount:
    acct = StreamAccount()
    for d in deltas:
        acct.observe(d)
    return acct


async def test_streamed_call_path_headers_body_and_echo(world):
    route = world.route()
    assert route.upstream_model == GEMINI and route.product_id == GEMINI_PRODUCT
    deltas = await collect(world.supplier, route, request(), request_id="01JGEMINI")
    assert world.targets == [b"/v1beta/models/gemini-example-1:streamGenerateContent?alt=sse"]
    (sent,) = [r for r in world.relay.requests if r.method == "POST"]
    h = sent.headers
    assert h[contract.H_UPSTREAM_MODEL] == GEMINI and h[contract.H_PROVIDER] == "google"
    assert h["accept"] == "text/event-stream" and "anthropic-version" not in h
    up = world.upstream.requests[0]
    assert up.url == (
        "https://google.upstream.test/v1beta/models/gemini-example-1:streamGenerateContent?alt=sse"
    )
    assert up.headers["x-goog-api-key"].startswith("sk-test-not-a-real-key-1-google-")
    assert "authorization" not in up.headers
    assert up.json == {
        "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
        "generationConfig": {"maxOutputTokens": 64},
    }  # no model and no stream flag in the body
    assert "".join(d.text for d in deltas if d.kind is DeltaKind.TEXT) == "Hello, world"
    assert deltas[-1].kind is DeltaKind.DONE and deltas[-1].model_echo == GEMINI
    assert deltas[-1].finish_reason == "stop"
    call = world.supplier.call_result("01JGEMINI")
    assert (call.completed, call.model_echo, call.usage) == (True, GEMINI, Usage(12, 5, 0))


async def test_tools_system_and_results_in_history(world):
    world.upstream.chunks = ["Checking."]
    world.upstream.function_calls = [
        {"name": "get_weather", "args": {"city": "Paris"}},
        {"name": "get_time", "args": {}},
    ]
    history = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "weather?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c0", "type": "function", "function": {"name": "ls", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c0", "content": "a.txt"},
    ]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }
    ]
    deltas = await collect(
        world.supplier, world.route(), request(messages=history, tools=tools), request_id="RQ7"
    )
    body = world.upstream.requests[0].json
    assert body["systemInstruction"] == {"parts": [{"text": "be brief"}]}
    assert body["contents"][-1] == {
        "role": "user",
        "parts": [{"functionResponse": {"name": "ls", "response": {"content": "a.txt"}}}],
    }
    assert body["tools"][0]["functionDeclarations"][0]["name"] == "get_weather"
    calls = account(deltas).tool_calls()
    assert [
        (c["id"], c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls
    ] == [
        ("call_RQ7_0", "get_weather", {"city": "Paris"}),
        ("call_RQ7_1", "get_time", {}),
    ]
    assert deltas[-1].finish_reason == "tool_calls"


async def test_cache_and_thought_usage_and_cost_is_the_price_row(world):
    world.upstream.usage = {
        "promptTokenCount": 400,
        "candidatesTokenCount": 6,
        "thoughtsTokenCount": 20,
        "cachedContentTokenCount": 300,
        "totalTokenCount": 426,
    }
    route = world.route()
    usage = account(await collect(world.supplier, route, request())).usage
    assert usage == Usage(input_tokens=400, output_tokens=26, cached_tokens=300)
    cost = world.supplier.cost(route, usage, None)
    assert cost.pico == price(route.price, usage) and cost.source is CostSource.PRICED


async def test_whole_reply_path_and_receipt(world):
    world.upstream.usage = {
        "promptTokenCount": 30,
        "candidatesTokenCount": 4,
        "thoughtsTokenCount": 3,
    }
    world.receipt = lambda req: receipt_headers(
        {
            "request_id": req.headers[contract.H_REQUEST_ID],
            "provider": "google",
            "upstream_host": "generativelanguage.example",
            "model_echo": GEMINI,
            "input_tokens": 30,
            "output_tokens": 7,  # the relay adds thoughts to candidates, as the reader does
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "ts": int(time.time()),
        }
    )
    deltas = await collect(world.supplier, world.route(), request(stream=False), request_id="rq")
    assert world.targets == [b"/v1beta/models/gemini-example-1:generateContent"]
    assert [d.kind for d in deltas] == [DeltaKind.TEXT, DeltaKind.USAGE, DeltaKind.DONE]
    assert deltas[0].text == "Hello, world"
    call = world.supplier.call_result("rq")
    assert call.receipt is ReceiptVerdict.VALID and call.fault is None


async def test_mid_stream_error(world):
    world.upstream.chunks = ["a", "b", "c"]
    world.upstream.error_after = 1
    deltas = await collect(world.supplier, world.route(), request())
    assert [d.kind for d in deltas] == [DeltaKind.TEXT, DeltaKind.ERROR]
    assert deltas[-1].text == MSG_UPSTREAM_ERROR and deltas[-1].retryable is False


async def test_empty_reply(world):
    world.upstream.chunks = []
    deltas = await collect(world.supplier, world.route(), request())
    assert [d.kind for d in deltas] == [DeltaKind.USAGE, DeltaKind.DONE]


async def test_model_echo_is_surfaced(world):
    world.upstream.model_echo = "gemini-example-1-002"
    deltas = await collect(world.supplier, world.route(), request())
    assert deltas[-1].model_echo == "gemini-example-1-002"


async def test_models_prefix_is_stripped_for_path_and_header(tmp_path):
    w = World(tmp_path, upstream_model="models/gemini-example-1")
    deltas = await collect(w.supplier, w.route(), request())
    assert deltas[-1].kind is DeltaKind.DONE  # the fake relay's path rule passed
    assert w.relay.requests[-1].headers[contract.H_UPSTREAM_MODEL] == GEMINI


def test_a_model_the_relay_cannot_take_in_a_path_is_left_out(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, "fugal_gateway.suppliers"):
        w = World(tmp_path, upstream_model="google/gemini-example-1")
        assert w.supplier.routes() == ()
    assert any("Gemini model" in r.getMessage() for r in caplog.records)


async def test_documented_vector_replayed_through_the_relay(world):
    world.upstream.sse_body = (FIX / "gemini_stream_text.sse").read_bytes()
    deltas = await collect(world.supplier, world.route(), request())
    assert "".join(d.text for d in deltas if d.kind is DeltaKind.TEXT) == "Hello, world. Done."
    assert account(deltas).usage == Usage(input_tokens=400, output_tokens=26, cached_tokens=300)


async def test_upstream_status_is_masked_and_retryable(world):
    world.upstream.statuses = [503]
    deltas = await collect(world.supplier, world.route(), request())
    assert [(d.kind, d.retryable) for d in deltas] == [(DeltaKind.ERROR, True)]
    assert "RESOURCE_EXHAUSTED" not in deltas[0].text


@pytest.mark.parametrize(
    ("target", "header", "status"),
    [
        ("/v1beta/models/gemini-example-1:generateContent", "gemini-other", 400),
        ("/v1beta/models/gemini-example-1:countTokens", GEMINI, 403),
        ("/v1beta/models/gemini-example-1:generateContent?key=x", GEMINI, 400),
        ("/v1beta/models/gemini-example-1:generateContent", GEMINI, 200),
    ],
)
async def test_the_fake_relay_enforces_the_real_relays_path_rule(world, target, header, status):
    relay = world.relay
    headers = {
        contract.H_NODE_KEY: relay.node_secret,
        contract.H_PROVIDER: "google",
        contract.H_SLOT: relay.slots("google")[0],
        contract.H_UPSTREAM_MODEL: header,
    }
    async with httpx.AsyncClient(transport=relay.transport()) as client:
        resp = await client.post(relay.endpoint + target, json={"contents": []}, headers=headers)
    assert resp.status_code == status
