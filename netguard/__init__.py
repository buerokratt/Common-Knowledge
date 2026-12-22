"""Refuse outbound requests to destinations that are not on the public internet.

Services that fetch URLs taken from user input or from scraped pages (cleaning
image downloads, the scrapper) must not reach internal services, the cluster
network or cloud metadata endpoints. ``check_url`` resolves a URL's host and
rejects it unless every address it resolves to is publicly routable.

A check before the request is not enough on its own: the name can resolve
differently when the connection is made (DNS rebinding). ``netguard.http``
also checks the address each connection actually reached, and ``netguard.proxy``
connects only to addresses that were checked.

Only ``allowed_hosts`` passed in by the caller are exempt. There is no global
exception list.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterable
from urllib.parse import urlsplit

ALLOWED_SCHEMES = frozenset({"http", "https"})

# Ranges that are not public but that is_global reports, or in some Python
# versions reported, as global.
_BLOCKED_NETWORKS = (
    # 6to4 routes through a relay to the IPv4 address in bits 16-48. Public
    # 6to4 is practically unused. The second one is the relays' own address.
    ipaddress.ip_network("2002::/16"),
    ipaddress.ip_network("192.88.99.0/24"),
    ipaddress.ip_network("168.63.129.16/32"),  # Azure platform services
    ipaddress.ip_network("fec0::/10"),  # site-local, the predecessor of ULA
    ipaddress.ip_network("5f00::/16"),  # segment routing inside a network
)

# IPv6 prefixes whose last 32 bits are an IPv4 address that a translator
# (NAT64, SIIT) or a legacy stack would reach: 64:ff9b::a00:1 goes to 10.0.0.1.
# For these the embedded IPv4 address is what counts. (IPv4-mapped ::ffff:0:0/96
# is handled through ipv4_mapped.) Python reports some of them as global.
_EMBEDDED_IPV4_PREFIXES = (
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64
    ipaddress.ip_network("::ffff:0:0:0/96"),  # SIIT, IPv4-translated
    ipaddress.ip_network("::/96"),  # IPv4-compatible (deprecated)
)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class BlockedDestinationError(ValueError):
    """The destination is not allowed.

    A ValueError rather than an OSError on purpose: urllib3 retries OSErrors
    raised while connecting, and a blocked address must fail at once.
    """


class UnresolvableHostError(BlockedDestinationError):
    """The host name could not be resolved.

    Blocked like any other destination that cannot be checked, but possibly a
    passing DNS problem, so a caller may try again.
    """


def is_public_ip(address: str | IPAddress) -> bool:
    """True if *address* is a publicly routable unicast address."""
    ip = ipaddress.ip_address(address) if isinstance(address, str) else address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in prefix for prefix in _EMBEDDED_IPV4_PREFIXES):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if any(ip in network for network in _BLOCKED_NETWORKS):
        return False
    # is_global excludes loopback, RFC 1918, link-local (incl. 169.254.169.254),
    # shared address space (100.64/10), ULA, unspecified and reserved ranges.
    # It does not exclude every multicast range, hence the second test.
    return ip.is_global and not ip.is_multicast


def normalize_host(host: str) -> str:
    return host.strip().rstrip(".").lower()


def host_of(url: str) -> str:
    """Lower-cased host of *url*, or "" if it has none."""
    return normalize_host(urlsplit(url).hostname or "")


def resolve(host: str, port: int) -> list[str]:
    """All addresses *host* resolves to (IPv4 and IPv6)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def resolve_public(host: str, port: int) -> list[str]:
    """Addresses of *host*, all of them public.

    Raises BlockedDestinationError if any address is not public, and
    UnresolvableHostError if there is none.
    """
    try:
        addresses = resolve(host, port)
    except (OSError, UnicodeError) as e:
        raise UnresolvableHostError(f"cannot resolve {host!r}: {e}") from e
    if not addresses:
        raise UnresolvableHostError(f"{host!r} resolves to no address")
    blocked = [a for a in addresses if not is_public_ip(a)]
    if blocked:
        raise BlockedDestinationError(
            f"{host!r} resolves to non-public address {', '.join(blocked)}"
        )
    return addresses


def check_url(url: str, allowed_hosts: Iterable[str] = ()) -> None:
    """Raise BlockedDestinationError unless *url* may be fetched.

    The scheme must be http or https and the host must resolve, and only to
    public addresses. A host in *allowed_hosts* skips the address check.
    Resolution failures block: when in doubt, don't fetch.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise BlockedDestinationError(f"scheme not allowed: {parts.scheme!r}")
    host = normalize_host(parts.hostname or "")
    if not host:
        raise BlockedDestinationError("URL has no host")
    if host in {normalize_host(h) for h in allowed_hosts}:
        return
    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError as e:
        raise BlockedDestinationError(f"invalid port in {url!r}") from e
    resolve_public(host, port)
