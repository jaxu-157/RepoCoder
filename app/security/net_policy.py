"""Validate destinations used by the host-side webpage reader."""

import ipaddress
import socket
from urllib.parse import urlparse


PROXY_FAKE_IP_V4 = ipaddress.ip_network("198.18.0.0/15")
PROXY_FAKE_IP_V6 = (
    ipaddress.ip_network("2001:2::/48"),  # RFC 5180 benchmarking (Clash/Mihomo IPv6 Fake-IP)
    ipaddress.ip_network("fc00::/18"),    # Mihomo/Clash IPv6 Fake-IP (disjoint from ULA fd00::/8)
)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _is_proxy_fake_ip(ip) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        return ip in PROXY_FAKE_IP_V4
    return any(ip in net for net in PROXY_FAKE_IP_V6)


def public_url(url: object) -> bool:
    if not isinstance(url, str) or len(url) > 2048:
        return False
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        return False
    host = parsed.hostname.lower().rstrip(".")
    allow_proxy_fake_ip = (
        not _is_ip_literal(host)
        and host != "localhost"
        and not host.endswith((".localhost", ".local"))
    )
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or
                                      (443 if parsed.scheme == "https" else 80))
        if not addresses:
            return False
        for item in addresses:
            ip = ipaddress.ip_address(item[4][0])
            if ip.is_global:
                continue
            if allow_proxy_fake_ip and _is_proxy_fake_ip(ip):
                continue
            return False
        return True
    except (OSError, ValueError):
        return False
