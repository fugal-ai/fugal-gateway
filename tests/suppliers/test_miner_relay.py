"""The miner relay supplier against fake relays: routes from the snapshot, the call on the
wire, status mapping, receipts, cost, and secrets. Nothing leaves the process."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import time

import httpx
import pytest

from fugal_gateway.billing.pricing import PricingConfig, compute_charge
from fugal_gateway.contracts import relay as contract
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    DeltaKind,
    PayTier,
    Supplier,
    SupplierClass,
)
from fugal_gateway.registry.probes import ProbePlan, ProviderWire
from fugal_gateway.selection.health import OPEN, HealthRegistry
from fugal_gateway.suppliers.base import MSG_UNAVAILABLE, MSG_UNREACHABLE
from fugal_gateway.suppliers.miner_relay import (
    F_NODE_KEY,
    F_PROVIDER,
    F_PROVIDER_KEY,
    F_RECEIPT,
    F_SLOT,
    F_TLS_PIN,
    MinerRelaySupplier,
    ReceiptVerdict,
)
from tests.suppliers.test_miner_relay_helpers import (
    PRODUCT,
    PROMPT,
    RETAIL,
    T0,
    TD_HEX,
    Clock,
    Net,
    collect,
    make_relay,
    receipt_headers,
    request,
    route_doc,
    worker_doc,
    write,
)


@pytest.fixture
def setup(tmp_path):
    relay = make_relay(1)
    net = Net(relay)
    path = tmp_path / "registry_snapshot.json"
    write(path, [worker_doc(relay, "wk_1")])
    clock = Clock()
    health = HealthRegistry(failure_threshold=1, clock=lambda: float(clock.t))
    supplier = MinerRelaySupplier(
        path, health=health, transport_factory=net.factory, clock=clock, td_keys={}.get
    )
    return supplier, relay, net, path, clock, health


def only_route(supplier):
    (route,) = supplier.routes()
    return route


# ------------------------------------------------------------------ routes


def test_is_a_supplier(setup):
    supplier = setup[0]
    assert isinstance(supplier, Supplier)
    assert supplier.cls is SupplierClass.MINER and supplier.supplier_id == "miner"


def test_one_route_per_eligible_offer(tmp_path):
    a, b = make_relay(1, providers=("openai", "other")), make_relay(2)
    path = tmp_path / "snap.json"
    write(
        path,
        [
            worker_doc(
                a,
                "wk_a",
                [
                    route_doc("wk_a", discount_bp=500),
                    route_doc("wk_a", provider="other", product="example/open-70b"),
                ],
            ),
            worker_doc(b, "wk_b", [route_doc("wk_b", discount_bp=2000)]),
        ],
    )
    supplier = MinerRelaySupplier(path, clock=Clock())
    routes = {r.route_id: r for r in supplier.routes()}
    assert set(routes) == {
        f"miner:wk_a:openai:{PRODUCT}",
        "miner:wk_a:other:example/open-70b",
        f"miner:wk_b:openai:{PRODUCT}",
    }
    r = routes[f"miner:wk_b:openai:{PRODUCT}"]
    assert (r.cls, r.supplier_id, r.cost_source) == (
        SupplierClass.MINER,
        "miner",
        CostSource.PRICED,
    )
    assert (r.miner_hotkey, r.worker_id) == (b.hotkey, "wk_b")
    assert (r.price.in_pico, r.price.out_pico) == (80_000, 160_000)  # retail less 20%
    assert r.upstream_model == PRODUCT and r.product_id == PRODUCT


def test_snapshot_is_reloaded_when_the_file_changes(setup, tmp_path):
    supplier, relay, _net, path, clock, _ = setup
    assert [r.worker_id for r in supplier.routes()] == ["wk_1"]
    other = make_relay(2)
    clock.t += 5
    write(path, [worker_doc(relay, "wk_1"), worker_doc(other, "wk_2")], written_at=clock.t)
    assert sorted(r.worker_id for r in supplier.routes()) == ["wk_1", "wk_2"]


def test_stale_snapshot_gives_no_routes(setup, caplog):
    supplier, _relay, _net, _path, clock, _ = setup
    assert supplier.routes()
    clock.t = T0 + supplier.max_age_s + 1  # the control process stopped writing
    with caplog.at_level(logging.ERROR, "fugal_gateway.suppliers"):
        assert supplier.routes() == ()
        assert supplier.routes() == ()
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "stale" in errors[0].getMessage()  # once per change of state
    assert supplier.status()["snapshot"] == "stale"


def test_snapshot_stale_at_load_and_from_the_future(tmp_path):
    relay = make_relay(1)
    path = tmp_path / "snap.json"
    write(path, [worker_doc(relay, "wk_1")], written_at=T0 - 1000)
    assert MinerRelaySupplier(path, clock=Clock()).routes() == ()
    write(path, [worker_doc(relay, "wk_1")], written_at=T0 + 1000)
    assert MinerRelaySupplier(path, clock=Clock()).routes() == ()


def test_malformed_snapshot_never_keeps_old_routes(setup, caplog):
    supplier, _relay, _net, path, _clock, _ = setup
    assert supplier.routes()
    with caplog.at_level(logging.ERROR, "fugal_gateway.suppliers"):
        path.write_bytes(b'{"schema": "fugal.gateway.registry_snapshot/1", "workers": [')
        assert supplier.routes() == ()
        path.write_text('{"schema": "something/else", "version": 1, "written_at": 1}')
        assert supplier.routes() == ()
    assert any("malformed" in r.getMessage() for r in caplog.records)
    assert supplier.status() == {"snapshot": "malformed", "detail": supplier.status()["detail"],
                                 "workers": 0, "routes": 0}  # fmt: skip


def test_missing_snapshot_and_recovery(setup):
    supplier, relay, _net, path, _clock, _ = setup
    os.unlink(path)
    assert supplier.routes() == ()
    assert supplier.status()["snapshot"] == "missing"
    write(path, [worker_doc(relay, "wk_1")])
    assert len(supplier.routes()) == 1
    status = supplier.status()
    assert (status["snapshot"], status["workers"], status["routes"]) == ("ok", 1, 1)


def test_providers_of_an_unsupported_wire_are_left_out(tmp_path, caplog):
    # M6b: the anthropic and gemini wires are served now (tests/suppliers/
    # test_miner_relay_wire_*.py); a wire this adapter does not know is still left out.
    relay = make_relay(1, providers=("openai", "other"))
    path = tmp_path / "snap.json"
    write(
        path,
        [
            worker_doc(
                relay,
                "wk_1",
                [route_doc("wk_1"), route_doc("wk_1", provider="other", product="x/other")],
            )
        ],
    )
    plan = ProbePlan(wires={"other": ProviderWire("future", None, "/v1/future")})
    with caplog.at_level(logging.WARNING, "fugal_gateway.suppliers"):
        supplier = MinerRelaySupplier(path, clock=Clock(), plan=plan)
        assert [r.route_id for r in supplier.routes()] == [f"miner:wk_1:openai:{PRODUCT}"]
    assert any("future wire" in r.getMessage() for r in caplog.records)


# ------------------------------------------------------------------ the call


async def test_headers_and_body_on_the_wire(setup):
    supplier, relay, _net, *_ = setup
    route = only_route(supplier)
    deltas = await collect(supplier, route, request(), request_id="01JREQUESTIDXXXXXXXXXXXXXX")
    assert [d.kind for d in deltas][-1] is DeltaKind.DONE
    (sent,) = [r for r in relay.requests if r.method == "POST"]
    assert sent.path == "/v1/chat/completions"
    h = sent.headers
    assert h[contract.H_NODE_KEY] == relay.node_secret
    assert h[contract.H_PROVIDER] == "openai"
    assert h[contract.H_SLOT] in relay.slots("openai")
    assert h[contract.H_REQUEST_ID] == "01JREQUESTIDXXXXXXXXXXXXXX"
    assert h[contract.H_UPSTREAM_MODEL] == PRODUCT
    assert "authorization" not in h and "x-api-key" not in h
    assert h["content-type"] == "application/json" and h["accept"] == "text/event-stream"
    # What reached the provider: the miner's key, the OpenAI body, no gateway header.
    upstream = relay.upstreams["openai"].requests[0]
    assert upstream.json["model"] == PRODUCT and upstream.json["stream"] is True
    assert upstream.json["messages"] == [{"role": "user", "content": PROMPT}]
    assert upstream.json["stream_options"] == {"include_usage": True}
    assert upstream.headers["authorization"].startswith("Bearer sk-test-not-a-real-key-1")
    assert not any(k.startswith("x-fugal-") for k in upstream.headers)


async def test_stream_and_whole_reply_parse_into_deltas(setup):
    supplier, relay, *_ = setup
    route = only_route(supplier)
    relay.upstreams["openai"].chunks = ["Hel", "lo"]
    deltas = await collect(supplier, route, request(stream=True))
    assert "".join(d.text for d in deltas if d.kind is DeltaKind.TEXT) == "Hello"
    usage = [d.usage for d in deltas if d.kind is DeltaKind.USAGE]
    assert usage == [Usage(input_tokens=12, output_tokens=5)]
    assert deltas[-1].kind is DeltaKind.DONE and deltas[-1].model_echo == PRODUCT
    deltas = await collect(supplier, route, request(stream=False), request_id="r2")
    assert [d.kind for d in deltas] == [DeltaKind.TEXT, DeltaKind.USAGE, DeltaKind.DONE]
    assert deltas[0].text == "Hello" and deltas[0].model_echo == PRODUCT
    call = supplier.call_result("r2")
    assert (call.status, call.completed, call.model_echo) == (200, True, PRODUCT)
    assert call.usage == Usage(input_tokens=12, output_tokens=5)


async def test_model_echo_is_surfaced(setup):
    supplier, relay, *_ = setup
    relay.upstreams["openai"].model_echo = "someone/else"
    deltas = await collect(supplier, only_route(supplier), request())
    assert deltas[-1].model_echo == "someone/else"


async def test_slots_take_turns(setup):
    supplier, relay, *_ = setup
    route = only_route(supplier)
    for i in range(4):
        await collect(supplier, route, request(), request_id=f"r{i}")
    used = [r.headers[contract.H_SLOT] for r in relay.requests if r.method == "POST"]
    s0, s1 = relay.slots("openai")
    assert used == [s0, s1, s0, s1]
    keys = [r.headers["authorization"] for r in relay.forwarded]
    assert keys[0] != keys[1] and keys[0] == keys[2]


async def test_one_pinned_client_per_worker_is_reused(setup):
    supplier, _relay, net, *_ = setup
    route = only_route(supplier)
    for i in range(3):
        await collect(supplier, route, request(), request_id=f"r{i}")
    assert net.made == ["wk_1"]
    await supplier.aclose()


async def test_a_worker_gone_from_the_snapshot_is_not_called(setup):
    supplier, relay, _net, path, *_ = setup
    route = only_route(supplier)
    write(path, [worker_doc(make_relay(2), "wk_2")])
    deltas = await collect(supplier, route, request())
    assert [(d.kind, d.retryable) for d in deltas] == [(DeltaKind.ERROR, True)]
    assert relay.requests == []


async def test_stale_snapshot_stops_calls_too(setup):
    supplier, relay, _net, _path, clock, _ = setup
    route = only_route(supplier)
    clock.t += supplier.max_age_s + 1
    deltas = await collect(supplier, route, request())
    assert deltas[0].kind is DeltaKind.ERROR and relay.requests == []


# ------------------------------------------------------------------ statuses and health


def two_provider_setup(tmp_path):
    relay = make_relay(1, providers=("openai", "other"))
    path = tmp_path / "snap.json"
    routes = [route_doc("wk_1"), route_doc("wk_1", provider="other", product="example/open-70b")]
    write(path, [worker_doc(relay, "wk_1", routes)])
    clock = Clock()
    health = HealthRegistry(failure_threshold=1, clock=lambda: float(clock.t))
    net = Net(relay)
    supplier = MinerRelaySupplier(path, health=health, transport_factory=net.factory, clock=clock)
    by_provider = {r.route_id.split(":")[2]: r for r in supplier.routes()}
    return supplier, relay, health, by_provider


@pytest.mark.parametrize(
    ("switch", "status", "fault"),
    [
        ("wrong_node_key", 401, F_NODE_KEY),
        ("wrong_slot", 421, F_SLOT),
        ("key_missing", 501, F_PROVIDER),
    ],
)
async def test_relay_refusals_are_worker_faults(tmp_path, switch, status, fault):
    supplier, relay, health, routes = two_provider_setup(tmp_path)
    if switch == "key_missing":
        relay.key_missing = {"openai"}
    else:
        setattr(relay, switch, True)
    deltas = await collect(supplier, routes["openai"], request(), request_id="rq")
    assert [(d.kind, d.text, d.retryable) for d in deltas] == [
        (DeltaKind.ERROR, MSG_UNAVAILABLE, True)
    ]
    call = supplier.call_result("rq")
    assert (call.status, call.fault, call.saturated) == (status, fault, False)
    # Every route of the worker is marked, not only the one called.
    assert {health.state(r.route_id) for r in routes.values()} == {OPEN}


async def test_a_providers_401_is_the_miners_key_not_the_node_key(tmp_path):
    # Seen through a real TDX relay (testnet run 2026-11-27): the provider refuses the
    # miner's key with its own 401, which the relay passes through unchanged. A worker
    # fault, named for the key it is about.
    supplier, relay, health, routes = two_provider_setup(tmp_path)
    relay.upstreams["openai"].statuses = [401]
    relay.upstreams[
        "openai"
    ].error_body = b'{"error":{"message":"Incorrect API key","code":"invalid_api_key"}}'
    deltas = await collect(supplier, routes["openai"], request(), request_id="rq")
    assert [(d.kind, d.retryable) for d in deltas] == [(DeltaKind.ERROR, True)]
    call = supplier.call_result("rq")
    assert (call.status, call.fault) == (401, F_PROVIDER_KEY)
    assert {health.state(r.route_id) for r in routes.values()} == {OPEN}


async def test_429_marks_the_providers_routes_saturated_once_every_key_slot_is(tmp_path):
    """2026-12-13: a 429 parks the key slot it came from; the worker's routes for that
    provider are saturated only when every one of its slots (two here) is parked."""
    supplier, relay, health, routes = two_provider_setup(tmp_path)
    relay.saturated = True
    deltas = await collect(supplier, routes["openai"], request(), request_id="rq")
    assert [(d.kind, d.text, d.retryable) for d in deltas] == [
        (DeltaKind.ERROR, MSG_UNAVAILABLE, True)
    ]
    call = supplier.call_result("rq")
    assert (call.status, call.fault, call.saturated) == (429, None, False)
    assert not health.saturated(routes["openai"].route_id)  # its other key is free
    await collect(supplier, routes["openai"], request(), request_id="rq2")
    call = supplier.call_result("rq2")
    assert (call.status, call.fault, call.saturated) == (429, None, True)
    assert health.saturated(routes["openai"].route_id)
    assert not health.saturated(routes["other"].route_id)  # another provider's key
    assert health.healthy(routes["openai"].route_id)  # busy, not broken


async def test_a_conversation_goes_to_the_same_key_slot_every_turn(tmp_path):
    """2026-12-13: the conversation's key picks one key slot (its upstream account, where
    its prompt cache is); without a key, round robin."""
    supplier, relay, health, routes = two_provider_setup(tmp_path)
    keyed = dataclasses.replace(request(), affinity_key="conv-abc")
    for i in range(4):
        await collect(supplier, routes["openai"], keyed, request_id=f"k{i}")
    used = {supplier.call_result(f"k{i}").slot for i in range(4)}
    assert len(used) == 1
    for i in range(4):
        await collect(supplier, routes["openai"], request(), request_id=f"r{i}")
    assert len({supplier.call_result(f"r{i}").slot for i in range(4)}) == 2


async def test_an_upstream_error_is_not_a_worker_fault(tmp_path):
    supplier, relay, health, routes = two_provider_setup(tmp_path)
    relay.upstreams["openai"].statuses = [500]
    deltas = await collect(supplier, routes["openai"], request(), request_id="rq")
    assert deltas[0].kind is DeltaKind.ERROR and "500" in deltas[0].text
    assert supplier.call_result("rq").fault is None
    assert health.healthy(routes["openai"].route_id)  # the caller decides


async def test_spki_mismatch_is_a_worker_fault_with_no_fallback(setup):
    supplier, relay, _net, _path, _clock, health = setup
    route = only_route(supplier)
    relay.rotate_tls()  # the relay now presents another key than the snapshot pins
    deltas = await collect(supplier, route, request(), request_id="rq")
    assert [(d.kind, d.text, d.retryable) for d in deltas] == [
        (DeltaKind.ERROR, MSG_UNAVAILABLE, True)
    ]
    assert supplier.call_result("rq").fault == F_TLS_PIN
    assert health.state(route.route_id) == OPEN
    assert relay.requests == []  # nothing, so not the node secret, was sent


async def test_unreachable_relay(setup):
    supplier, relay, *_ = setup
    relay.down = True
    deltas = await collect(supplier, only_route(supplier), request(), request_id="rq")
    assert deltas[0].kind is DeltaKind.ERROR and deltas[0].retryable
    assert supplier.call_result("rq").fault is None


async def test_cut_stream_after_bytes_is_not_retryable(setup):
    supplier, relay, *_ = setup
    relay.upstreams["openai"].chunks = ["a", "b", "c"]
    relay.upstreams["openai"].cut_after = 1
    deltas = await collect(supplier, only_route(supplier), request())
    assert deltas[0].kind is DeltaKind.TEXT
    assert deltas[-1].kind is DeltaKind.ERROR and deltas[-1].retryable is False


# ------------------------------------------------------------------ cost


def test_cost_is_the_price_row_and_passes_the_pricing_policy(setup):
    supplier = setup[0]
    route = only_route(supplier)
    usage = Usage(input_tokens=1234, output_tokens=567, cached_tokens=0)
    cost = supplier.cost(route, usage, raw_cost="0.5")  # a reported cost is ignored
    assert cost == Cost(pico=price(route.price, usage), source=CostSource.PRICED)
    charge = compute_charge(route, usage, cost, RETAIL, PayTier.PAID, PricingConfig())
    assert charge.policy == "market"
    assert charge.miner_earn_pico == cost.pico == charge.cost_pico
    assert charge.bill_pico <= price(RETAIL, usage)
    assert charge.bill_pico >= cost.pico


# ------------------------------------------------------------------ receipts


def receipt_fields(req: httpx.Request, **over):
    fields = {
        "request_id": req.headers[contract.H_REQUEST_ID],
        "provider": req.headers[contract.H_PROVIDER],
        "upstream_host": "openai.upstream.test",
        "model_echo": PRODUCT,
        "input_tokens": 12,
        "output_tokens": 5,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "ts": int(time.time()),
    }
    fields.update(over)
    return fields


def receipts_setup(tmp_path, *, td_keys=None):
    relay = make_relay(1)
    path = tmp_path / "snap.json"
    write(path, [worker_doc(relay, "wk_1")])
    clock = Clock()
    health = HealthRegistry(failure_threshold=1, clock=lambda: float(clock.t))
    net = Net(relay)
    calls = []
    supplier = MinerRelaySupplier(
        path,
        health=health,
        transport_factory=net.factory,
        clock=clock,
        td_keys=td_keys if td_keys is not None else {"wk_1": TD_HEX}.get,
        on_call=calls.append,
    )
    return supplier, net, health, calls


def stamp(net: Net, make):
    def hook(req, resp):
        resp.headers.update(make(req))

    net.on_response = hook


async def test_receipt_valid(tmp_path):
    supplier, net, health, calls = receipts_setup(tmp_path)
    stamp(net, lambda req: receipt_headers(receipt_fields(req)))
    route = only_route(supplier)
    await collect(supplier, route, request(stream=False), request_id="rq")
    assert supplier.call_result("rq").receipt is ReceiptVerdict.VALID
    assert [c.request_id for c in calls] == ["rq"] and calls[0].receipt is ReceiptVerdict.VALID
    assert health.healthy(route.route_id)


async def test_receipt_absent_is_not_a_fault(tmp_path):
    supplier, _net, health, _ = receipts_setup(tmp_path)
    route = only_route(supplier)
    await collect(supplier, route, request(stream=False), request_id="whole")
    await collect(supplier, route, request(stream=True), request_id="streamed")
    for rid in ("whole", "streamed"):
        call = supplier.call_result(rid)
        assert (call.receipt, call.fault) == (ReceiptVerdict.ABSENT, None)
    assert health.healthy(route.route_id)


@pytest.mark.parametrize(
    "tamper",
    ["other_key", "request_id", "provider", "model_echo", "tokens", "half", "not_canonical"],
)
async def test_receipt_invalid_is_a_worker_fault(tmp_path, tamper):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    supplier, net, health, _ = receipts_setup(tmp_path)

    def make(req):
        if tamper == "other_key":
            return receipt_headers(receipt_fields(req), key=Ed25519PrivateKey.generate())
        if tamper == "half":
            return {contract.H_RECEIPT: receipt_headers(receipt_fields(req))[contract.H_RECEIPT]}
        if tamper == "not_canonical":
            import base64
            import json

            from tests.suppliers.test_miner_relay_helpers import TD_KEY

            payload = json.dumps(receipt_fields(req), indent=1).encode()
            return {
                contract.H_RECEIPT: base64.b64encode(TD_KEY.sign(payload)).decode(),
                "x-fugal-receipt-payload": base64.b64encode(payload).decode(),
            }
        over = {
            "request_id": {"request_id": "01JSOMEONEELSE"},
            "provider": {"provider": "anthropic"},
            "model_echo": {"model_echo": "someone/else"},
            "tokens": {"output_tokens": 5000},
        }[tamper]
        return receipt_headers(receipt_fields(req, **over))

    stamp(net, make)
    route = only_route(supplier)
    deltas = await collect(supplier, route, request(stream=False), request_id="rq")
    assert deltas[-1].kind is DeltaKind.DONE  # the answer itself still arrives
    call = supplier.call_result("rq")
    assert (call.receipt, call.fault) == (ReceiptVerdict.INVALID, F_RECEIPT)
    assert health.state(route.route_id) == OPEN


async def test_receipt_without_a_td_key_is_unverifiable(tmp_path):
    supplier, net, health, _ = receipts_setup(tmp_path, td_keys=lambda wid: None)
    stamp(net, lambda req: receipt_headers(receipt_fields(req)))
    route = only_route(supplier)
    await collect(supplier, route, request(stream=False), request_id="rq")
    call = supplier.call_result("rq")
    assert (call.receipt, call.fault) == (ReceiptVerdict.UNVERIFIABLE, None)
    assert health.healthy(route.route_id)


# ------------------------------------------------------------------ secrets


async def test_no_secret_in_logs_or_errors(tmp_path, caplog):
    supplier, relay, health, routes = two_provider_setup(tmp_path)
    route = routes["openai"]
    secret = relay.node_secret
    slots = relay.slots("openai") + relay.slots("other")
    errors: list[str] = []
    with caplog.at_level(logging.DEBUG):
        await collect(supplier, route, request(), request_id="ok")
        await collect(supplier, route, request(stream=False), request_id="ok2")
        for switch in ("wrong_node_key", "wrong_slot", "saturated", "down"):
            setattr(relay, switch, True)
            for d in await collect(supplier, route, request(), request_id=switch):
                errors.append(d.text)
            setattr(relay, switch, False)
        relay.rotate_tls()
        for d in await collect(supplier, route, request(), request_id="pin"):
            errors.append(d.text)
        # A library error whose message quotes the secret and a slot.
        boom = MinerRelaySupplier(
            supplier.snapshot_path,
            clock=supplier._clock,
            transport_factory=lambda w: httpx.MockTransport(_raise(secret, slots[0])),
        )
        for d in await collect(boom, route, request(), request_id="boom"):
            errors.append(d.text)
    text = caplog.text + "\n".join(errors)
    text += repr(supplier.call_result("ok")) + repr(supplier) + str(supplier.status())
    assert secret not in text
    assert not any(s in text for s in slots)
    assert PROMPT not in text and "sk-test-not-a-real-key" not in text
    assert "Hello" not in caplog.text and '"o"' not in caplog.text  # no response body


def _raise(secret: str, slot: str):
    def handler(req):
        raise RuntimeError(f"socket failed for {secret} slot {slot}")

    return handler


async def test_a_stopped_relay_takes_all_its_worker_routes_out_at_once(tmp_path):
    """Walkthrough 2026-11-28: a stopped relay kept getting traffic for about three minutes,
    route by route, until the registry's health checks suspended it. A refused connection
    now opens every route of that worker in this process at once (the threshold here is
    3, as in production), without calling it a fault of the worker."""
    supplier, relay, _health, routes = two_provider_setup(tmp_path)
    clock = Clock()
    health = HealthRegistry(failure_threshold=3, cooldown_s=30.0, clock=lambda: float(clock.t))
    supplier.health = health
    relay.down = True
    deltas = await collect(supplier, routes["openai"], request(), request_id="rq")
    assert [(d.kind, d.text, d.retryable) for d in deltas] == [
        (DeltaKind.ERROR, MSG_UNREACHABLE, True)
    ]
    assert supplier.call_result("rq").fault is None  # not a fault: relays restart
    assert {health.state(r.route_id) for r in routes.values()} == {OPEN}
    clock.t += 31  # after the cooldown, one request may try it again
    assert all(health.healthy(r.route_id) for r in routes.values())


async def test_a_read_timeout_is_not_a_stopped_relay(tmp_path):
    supplier, relay, _health, routes = two_provider_setup(tmp_path)
    health = HealthRegistry(failure_threshold=3)
    supplier.health = health
    original = relay.handler

    async def slow(req):
        raise httpx.ReadTimeout("slow", request=req)

    relay.handler = slow
    try:
        await collect(supplier, routes["openai"], request(), request_id="rq")
    finally:
        relay.handler = original
    assert all(health.healthy(r.route_id) for r in routes.values())


async def test_caching_fields_are_dropped_not_a_reason_to_refuse(tmp_path):
    """2026-12-13 (owner plan M3): a request carrying a buyer's cache key, Anthropic's
    top-level caching switch and cache markers is SERVED by a relay route (every agent
    session carries them; they had made every miner route refuse); none of them is sent."""
    supplier, relay, health, routes = two_provider_setup(tmp_path)
    req = dataclasses.replace(
        request(),
        messages=[
            {
                "role": "user",
                "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}],
            }
        ],
        extra={"prompt_cache_key": "fgl-abc", "cache_control": {"type": "ephemeral"}},
        cache_control="keep",
        affinity_key="conv-1",
    )
    deltas = await collect(supplier, routes["openai"], req, request_id="rq")
    assert not any(d.kind is DeltaKind.ERROR for d in deltas), deltas
    sent = relay.upstreams["openai"].requests[-1].json
    assert "prompt_cache_key" not in sent and "cache_control" not in sent
    assert "cache_control" not in json.dumps(sent["messages"])
