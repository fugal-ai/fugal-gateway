"""The fake relay is shared with other lanes; these tests pin what it does."""

from __future__ import annotations

import httpx
import pytest

from fugal_gateway import schemas
from fugal_gateway.chain.keys import ss58_decode, verify_sr25519
from fugal_gateway.contracts import relay as contract
from fugal_gateway.contracts.types import canonical_json
from fugal_gateway.registry import is_pin_mismatch
from tests.fakes.relay import FakeRelay, FakeRelayNet, TestMiner

NONCE = "60" * 16


@pytest.fixture
def miner():
    return TestMiner(seed=3)


@pytest.fixture
def relay(miner):
    return FakeRelay(hotkey=miner.address)


def headers(relay: FakeRelay, **over) -> dict[str, str]:
    h = {
        contract.H_NODE_KEY: relay.node_secret,
        contract.H_PROVIDER: "openai",
        contract.H_SLOT: relay.slots("openai")[0],
        contract.H_REQUEST_ID: "01TESTREQUESTID00000000000",
        contract.H_UPSTREAM_MODEL: "m-1",
        "authorization": "Bearer buyer-credential",
    }
    h.update(over)
    return h


BODY = {"model": "m-1", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}


async def test_attestation_info_is_schema_valid_and_bound(relay, miner):
    async with httpx.AsyncClient(transport=relay.transport(), base_url=relay.endpoint) as c:
        resp = await c.get(contract.ATTESTATION_PATH, params={"nonce": NONCE})
        assert (await c.get(contract.ATTESTATION_PATH, params={"nonce": "zz"})).status_code == 400
        assert (await c.get(contract.HEALTH_PATH)).status_code == 200
    info = resp.json()
    schemas.validate("attestation_info", info)
    assert info["attestation"] == {"kind": "mock"}
    expected = contract.report_data(
        ss58_decode(miner.address),
        bytes.fromhex(relay.td_pubkey),
        bytes.fromhex(relay.tls_spki_sha256),
        bytes.fromhex(NONCE),
    )
    assert info["report_data"] == expected.hex()
    assert info["providers"] == relay.providers()


def test_registration_body_matches_the_schema_including_the_secret(relay, miner):
    body = miner.sign(relay.registration(terms_version="v1", timestamp=5))
    assert body["node_secret"] == relay.node_secret
    schemas.validate("worker_registration", body)  # the schema now carries node_secret
    unsigned = {k: v for k, v in body.items() if k != "signature"}
    assert verify_sr25519(miner.address, canonical_json(unsigned), body["signature"])
    # Slot ids are the contract's HMAC of the miner's key under the node secret.
    assert relay.slots("openai") == [
        contract.slot_id(bytes.fromhex(relay.node_secret), relay.api_keys["openai"][0])
    ]


async def test_forwarding_strips_gateway_headers_and_injects_the_miners_key(relay):
    async with httpx.AsyncClient(transport=relay.transport(), base_url=relay.endpoint) as c:
        resp = await c.post("/v1/chat/completions", headers=headers(relay), json=BODY)
    assert resp.status_code == 200
    assert resp.json()["model"] == "m-1"
    seen = relay.upstreams["openai"].requests[0].headers
    assert seen["authorization"] == f"Bearer {relay.api_keys['openai'][0]}"
    assert not [k for k in seen if k.lower().startswith("x-fugal-")]
    assert relay.forwarded[0].path == "/v1/chat/completions"


async def test_streaming_passes_through(relay):
    relay.upstreams["openai"].chunks = ["a", "b"]
    async with httpx.AsyncClient(transport=relay.transport(), base_url=relay.endpoint) as c:
        resp = await c.post(
            "/v1/chat/completions", headers=headers(relay), json={**BODY, "stream": True}
        )
    assert resp.headers["content-type"] == "text/event-stream"
    assert resp.text.rstrip().endswith("data: [DONE]")


@pytest.mark.parametrize(
    ("switch", "status"),
    [
        ("wrong_node_key", 401),
        ("wrong_slot", 421),
        ("saturated", 429),
        ("key_missing", 501),
        ("bad_header_key", 401),
        ("unknown_slot", 421),
        ("unknown_provider", 501),
        ("model_differs", 400),
    ],
)
async def test_switches(relay, switch, status):
    h = headers(relay)
    if switch == "key_missing":
        relay.key_missing = {"openai"}
    elif switch == "bad_header_key":
        h[contract.H_NODE_KEY] = "00" * 32
    elif switch == "unknown_slot":
        h[contract.H_SLOT] = "aaaaaaaaaaaa"
    elif switch == "unknown_provider":
        h[contract.H_PROVIDER] = "nobody"
    elif switch == "model_differs":
        h[contract.H_UPSTREAM_MODEL] = "m-2"
    else:
        setattr(relay, switch, True)
    async with httpx.AsyncClient(transport=relay.transport(), base_url=relay.endpoint) as c:
        resp = await c.post("/v1/chat/completions", headers=h, json=BODY)
    assert resp.status_code == status
    assert relay.upstreams["openai"].calls == 0  # nothing reached the provider


async def test_net_imitates_the_pinned_transport(relay):
    net = FakeRelayNet(relay)
    async with net.client(relay.endpoint, relay.tls_spki_sha256) as c:
        assert (await c.get(contract.HEALTH_PATH)).status_code == 200
    old_key = relay.tls_spki_sha256
    relay.rotate_tls()
    async with net.client(relay.endpoint, old_key) as c:
        with pytest.raises(httpx.ConnectError) as caught:
            await c.get(contract.HEALTH_PATH)
    assert is_pin_mismatch(caught.value)
    relay.down = True
    async with net.client(relay.endpoint, relay.tls_spki_sha256) as c:
        with pytest.raises(httpx.ConnectError) as caught:
            await c.get(contract.HEALTH_PATH)
    assert not is_pin_mismatch(caught.value)
    async with net.client("https://nowhere.test", "b2" * 32) as c:
        with pytest.raises(httpx.ConnectError):
            await c.get(contract.HEALTH_PATH)


async def test_asgi_app_behaves_like_the_handler(relay):
    transport = httpx.ASGITransport(app=relay.asgi_app())
    async with httpx.AsyncClient(transport=transport, base_url=relay.endpoint) as c:
        info = await c.get(contract.ATTESTATION_PATH, params={"nonce": NONCE})
        assert info.status_code == 200 and info.json()["nonce"] == NONCE
        resp = await c.post("/v1/chat/completions", headers=headers(relay), json=BODY)
        assert resp.status_code == 200 and resp.json()["model"] == "m-1"
        sse = await c.post(
            "/v1/chat/completions", headers=headers(relay), json={**BODY, "stream": True}
        )
        assert "data: [DONE]" in sse.text
        relay.saturated = True
        assert (
            await c.post("/v1/chat/completions", headers=headers(relay), json=BODY)
        ).status_code == 429
