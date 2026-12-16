"""The node secret, signatures and provider keys never reach a log line or a response.

Every flow the registry has is run once with all logging captured at DEBUG (the registry's
own logger and every library's), then every captured record is searched: its formatted
message, its raw arguments and any exception text.
"""

from __future__ import annotations

import logging

from fugal_gateway.registry import load_snapshot
from tests.fakes.relay import FakeRelay, TestMiner
from tests.registry.conftest import M_OK, N_FAIL, NETUID, PRODUCT


def everything_logged(caplog) -> str:
    parts = []
    for rec in caplog.records:
        parts.append(rec.getMessage())
        parts.append(repr(rec.args))
        parts.append(repr(rec.msg))
        if rec.exc_info:
            parts.append(repr(rec.exc_info[1]))
        if rec.exc_text:
            parts.append(rec.exc_text)
    return "\n".join(parts) + "\n" + caplog.text


async def test_secrets_and_signatures_never_appear_in_logs_or_responses(world, caplog):
    caplog.set_level(logging.DEBUG)  # root: this package, httpx, httpcore, asyncio, ...
    secret = world.relay.node_secret
    api_key = world.relay.api_keys["openai"][0]
    signatures: list[str] = []

    def signed(body):
        out = world.miner.sign(body)
        signatures.append(out["signature"])
        return out

    # 1. Refusals that still carry the secret in the body.
    body = signed(world.registration())
    tampered = {**body, "endpoint": "https://elsewhere.test"}
    await world.call("POST", "/registry/v1/workers", tampered)  # bad signature
    await world.call("POST", "/registry/v1/workers", {**body, "surprise": secret})  # schema
    await world.call("POST", "/registry/v1/workers", {**body, "td_pubkey": secret + "zz"})
    stale = signed(world.registration(ts=world.clock.t - 9999))
    await world.call("POST", "/registry/v1/workers", stale)
    stranger = TestMiner(seed=5)
    strange_relay = FakeRelay(hotkey=stranger.address, endpoint="https://relay-x.test")
    strange_body = stranger.sign(
        strange_relay.registration(terms_version="2026-11", timestamp=world.clock.t)
    )
    signatures.append(strange_body["signature"])
    await world.call("POST", "/registry/v1/workers", strange_body)  # unknown hotkey

    # 2. A failed attestation, then a good registration and its replay.
    world.relay.bad_binding = "td_pubkey"
    world.clock.advance(1)
    failed = signed(world.registration())
    assert (await world.call("POST", "/registry/v1/workers", failed)).status_code == 422
    world.relay.bad_binding = None
    world.clock.advance(1)
    good = signed(world.registration())
    assert (await world.call("POST", "/registry/v1/workers", good)).status_code == 200
    assert (await world.call("POST", "/registry/v1/workers", good)).status_code == 409

    # 3. Offers: accepted, replayed, forged, withdrawn.
    world.clock.advance(1)
    offer = signed(world.offer_body("openai", PRODUCT, 1000))
    assert (await world.call("POST", "/registry/v1/offers", offer)).status_code == 200
    await world.call("POST", "/registry/v1/offers", offer)
    await world.call("POST", "/registry/v1/offers", {**offer, "discount_bp": 1})
    world.clock.advance(1)
    increase = signed(world.offer_body("openai", PRODUCT, 100))
    assert (await world.call("POST", "/registry/v1/offers", increase)).status_code == 200

    # 4. Probes: passing, then each failure the relay can produce.
    await world.probes(M_OK)
    assert world.worker()["state"] == "active"
    step = world.registry.prober.config.capability_interval_s
    for switch in ("saturated", "wrong_slot", "wrong_node_key", "unhealthy", "down"):
        setattr(world.relay, switch, True)
        for _ in range(N_FAIL):
            world.clock.advance(step)
            await world.registry.probe(world.clock.t)
        setattr(world.relay, switch, False)
        for _ in range(M_OK):
            world.clock.advance(step)
            await world.registry.probe(world.clock.t)
    world.relay.rotate_tls()
    await world.probes(N_FAIL)
    world.relay.rotate_tls(world.store.workers()[0].tls_spki_sha256)

    # 5. Timers: chain refresh (ok and failing), attestation refresh (ok and failing),
    #    the price increase taking effect, snapshots, a whole tick.
    world.chain.fail("finalized_head")
    world.clock.advance(world.registry.config.chain_interval_s)
    await world.registry.tick(world.clock.t)
    world.relay.replay_nonce = True
    world.clock.advance(world.registry.config.attest_interval_s)
    await world.registry.tick(world.clock.t)
    world.relay.replay_nonce = False
    world.clock.advance(world.registry.config.attest_interval_s)
    await world.registry.tick(world.clock.t)
    await world.probes(M_OK)
    world.clock.advance(3600)
    await world.registry.tick(world.clock.t)
    await world.probes(M_OK)
    world.registry.write_snapshot()
    snapshot = load_snapshot(world.snapshot_path, now=world.clock.t)
    logging.getLogger("fugal_gateway.registry").info("loaded %s", snapshot)  # a careless log
    world.chain.register(NETUID, world.miner.address, uid=None, block=world.chain.advance(1))
    world.clock.advance(world.registry.config.chain_interval_s)
    await world.registry.tick(world.clock.t)
    world.clock.advance(1)
    withdrawal = signed(
        {
            "schema": "fugal.inference.offer_withdrawal/1",
            "hotkey": world.miner.address,
            "provider": "openai",
            "model": PRODUCT,
            "timestamp": world.clock.t,
        }
    )
    await world.call("DELETE", f"/registry/v1/offers/openai/{PRODUCT}", withdrawal)
    await world.call("GET", f"/registry/v1/miners/{world.miner.address}")

    # The flows above really ran and really logged.
    assert snapshot.workers and snapshot.workers[0].node_secret.reveal() == secret
    logged = everything_logged(caplog)
    assert "snapshot written" in logged and "registered by" in logged
    assert "attestation" in logged and "capability" in logged
    assert len(caplog.records) > 20

    for needle in (secret, api_key, *signatures):
        assert needle not in logged, "a secret reached a log line"
        for resp in world.responses:
            assert needle not in resp.text, "a secret reached an HTTP response"
    # Request bodies are not logged either.
    assert '"messages"' not in logged and "max_tokens" not in logged


async def test_handler_crash_logs_the_type_only(world, caplog):
    """An unexpected exception becomes a 500 with no traceback and no exception text."""
    caplog.set_level(logging.DEBUG)
    secret = world.relay.node_secret

    def explode(*a, **kw):
        raise RuntimeError(f"boom with {secret}")

    world.store.register_worker = explode  # type: ignore[method-assign]
    resp = await world.register()
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "internal_error"
    assert secret not in resp.text
    assert secret not in everything_logged(caplog)
    assert "RuntimeError" in caplog.text
