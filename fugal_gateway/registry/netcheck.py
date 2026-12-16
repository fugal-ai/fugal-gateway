"""Where a relay's name points: refuse internal addresses, and dial only what was checked.

A relay registers a DNS name. ``normalize_endpoint`` refuses internal addresses written
as literals, but a public-looking name can resolve to ``10.0.0.5``, ``127.0.0.1`` or the
cloud metadata address, and can be changed to do so after registration (DNS rebinding).
Two checks close that:

- **At registration** (``Registry.register_worker``): every address the name resolves to
  must be public (``resolve_public``), or the registration is refused.
- **At every new connection** (``CheckedAddressBackend``, used under the serving side's
  ``PinnedTransport``): the name is resolved again, every address is checked, and the
  socket is opened to one of THOSE addresses, by number. Nothing resolves the name a
  second time, so the answer that was checked is the answer that is dialled.

"Public" is ``ipaddress``'s ``is_global`` (which already excludes private, loopback,
link-local, shared, documentation and reserved ranges), and not multicast or
unspecified. An IPv4 address embedded in IPv6 (``::ffff:10.0.0.1``, 6to4, Teredo) is
judged as the IPv4 address it carries.

The resolver is injectable so tests resolve nothing for real.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpcore

# The text of the connect error raised when a name resolves to an internal address; the
# serving side recognises it with ``is_private_address_error``.
PRIVATE_ADDRESS = "the relay's name resolves to a non-public address"
UNRESOLVABLE = "the relay's name does not resolve"

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# host, port -> the addresses it resolves to, as text.
Resolver = Callable[[str, int], Awaitable[Sequence[str]]]


class EndpointAddressError(ValueError):
    """The name cannot be used: it resolves to an internal address, or not at all."""


class PrivateAddress(EndpointAddressError):
    pass


class Unresolvable(EndpointAddressError):
    pass


async def system_resolver(host: str, port: int) -> list[str]:
    """The operating system's resolver, run off the event loop."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        addr = str(sockaddr[0]).split("%", 1)[0]  # drop an IPv6 zone id
        if addr not in out:
            out.append(addr)
    return out


def _embedded_v4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]
    return None


def is_public_address(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        inner = _embedded_v4(ip)
        if inner is not None and not is_public_address(inner):
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_unspecified


async def resolve_public(
    host: str,
    port: int,
    *,
    resolver: Resolver | None = None,
    allow_private: bool = False,
) -> list[str]:
    """Resolve ``host`` and return its addresses, in the resolver's order. Raises
    ``Unresolvable`` when there are none, and ``PrivateAddress`` when ANY of them is not
    public (one internal answer is enough: a client may pick any of them).
    ``allow_private`` (tests and the offline rehearsal only) skips the address check but
    still returns only well-formed addresses."""
    try:
        literal: IPAddress | None = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        raw: Sequence[str] = [str(literal)]
    else:
        try:
            raw = await (resolver or system_resolver)(host, port)
        except (OSError, UnicodeError) as e:
            raise Unresolvable(UNRESOLVABLE) from e
    addresses: list[IPAddress] = []
    for a in raw:
        try:
            addresses.append(ipaddress.ip_address(str(a).split("%", 1)[0]))
        except ValueError as e:
            raise Unresolvable(UNRESOLVABLE) from e
    if not addresses:
        raise Unresolvable(UNRESOLVABLE)
    if not allow_private and not all(is_public_address(ip) for ip in addresses):
        raise PrivateAddress(PRIVATE_ADDRESS)
    return [str(ip) for ip in addresses]


def is_private_address_error(exc: BaseException) -> bool:
    """Whether an httpx/httpcore connect error is this module's refusal."""
    text = str(exc)
    return PRIVATE_ADDRESS in text or UNRESOLVABLE in text


class CheckedAddressBackend(httpcore.AsyncNetworkBackend):
    """An httpcore network backend that resolves and checks the host itself, then opens
    the TCP connection to a checked address by number.

    Put it under ``PinnedTransport(pin, network_backend=CheckedAddressBackend(...))``:
    the pin check runs on top of the socket this backend opened, so a connection is
    both to a public address and to the attested TLS key. The TLS server name and the
    Host header stay the relay's name; only the socket address is pinned.
    """

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        allow_private: bool = False,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._resolver = resolver
        self._allow_private = allow_private
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            addresses = await resolve_public(
                host, port, resolver=self._resolver, allow_private=self._allow_private
            )
        except EndpointAddressError as e:
            raise httpcore.ConnectError(str(e)) from e
        last: Exception | None = None
        for addr in addresses:
            try:
                return await self._inner.connect_tcp(
                    addr,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as e:
                last = e
        assert last is not None
        raise last

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("a relay connection is TCP only")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)
