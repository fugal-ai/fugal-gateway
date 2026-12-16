"""A verification verdict is about the keys it checked, and lands only on those keys.

An attestation (or a probe) can finish AFTER a re-registration that replaced the worker's
TD key or TLS key. Its verdict was about the old key; the store discards it rather than
mark the new key attested, and the worker stays as the re-registration left it.
"""

from __future__ import annotations

import asyncio

from fugal_gateway.registry import MockAttestationVerifier
from fugal_gateway.registry.attest import AttestationResult
from fugal_gateway.registry.store import ATTEST_PENDING, PROBATION, RegistryStore


class HeldVerifier:
    """Wraps the mock verifier. The first call (the timer's re-attestation) waits on
    ``release`` and then reports what the real check said, about the keys it was given;
    the next call (the re-registration's own check) cannot judge, so the new key stays
    unattested and the test can see whether the old verdict lands on it."""

    mock = True

    def __init__(self, inner: MockAttestationVerifier) -> None:
        self.inner = inner
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.calls = 0

    def ensure_ready(self) -> None:
        self.inner.ensure_ready()

    async def verify(self, subject, http) -> AttestationResult:
        self.calls += 1
        if self.calls == 1:
            result = await self.inner.verify(subject, http)
            self.started.set()
            await self.release.wait()
            return result
        return AttestationResult(ok=False, reason="pccs_down", unverifiable=True)


async def test_an_attestation_finishing_after_a_key_change_does_not_attest_the_new_key(world):
    wid = await world.make_active()
    held = HeldVerifier(world.registry.verifier)
    world.registry.verifier = held
    world.clock.advance(world.registry.config.attest_interval_s)

    refresh = asyncio.create_task(world.registry.refresh_attestations(world.clock.t))
    await held.started.wait()  # the check of the OLD keys passed and is in flight

    world.relay.td_pubkey = "a9" * 32  # the miner re-registers with a new TD key
    resp = await world.register()
    assert resp.status_code == 202, resp.text  # stored; its own check could not judge
    assert world.store.worker(wid).attest_state == ATTEST_PENDING

    held.release.set()
    await refresh  # the old verdict ("ok") arrives now

    w = world.store.worker(wid)
    assert w.td_pubkey == "a9" * 32
    assert (w.attest_state, w.attested_at) == (ATTEST_PENDING, None)
    assert w.health_state == PROBATION
    assert world.worker()["state"] != "active"
    assert world.registry.build_snapshot(world.clock.t)["workers"] == []


async def test_a_tls_key_change_during_the_check_discards_the_verdict_too(world):
    wid = await world.make_active()
    held = HeldVerifier(world.registry.verifier)
    world.registry.verifier = held
    world.clock.advance(world.registry.config.attest_interval_s)
    refresh = asyncio.create_task(world.registry.refresh_attestations(world.clock.t))
    await held.started.wait()
    world.relay.rotate_tls()
    assert (await world.register()).status_code == 202
    held.release.set()
    await refresh
    assert world.store.worker(wid).attest_state == ATTEST_PENDING


def test_every_verdict_write_is_refused_for_keys_the_worker_no_longer_holds(tmp_path):
    from tests.registry.test_store import HK, registration

    store = RegistryStore(tmp_path / "registry.sqlite")
    store.invite(HK, 1)
    row, _ = store.register_worker(registration(1), "d1", 1, max_workers=8)
    wid = row.worker_id
    old = {"td_pubkey": row.td_pubkey, "tls_spki_sha256": row.tls_spki_sha256}
    store.register_worker(registration(2, td="a9" * 32), "d2", 2, max_workers=8)
    assert not store.record_attestation(wid, **old, ok=True, reason="", now=3)
    assert not store.note_attestation_unjudged(wid, 3, **old)
    assert not store.record_health(
        wid, **old, state="healthy", reason="", ok_streak=3, fail_streak=0, ok=True, now=3
    )
    provider = store.providers(wid)[0].provider
    assert not store.record_capability(
        wid, provider, **old, state="healthy", reason="", ok_streak=3, fail_streak=0, ok=True, now=3
    )
    w = store.worker(wid)
    assert (w.attest_state, w.attest_checked_at, w.health_state, w.ok_streak) == (
        ATTEST_PENDING,
        None,
        PROBATION,
        0,
    )
    assert (w.rel_ok, w.rel_fail) == (0, 0)
    assert store.providers(wid)[0].cap_state == PROBATION
    new = {"td_pubkey": w.td_pubkey, "tls_spki_sha256": w.tls_spki_sha256}
    assert store.record_attestation(wid, **new, ok=True, reason="", now=4)
    assert store.worker(wid).attest_state == "ok"
    store.close()
