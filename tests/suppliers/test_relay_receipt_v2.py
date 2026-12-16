"""Relay receipts version 2 (RECEIPT-SPEC-2026-12-15, go-live item 8): the gateway reads the
receipt event at a stream's end, strips it, checks it against what it sent and received,
bills the signed usage, and with receipts required treats a missing or bad receipt as
unbilled plus a worker fault. Nothing leaves the process."""

from __future__ import annotations

import base64
import hashlib
import json

import httpx
import pytest

from fugal_gateway.contracts.types import DeltaKind
from fugal_gateway.registry import snapshot as snap
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.suppliers import relay_receipt as rr
from fugal_gateway.suppliers.base import USAGE_RECEIPT_REJECTED
from fugal_gateway.suppliers.miner_relay import F_RECEIPT, MinerRelaySupplier
from tests.suppliers.test_miner_relay_helpers import (
    PRODUCT,
    T0,
    TD_HEX,
    TD_KEY,
    Clock,
    make_relay,
    request,
    worker_doc,
)

RID = "01JTESTREQUEST000000000000"
EPOCH = 26934


def sse_body(text: str = "Hello", usage=(10, 5)) -> bytes:
    chunks = [
        {"id": "c1", "model": PRODUCT, "choices": [{"index": 0, "delta": {"content": text}}]},
        {
            "id": "c1",
            "model": PRODUCT,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
        {
            "id": "c1",
            "model": PRODUCT,
            "choices": [],
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]},
        },
    ]
    out = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks)
    return out + b"data: [DONE]\n\n"


def receipt_fields(miner: str, body: bytes, **over) -> dict:
    f = {
        "schema": rr.SCHEMA_V2,
        "relay_version": "2.0.0",
        "hotkey": miner,
        "td_pubkey": TD_HEX,
        "epoch_index": EPOCH,
        "request_id": RID,
        "provider": "openai",
        "upstream_host": "api.openai.test",
        "model_requested": PRODUCT,
        "model_echo": PRODUCT,
        "streamed": True,
        "status": 200,
        "input_tokens": 12,
        "output_tokens": 5,
        "cache_read_input_tokens": 2,
        "cache_creation_input_tokens": 0,
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "body_bytes": len(body),
        "ts": T0,
    }
    f.update(over)
    return f


def signed(fields: dict, key=TD_KEY) -> tuple[str, str]:
    payload = rr.canonical(fields)
    sig = key.sign(rr.SIGN_PREFIX + payload)
    return base64.b64encode(payload).decode(), base64.b64encode(sig).decode()


def receipt_event(fields: dict, *, extra_newline: bool = False, key=TD_KEY) -> bytes:
    p, s = signed(fields, key)
    data = rr.canonical({"payload": p, "signature": s})
    return (
        (b"\n" if extra_newline else b"") + b"event: fugal_relay_receipt\ndata: " + data + b"\n\n"
    )


class World:
    def __init__(self, tmp_path, *, receipts: str = "required", epoch: int | None = EPOCH):
        self.relay = make_relay(1)
        self.path = tmp_path / "registry_snapshot.json"
        doc = worker_doc(self.relay, "wk_1")
        doc["td_pubkey"] = TD_HEX
        snap.write_snapshot(
            self.path, snap.snapshot_document([doc], written_at=T0, epoch_index=epoch)
        )
        self.clock = Clock()
        self.health = HealthRegistry(failure_threshold=1, clock=lambda: float(self.clock.t))
        self.respond = None  # (request) -> httpx.Response
        self.seen: list[httpx.Request] = []

        async def handler(req: httpx.Request) -> httpx.Response:
            self.seen.append(req)
            return self.respond(req)

        self.supplier = MinerRelaySupplier(
            self.path,
            health=self.health,
            transport_factory=lambda _w: httpx.MockTransport(handler),
            clock=self.clock,
            receipts=receipts,
        )

    def sse(self, raw: bytes):
        self.respond = lambda req: httpx.Response(
            200, content=raw, headers={"content-type": "text/event-stream"}
        )

    async def run(self, stream: bool = True):
        (route,) = self.supplier.routes()
        out = [d async for d in self.supplier.stream(route, request(stream=stream), request_id=RID)]
        return out, self.supplier.call_result(RID)


def usages(deltas):
    return [d for d in deltas if d.kind is DeltaKind.USAGE]


async def test_a_valid_stream_receipt_is_stripped_and_its_usage_is_billed(tmp_path):
    w = World(tmp_path)
    body = sse_body()
    w.sse(body + receipt_event(receipt_fields(w.relay.hotkey, body)))
    deltas, call = await w.run()
    assert deltas[-1].kind is DeltaKind.DONE
    assert "".join(d.text or "" for d in deltas if d.kind is DeltaKind.TEXT) == "Hello"
    last = usages(deltas)[-1]
    assert (last.usage.input_tokens, last.usage.output_tokens, last.usage.cached_tokens) == (
        12,
        5,
        2,
    )  # the signed usage, not the stream's 10
    assert call.receipt_v2 == rr.OK and call.receipt_v2_obj is not None
    assert call.epoch_index == EPOCH and call.fault is None
    sent = w.seen[-1]
    assert sent.headers[rr.H_EPOCH] == str(EPOCH)
    assert call.receipt_v2_obj.payload_b64 == signed(receipt_fields(w.relay.hotkey, body))[0]


