"""Venice's e2ee-* routes, served end-to-end encrypted (fugal_gateway/suppliers/venice_e2ee.py).

A fake TEE stands in for Venice: it opens every message with the model's private key
(failing the test on any plaintext) and answers encrypted to the client key in the request's
header, as the real one does. One test replays the real exchange recorded through this
adapter on 2026-12-15 (tests/fixtures/venice_e2ee).
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from fugal_gateway.attest import venice_e2ee as e2ee
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import DeltaKind, SupplierClass, UpstreamRequest
from fugal_gateway.suppliers import venice_e2ee as adapter
from fugal_gateway.suppliers.base import (
    MSG_BAD_RESPONSE,
    MSG_CANNOT_CARRY,
    MSG_NOT_ATTESTED,
    RouteSpec,
)
from fugal_gateway.suppliers.rules import RequestRules

from .conftest import SECRET

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "venice_e2ee" / "2026-12-15"
MODEL = "e2ee-qwen3-8-27b"
ROW = PriceRow(in_pico=470_000, out_pico=3_530_000)
NOW = 100_000


class FakeTee:
    """Venice in E2EE mode. ``mode``: "ok", "plain" (answers in clear), "wrongkey" (answers
    encrypted to some other key), or an HTTP status to return."""

    def __init__(self, mode="ok", reply="Hello from the enclave", thought="thinking"):
        self.priv = ec.generate_private_key(ec.SECP256K1())
        self.pub_hex = e2ee.point_bytes(self.priv.public_key()).hex()
        self.mode, self.reply, self.thought = mode, reply, thought
        self.requests: list[httpx.Request] = []
        self.opened: list[list[tuple[str, str]]] = []
        self.statuses: list = []

    def _seal(self, text: str, client_hex: str) -> str:
        if self.mode == "plain":
            return text
        if self.mode == "wrongkey":
            other = ec.generate_private_key(ec.SECP256K1()).public_key()
            return e2ee.encrypt(text, other)
        return e2ee.encrypt(text, e2ee.model_key(client_hex))

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self.statuses.pop(0) if self.statuses else self.mode
        if isinstance(status, int):
            return httpx.Response(status, json={"error": "nope"})
        h = request.headers
        assert h[e2ee.HEADER_MODEL_KEY] == self.pub_hex
        assert h[e2ee.HEADER_ALGO] == "ecdsa"
        client_hex = h[e2ee.HEADER_CLIENT_KEY]
        e2ee.model_key(client_hex)
        body = json.loads(request.content)
        opened = []
        for m in body["messages"]:
            c = m["content"]
            assert c == "" or e2ee.looks_encrypted(c), f"plaintext {m['role']} message sent"
            opened.append((m["role"], e2ee._open(c, self.priv) if c else ""))
        self.opened.append(opened)
        if body["stream"]:
            frames = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]},
                {
                    "choices": [
                        {"delta": {"reasoning_content": self._seal(self.thought, client_hex)}}
                    ]
                },
            ]
            half = len(self.reply) // 2
            for part in (self.reply[:half], self.reply[half:]):
                frames.append({"choices": [{"delta": {"content": self._seal(part, client_hex)}}]})
            frames.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            frames.append({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 7}})
            sse = "".join(
                "data: " + json.dumps({"id": "c1", "model": MODEL, **f}) + "\n\n" for f in frames
            )
            return httpx.Response(200, content=(sse + "data: [DONE]\n\n").encode())
        msg = {
            "role": "assistant",
            "content": self._seal(self.reply, client_hex),
            "reasoning_content": self._seal(self.thought, client_hex),
        }
        return httpx.Response(
            200,
            json={
                "id": "c2",
                "model": MODEL,
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 7},
            },
        )


def status_file(tmp_path, tee: FakeTee | None, verified_at=NOW) -> str:
    entries = {}
    if tee is not None:
        key = e2ee.model_key(tee.pub_hex)
        entries[MODEL] = {
            "signing_key": tee.pub_hex,
            "signing_address": e2ee.eth_address(key),
            "verified_at": verified_at,
            "checked_at": verified_at,
            "last_reason": None,
        }
    path = str(tmp_path / "venice-e2ee.json")
    e2ee.write_status(
        path, {"version": 1, "supplier_id": "venice", "host": "api.venice.ai", "models": entries}
    )
    return path


def make(tee: FakeTee | None, tmp_path, key_env, *, clock=lambda: NOW, status=True, **kw):
    transport = httpx.MockTransport(tee.handler if tee else lambda r: httpx.Response(500))
    reader = (
        e2ee.StatusReader(status_file(tmp_path, tee), clock=clock, reread_s=0) if status else None
    )
    return adapter.VeniceSupplier(
        supplier_id="venice",
        cls=SupplierClass.AGGREGATOR,
        base_url="https://api.venice.ai/api/v1",
        key_env=key_env,
        routes=[
            RouteSpec(product_id="qwen/qwen3.8-27b", upstream_model=MODEL, price=ROW),
            RouteSpec(product_id="qwen/qwen4-35b-a3b", upstream_model="qwen-4-35b-a3b", price=ROW),
        ],
        rules=RequestRules.from_config(
            {"force_body": {"venice_parameters": {"include_venice_system_prompt": False}}}
        ),
        transport=transport,
        e2ee_status=reader,
        sleep=_no_sleep,
        rand=lambda: 0.0,
        **kw,
    )


async def _no_sleep(s):
    return None


PARTS = [{"type": "text", "text": "Secret: "}, {"type": "text", "text": "TULIP"}]
CONVERSATION = [
    {"role": "system", "content": "Be brief."},
    {"role": "user", "content": PARTS},
    {"role": "assistant", "content": "Noted."},
    {"role": "user", "content": "Say it back."},
]


def req(**kw):
    base = {"model": MODEL, "messages": CONVERSATION, "max_tokens": 64}
    base.update(kw)
    return UpstreamRequest(**base)


async def run(sup, rq=None, product="qwen/qwen3.8-27b"):
    route = next(r for r in sup.routes() if r.product_id == product)
    return [d async for d in sup.stream(route, rq or req(), request_id="r1")], route


def text_of(out):
    return "".join(d.text for d in out if d.kind is DeltaKind.TEXT)


# --------------------------------------------------------------- the happy path


@pytest.mark.parametrize("stream", [True, False])
async def test_every_message_is_encrypted_and_the_answer_decrypted(tmp_path, key_env, stream):
    tee = FakeTee()
    sup = make(tee, tmp_path, key_env)
    out, route = await run(sup, req(stream=stream))
    assert route.attested and route.attested_by == "venice-e2ee"
    assert text_of(out) == "Hello from the enclave"
    assert out[-1].kind is DeltaKind.DONE and out[-1].finish_reason == "stop"
    assert any(d.kind is DeltaKind.USAGE and d.usage for d in out)
    assert tee.opened[0] == [
        ("system", "Be brief."),
        ("user", "Secret: TULIP"),
        ("assistant", "Noted."),
        ("user", "Say it back."),
    ]
    raw = tee.requests[0].content.decode()
    assert "TULIP" not in raw and "Be brief" not in raw and SECRET not in raw.lower()
    assert json.loads(raw)["venice_parameters"] == {"include_venice_system_prompt": False}


async def test_each_attempt_has_its_own_client_key(tmp_path, key_env):
    tee = FakeTee()
    tee.statuses = [502]
    sup = make(tee, tmp_path, key_env)
    out, _ = await run(sup)
    assert text_of(out) == "Hello from the enclave"
    keys = [r.headers[e2ee.HEADER_CLIENT_KEY] for r in tee.requests]
    assert len(keys) == 2 and keys[0] != keys[1]
    assert not sup._pending


async def test_a_plain_route_of_venice_is_unchanged(tmp_path, key_env):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "plain"}, "finish_reason": "stop"}]}
        )

    sup = make(None, tmp_path, key_env)
    sup._transport = httpx.MockTransport(handler)
    route = next(r for r in sup.routes() if r.product_id == "qwen/qwen4-35b-a3b")
    assert not route.attested
    rq = UpstreamRequest(model="qwen-4-35b-a3b", messages=[{"role": "user", "content": "hi"}],
                         max_tokens=8, stream=False)  # fmt: skip
    out = [d async for d in sup.stream(route, rq, request_id="r")]
    assert text_of(out) == "plain"
    assert e2ee.HEADER_CLIENT_KEY not in seen[0].headers
    assert json.loads(seen[0].content)["messages"][0]["content"] == "hi"


async def test_the_recorded_real_exchange_replays(tmp_path, key_env, monkeypatch):
    """The answers Venice really sent on 2026-12-15, through this adapter, open with the
    client keys of that call: the adapter's parsing matches the live wire."""
    ex = json.loads((FIX / "exchange-qwen3-8-27b.json").read_text())
    keys = iter(ex["client_keys"])
    real = e2ee.ClientKey
    monkeypatch.setattr(
        e2ee,
        "ClientKey",
        lambda: real(ec.derive_private_key(int(next(keys), 16), ec.SECP256K1())),
    )
    model_hex = ex["calls"][0]["headers"]["x-venice-tee-model-pub-key"]
    answers = iter(ex["calls"])

    def handler(request):
        call = next(answers)
        assert request.headers[e2ee.HEADER_MODEL_KEY] == model_hex
        return httpx.Response(call["status"], content=call["response"].encode())

    tee = FakeTee()
    tee.pub_hex = model_hex  # the status file names the real model key
    sup = make(tee, tmp_path, key_env)
    sup._transport = httpx.MockTransport(handler)
    for stream in (True, False):
        out, _ = await run(sup, req(stream=stream, messages=ex["messages"]))
        assert text_of(out).strip() == "ORCHID"
        assert out[-1].kind is DeltaKind.DONE


