"""The control process reaches relays only at checked public addresses.

A miner registers a public name, then repoints it at an internal address. Attestation
refreshes and probes must resolve, check and dial the checked address by number, exactly
as the serving side does, so nothing internal is ever dialled and the publicly readable
failure reason says nothing about the inside of the network.
"""

from __future__ import annotations

import httpcore
import httpx
import pytest

from fugal_gateway.contracts import relay
from fugal_gateway.registry import MockAttestationVerifier, PinnedRelayHttp, Registry
from fugal_gateway.registry.attest import R_UNREACHABLE
from fugal_gateway.registry.netcheck import PRIVATE_ADDRESS, is_private_address_error
from tests.registry.conftest import TERMS, FakeResolver
from tests.registry.test_tls_pin import TlsServer, expected_spki_hash, make_cert

PUBLIC = "93.184.215.14"
NAME = "relay-1.test"


class RecordingDialer(httpcore.AsyncNetworkBackend):
    """Records every address it is asked to dial and dials 127.0.0.1 instead (the test
    server), so a public answer can be used without leaving the machine."""

    def __init__(self) -> None:
        self.dialled: list[str] = []
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.dialled.append(host)
        return await self._inner.connect_tcp("127.0.0.1", port, timeout=timeout)

    async def sleep(self, seconds):
        await self._inner.sleep(seconds)


async def test_a_name_repointed_inside_after_it_was_checked_is_never_dialled(tmp_path):
    key, cert = make_cert()
    resolver = FakeResolver()
    resolver.answers[NAME] = [PUBLIC]
    dialer = RecordingDialer()
    http = PinnedRelayHttp(timeout_s=5, resolver=resolver, network_backend=dialer)
    async with TlsServer(tmp_path, key, cert) as server:
        endpoint = f"https://{NAME}:{server.port}"
        async with http.client(endpoint, expected_spki_hash(key)) as client:
            assert (await client.get(relay.HEALTH_PATH)).status_code == 200
        assert dialer.dialled == [PUBLIC]  # by number: the answer that was checked

        resolver.answers[NAME] = ["10.0.0.5"]  # DNS rebinding after registration
        async with http.client(endpoint, expected_spki_hash(key)) as client:
            with pytest.raises(httpx.ConnectError) as caught:
                await client.get(relay.HEALTH_PATH)
    assert is_private_address_error(caught.value)
    assert "10.0.0.5" not in str(caught.value)
    assert dialer.dialled == [PUBLIC]  # the internal address was never dialled
    assert len(server.heads) == 1


async def test_attestation_refresh_and_probes_go_through_the_address_check(world):
    """The registry's timers, with the real relay HTTP client in place of the fake net."""
    wid = await world.make_active()
    host = world.relay.endpoint.removeprefix("https://").split(":")[0]
    dialer = RecordingDialer()
    http = PinnedRelayHttp(timeout_s=5, resolver=world.resolver, network_backend=dialer)
    world.registry.http = http
    world.registry.prober.http = http
    world.resolver.answers[host] = ["10.0.0.5"]
    world.clock.advance(world.registry.config.attest_interval_s)

    assert await world.registry.refresh_attestations(world.clock.t) == 1
    await world.probes(1)

    assert dialer.dialled == []  # neither the attestation nor any probe dialled inside
    assert (host, 443) in world.resolver.calls
    w = world.store.worker(wid)
    assert (w.attest_state, w.attest_reason) == ("failed", R_UNREACHABLE)
    # What the miner can read back is the generic reason, never the address.
    assert "10.0.0.5" not in repr(world.registry.miner_status(world.miner.address))
    assert PRIVATE_ADDRESS not in repr(world.registry.miner_status(world.miner.address))


def test_the_registry_builds_its_relay_client_with_its_own_resolver(world, tmp_path):
    resolver = FakeResolver()
    registry = Registry(
        store=world.store,
        chain=world.chain,
        verifier=MockAttestationVerifier(world.chain),
        terms=TERMS,
        catalog=world.catalog,
        resolver=resolver,
    )
    assert isinstance(registry.http, PinnedRelayHttp)
    assert registry.http.resolver is resolver
    assert registry.http.allow_private is False
    assert registry.prober.http is registry.http
