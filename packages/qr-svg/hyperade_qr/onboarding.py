"""Validate and render a mobile onboarding URL without external services."""

import ipaddress
import re

from .encoder import encode_matrix
from .svg import _render

_LOCAL = tuple(map(ipaddress.ip_network, (
    "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "fd7a:115c:a1e0::/48",
)))


def build_mobile_connect_url(host, port, ticket=None, *, scheme="http", allow_public=False,
                             allow_remote_ticket=False) -> str:
    if ticket is not None and (not isinstance(ticket, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", ticket)):
        raise ValueError("Invalid onboarding ticket")
    if type(port) is not int or not 1 <= port <= 65535 or scheme not in ("http", "https"):
        raise ValueError("Invalid onboarding port or scheme")
    if not isinstance(host, str) or "%" in host:
        raise ValueError("Onboarding host must be an IP literal")
    if host.startswith("[") and host.endswith("]") and ":" in host:
        host = host[1:-1]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("Onboarding host must be an IP literal") from None
    local = any(address in network for network in _LOCAL)
    if not local and not (allow_public is True and scheme == "https" and address.is_global
                          and not address.is_multicast and not address.is_reserved
                          and getattr(address, "ipv4_mapped", None) is None):
        raise ValueError("Onboarding host is not allowed")
    authority = f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"
    base = f"{scheme}://{authority}/"
    if ticket is None:
        return base
    if not address.is_loopback and allow_remote_ticket is not True:
        raise ValueError("Onboarding tickets are loopback-only unless allow_remote_ticket=True")
    return base + f"?ticket={ticket}"


def mobile_connect_qr(host, port, ticket=None, *, scheme="http", allow_public=False,
                      allow_remote_ticket=False, ec_level="M", **kwargs) -> dict:
    url = build_mobile_connect_url(host, port, ticket, scheme=scheme, allow_public=allow_public,
                                   allow_remote_ticket=allow_remote_ticket)
    matrix = encode_matrix(url, ec_level=ec_level)
    return dict(url=url, svg=_render(matrix, **kwargs), version=matrix.version,
                size=matrix.size, ec_level=matrix.ec_level)


_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_NUMERIC_LABEL = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)")


def build_public_https_url(hostname) -> str:
    if not isinstance(hostname, str) or not 1 <= len(hostname) <= 253:
        raise ValueError("Expected a public DNS hostname")
    labels = hostname.split(".")
    if (len(labels) < 2 or not all(_DNS_LABEL.fullmatch(label) for label in labels)
            or labels[-1] in ("localhost", "local", "internal")
            or _NUMERIC_LABEL.fullmatch(labels[-1])):
        # Browsers also interpret shortened, octal and hexadecimal IPv4 forms.
        raise ValueError("Expected a public DNS hostname")
    return f"https://{hostname}/"


def public_https_qr(hostname, *, ec_level="M", **kwargs) -> dict:
    url = build_public_https_url(hostname)
    # The longest DNS name needs more than the general-purpose v10 budget.
    matrix = encode_matrix(url, ec_level=ec_level, max_version=17, _public_url=True)
    return dict(url=url, svg=_render(matrix, **kwargs), version=matrix.version,
                size=matrix.size, ec_level=matrix.ec_level)
