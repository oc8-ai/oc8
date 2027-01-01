"""Guard for outbound requests to a URL a person typed in.

Refuses anything that is not a plain http(s) URL to a globally routable
address (loopback, private, link-local incl. the cloud metadata address,
CGNAT, reserved, multicast; IPv4 and IPv6), and hands back the address that
was checked so the caller can connect to exactly that one (`PinnedTransport`):
a second DNS lookup at connect time could otherwise answer differently
(DNS rebinding).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import posixpath
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse, urlsplit

import httpx

from oc8 import __version__
from oc8.config import get_settings

_ALLOWED_SCHEMES = {"http", "https"}

#: What oc8 calls itself on outbound requests. httpx's default
#: `python-httpx/x.y` is what bot protection blocks; a stable, named agent can
#: be allowlisted by a site owner. The release version, not the plugin-compat
#: `CORE_VERSION`.
USER_AGENT = f"oc8/{__version__}"


#: Never reachable, whatever the operator allows: link-local (cloud metadata
#: lives here, as do container credential endpoints), Alibaba's metadata
#: address, and AWS's IPv6 metadata range.
_ALWAYS_BLOCKED_NETS = tuple(
    ipaddress.ip_network(n)
    for n in ("169.254.0.0/16", "fe80::/10", "100.100.100.200/32", "fd00:ec2::/32")
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")

logger = logging.getLogger(__name__)

_Addr = ipaddress.IPv4Address | ipaddress.IPv6Address


def _parse(ip: str) -> _Addr | None:
    """The address a request would really reach: an IPv4 hidden inside an
    IPv6 form (v4-mapped, NAT64, 6to4) is unwrapped so that the IPv4 rules
    apply to it."""
    try:
        addr: _Addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
        if addr in _NAT64:
            return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if addr in _SIX_TO_FOUR:
            return ipaddress.IPv4Address((int(addr) >> 80) & 0xFFFFFFFF)
    return addr


def _always_blocked(ip: str) -> bool:
    addr = _parse(ip)
    if addr is None:
        return True
    raw = ipaddress.ip_address(ip)
    return any(
        (addr in net or raw in net) for net in _ALWAYS_BLOCKED_NETS if net.version == addr.version
    ) or any(raw in net for net in _ALWAYS_BLOCKED_NETS if net.version == raw.version)


def _nets_and_hosts(
    value: str,
) -> tuple[list[ipaddress.IPv4Network | ipaddress.IPv6Network], set[str]]:
    """A comma list of CIDRs and exact hostnames. An unparsable entry is
    treated as a hostname, lowercased."""
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    hosts: set[str] = set()
    for raw in value.split(","):
        entry = raw.strip().lower()
        if not entry:
            continue
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            hosts.add(entry)
    return nets, hosts


def _allowed_private() -> tuple[list[ipaddress.IPv4Network | ipaddress.IPv6Network], set[str]]:
    """The operator's allowlist (OC8_OUTBOUND_ALLOWED_PRIVATE): networks and
    exact hostnames."""
    return _nets_and_hosts(get_settings().outbound_allowed_private)


def _ip_allowed(ip: str, host: str, nets: list[Any], hosts: set[str]) -> bool:
    if _always_blocked(ip):
        return False
    if not is_blocked_ip(ip):
        return True
    if host.lower() in hosts:
        return True
    addr = _parse(ip)
    assert addr is not None
    return any(addr in net for net in nets if net.version == addr.version)


def url_origin(url: httpx.URL) -> tuple[str, str, int | None]:
    """What "the same origin" means when a redirect is followed by hand:
    scheme, host and port."""
    return (url.scheme, url.host, url.port)


def join_tool_url(base_url: str, path: str) -> str:
    """The address an HTTP API tool calls. The path is appended as it is, so
    one without a leading slash can continue the host (`tool_origin`)."""
    return base_url.rstrip("/") + path


def tool_origin(base_url: str, url_template: str = "") -> tuple[str, str, int | None] | None:
    """The origin a tool's calls go to, None when that is no web address. A
    placeholder is left in: inside the host it makes another origin than the
    base URL's, and elsewhere no value can change the origin."""
    try:
        url = httpx.URL(join_tool_url(base_url, url_template))
    except (httpx.InvalidURL, ValueError):
        return None
    return url_origin(url) if url.scheme in ("http", "https") and url.host else None


