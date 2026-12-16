"""The miner relay supplier over real sockets: TLS key pinning and the connect-time DNS
check, against a local HTTPS server on 127.0.0.1. Names are resolved by a fake resolver;
nothing leaves the machine."""

from __future__ import annotations

import asyncio
import json
import ssl

import httpcore
import pytest
from cryptography.hazmat.primitives import serialization

from fugal_gateway.contracts.types import DeltaKind
from fugal_gateway.registry.attest import PinnedTransport
from fugal_gateway.registry.netcheck import CheckedAddressBackend
from fugal_gateway.selection.health import OPEN, HealthRegistry
from fugal_gateway.suppliers.miner_relay import F_PRIVATE_ADDRESS, F_TLS_PIN, MinerRelaySupplier
from tests.registry.test_tls_pin import expected_spki_hash, make_cert
from tests.suppliers.test_miner_relay_helpers import (
    PRODUCT,
    Clock,
    collect,
    make_relay,
    request,
    worker_doc,
    write,
)

NAME = "relay-1.test"
PUBLIC = "93.184.215.14"


class ChatServer:
    """A one-reply-per-connection HTTPS server that answers any POST with a whole chat
    completion and records each request head."""

    def __init__(self, tmp_path, key, cert) -> None:
        self.heads: list[bytes] = []
        self.connections = 0
        cert_file, key_file = tmp_path / "srv.crt", tmp_path / "srv.private"
        cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(cert_file, key_file)
        self.port = 0

    async def _handle(self, reader, writer) -> None:
        self.connections += 1
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            await reader.readexactly(length)
        except (asyncio.IncompleteReadError, TimeoutError, ConnectionError, ssl.SSLError):
            head = b""
        if head:
            self.heads.append(head)
            body = json.dumps(
                {
                    "model": PRODUCT,
                    "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1},
                }
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                + f"content-length: {len(body)}\r\nconnection: close\r\n\r\n".encode()
                + body
            )
            try:
                await writer.drain()
            except ConnectionError:
                pass
        writer.close()

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self._ctx)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()


