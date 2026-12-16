"""The gateway side of the relay's requirements (relay/clouds 0980f2f): receipts bound to
the worker's host, the new receipt shape (and what an old relay's receipt does), relay
codes that are worker faults or route errors, and a stream that ends without its
terminator. Fakes only."""

from __future__ import annotations

import base64
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    DeltaKind,
    PayTier,
    SupplierClass,
    SupplierRoute,
    canonical_json,
)
from fugal_gateway.handlers.charge import Abandon, Bill, decide
from fugal_gateway.registry.probes import RELAY_CODE_REASON, reason_for_status
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.stream.relay import StreamResult
from fugal_gateway.suppliers.base import (
    MSG_INTERRUPTED,
    MSG_RELAY_CUT,
    MSG_UNAVAILABLE,
    MSG_UNVERIFIED_END,
)
from fugal_gateway.suppliers.miner_relay import (
    F_OWN_KEY,
    MinerRelaySupplier,
    ReceiptVerdict,
    RelayCall,
    _OpenAIWire,
    verify_receipt,
)
from fugal_gateway.wire.outbound_anthropic import AnthropicReader

from .test_miner_relay_helpers import Clock, make_relay, worker_doc, write

KEY = Ed25519PrivateKey.generate()
KEY_HEX = KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def signed(fields):
    payload = canonical_json(fields)
    return base64.b64encode(KEY.sign(payload)).decode(), base64.b64encode(payload).decode()


def fields(**over):
    out = {
        "request_id": "rq1",
        "provider": "vertex",
        "upstream_host": "us-central1-aiplatform.googleapis.com",
        "model_echo": "gemini-2.5-pro-001",
        "input_tokens": 120,
        "output_tokens": 30,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "ts": int(time.time()),
    }
    out.update(over)
    return out


def judge(f, **kw):
    sig, payload = signed(f)
    base = dict(
        td_pubkey_hex=KEY_HEX,
        request_id="rq1",
        provider="vertex",
        sent_model="gemini-2.5-pro",
        model_echo=None,
        usage=Usage(input_tokens=120, output_tokens=30),
        upstream_host="us-central1-aiplatform.googleapis.com",
    )
    base.update(kw)
    return verify_receipt(sig, payload, **base)


def test_a_receipt_must_name_the_host_the_worker_is_bound_to():
    assert judge(fields()) is ReceiptVerdict.VALID
    other = fields(upstream_host="europe-west1-aiplatform.googleapis.com")
    assert judge(other) is ReceiptVerdict.INVALID


def test_anthropic_receipts_carry_the_whole_input_and_the_cache_counts():
    f = fields(
        provider="anthropic",
        upstream_host="api.anthropic.com",
        model_echo="claude-x",
        input_tokens=420,
        output_tokens=9,
        cache_creation_input_tokens=100,
        cache_read_input_tokens=300,
    )
    kw = dict(
        provider="anthropic",
        sent_model="claude-x",
        upstream_host="api.anthropic.com",
        usage=Usage(input_tokens=420, output_tokens=9, cached_tokens=300),
    )
    assert judge(f, cache=(100, 300), **kw) is ReceiptVerdict.VALID
    assert judge({**f, "input_tokens": 20}, cache=(100, 300), **kw) is ReceiptVerdict.INVALID
    assert judge(f, cache=(0, 300), **kw) is ReceiptVerdict.INVALID
    # Cache counts larger than the input they are part of: never valid.
    assert judge({**f, "cache_read_input_tokens": 500}, **{**kw, "usage": None}) is (
        ReceiptVerdict.INVALID
    )


def test_an_old_relays_receipt_is_outdated_not_valid_and_not_a_fault():
    old = {k: v for k, v in fields().items() if not k.startswith("cache_")}
    assert judge(old) is ReceiptVerdict.OUTDATED
    # Tampered old receipts are still invalid (the signature is checked first).
    sig, payload = signed(old)
    bad = verify_receipt(
        sig,
        base64.b64encode(b"{}").decode(),
        td_pubkey_hex=KEY_HEX,
        request_id="rq1",
        provider="vertex",
        sent_model="gemini-2.5-pro",
        model_echo=None,
        usage=None,
    )
    assert bad is ReceiptVerdict.INVALID


def _supplier(tmp_path):
    relay = make_relay(1)
    path = tmp_path / "snap.json"
    write(path, [worker_doc(relay, "wk_1")])
    clock = Clock()
    health = HealthRegistry(failure_threshold=1, clock=lambda: float(clock.t))
    sup = MinerRelaySupplier(path, health=health, clock=clock, allow_private_addresses=True)
    return sup, health