def server_address(url: str) -> str | None:
    """Which server an address leads to, however it is spelled: scheme, host, port and path.
    Not what follows `?`, nor a login in it. None: no web address."""
    try:
        parts = httpx.URL(url.strip())
        host, port = parts.host.rstrip("."), parts.port
    except (httpx.InvalidURL, ValueError):
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    path = posixpath.normpath("/" + parts.path.lstrip("/")).rstrip("/")
    return json.dumps([parts.scheme, host, port or {"http": 80, "https": 443}[parts.scheme], path])


#: Why an address with a username or password in it is refused.
LOGIN_IN_BASE_URL = (
    "The base URL contains a login. Logins belong in the login fields, not in the address."
)


#: The same refusal for a connection already stored with such an address:
#: its base URL cannot be edited in place, so the way out is a new one.
STORED_LOGIN_IN_BASE_URL = (
    "This connection's base URL contains a login. Delete this connection and "
    "create it again with the login in the login fields."
)


def base_url_has_login(url: str) -> bool:
    """Whether `url` carries a username or password (`https://user:pw@host`).
    httpx would send it as Basic auth on every call, and the address is shown
    and logged where a secret must not be."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return bool(parts.username) or bool(parts.password)


class OutboundBlocked(ValueError):
    """The URL points somewhere an outbound request must not go."""


def is_blocked_ip(ip: str) -> bool:
    addr = _parse(ip)
    if addr is None:
        return True
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
        or not addr.is_global
    )


def resolve_ips(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None)
    return [str(info[4][0]) for info in infos]


def _check_host(host: str, resolver: Callable[[str], list[str]] | None) -> str:
    resolve = resolver or resolve_ips
    try:
        ips = resolve(host)
    except OSError as exc:
        logger.info("outbound refused: cannot resolve %r", host)
        raise OutboundBlocked(f"cannot resolve {host!r}: {exc}") from exc
    if not ips:
        logger.info("outbound refused: cannot resolve %r", host)
        raise OutboundBlocked(f"cannot resolve {host!r}")
    nets, hosts = _allowed_private()
    for ip in ips:
        if not _ip_allowed(ip, host, nets, hosts):
            logger.info("outbound refused: host %r resolves to a blocked address", host)
            raise OutboundBlocked(f"blocked host {host!r} -> {ip}")
    return ips[0]


def guard_outbound_url(url: str, resolver: Callable[[str], list[str]] | None = None) -> str:
    """Return the resolved IP to connect to, or raise `OutboundBlocked`.

    Every address the host resolves to must be acceptable, not just the first.
    A value typed without a scheme ("minio:9000", "s3.example.com") is judged
    as https://<value>; the caller keeps the value as typed.
    """
    value = url.strip()
    if "://" not in value:
        value = f"https://{value}"
    parsed = urlparse(value)
    if parsed.scheme not in _ALLOWED_SCHEMES:
        logger.info("outbound refused: scheme %r", parsed.scheme)
        raise OutboundBlocked(f"scheme not allowed: {parsed.scheme!r}")
    try:
        host = parsed.hostname
    except ValueError as exc:
        raise OutboundBlocked("malformed address") from exc
    if not host:
        raise OutboundBlocked("missing host")
    return _check_host(host, resolver)


def guard_outbound_host(host: str, resolver: Callable[[str], list[str]] | None = None) -> str:
    """The same rules for a bare host name (database, SMTP): scheme-agnostic."""
    value = host.strip()
    if not value:
        raise OutboundBlocked("missing host")
    return _check_host(value, resolver)


#: What counts as inside the deployment for a "local" endpoint: loopback and
#: the RFC 1918 / ULA private ranges, and nothing else. A positive list on
#: purpose: `is_private` also covers documentation, benchmarking, "this
#: network" and tunnel ranges (6to4, Teredo, NAT64) that can reach elsewhere.
_LOCAL_NETS = tuple(
    ipaddress.ip_network(n)
    for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7")
)


def _local_addr(ip: str) -> _Addr | None:
    """The address `ip` names, unwrapping a v4-mapped IPv6 (``::ffff:a.b.c.d``)
    only. NAT64, 6to4 and Teredo stay IPv6 and fall outside every local range."""
    try:
        addr: _Addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _private_ip(ip: str) -> bool:
    """Whether `ip` is in `_LOCAL_NETS`, and nothing a tunnel could carry
    elsewhere: never always-blocked (cloud metadata), and non-global once
    fully unwrapped (`_parse`), so 6to4, Teredo and NAT64 never count."""
    if _always_blocked(ip):
        return False
    addr = _local_addr(ip)
    unwrapped = _parse(ip)
    if addr is None or unwrapped is None or unwrapped.is_global:
        return False
    if addr.is_multicast or addr.is_unspecified:
        return False
    return any(addr in net for net in _LOCAL_NETS if net.version == addr.version)


def _url_host(url: str) -> str:
    value = url.strip()
    if not value:
        raise OutboundBlocked("missing host")
    if "://" not in value:
        value = f"https://{value}"
    try:
        parsed = urlparse(value)
        host = parsed.hostname
    except ValueError as exc:
        raise OutboundBlocked("malformed address") from exc
    if parsed.scheme not in _ALLOWED_SCHEMES:
        raise OutboundBlocked(f"scheme not allowed: {parsed.scheme!r}")
    if not host:
        raise OutboundBlocked("missing host")
    return host


def _resolve_all(host: str, resolver: Callable[[str], list[str]] | None) -> list[str]:
    resolve = resolver or resolve_ips
    try:
        ips = resolve(host)
    except OSError as exc:
        raise OutboundBlocked(f"cannot resolve {host!r}: {exc}") from exc
    if not ips:
        raise OutboundBlocked(f"cannot resolve {host!r}")
    return ips


def private_endpoint_ip(url: str, resolver: Callable[[str], list[str]] | None = None) -> str:
    """The inverse of `guard_outbound_url`: return the IP to connect to when
    EVERY address `url`'s host resolves to is loopback or private
    (`_LOCAL_NETS`), else raise `OutboundBlocked`.

    OC8_OUTBOUND_ALLOWED_PRIVATE plays no part: it opens SSRF exceptions, it
    never makes anything local. A decision model also needs the operator's
    approval: `local_decision_ip`."""
    host = _url_host(url)
    ips = _resolve_all(host, resolver)
    for ip in ips:
        if not _private_ip(ip):
            logger.info("local endpoint refused: host %r resolves to a non-private address", host)
            raise OutboundBlocked(f"host {host!r} -> {ip} is not a private address")
    return ips[0]


def local_decision_ip(
    url: str, approved: str, resolver: Callable[[str], list[str]] | None = None
) -> str:
    """The IP a decision model marked local may be called at, or
    `OutboundBlocked`. Both must hold for EVERY resolved address:

    - the platform operator approved it (`approved`, the
      OC8_DECISION_LOCAL_ENDPOINTS list): a hostname entry matches the URL's
      host exactly, ignoring case; a CIDR entry matches the address;
    - it is loopback or private (`private_endpoint_ip`'s positive list).

    Without the approval a tenant admin could point a "local" model at any
    internal service (SSRF). Call it at dispatch time, and connect through
    `PinnedTransport` to the address it returns."""
    nets, hosts = _nets_and_hosts(approved)
    if not nets and not hosts:
        raise OutboundBlocked("no local decision endpoint is approved")
    host = _url_host(url)
    host_ok = host.lower() in hosts
    ips = _resolve_all(host, resolver)
    for ip in ips:
        addr = _local_addr(ip)
        net_ok = addr is not None and any(
            addr in net for net in nets if net.version == addr.version
        )
        if not (host_ok or net_ok):
            logger.info("local decision endpoint refused: %r -> %s is not approved", host, ip)
            raise OutboundBlocked(f"host {host!r} -> {ip} is not an approved endpoint")
        if not _private_ip(ip):
            logger.info("local decision endpoint refused: %r -> %s is not private", host, ip)
            raise OutboundBlocked(f"host {host!r} -> {ip} is not a private address")
    return ips[0]


class PinnedTransport(httpx.AsyncBaseTransport):
    """Connect to a fixed, already-checked IP while keeping the original Host
    header and TLS server name, so certificate checks still use the hostname."""

    def __init__(self, ip: str, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self._ip = ip
        self._inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Send a pinned copy and leave the caller's request alone: httpx keeps
        # that object as response.request and resolves a relative redirect
        # ("Location: /de") against it. Rewriting it in place made the next hop
        # https://<ip>/de, which has no SNI and fails the TLS handshake.
        host = request.url.host
        headers = httpx.Headers(request.headers)
        headers["Host"] = host if request.url.port is None else f"{host}:{request.url.port}"
        pinned = httpx.Request(
            request.method,
            request.url.copy_with(host=self._ip),
            headers=headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return await self._inner.handle_async_request(pinned)

    async def aclose(self) -> None:
        await self._inner.aclose()
