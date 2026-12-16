"""The status route: a public view for anyone, the detailed view only for the hotkey.

Endpoints, per-offer eligibility and probe or attestation failure reasons tell a stranger
where a miner's relays are and how they fail. Without credentials the route answers only
whether the hotkey is registered and active, and counts. The detailed view needs a
request signed by that hotkey, with the write routes' scheme and replay protection.
"""

from __future__ import annotations

from fugal_gateway.registry.api import STATUS_REQUEST_SCHEMA
from tests.fakes.relay import TestMiner

from .status_auth import status_headers


def path(world, miner=None) -> str:
    return f"/registry/v1/miners/{(miner or world.miner).address}"


def code(resp) -> str:
    return resp.json()["error"]["code"]


async def test_the_public_view_says_registered_active_and_counts_only(world):
    await world.make_active()
    resp = await world.call("GET", path(world))
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "hotkey": world.miner.address,
        "view": "public",
        "registered": True,
        "invited": True,
        "active": True,
        "workers": {"total": 1, "active": 1},
        "offers": {"total": 1, "eligible": 1},
        "detail": "Sign the request with this hotkey for the detailed view.",
    }
    host = world.relay.endpoint.removeprefix("https://")
    assert host not in resp.text and "reason" not in resp.text


async def test_the_hotkey_gets_the_detailed_view_with_a_signed_request(world):
    await world.make_active()
    world.relay.unhealthy = True
    await world.probes(1)
    headers = status_headers(world.miner, timestamp=world.clock.t)
    resp = await world.call("GET", path(world), headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["view"] == "detailed"
    (worker,) = body["workers"]
    assert worker["endpoint"] == world.relay.endpoint
    assert worker["health"]["reason"]  # the probe's failure reason is there for its owner
    assert body["offers"][0]["reason"]
    assert headers["X-Fugal-Signature"] not in resp.text


async def test_a_signed_status_request_cannot_be_replayed(world):
    await world.make_active()
    headers = status_headers(world.miner, timestamp=world.clock.t)
    assert (await world.call("GET", path(world), headers=headers)).status_code == 200
    again = await world.call("GET", path(world), headers=headers)
    assert (again.status_code, code(again)) == (409, "replay")
    fresh = status_headers(world.miner, timestamp=world.clock.t)  # a new nonce is fine
    assert (await world.call("GET", path(world), headers=fresh)).status_code == 200


async def test_wrong_stale_or_partial_credentials_are_refused_not_downgraded(world):
    await world.make_active()
    other = TestMiner(seed=9)
    # Another key signing for this hotkey.
    resp = await world.call(
        "GET",
        path(world),
        headers=status_headers(other, world.miner.address, timestamp=world.clock.t),
    )
    assert (resp.status_code, code(resp)) == (401, "bad_signature")
    # This hotkey's own signature, sent for another hotkey's path.
    world.registry.invite(other.address)
    resp = await world.call(
        "GET",
        path(world, other),
        headers=status_headers(world.miner, timestamp=world.clock.t),
    )
    assert (resp.status_code, code(resp)) == (401, "bad_signature")
    # Outside the timestamp window.
    old = world.clock.t - world.registry.config.timestamp_window_s - 1
    resp = await world.call("GET", path(world), headers=status_headers(world.miner, timestamp=old))
    assert (resp.status_code, code(resp)) == (401, "stale_timestamp")
    # Only some of the headers, or a malformed nonce.
    full = status_headers(world.miner, timestamp=world.clock.t)
    for drop in full:
        partial = {k: v for k, v in full.items() if k != drop}
        resp = await world.call("GET", path(world), headers=partial)
        assert (resp.status_code, code(resp)) == (400, "bad_status_auth")
    resp = await world.call("GET", path(world), headers={**full, "X-Fugal-Nonce": "NOT-HEX"})
    assert (resp.status_code, code(resp)) == (400, "bad_status_auth")


def test_the_signed_document_is_named():
    assert STATUS_REQUEST_SCHEMA == "fugal.inference.miner_status_request/1"