@pytest.mark.parametrize("code", ["own_key_reply_refused", "own_key_unverified"])
def test_openrouter_own_key_replies_are_the_workers_fault(tmp_path, code):
    sup, health = _supplier(tmp_path)
    view = sup._current()
    (route,) = sup.routes()
    call = RelayCall("rq", route.route_id, "wk_1", route.miner_hotkey or "", "openai")
    d = sup._refused(view, call, httpx.Response(502), json.dumps({"error": code}).encode())
    assert d.kind is DeltaKind.ERROR and d.text == MSG_UNAVAILABLE and d.retryable
    assert call.fault == F_OWN_KEY
    assert not health.healthy(route.route_id)  # the worker is out; not tried again


@pytest.mark.parametrize(
    "code", ["model_not_public", "reasoning_not_allowed", "provider_logging_unknown"]
)
def test_route_codes_take_the_route_out_without_a_worker_fault(tmp_path, code):
    sup, health = _supplier(tmp_path)
    view = sup._current()
    (route,) = sup.routes()
    call = RelayCall("rq", route.route_id, "wk_1", route.miner_hotkey or "", "openai")
    d = sup._refused(view, call, httpx.Response(400), json.dumps({"error": code}).encode())
    assert d.retryable and d.text == MSG_UNAVAILABLE and call.fault is None
    assert not health.healthy(route.route_id)


def test_probe_reasons_name_each_relay_code():
    assert reason_for_status(401, {"error": "provider_credential_refused"}) == (
        "provider_key_rejected"
    )
    assert reason_for_status(403, {"error": "provider_logging_enabled"}) == (
        "provider_logging_enabled"
    )
    assert reason_for_status(502, {"error": "token_endpoint_failed"}) == (
        "provider_token_service_failed"
    )
    assert set(RELAY_CODE_REASON) >= {"own_key_reply_refused", "model_not_public"}


# ------------------------------------------------------------------ a stream without its end


def sse(*events: bytes) -> httpx.Response:
    return httpx.Response(200, content=b"".join(b"data: " + e + b"\n\n" for e in events))


CHUNK = b'{"model":"m","choices":[{"delta":{"content":"Hi"}}]}'
FINISH = b'{"model":"m","choices":[{"delta":{},"finish_reason":"stop"}]}'
USAGE = b'{"model":"m","choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2}}'


async def read(resp, require_end=False):
    from fugal_gateway.suppliers.base import _StreamState

    wire = _OpenAIWire(())
    route = SupplierRoute(
        "r",
        "miner",
        SupplierClass.MINER,
        "p",
        "m",
        CostSource.PRICED,
        price=PriceRow(1, 1),
        miner_hotkey="5F",
        worker_id="w",
    )
    st = _StreamState(require_end=require_end)
    return [d async for d in wire._read_sse(resp, route, st)]


CUT = b'event: fugal_relay_cut\ndata: {"reason": "own_key_reply_refused"}'


def raw(*events: bytes) -> httpx.Response:
    """Events given whole (an ``event:`` line allowed), or as bare data."""
    parts = [e if e.startswith(b"event:") else b"data: " + e for e in events]
    return httpx.Response(200, content=b"".join(p + b"\n\n" for p in parts))


@pytest.mark.parametrize(
    "events",
    [
        (CHUNK, FINISH, USAGE),  # usage arrived, then the end (no [DONE])
        (CHUNK, USAGE, FINISH),  # the other order
        (CHUNK,),  # ended before any usage
    ],
)
async def test_without_done_a_verdict_route_is_unverified_and_others_keep_the_old_rule(events):
    strict = await read(sse(*events), require_end=True)
    assert strict[-1].kind is DeltaKind.ERROR and strict[-1].text == MSG_UNVERIFIED_END
    lax = await read(sse(*events))
    if len(events) > 1:  # a finish reason or usage completes it, as before
        assert lax[-1].kind is DeltaKind.DONE
    else:
        assert lax[-1].kind is DeltaKind.ERROR and lax[-1].text == MSG_INTERRUPTED
    for require_end in (True, False):
        done = await read(sse(*events, b"[DONE]"), require_end=require_end)
        assert done[-1].kind is DeltaKind.DONE


async def test_the_relays_cut_marker_on_a_verdict_route_is_a_relay_cut_with_its_reason():
    from fugal_gateway.suppliers.base import _StreamState

    for events in ((CHUNK, USAGE, CUT), (CHUNK, CUT, b"[DONE]")):  # [DONE] after: still cut
        st = _StreamState(require_end=True)
        wire = _OpenAIWire(())
        out = [d async for d in wire._read_sse(raw(*events), _miner(), st)]
        assert out[-1].kind is DeltaKind.ERROR and out[-1].text == MSG_RELAY_CUT
        assert st.relay_cut_reason == "own_key_reply_refused"
        assert not any(d.kind is DeltaKind.DONE for d in out)
        # The marker is never content: only the text chunk reaches the buyer.
        assert [d.text for d in out if d.kind is DeltaKind.TEXT] == ["Hi"]
    # [DONE] before a marker: the answer completed; nothing after it is read.
    done = await read(raw(CHUNK, b"[DONE]", CUT), require_end=True)
    assert done[-1].kind is DeltaKind.DONE


