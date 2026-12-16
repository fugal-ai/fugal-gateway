"""The registry's HTTP API: signed writes, admission, status."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.chain.reader import FINNEY_GENESIS
from fugal_gateway.registry import (
    AttestationConfigError,
    MockAttestationVerifier,
    Registry,
    Terms,
    normalize_endpoint,
)
from fugal_gateway.registry.store import worker_id_for
from tests.fakes.chain import FakeChain
from tests.fakes.relay import FakeRelay, TestMiner
from tests.registry.conftest import M_OK, NETUID, PRODUCT, TERMS, build_world


def code(resp) -> str:
    return resp.json()["error"]["code"]


# ------------------------------------------------------------------ registration


async def test_registration_is_stored_and_attested(world):
    resp = await world.register()
    assert resp.status_code == 200, resp.text
    worker = resp.json()["worker"]
    assert worker["worker_id"] == worker_id_for(world.miner.address, world.relay.endpoint)
    assert worker["attestation"]["state"] == "ok"
    # Attested, but not yet served: it has to pass M health checks first.
    assert (worker["state"], worker["reason"]) == ("pending", "health_probation")
    assert worker["hint"]
    # The chain was read at the finalized head, and that block is what was recorded.
    head = world.chain.finalized_head().block
    assert ("uid_of", NETUID, world.miner.address, head) in world.chain.calls
    assert world.status()["chain"] == {"netuid": NETUID, "uid": 11, "block": head}
    # The connection to the relay was pinned to the key the miner registered.
    assert world.net.pins == [(world.relay.endpoint, world.relay.tls_spki_sha256)]


async def test_response_never_echoes_the_secret_or_the_signature(world):
    body = world.miner.sign(world.registration())
    resp = await world.call("POST", "/registry/v1/workers", body)
    assert resp.status_code == 200
    assert world.relay.node_secret not in resp.text
    assert body["signature"] not in resp.text
    status = await world.call("GET", f"/registry/v1/miners/{world.miner.address}")
    assert status.status_code == 200
    assert world.relay.node_secret not in status.text


async def test_forged_signature_is_refused(world):
    other = TestMiner(seed=9)
    # Signed by another key, naming the invited hotkey.
    resp = await world.register(miner=other)
    assert (resp.status_code, code(resp)) == (401, "bad_signature")
    # Signed correctly, then altered.
    body = world.miner.sign(world.registration())
    body["endpoint"] = "https://elsewhere.test"
    resp = await world.call("POST", "/registry/v1/workers", body)
    assert (resp.status_code, code(resp)) == (401, "bad_signature")
    # The signature covers the node secret too.
    body = world.miner.sign(world.registration())
    body["node_secret"] = "77" * 32
    resp = await world.call("POST", "/registry/v1/workers", body)
    assert (resp.status_code, code(resp)) == (401, "bad_signature")
    assert world.store.workers() == []


@pytest.mark.parametrize("signature", ["zz", "00" * 10, ""])
async def test_malformed_signature_is_refused(world, signature):
    body = {**world.registration(), "signature": signature}
    resp = await world.call("POST", "/registry/v1/workers", body)
    assert (resp.status_code, code(resp)) == (400, "bad_signature")


@pytest.mark.parametrize("offset", [-301, 301, -86400])
async def test_stale_timestamp_is_refused(world, offset):
    resp = await world.register(ts=world.clock.t + 1 + offset)
    assert (resp.status_code, code(resp)) == (401, "stale_timestamp")
    assert world.store.workers() == []


async def test_timestamp_at_the_edge_of_the_window_is_accepted(world):
    resp = await world.register(ts=world.clock.t + 1 - 300)
    assert resp.status_code == 200


async def test_replayed_registration_is_refused(world):
    body = world.miner.sign(world.registration())
    first = await world.call("POST", "/registry/v1/workers", body)
    assert first.status_code == 200
    again = await world.call("POST", "/registry/v1/workers", body)
    assert (again.status_code, code(again)) == (409, "replay")
    assert len(world.store.workers()) == 1


async def test_older_registration_cannot_roll_back_a_newer_one(world):
    old = world.miner.sign(world.registration(ts=world.clock.t - 50))
    new = world.miner.sign(world.registration(ts=world.clock.t))
    assert (await world.call("POST", "/registry/v1/workers", new)).status_code == 200
    resp = await world.call("POST", "/registry/v1/workers", old)
    assert (resp.status_code, code(resp)) == (409, "stale_write")


async def test_unknown_hotkey_is_refused(world):
    stranger = TestMiner(seed=5)
    world.chain.register(NETUID, stranger.address, uid=12)
    relay = world.net.add(FakeRelay(hotkey=stranger.address, endpoint="https://relay-x.test"))
    resp = await world.register(relay, stranger)
    assert (resp.status_code, code(resp)) == (403, "unknown_hotkey")
    assert relay.requests == []  # nothing was fetched for a hotkey that is not admitted


async def test_uninvited_hotkey_is_refused(world):
    world.registry.revoke_invite(world.miner.address)
    resp = await world.register()
    assert (resp.status_code, code(resp)) == (403, "not_invited")
    assert world.store.workers() == []


async def test_unaccepted_terms_are_refused(world):
    def old_terms(body):
        body["accepted_terms_version"] = "2025-01"

    resp = await world.register(mutate=old_terms)
    assert (resp.status_code, code(resp)) == (403, "terms_not_accepted")
    assert "/registry/v1/terms" in resp.json()["error"]["hint"]
    assert world.store.workers() == []


async def test_hotkey_not_registered_on_the_subnet_is_refused(world):
    late = TestMiner(seed=6)
    world.registry.invite(late.address)
    relay = world.net.add(FakeRelay(hotkey=late.address, endpoint="https://relay-late.test"))
    resp = await world.register(relay, late)
    assert (resp.status_code, code(resp)) == (403, "not_registered_on_subnet")
    # Registered, but only at a block past the finalized head: still refused.
    world.chain.register(NETUID, late.address, uid=40, block=world.chain.finalized_head().block + 5)
    resp = await world.register(relay, late)
    assert (resp.status_code, code(resp)) == (403, "not_registered_on_subnet")
    world.chain.advance(5)
    resp = await world.register(relay, late)
    assert resp.status_code == 200


async def test_chain_down_fails_closed(world):
    world.chain.fail("uid_of")
    resp = await world.register()
    assert (resp.status_code, code(resp)) == (503, "chain_unavailable")
    assert world.store.workers() == []


@pytest.mark.parametrize("secret", [None, "", "5E" * 32, "zz" * 32, "5e" * 15, "5e" * 65, 7])
async def test_bad_node_secret_is_refused_without_echo(world, secret):
    body = world.registration()
    if secret is None:
        del body["node_secret"]
    else:
        body["node_secret"] = secret
    resp = await world.call("POST", "/registry/v1/workers", world.miner.sign(body))
    assert (resp.status_code, code(resp)) == (400, "bad_node_secret")
    if isinstance(secret, str) and secret:
        assert secret not in resp.text


async def test_schema_violation_names_the_place_not_the_value(world):
    def extra(body):
        body["td_pubkey"] = "NOT-HEX-" + "5e" * 28

    resp = await world.register(mutate=extra)
    assert (resp.status_code, code(resp)) == (400, "invalid_body")
    assert "td_pubkey" in resp.json()["error"]["message"]
    assert "NOT-HEX" not in resp.text
    resp = await world.register(mutate=lambda b: b.update(surprise=1))
    assert (resp.status_code, code(resp)) == (400, "invalid_body")


async def test_body_limits(world):
    big = b'{"pad": "' + b"a" * 70_000 + b'"}'
    resp = await world.call("POST", "/registry/v1/workers", content=big)
    assert (resp.status_code, code(resp)) == (413, "body_too_large")
    resp = await world.call("POST", "/registry/v1/workers", content=b"not json")
    assert (resp.status_code, code(resp)) == (400, "invalid_body")
    resp = await world.call("POST", "/registry/v1/workers", content=b"[1, 2]")
    assert (resp.status_code, code(resp)) == (400, "invalid_body")
    # A float is refused before anything is signed or priced.
    body = world.miner.sign(world.offer_body("openai", PRODUCT, 100))
    raw = json.dumps(body).replace('"discount_bp": 100', '"discount_bp": 100.0')
    resp = await world.call("POST", "/registry/v1/offers", content=raw.encode())
    assert (resp.status_code, code(resp)) == (400, "invalid_body")


async def test_errors_use_the_gateway_envelope(world):
    resp = await world.call("POST", "/registry/v1/workers", content=b"{}")
    err = resp.json()["error"]
    assert set(err) >= {"message", "type", "code"}
    assert err["type"] == "invalid_request_error"


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://127.0.0.1",
        "https://10.1.2.3:8443",
        "https://192.168.1.9",
        "https://169.254.169.254",
        "https://[::1]",
        "https://localhost",
        "https://metadata.internal",
        "https://user:pw@relay.example.com",
        "https://relay.example.com/path",
        "https://relay.example.com?x=1",
        "https://relay.example.com:99999",
        "http://relay.example.com",
        "https://2130706433",
        "https://127.1",
        "https://0x7f000001",
        "https://0x7f.0.0.1",
        "https://[::ffff:127.0.0.1]",
        "https://" + "a" * 260 + ".example.com",
    ],
)
def test_endpoint_policy_refuses(endpoint):
    with pytest.raises(ValueError):
        normalize_endpoint(endpoint)


def test_endpoint_is_normalised():
    assert normalize_endpoint("https://Relay.Example.COM:443/") == "https://relay.example.com"
    assert normalize_endpoint("https://relay.example.com:8443") == "https://relay.example.com:8443"
    assert normalize_endpoint("https://8.8.8.8") == "https://8.8.8.8"
    assert normalize_endpoint("https://127.0.0.1:9", allow_private=True) == "https://127.0.0.1:9"


async def test_private_endpoint_is_refused_at_registration(world):
    relay = world.net.add(FakeRelay(hotkey=world.miner.address, endpoint="https://10.0.0.7"))
    resp = await world.register(relay)
    assert (resp.status_code, code(resp)) == (400, "bad_endpoint")
    assert relay.requests == []


async def test_duplicate_provider_or_slot_is_refused(world):
    def twice(body):
        body["providers"] = body["providers"] * 2

    resp = await world.register(mutate=twice)
    assert (resp.status_code, code(resp)) == (400, "bad_provider")

    def same_slot(body):
        body["providers"][0]["slots"] = body["providers"][0]["slots"] * 2

    resp = await world.register(mutate=same_slot)
    assert (resp.status_code, code(resp)) == (400, "bad_provider")


async def test_worker_cap_per_hotkey(tmp_path):
    world = build_world(tmp_path, config={"max_workers_per_hotkey": 2})
    for i in range(2):
        relay = world.net.add(FakeRelay(hotkey=world.miner.address, endpoint=f"https://r{i}.test"))
        assert (await world.register(relay)).status_code == 200
    relay = world.net.add(FakeRelay(hotkey=world.miner.address, endpoint="https://r9.test"))
    resp = await world.register(relay)
    assert (resp.status_code, code(resp)) == (409, "too_many_workers")
    world.store.close()


async def test_failed_attestation_at_registration(world):
    world.relay.bad_binding = "td_pubkey"
    resp = await world.register()
    assert (resp.status_code, code(resp)) == (422, "attestation_failed")
    worker = world.worker()
    assert worker["state"] == "suspended"
    assert worker["reason"] == "attestation_failed:binding_names_another_td_key"
    assert worker["hint"]


# ------------------------------------------------------------------ re-checks on a timer


async def test_new_terms_version_drops_workers_until_the_miner_signs_again(world):
    await world.make_active()
    assert world.worker()["state"] == "active"
    world.registry.terms = Terms.from_text("2027-01", "New terms.\n")
    worker = world.worker()
    assert (worker["state"], worker["reason"]) == ("suspended", "terms_not_accepted")
    assert world.registry.build_snapshot()["workers"] == []
    assert world.the_offer()["reason"] == "no_active_worker"
    # Signing the new version restores it; nothing about the relay changed, so its
    # health record is kept.
    assert (await world.register()).status_code == 200
    assert world.worker()["state"] == "active"
    world.registry.terms = TERMS


async def test_deregistered_hotkey_is_dropped_on_the_chain_refresh(world):
    await world.make_active()
    world.chain.advance(10)
    world.chain.register(NETUID, world.miner.address, uid=None)
    world.clock.advance(world.registry.config.chain_interval_s)
    await world.registry.refresh_chain(world.clock.t)
    worker = world.worker()
    assert (worker["state"], worker["reason"]) == ("suspended", "not_registered_on_subnet")


async def test_unreadable_chain_ages_out(world):
    await world.make_active()
    world.chain.fail("finalized_head", times=100)
    world.clock.advance(world.registry.config.chain_interval_s)
    await world.registry.refresh_chain(world.clock.t)
    assert world.worker()["state"] == "active"  # one failed read changes nothing
    world.clock.advance(world.registry.config.chain_max_age_s)
    await world.registry.refresh_chain(world.clock.t)
    assert world.worker()["reason"] == "chain_check_stale"


async def test_operator_suspension(world):
    wid = await world.make_active()
    world.registry.suspend_worker(wid, "investigating")
    assert world.worker()["reason"] == "suspended_by_operator"
    assert world.registry.build_snapshot()["workers"] == []
    world.registry.unsuspend_worker(wid)
    assert world.worker()["reason"] == "health_probation"
    await world.probes(M_OK)
    assert world.worker()["state"] == "active"


# ------------------------------------------------------------------ offers over HTTP


async def test_offer_post_and_status(world):
    await world.register()
    resp = await world.offer(1500)
    assert resp.status_code == 200, resp.text
    offer = resp.json()["offer"]
    assert offer["discount_bp"] == 1500
    assert offer["price"] == {"in_pico": 85000, "out_pico": 170000, "cached_in_pico": None}
    assert (offer["eligible"], offer["reason"]) == (False, "no_active_worker")
    assert offer["hint"]


async def test_offer_writes_are_authenticated(world):
    other = TestMiner(seed=9)
    body = other.sign(world.offer_body("openai", PRODUCT, 100))
    resp = await world.call("POST", "/registry/v1/offers", body)
    assert (resp.status_code, code(resp)) == (401, "bad_signature")
    stale = world.miner.sign(world.offer_body("openai", PRODUCT, 100, ts=world.clock.t - 1000))
    resp = await world.call("POST", "/registry/v1/offers", stale)
    assert (resp.status_code, code(resp)) == (401, "stale_timestamp")
    good = world.miner.sign(world.offer_body("openai", PRODUCT, 100))
    assert (await world.call("POST", "/registry/v1/offers", good)).status_code == 200
    resp = await world.call("POST", "/registry/v1/offers", good)
    assert (resp.status_code, code(resp)) == (409, "replay")
    stranger = TestMiner(seed=5)
    body = stranger.sign(world.offer_body("openai", PRODUCT, 100, hotkey=stranger.address))
    resp = await world.call("POST", "/registry/v1/offers", body)
    assert (resp.status_code, code(resp)) == (403, "unknown_hotkey")
    bad = world.miner.sign(world.offer_body("openai", PRODUCT, 9991))
    resp = await world.call("POST", "/registry/v1/offers", bad)
    assert (resp.status_code, code(resp)) == (400, "invalid_body")


async def test_offer_delete_is_signed_the_same_way(world):
    await world.make_active()
    assert world.the_offer()["eligible"]
    # Unsigned, forged, and mismatched withdrawals do nothing.
    path = f"/registry/v1/offers/openai/{PRODUCT}"
    body = {
        "schema": "fugal.inference.offer_withdrawal/1",
        "hotkey": world.miner.address,
        "provider": "openai",
        "model": PRODUCT,
        "timestamp": world.clock.t,
    }
    resp = await world.call("DELETE", path, body)
    assert (resp.status_code, code(resp)) == (400, "invalid_body")
    resp = await world.call("DELETE", path, TestMiner(seed=9).sign(body))
    assert (resp.status_code, code(resp)) == (401, "bad_signature")
    resp = await world.call(
        "DELETE", "/registry/v1/offers/openai/example/open-70b", world.miner.sign(body)
    )
    assert (resp.status_code, code(resp)) == (400, "invalid_body")
    assert world.the_offer()["eligible"]

    resp = await world.withdraw()
    assert resp.status_code == 200, resp.text
    offer = world.the_offer()
    assert (offer["eligible"], offer["reason"]) == (False, "withdrawn")
    assert world.registry.build_snapshot()["workers"][0]["routes"] == []
    # The same signed withdrawal again is a replay.
    replay = await world.call("DELETE", path, content=world.responses[-1].request.content)
    assert (replay.status_code, code(replay)) == (409, "replay")


async def test_delete_of_an_offer_that_does_not_exist(world):
    await world.register()
    resp = await world.withdraw(model="example/open-70b")
    assert (resp.status_code, code(resp)) == (404, "no_such_offer")


# ------------------------------------------------------------------ reads


async def test_terms_endpoint(world):
    resp = await world.call("GET", "/registry/v1/terms")
    assert resp.status_code == 200
    assert resp.json() == {"version": TERMS.version, "text_sha256": TERMS.text_sha256}


async def test_miner_status_errors(world):
    resp = await world.call("GET", f"/registry/v1/miners/{TestMiner(seed=5).address}")
    assert (resp.status_code, code(resp)) == (404, "unknown_hotkey")
    resp = await world.call("GET", "/registry/v1/miners/not-an-address")
    assert (resp.status_code, code(resp)) == (400, "bad_hotkey")


# ------------------------------------------------------------------ mock is never mainnet


def test_registry_refuses_a_mock_verifier_on_finney(tmp_path):
    local = FakeChain()
    verifier = MockAttestationVerifier(local)  # built against a test chain...
    finney = FakeChain(genesis=FINNEY_GENESIS)
    world = build_world(tmp_path)
    with pytest.raises(AttestationConfigError):
        Registry(  # ...but wired into a registry that reads mainnet
            store=world.store,
            chain=finney,
            verifier=verifier,
            terms=TERMS,
            catalog=world.catalog,
            http=world.net,
        )
    world.store.close()
