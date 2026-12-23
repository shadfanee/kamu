"""HTTP for kamu-web that can only reach public internet addresses.

Every connection resolves the host itself, refuses the whole host if any of its
addresses is not a public unicast address (loopback, private ranges, link-local,
CGNAT/Tailscale, multicast, IPv4-mapped tricks...), and then connects to an
address it checked. That covers redirects and DNS rebinding: there is no second
lookup between the check and the connection. The firewall enforces the same
rule for the ``web`` user in the kernel; this layer gives clear errors and
protects development setups that have no firewall.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import anyio
import httpcore
import httpx

ALLOWED_PORTS = frozenset({80, 443})
USER_AGENT = "Mozilla/5.0 (compatible; kamu-web/1.0; +https://github.com/shadfanee/kamu)"

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[IPAddress]]]


class BlockedAddress(Exception):
    """The destination is not a public internet address (or not port 80/443)."""


def public_ip(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        for embedded in (ip.ipv4_mapped, ip.sixtofour, ip.teredo[1] if ip.teredo else None):
            if embedded is not None:
                return public_ip(embedded)
        if ip in ipaddress.ip_network("64:ff9b::/96"):  # NAT64 maps IPv4 here
            return public_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def system_resolve(host: str, port: int) -> list[IPAddress]:
    infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out: list[IPAddress] = []
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        ip = ipaddress.ip_address(addr)
        if ip not in out:
            out.append(ip)
    return out


class GuardedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, resolver: Resolver = system_resolve) -> None:
        self.inner = httpcore.AnyIOBackend()
        self.resolver = resolver

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if port not in ALLOWED_PORTS:
            raise BlockedAddress(f"port {port} is not allowed (only 80 and 443)")
        try:
            with anyio.fail_after(timeout) if timeout else _nullctx():
                addrs = await self.resolver(host, port)
        except (OSError, ValueError) as e:
            raise httpcore.ConnectError(f"could not resolve {host}") from e
        if not addrs:
            raise httpcore.ConnectError(f"could not resolve {host}")
        bad = [a for a in addrs if not public_ip(a)]
        if bad:
            raise BlockedAddress(f"{host} resolves to a non-public address ({bad[0]}); refusing to connect")
        last: Exception | None = None
        for ip in addrs[:4]:
            try:
                return await self.inner.connect_tcp(
                    str(ip), port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last = e
        assert last is not None
        raise last

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedAddress("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


class PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connects to one fixed address, whatever host a URL names."""

    def __init__(self, address: str, port: int) -> None:
        self.inner = httpcore.AnyIOBackend()
        self.address = address
        self.port = port

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self.inner.connect_tcp(
            self.address, self.port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedAddress("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


class _nullctx:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


def guarded_client(timeout: float, resolver: Resolver = system_resolve) -> httpx.AsyncClient:
    """An httpx client that only connects to public addresses on ports 80/443.

    No proxies from the environment, no cookies kept between calls, no
    automatic redirects (callers follow them and check each hop).
    """
    return _client(timeout, GuardedBackend(resolver))


def pinned_client(timeout: float, address: str, port: int) -> httpx.AsyncClient:
    """An httpx client that can only reach ``address:port``: the user's own SearXNG.
    Used for searches only; page fetches always go through ``guarded_client``."""
    return _client(timeout, PinnedBackend(address, port))


def _client(timeout: float, backend: httpcore.AsyncNetworkBackend) -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(trust_env=False, retries=0)
    # httpcore picks its network backend at construction; swap in ours.
    transport._pool._network_backend = backend
    return httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": USER_AGENT},
    )