async def test_the_relays_separator_newline_is_not_in_the_body_hash(tmp_path):
    w = World(tmp_path)
    body = sse_body()[:-1]  # ends in a single "\n": the relay adds one before the event
    w.sse(body + receipt_event(receipt_fields(w.relay.hotkey, body), extra_newline=True))
    deltas, call = await w.run()
    assert call.receipt_v2 == rr.OK, call.receipt_v2


@pytest.mark.parametrize("mode", ["required", "check"])
async def test_no_receipt_is_unbilled_and_a_worker_fault_when_required(tmp_path, mode):
    w = World(tmp_path, receipts=mode)
    w.sse(sse_body())
    deltas, call = await w.run()
    rejected = [d for d in usages(deltas) if d.text == USAGE_RECEIPT_REJECTED]
    assert call.receipt_v2 == rr.ABSENT
    if mode == "required":
        assert rejected and call.fault == F_RECEIPT
    else:
        assert not rejected and call.fault is None


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"epoch_index": EPOCH + 1}, rr.MISMATCH),
        ({"request_id": "01JOTHER"}, rr.MISMATCH),
        ({"provider": "venice"}, rr.MISMATCH),
        ({"relay_version": "1.4.0"}, rr.OLD_RELAY),
        ({"body_sha256": "00" * 32}, rr.BODY_MISMATCH),
        ({"cache_read_input_tokens": 13}, rr.BAD_FIELDS),
        ({"hotkey": "5Other"}, rr.MISMATCH),
    ],
)
async def test_a_bad_receipt_is_unbilled(tmp_path, over, reason):
    w = World(tmp_path)
    body = sse_body()
    w.sse(body + receipt_event(receipt_fields(w.relay.hotkey, body, **over)))
    deltas, call = await w.run()
    assert call.receipt_v2 == reason
    assert any(d.text == USAGE_RECEIPT_REJECTED for d in usages(deltas))
    assert call.fault == F_RECEIPT


async def test_a_receipt_signed_by_another_key_is_refused(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    w = World(tmp_path)
    body = sse_body()
    other = Ed25519PrivateKey.generate()
    w.sse(body + receipt_event(receipt_fields(w.relay.hotkey, body), key=other))
    _deltas, call = await w.run()
    assert call.receipt_v2 == rr.BAD_SIGNATURE


async def test_a_whole_json_reply_uses_the_header_receipt(tmp_path):
    w = World(tmp_path)
    obj = {
        "id": "c1",
        "model": PRODUCT,
        "choices": [{"index": 0, "message": {"content": "Hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    body = json.dumps(obj).encode()
    p, s = signed(receipt_fields(w.relay.hotkey, body, streamed=False))
    w.respond = lambda req: httpx.Response(
        200,
        content=body,
        headers={
            "content-type": "application/json",
            "x-fugal-receipt": s,
            "x-fugal-receipt-payload": p,
        },
    )
    deltas, call = await w.run(stream=False)
    assert call.receipt_v2 == rr.OK
    assert usages(deltas)[-1].usage.input_tokens == 12


async def test_required_receipts_without_a_billing_epoch_call_nobody(tmp_path):
    w = World(tmp_path, epoch=None)
    w.sse(sse_body())
    deltas, _call = await w.run()
    assert deltas[-1].kind is DeltaKind.ERROR and deltas[-1].retryable
    assert not w.seen


def test_versions_compare_as_numbers():
    assert rr.version_at_least("2.0.0", "2.0.0")
    assert rr.version_at_least("2.10.1", "2.9.9")
    assert not rr.version_at_least("1.9.9", "2.0.0")
    assert not rr.version_at_least("fake-relay/1", "2.0.0")
    assert rr.relay_major("2.0.0-rc1") is None  # validators refuse pre-releases too


def test_base64_must_be_canonical():
    with pytest.raises(ValueError):
        rr.b64_strict("YQ")  # no padding
    assert rr.b64_strict("YQ==") == b"a"


async def test_with_receipts_off_a_call_bills_exactly_as_before(tmp_path):
    """#40 merges with receipts off: no epoch header, no tap, the stream's own usage is the
    billed usage, nothing is rejected and no fault is marked, even with a receipt event."""
    w = World(tmp_path, receipts="off")
    body = sse_body()
    w.sse(body)
    deltas, call = await w.run()
    assert rr.H_EPOCH not in w.seen[-1].headers
    us = usages(deltas)
    assert [(u.usage.input_tokens, u.usage.output_tokens) for u in us if u.usage] == [(10, 5)]
    assert not any(u.text == USAGE_RECEIPT_REJECTED for u in us)
    assert call.fault is None and call.receipt_v2 is None and call.epoch_index is None
    assert deltas[-1].kind is DeltaKind.DONE
