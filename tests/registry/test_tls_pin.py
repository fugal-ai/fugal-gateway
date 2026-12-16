"""TLS key pinning against a real local TLS server with generated certificates.

The server listens on 127.0.0.1 at an ephemeral port. Nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import ssl

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from fugal_gateway.contracts import relay
from fugal_gateway.registry import (
    PinnedRelayHttp,
    PinnedTransport,
    SpkiMismatch,
    check_spki,
    is_pin_mismatch,
    spki_sha256,
)

SECRET = "5e" * 32


def make_cert(key=None, *, common_name="relay.test"):
    """A self-signed certificate, the kind a relay makes for itself inside its TD."""
    key = key or ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return key, cert


def expected_spki_hash(key) -> str:
    spki = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(spki).hexdigest()


class TlsServer:
    """A tiny HTTPS server that records every request head it receives."""

    def __init__(self, tmp_path, key, cert) -> None:
        self.heads: list[bytes] = []
        self.connections = 0
        cert_file, key_file = tmp_path / "cert.crt", tmp_path / "cert.private"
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
        self._server: asyncio.AbstractServer | None = None
        self.port = 0

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        except (asyncio.IncompleteReadError, TimeoutError, ConnectionError, ssl.SSLError):
            head = b""
        if head:
            self.heads.append(head)
            writer.write(
                b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                b"content-length: 11\r\nconnection: close\r\n\r\n"
                b'{"ok":true}'
            )
            try:
                await writer.drain()
            except ConnectionError:
                pass
        writer.close()

    async def __aenter__(self) -> TlsServer:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self._ctx)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self.port}"


def test_spki_hash_is_over_the_public_key_not_the_certificate():
    key, cert = make_cert()
    der = cert.public_bytes(serialization.Encoding.DER)
    assert spki_sha256(der) == expected_spki_hash(key)
    # A re-issued certificate for the same key has the same pin; another key does not.
    _, reissued = make_cert(key, common_name="renamed.test")
    assert spki_sha256(reissued.public_bytes(serialization.Encoding.DER)) == spki_sha256(der)
    _, other = make_cert()
    assert spki_sha256(other.public_bytes(serialization.Encoding.DER)) != spki_sha256(der)


def test_check_spki():
    key, cert = make_cert()
    der = cert.public_bytes(serialization.Encoding.DER)
    check_spki(der, expected_spki_hash(key))
    check_spki(der, expected_spki_hash(key).upper())
    for bad_cert, pin in ((der, "00" * 32), (None, "00" * 32), (b"", "00" * 32), (b"junk", "0")):
        with pytest.raises(SpkiMismatch):
            check_spki(bad_cert, pin)


@pytest.mark.parametrize("pin", ["", "zz" * 32, "ab" * 31, None, 5])
def test_transport_needs_a_real_pin(pin):
    with pytest.raises(ValueError):
        PinnedTransport(pin)  # type: ignore[arg-type]


async def test_matching_key_connects(tmp_path):
    key, cert = make_cert()
    async with TlsServer(tmp_path, key, cert) as server:
        transport = PinnedTransport(expected_spki_hash(key))
        async with httpx.AsyncClient(transport=transport) as client:
            resp = await client.get(
                server.url + relay.HEALTH_PATH, headers={relay.H_NODE_KEY: SECRET}
            )
        assert resp.status_code == 200 and resp.json() == {"ok": True}
        assert len(server.heads) == 1
        assert SECRET.encode() in server.heads[0]


async def test_reissued_certificate_for_the_same_key_still_connects(tmp_path):
    key, _ = make_cert()
    _, reissued = make_cert(key, common_name="another-name.test")
    async with TlsServer(tmp_path, key, reissued) as server:
        async with httpx.AsyncClient(transport=PinnedTransport(expected_spki_hash(key))) as c:
            assert (await c.get(server.url + "/healthz")).status_code == 200


async def test_spki_mismatch_stops_before_any_request_byte(tmp_path):
    """Another key behind the same address: the connection is dropped after the
    handshake, and the request (which carries the node secret) is never written."""
    key, cert = make_cert()
    other_key, _ = make_cert()
    async with TlsServer(tmp_path, key, cert) as server:
        transport = PinnedTransport(expected_spki_hash(other_key))
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(httpx.ConnectError) as caught:
                await client.post(
                    server.url + "/v1/chat/completions",
                    headers={relay.H_NODE_KEY: SECRET},
                    json={"model": "m"},
                )
        assert is_pin_mismatch(caught.value)
        assert SECRET not in str(caught.value)
        await asyncio.sleep(0.05)  # let the server notice the close
        assert server.connections == 1  # the handshake happened
        assert server.heads == []  # and nothing else did


async def test_plain_http_is_refused(tmp_path):
    key, _ = make_cert()
    async with httpx.AsyncClient(transport=PinnedTransport(expected_spki_hash(key))) as client:
        with pytest.raises(httpx.UnsupportedProtocol):
            await client.get("http://127.0.0.1:9/healthz")


async def test_relay_http_factory_pins_each_client(tmp_path):
    key, cert = make_cert()
    other_key, _ = make_cert()
    async with TlsServer(tmp_path, key, cert) as server:
        # The server is on loopback, which the address check refuses unless told
        # otherwise (tests and the offline rehearsal only): see test_relay_addresses.
        http = PinnedRelayHttp(timeout_s=5, allow_private=True)
        async with http.client(server.url, expected_spki_hash(key)) as client:
            assert (await client.get(relay.HEALTH_PATH)).status_code == 200
        async with http.client(server.url, expected_spki_hash(other_key)) as client:
            with pytest.raises(httpx.ConnectError) as caught:
                await client.get(relay.HEALTH_PATH)
        assert is_pin_mismatch(caught.value)
        assert len(server.heads) == 1
