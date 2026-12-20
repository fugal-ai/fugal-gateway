"""Relay receipts, end to end: the control process attests the relay's TD key and writes it
into the registry snapshot; the serving process's miner supplier, built by the CLI with no
``td_keys`` lookup, reads the key from that snapshot and judges each receipt with it. The
fake relay signs a whole JSON reply the way the real relay's ``receipt.py`` does; a
streamed reply carries no receipt.

The buyer-facing handler always streams from its supplier (``handlers/run.py``: the usage
frame and the disconnect rule need a stream), so a buyer's request through the app never
gets a receipt today. The whole-reply cases therefore call the CLI-built supplier directly,
through the fake relay, with a non-streamed request.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from fugal_gateway.contracts import relay as contract
from fugal_gateway.contracts.types import DeltaKind, canonical_json
from fugal_gateway.registry import snapshot as snap
from fugal_gateway.suppliers.miner_relay import F_RECEIPT, H_RECEIPT_PAYLOAD, ReceiptVerdict
from tests.fakes.relay import FakeRelay, TestMiner
from tests.suppliers.test_miner_relay_helpers import collect, request

from .world import MODEL, build_loop

TD_KEY = Ed25519PrivateKey.generate()  # the key "inside the relay"; a throwaway
TD_HEX = TD_KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
RID = "01JRECEIPTTEST000000000000"


def signing_relay(loop, key: Ed25519PrivateKey) -> list[str]:
    """Make the relay sign every whole JSON 200 reply with ``key``, as the real relay does.
    Returns the request ids the relay saw, in order."""
    seen: list[str] = []

    def hook(req: httpx.Request, resp: httpx.Response) -> None:
        seen.append(req.headers[contract.H_REQUEST_ID])
        if resp.status_code != 200 or "json" not in resp.headers.get("content-type", ""):
            return  # a stream (or an error) has no receipt
        body = json.loads(resp.content)
        payload = canonical_json(
            {
                "request_id": req.headers[contract.H_REQUEST_ID],
                "provider": req.headers[contract.H_PROVIDER],
                "upstream_host": "api.openai.com",  # the list's host for provider openai
                "model_echo": body["model"],
                "input_tokens": body["usage"]["prompt_tokens"],
                "output_tokens": body["usage"]["completion_tokens"],
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "ts": int(time.time()),
            }
        )
        resp.headers[contract.H_RECEIPT] = base64.b64encode(key.sign(payload)).decode()
        resp.headers[H_RECEIPT_PAYLOAD] = base64.b64encode(payload).decode()

    loop.serve_net.on_response = hook
    return seen


async def keyed_loop(tmp_path):
    relay = FakeRelay(hotkey=TestMiner(seed=1).address, td_pubkey=TD_HEX)
    loop = build_loop(tmp_path, relay=relay)
    worker_id = await loop.make_active()
    loaded = snap.load_snapshot(loop.miners.snapshot_path, now=loop.clock.t)
    # No stake feature on: written as version 4 (no lockers' switches), read by every build.
    assert loaded.version == snap.VERSION_ONE_POOL_GATE
    assert loaded.worker(worker_id).td_pubkey == TD_HEX  # the attested key, nothing else
    return loop, worker_id


async def whole_reply(loop):
    """One non-streamed call through the CLI-built supplier and the fake relay."""
    (route,) = loop.gw.miners.routes()
    deltas = await collect(
        loop.gw.miners, route, request(stream=False, model=route.upstream_model), request_id=RID
    )
    assert deltas[-1].kind is DeltaKind.DONE  # the answer arrives whatever the receipt
    return route, loop.gw.miners.call_result(RID)


async def test_a_receipt_signed_by_the_attested_key_is_valid(tmp_path):
    loop, _ = await keyed_loop(tmp_path)
    try:
        seen = signing_relay(loop, TD_KEY)
        route, call = await whole_reply(loop)
        assert seen == [RID]
        assert (call.receipt, call.fault) == (ReceiptVerdict.VALID, None)
        assert loop.gw.health.healthy(route.route_id)
    finally:
        await loop.aclose()


async def test_a_receipt_signed_by_another_key_is_invalid_and_a_worker_fault(tmp_path):
    loop, _ = await keyed_loop(tmp_path)
    try:
        signing_relay(loop, Ed25519PrivateKey.generate())
        faults: list[str] = []
        real = loop.gw.health.mark_failure

        def spy(route_id: str) -> None:
            faults.append(route_id)
            real(route_id)

        loop.gw.health.mark_failure = spy
        route, call = await whole_reply(loop)
        assert (call.receipt, call.fault) == (ReceiptVerdict.INVALID, F_RECEIPT)
        assert faults == [route.route_id]  # the worker's routes were marked failed
    finally:
        await loop.aclose()


async def test_a_streamed_reply_without_a_receipt_is_absent_not_a_fault(tmp_path):
    """A buyer's request through the real app: served by the miner as a stream, no
    receipt, verdict "absent", no fault."""
    loop, _ = await keyed_loop(tmp_path)
    try:
        seen = signing_relay(loop, TD_KEY)
        loop.paid()
        r = await loop.ask(MODEL)
        assert r.status_code == 200, r.text
        assert r.json()["fugal"]["supplier"] == "miner"
        call = loop.gw.miners.call_result(seen[-1])
        assert (call.receipt, call.fault) == (ReceiptVerdict.ABSENT, None)
        (route,) = loop.gw.miners.routes()
        assert loop.gw.health.healthy(route.route_id)
    finally:
        await loop.aclose()


async def test_an_old_version_1_snapshot_serves_with_unverifiable_receipts(tmp_path, caplog):
    """A snapshot written before keys were carried: the serving process still offers its
    workers, but cannot check their receipts, so even a correctly signed one is
    "unverifiable" (never "valid") and no worker is faulted for it."""
    loop, worker_id = await keyed_loop(tmp_path)
    try:
        path = Path(loop.miners.snapshot_path)
        doc = json.loads(path.read_text())
        doc["version"] = snap.VERSION_NO_TD_KEY
        doc.pop("pool", None)  # version 4's pool reading: not in a version 1 file
        doc.pop("epoch_index", None)  # receipts version 2's billing epoch: not in version 1
        for w in doc["workers"]:
            del w["td_pubkey"]
            for r in w["routes"]:  # version 4's full price rows: base rates only in v1
                for k in ("cache_write_pico", "cache_write_1h_pico", "long_context", "windows"):
                    r["price"].pop(k, None)
        loop.clock.advance(1)
        doc["written_at"] = loop.clock.t
        path.write_text(json.dumps(doc))  # what an older control process would have written

        signing_relay(loop, TD_KEY)
        route, call = await whole_reply(loop)
        assert (call.worker_id, call.receipt, call.fault) == (
            worker_id,
            ReceiptVerdict.UNVERIFIABLE,
            None,
        )
        assert loop.gw.health.healthy(route.route_id)
        assert "version 1 carries no TD keys" in caplog.text
    finally:
        await loop.aclose()