class Resolver:
    def __init__(self, *answers: list[str]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append((host, port))
        return self.answers[min(len(self.calls), len(self.answers)) - 1]


class LoopbackDialer(httpcore.AsyncNetworkBackend):
    """Records the address it was asked to dial, then dials 127.0.0.1 instead (the test
    server), so a public answer can be used without leaving the machine."""

    def __init__(self) -> None:
        self.dialled: list[str] = []
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.dialled.append(host)
        return await self._inner.connect_tcp("127.0.0.1", port, timeout=timeout)

    async def sleep(self, seconds):
        await self._inner.sleep(seconds)


class NoDial(httpcore.AsyncNetworkBackend):
    async def connect_tcp(self, *a, **kw):  # pragma: no cover - must never run
        raise AssertionError("a refused address was dialled")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


def setup(tmp_path, server, pin, **kw):
    relay = make_relay(1)
    relay.endpoint = f"https://{NAME}:{server.port}"
    relay.tls_spki_sha256 = pin
    path = tmp_path / "snap.json"
    write(path, [worker_doc(relay, "wk_1")])
    clock = Clock()
    health = HealthRegistry(failure_threshold=1, clock=lambda: float(clock.t))
    supplier = MinerRelaySupplier(path, health=health, clock=clock, **kw)
    (route,) = supplier.routes()
    return supplier, route, relay, health


@pytest.fixture
def keys():
    key, cert = make_cert()
    other, _ = make_cert()
    return key, cert, other


async def test_pinned_call_over_tls(tmp_path, keys):
    key, cert, _ = keys
    async with ChatServer(tmp_path, key, cert) as server:
        resolver = Resolver(["127.0.0.1"])
        supplier, route, relay, _ = setup(
            tmp_path,
            server,
            expected_spki_hash(key),
            resolver=resolver,
            allow_private_addresses=True,  # the test server is on loopback
        )
        deltas = await collect(supplier, route, request(stream=False))
        await supplier.aclose()
    assert [d.kind for d in deltas] == [DeltaKind.TEXT, DeltaKind.USAGE, DeltaKind.DONE]
    (head,) = server.heads
    assert relay.node_secret.encode() in head
    assert f"host: {NAME}:{server.port}".encode() in head.lower()
    assert resolver.calls == [(NAME, server.port)]


async def test_spki_mismatch_sends_nothing(tmp_path, keys):
    key, cert, other = keys
    async with ChatServer(tmp_path, key, cert) as server:
        supplier, route, relay, health = setup(
            tmp_path,
            server,
            expected_spki_hash(other),  # the snapshot pins another key
            resolver=Resolver(["127.0.0.1"]),
            allow_private_addresses=True,
        )
        deltas = await collect(supplier, route, request(stream=False), request_id="rq")
        await supplier.aclose()
        await asyncio.sleep(0.05)
    assert [(d.kind, d.retryable) for d in deltas] == [(DeltaKind.ERROR, True)]
    assert supplier.call_result("rq").fault == F_TLS_PIN
    assert health.state(route.route_id) == OPEN
    assert server.connections == 1 and server.heads == []  # handshake only
    assert relay.node_secret not in deltas[0].text


@pytest.mark.parametrize(
    "answer",
    [
        ["10.0.0.8"],
        ["127.0.0.1"],
        ["169.254.169.254"],
        [PUBLIC, "192.168.1.4"],
        ["::ffff:10.1.1.1"],
    ],
)
async def test_a_name_resolving_to_an_internal_address_is_never_dialled(tmp_path, keys, answer):
    key, cert, _ = keys
    async with ChatServer(tmp_path, key, cert) as server:
        pin = expected_spki_hash(key)

        def factory(worker):
            backend = CheckedAddressBackend(resolver=Resolver(answer), inner=NoDial())
            return PinnedTransport(worker.tls_spki_sha256, network_backend=backend)

        supplier, route, _relay, health = setup(tmp_path, server, pin, transport_factory=factory)
        deltas = await collect(supplier, route, request(), request_id="rq")
        await supplier.aclose()
    assert [(d.kind, d.retryable) for d in deltas] == [(DeltaKind.ERROR, True)]
    assert supplier.call_result("rq").fault == F_PRIVATE_ADDRESS
    assert health.state(route.route_id) == OPEN
    assert server.connections == 0


async def test_the_checked_address_is_the_one_dialled(tmp_path, keys):
    """The name answers public, then (rebinding) loopback. Each connection resolves once
    and dials the address it checked: the second answer is never used for that socket."""
    key, cert, _ = keys
    async with ChatServer(tmp_path, key, cert) as server:
        resolver = Resolver([PUBLIC], ["127.0.0.1"])
        dialer = LoopbackDialer()

        def factory(worker):
            backend = CheckedAddressBackend(resolver=resolver, inner=dialer)
            return PinnedTransport(worker.tls_spki_sha256, network_backend=backend)

        supplier, route, _relay, _ = setup(
            tmp_path, server, expected_spki_hash(key), transport_factory=factory
        )
        first = await collect(supplier, route, request(stream=False), request_id="a")
        # The server closes each connection, so the next call opens a new one and
        # resolves again: now the name points inside, and the call is refused.
        second = await collect(supplier, route, request(stream=False), request_id="b")
        await supplier.aclose()
    assert first[-1].kind is DeltaKind.DONE
    assert dialer.dialled == [PUBLIC]  # by number, the checked answer
    assert resolver.calls == [(NAME, server.port), (NAME, server.port)]
    assert second[0].kind is DeltaKind.ERROR
    assert supplier.call_result("b").fault == F_PRIVATE_ADDRESS
    assert len(server.heads) == 1


async def test_default_transport_is_pinned_and_checked(tmp_path, keys):
    """Without a transport factory the supplier builds PinnedTransport over the checked
    backend itself: a private answer is refused by default."""
    key, cert, _ = keys
    async with ChatServer(tmp_path, key, cert) as server:
        supplier, route, _relay, _ = setup(
            tmp_path, server, expected_spki_hash(key), resolver=Resolver(["127.0.0.1"])
        )
        deltas = await collect(supplier, route, request(), request_id="rq")
        await supplier.aclose()
    assert deltas[0].kind is DeltaKind.ERROR
    assert supplier.call_result("rq").fault == F_PRIVATE_ADDRESS
    assert server.connections == 0
