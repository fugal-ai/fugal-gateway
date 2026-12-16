"""Relay names must resolve to public addresses: the resolver check and its use at
registration. A fake resolver answers; nothing is looked up for real."""

from __future__ import annotations

import ipaddress

import httpcore
import pytest

from fugal_gateway.registry.netcheck import (
    CheckedAddressBackend,
    PrivateAddress,
    Unresolvable,
    is_private_address_error,
    is_public_address,
    resolve_public,
)
from tests.registry.conftest import PUBLIC_ADDRESS


def fixed(*answer: str):
    async def resolver(host, port):
        return list(answer)

    return resolver


@pytest.mark.parametrize(
    "addr",
    [
        "10.1.2.3",
        "172.16.0.1",
        "192.168.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:10.0.0.1",
        "2002:0a00:0001::1",  # 6to4 wrapping 10.0.0.1
    ],
)
def test_internal_addresses_are_not_public(addr):
    assert not is_public_address(ipaddress.ip_address(addr))


@pytest.mark.parametrize("addr", [PUBLIC_ADDRESS, "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses(addr):
    assert is_public_address(ipaddress.ip_address(addr))


async def test_every_address_must_be_public():
    assert await resolve_public("a.example", 443, resolver=fixed(PUBLIC_ADDRESS)) == [
        PUBLIC_ADDRESS
    ]
    with pytest.raises(PrivateAddress):
        await resolve_public("a.example", 443, resolver=fixed(PUBLIC_ADDRESS, "10.0.0.1"))
    with pytest.raises(PrivateAddress):
        await resolve_public("10.0.0.1", 443, resolver=fixed(PUBLIC_ADDRESS))  # a literal
    assert await resolve_public(
        "a.example", 443, resolver=fixed("10.0.0.1"), allow_private=True
    ) == ["10.0.0.1"]


async def test_no_answer_or_a_failing_lookup_is_unresolvable():
    async def fails(host, port):
        raise OSError("NXDOMAIN")

    for resolver in (fixed(), fails, fixed("not-an-ip")):
        with pytest.raises(Unresolvable):
            await resolve_public("a.example", 443, resolver=resolver)


async def test_backend_refuses_before_dialling():
    class NoDial(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, *a, **kw):  # pragma: no cover
            raise AssertionError("dialled")

    backend = CheckedAddressBackend(resolver=fixed("192.168.1.1"), inner=NoDial())
    with pytest.raises(httpcore.ConnectError) as caught:
        await backend.connect_tcp("relay.example", 443)
    assert is_private_address_error(caught.value)


async def test_backend_tries_each_checked_address_in_turn():
    asked: list[str] = []

    class Dialer(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, host, port, **kw):
            asked.append(host)
            if host == "8.8.8.8":
                raise httpcore.ConnectError("refused")
            return "stream"

    backend = CheckedAddressBackend(resolver=fixed("8.8.8.8", "1.1.1.1"), inner=Dialer())
    assert await backend.connect_tcp("relay.example", 443) == "stream"
    assert asked == ["8.8.8.8", "1.1.1.1"]


# ------------------------------------------------------------------ at registration


def code(resp) -> str:
    return resp.json()["error"]["code"]


@pytest.mark.parametrize("answer", [["10.9.8.7"], [PUBLIC_ADDRESS, "127.0.0.1"], ["fd00::5"]])
async def test_registration_refuses_a_name_resolving_inside(world, answer):
    world.resolver.answers["relay-1.test"] = answer
    resp = await world.register()
    assert (resp.status_code, code(resp)) == (400, "bad_endpoint")
    assert "non-public" in resp.json()["error"]["message"]
    assert world.store.workers() == []
    assert world.net.relays["https://relay-1.test"].requests == []  # never contacted


async def test_registration_refuses_a_name_that_does_not_resolve(world):
    world.resolver.answers["relay-1.test"] = []
    resp = await world.register()
    assert (resp.status_code, code(resp)) == (400, "bad_endpoint")
    assert "does not resolve" in resp.json()["error"]["message"]


async def test_registration_resolves_the_name_once_and_accepts_public(world):
    resp = await world.register()
    assert resp.status_code == 200
    assert world.resolver.calls == [("relay-1.test", 443)]


async def test_private_endpoints_allowed_skips_the_lookup(tmp_path):
    from tests.registry.conftest import build_world

    w = build_world(tmp_path, config={"allow_private_endpoints": True})
    try:
        w.resolver.answers["relay-1.test"] = ["10.0.0.1"]
        assert (await w.register()).status_code == 200
        assert w.resolver.calls == []
    finally:
        w.store.close()