# --------------------------------------------------------------- fail closed


async def test_no_attestation_no_route_and_no_call(tmp_path, key_env):
    tee = FakeTee()
    sup = make(tee, tmp_path, key_env, status=False)
    assert [r.product_id for r in sup.routes()] == ["qwen/qwen4-35b-a3b"]
    # A route object selected earlier is still refused before any byte is sent.
    route = make(tee, tmp_path, key_env).routes()[0]
    out = [d async for d in sup.stream(route, req(), request_id="r")]
    assert out[-1].kind is DeltaKind.ERROR and out[-1].text == MSG_NOT_ATTESTED
    assert out[-1].retryable and not tee.requests


async def test_a_stale_attestation_takes_the_route_out(tmp_path, key_env):
    now = [NOW]
    tee = FakeTee()
    sup = make(tee, tmp_path, key_env, clock=lambda: now[0])
    route = sup.routes()[0]
    assert route.attested_by == "venice-e2ee"
    now[0] = NOW + e2ee.DEFAULT_MAX_AGE_S + 1
    assert [r.product_id for r in sup.routes()] == ["qwen/qwen4-35b-a3b"]
    out = [d async for d in sup.stream(route, req(), request_id="r")]
    assert out[-1].text == MSG_NOT_ATTESTED and not tee.requests


