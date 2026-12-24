"""Which addresses a direct connection may go to.

The person who fills in a login chooses the address, so it is not trusted: it
could point at the cloud's metadata service or at any server inside. The rules
are those of the core's own guard for addresses a person typed in (a test holds
the two together): everything public, and private ones as far as the operator
allows them.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass, field

from mcp_bridge.errors import AddressRefused

#: The operator's list, set by the core for every tool server: networks and
#: exact host names, separated by commas.
ALLOWED_ENV = "OC8_OUTBOUND_ALLOWED_PRIVATE"

_Address = ipaddress.IPv4Address | ipaddress.IPv6Address
_Network = ipaddress.IPv4Network | ipaddress.IPv6Network

#: Refused whatever the operator allows: link-local (cloud metadata and
#: container credentials), Alibaba's metadata address, AWS's IPv6 one.
_NEVER = tuple(
    ipaddress.ip_network(n)
    for n in ("169.254.0.0/16", "fe80::/10", "100.100.100.200/32", "fd00:ec2::/32")
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")


@dataclass(frozen=True, slots=True)
class Guard:
    """Check every new connection. `allowed` is the operator's list."""

    allowed: str = field(repr=False)


def vetted_addresses(host: str, allowed: str) -> list[str]:
    """The addresses of `host`, to connect to exactly these: a second lookup
    could answer differently. Raises `AddressRefused` unless all of them are
    acceptable, and OSError when there are none. Blocks during the lookup."""
    found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(str(entry[4][0]) for entry in found))
    if not addresses:
        raise OSError("the name has no address")
    networks, hosts = _parsed(allowed)
    listed = host.lower() in hosts
    if not all(_is_open(address, networks, listed=listed) for address in addresses):
        raise AddressRefused
    return addresses


def _parsed(allowed: str) -> tuple[list[_Network], set[str]]:
    networks: list[_Network] = []
    hosts: set[str] = set()
    for entry in filter(None, (part.strip().lower() for part in allowed.split(","))):
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            hosts.add(entry)
    return networks, hosts


def _is_open(text: str, networks: list[_Network], *, listed: bool) -> bool:
    try:
        raw = ipaddress.ip_address(text)
    except ValueError:
        return False
    # A network never contains an address of the other version.
    address = _reached(raw)
    if any(raw in network or address in network for network in _NEVER):
        return False
    # Multicast and reserved ranges can count as global, hence all three.
    if address.is_global and not (address.is_multicast or address.is_reserved):
        return True
    return listed or any(address in network for network in networks)


def _reached(address: _Address) -> _Address:
    """Where a connection really ends: an IPv4 address can be wrapped in an
    IPv6 one (v4-mapped, NAT64, 6to4)."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
        if address in _NAT64:
            return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if address in _SIX_TO_FOUR:
            return ipaddress.IPv4Address((int(address) >> 80) & 0xFFFFFFFF)
    return address