@pytest.mark.parametrize(
    "marker",
    [
        CUT,  # well formed, but not a verdict route: ignored
    ],
)
async def test_the_marker_is_ignored_on_any_other_route(marker):
    out = await read(raw(CHUNK, FINISH, USAGE, marker))
    assert out[-1].kind is DeltaKind.DONE  # finish and usage complete it, as before
    assert [d.text for d in out if d.kind is DeltaKind.TEXT] == ["Hi"]


@pytest.mark.parametrize(
    "marker",
    [
        b'event: fugal_relay_cut\ndata: {"reason": "something_else"}',
        b'event: fugal_relay_cut\ndata: {"reason": "own_key_unverified", "x": 1}',
        b"event: fugal_relay_cut\ndata: not json",
        b'data: {"reason": "own_key_reply_refused"}',  # no event name: plain data
    ],
)
async def test_a_malformed_marker_on_a_verdict_route_is_not_a_cut(marker):
    out = await read(raw(CHUNK, USAGE, marker), require_end=True)
    assert out[-1].text == MSG_UNVERIFIED_END  # an ordinary failure, not the worker's cut


def test_the_verdict_marker_comes_from_the_relay_list():
    from fugal_gateway.registry.probes import ProbePlan

    plan = ProbePlan.from_upstreams(
        json.loads(
            (
                __import__("pathlib").Path(__file__).resolve().parents[1]
                / "fixtures/relay/upstreams_clouds_0980f2f.json"
            ).read_text()
        )
    )
    marked = {n for n, w in plan.wires.items() if w.own_key_check}
    assert marked == {"openrouter"}


def test_anthropic_wire_message_stop_is_required_only_on_a_verdict_route():
    strict = AnthropicReader(require_stop=True)
    strict.finish_reason = "end_turn"
    assert strict.end()[-1].text == MSG_UNVERIFIED_END
    lax = AnthropicReader()
    lax.finish_reason = "end_turn"  # message_delta with a stop reason: complete, as before
    assert lax.end()[-1].kind is DeltaKind.DONE
    assert AnthropicReader().end()[-1].text == MSG_INTERRUPTED  # no stop reason: cut


def _miner():
    return SupplierRoute(
        "r",
        "miner",
        SupplierClass.MINER,
        "p",
        "m",
        CostSource.PRICED,
        price=PriceRow(100, 200),
        miner_hotkey="5F",
        worker_id="w",
        upstream_class=SupplierClass.MAKER,
    )


@pytest.mark.parametrize("usage_first", [True, False])
@pytest.mark.parametrize(
    ("error", "verdict", "policy"),
    [
        (MSG_RELAY_CUT, True, "relay_cut"),
        (MSG_UNVERIFIED_END, True, "stream_cut"),
        (MSG_INTERRUPTED, True, "stream_cut"),  # the gateway's read timeout, a break
        ("relay_cancelled", True, "stream_cut"),  # the buyer left
        (MSG_INTERRUPTED, False, None),  # any other miner route: the general rule
    ],
)
def test_who_is_paid_when_a_miner_stream_does_not_complete(usage_first, error, verdict, policy):
    from fugal_gateway.handlers.run import RELAY_CANCELLED

    if error == "relay_cancelled":
        error = RELAY_CANCELLED
    route = _miner()
    usage = Usage(input_tokens=5, output_tokens=2) if usage_first else None
    result = StreamResult(
        usage=usage,
        cost=Cost(1_000, CostSource.PRICED) if usage else None,
        error=error,
        accepted=True,
        first_byte_sent=True,
        chars_relayed=2,
    )
    d = decide(
        route,
        result,
        retail=PriceRow(1000, 2000),
        pay_tier=PayTier.PAID,
        pricing=PricingConfig(),
        delivered=True,
        verdict_route=verdict,
    )
    if policy == "relay_cut" or (policy and usage_first):
        assert isinstance(d, Bill) and d.note == policy
        assert (d.charge.bill_pico, d.charge.miner_earn_pico) == (0, 0)
    elif policy:
        assert isinstance(d, Abandon)  # no usage: nothing billed, nothing earned
    else:
        assert not (isinstance(d, Bill) and d.note in ("relay_cut", "stream_cut"))


def test_a_vertex_reply_must_name_the_publisher_model_asked_for():
    from fugal_gateway.stream.relay import model_matches

    assert judge(fields(model_echo="gemini-2.5-pro")) is ReceiptVerdict.VALID
    assert judge(fields(model_echo="gemini-2.5-flash")) is ReceiptVerdict.INVALID
    # Claude on Vertex: the snapshot stamp may come back with either separator or none.
    for echo in ("claude-haiku-4-5@20251001", "claude-haiku-4-5-20251001", "claude-haiku-4-5"):
        assert model_matches("claude-haiku-4-5@20251001", echo), echo
    assert not model_matches("claude-haiku-4-5@20251001", "claude-haiku-4-5-20250101")
    assert not model_matches("claude-haiku-4-5@20251001", "claude-sonnet-4-5@20251001")