async def test_a_withdrawn_key_takes_the_route_out(tmp_path, key_env):
    tee = FakeTee()
    sup = make(tee, tmp_path, key_env)
    assert sup.routes()[0].attested
    status_file(tmp_path, None)  # control withdrew it (a definite failure)
    assert all(not r.upstream_model.startswith("e2ee-") for r in sup.routes())


@pytest.mark.parametrize(
    "change",
    [
        {"tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}]},
        {"messages": [{"role": "user", "content": "hi"},
                      {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}]},
        {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:,"}}]}]},
        {"messages": [{"role": "developer", "content": "x"}]},
    ],
)  # fmt: skip
async def test_what_e2ee_would_leak_or_drop_is_declined(tmp_path, key_env, change):
    tee = FakeTee()
    sup = make(tee, tmp_path, key_env)
    rq = req(**change)
    assert sup.uncarried(rq)
    out, _ = await run(sup, rq)
    assert out[-1].kind is DeltaKind.ERROR and out[-1].text == MSG_CANNOT_CARRY
    assert not tee.requests


@pytest.mark.parametrize("mode", ["plain", "wrongkey"])
@pytest.mark.parametrize("stream", [True, False])
async def test_an_answer_that_does_not_open_is_never_shown(tmp_path, key_env, mode, stream):
    tee = FakeTee(mode=mode)
    sup = make(tee, tmp_path, key_env)
    out, _ = await run(sup, req(stream=stream))
    assert out[-1].kind is DeltaKind.ERROR and out[-1].text == MSG_BAD_RESPONSE
    assert text_of(out) == ""
    assert "Hello" not in json.dumps([d.text for d in out])


async def test_an_e2ee_model_on_another_supplier_is_refused(key_env):
    from fugal_gateway.supplier_config import SupplierConfigError, build_adapter

    cfg = {
        "supplier_id": "saygm",
        "class": "marketplace",
        "base_url": "https://api.saygm.com/v1",
        "key_env": key_env,
    }
    with pytest.raises(SupplierConfigError, match="end-to-end"):
        build_adapter(
            cfg,
            [RouteSpec(product_id="p", upstream_model="e2ee-x", price=ROW)],
            secrets_dir="/tmp",
        )
    venice = {**cfg, "supplier_id": "venice", "class": "aggregator"}
    a = build_adapter(
        venice,
        [RouteSpec(product_id="p", upstream_model="e2ee-x", price=ROW)],
        secrets_dir="/tmp",
    )
    assert isinstance(a, adapter.VeniceSupplier) and a.routes() == ()


def test_health_says_which_e2ee_models_are_off(tmp_path, key_env):
    now = [NOW]
    tee = FakeTee()
    sup = make(tee, tmp_path, key_env, clock=lambda: now[0])
    h = sup.attestation_health()
    assert h["attested"] is True and h["off"] == [] and h["kind"] == "venice-e2ee"
    now[0] = NOW + 10_000
    h = sup.attestation_health()
    assert h["attested"] is False and h["off"] == [MODEL]
    assert make(tee, tmp_path, key_env, status=False).attestation_health()["attested"] is False
    plain = adapter.VeniceSupplier(
        supplier_id="venice",
        cls=SupplierClass.AGGREGATOR,
        base_url="https://api.venice.ai/api/v1",
        key_env=key_env,
        routes=[RouteSpec(product_id="p", upstream_model="plain-model", price=ROW)],
    )
    assert plain.attestation_health is None  # no e2ee route: no attestation block
