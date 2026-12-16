"""Builders shared by the miner relay supplier tests. Nothing here is a real key; nothing
leaves the process."""

from __future__ import annotations

import base64
import pathlib
from collections.abc import Callable, Sequence
from typing import Any

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from fugal_gateway.contracts import relay as contract
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import Delta, UpstreamRequest, canonical_json
from fugal_gateway.registry import snapshot as snap
from fugal_gateway.registry.attest import PIN_MISMATCH
from fugal_gateway.suppliers.miner_relay import H_RECEIPT_PAYLOAD
from tests.fakes.relay import FakeRelay, TestMiner

T0 = 1_800_000_000
PRODUCT = "example/open-8b"
RETAIL = PriceRow(in_pico=100_000, out_pico=200_000, row_id="retail/example/open-8b/v1")
PROMPT = "PROMPT-TEXT-never-logged"
TD_KEY = Ed25519PrivateKey.generate()
TD_HEX = TD_KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


class Clock:
    def __init__(self, t: int = T0) -> None:
        self.t = t

    def __call__(self) -> float:
        return float(self.t)


def make_relay(n: int, providers: Sequence[str] = ("openai",), keys_per_provider: int = 2):
    return FakeRelay(
        hotkey=TestMiner(seed=n).address,
        endpoint=f"https://relay-{n}.test",
        node_secret=f"{n:02x}" * 32,
        api_keys={
            p: [f"sk-test-not-a-real-key-{n}-{p}-{i}" for i in range(keys_per_provider)]
            for p in providers
        },
    )


def route_doc(
    worker_id: str,
    *,
    provider: str = "openai",
    product: str = PRODUCT,
    discount_bp: int = 1000,
) -> dict[str, Any]:
    keep = 10_000 - discount_bp
    return {
        "route_id": f"miner:{worker_id}:{provider}:{product}",
        "product_id": product,
        "upstream_model": product,
        "provider": provider,
        "class": "miner",
        "price": {
            "row_id": RETAIL.row_id,
            "sha256": "ab" * 32,
            "in_pico": RETAIL.in_pico * keep // 10_000,
            "out_pico": RETAIL.out_pico * keep // 10_000,
            "cached_in_pico": None,
        },
        "discount_bp": discount_bp,
        "caps": ["stream"],
    }


def worker_doc(relay: FakeRelay, worker_id: str, routes: Sequence[dict] | None = None) -> dict:
    return {
        "worker_id": worker_id,
        "hotkey": relay.hotkey,
        "endpoint": relay.endpoint,
        "tls_spki_sha256": relay.tls_spki_sha256,
        "node_secret": relay.node_secret,
        "reliability": {"ok": 0, "fail": 0, "since": 0},
        "providers": relay.providers(),
        "routes": list(routes) if routes is not None else [route_doc(worker_id)],
    }


def write(path: pathlib.Path, workers: Sequence[dict], written_at: int = T0) -> None:
    snap.write_snapshot(path, snap.snapshot_document(list(workers), written_at=written_at))


def request(stream: bool = True, model: str = PRODUCT) -> UpstreamRequest:
    return UpstreamRequest(
        model=model,
        messages=[{"role": "user", "content": PROMPT}],
        max_tokens=50,
        stream=stream,
    )


async def collect(supplier, route, req, request_id: str = "01JTESTREQUEST000000000000") -> list:
    out: list[Delta] = []
    async for d in supplier.stream(route, req, request_id=request_id):
        out.append(d)
    return out


def receipt_headers(fields: dict[str, Any], key: Ed25519PrivateKey = TD_KEY) -> dict[str, str]:
    """The relay's receipt headers: base64 signature, base64 signed bytes."""
    payload = canonical_json(fields)
    return {
        contract.H_RECEIPT: base64.b64encode(key.sign(payload)).decode(),
        H_RECEIPT_PAYLOAD: base64.b64encode(payload).decode(),
    }


ResponseHook = Callable[[httpx.Request, httpx.Response], None]


class Net:
    """Fake relays by endpoint, behind a transport that imitates ``PinnedTransport``: a
    worker whose pinned key is not the one its relay presents cannot connect."""

    def __init__(self, *relays: FakeRelay) -> None:
        self.relays = {r.endpoint: r for r in relays}
        self.made: list[str] = []
        self.on_response: ResponseHook | None = None

    def add(self, relay: FakeRelay) -> FakeRelay:
        self.relays[relay.endpoint] = relay
        return relay

    def factory(self, worker) -> httpx.AsyncBaseTransport:
        self.made.append(worker.worker_id)
        pin = worker.tls_spki_sha256

        async def handler(req: httpx.Request) -> httpx.Response:
            relay = self.relays.get(f"{req.url.scheme}://{req.url.host}")
            if relay is None or relay.down:
                raise httpx.ConnectError("connection refused", request=req)
            if relay.tls_spki_sha256 != pin:
                raise httpx.ConnectError(PIN_MISMATCH, request=req)
            resp = await relay.handler(req)
            if self.on_response is not None:
                self.on_response(req, resp)
            return resp

        return httpx.MockTransport(handler)
