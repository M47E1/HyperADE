"""Short-lived, single-use pairing codes for an authenticated transport."""

import hmac
import ipaddress
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

from .ed25519 import parse_public_key
from .signing import _node, is_allowed_ip

_CODE = re.compile(r"[0-9]{6}")
TAILNET_CIDRS = _TAILNET = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
_LAN = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
_TAILNET_PREFIXES = tuple(map(ipaddress.ip_network, _TAILNET))
_PAIRING_PREFIXES = (*_LAN, *_TAILNET_PREFIXES, ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))


def _within(network, prefixes):
    return any(network.version == parent.version and network.subnet_of(parent) for parent in prefixes)


def is_private_lan_network(network):
    """Check the entire network against RFC1918 and IPv6 ULA, not is_private."""
    return _within(network, _LAN)


def _parse_cidrs(allowed_cidrs):
    try:
        if isinstance(allowed_cidrs, (str, bytes)):
            raise ValueError("Expected a collection of CIDRs")
        networks = []
        for cidr in allowed_cidrs:
            if not isinstance(cidr, (str, ipaddress.IPv4Network, ipaddress.IPv6Network)) or "%" in str(cidr):
                raise ValueError("Invalid pairing CIDR")
            networks.append(ipaddress.ip_network(cidr))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid pairing CIDRs") from exc
    return tuple(networks)


def validate_pairing_cidrs(allowed_cidrs):
    """Reject any prefix that is not wholly within an eligible pairing range."""
    networks = _parse_cidrs(allowed_cidrs)
    if any(not _within(network, _PAIRING_PREFIXES) for network in networks):
        raise ValueError("Pairing CIDRs must be private LAN, tailnet or loopback")
    return networks


def node_pairing_cidrs(allowed_cidrs):
    """Extract only explicit LAN additions from the Node's TCP ingress policy."""
    return tuple(network for network in _parse_cidrs(allowed_cidrs) if is_private_lan_network(network))


@dataclass(frozen=True)
class PairingChallenge:
    code: str = field(repr=False)
    expires_in: int
    challenge_id: str


def _name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 64
            or value != value.strip() or not value.isprintable()):
        raise ValueError("invalid node name")
    return value


def validate_pairing_peer(peer, allowed_cidrs, *, min_port=1024):
    if not isinstance(peer, dict):
        raise ValueError("invalid peer descriptor")
    node = _node(peer.get("id"))
    name = _name(peer.get("name"))
    public_key = peer.get("public_key")
    parse_public_key(public_key)
    ip, port = peer.get("tailscale_ip"), peer.get("port")
    if not is_allowed_ip(ip, allowed_cidrs) or type(port) is not int or not min_port <= port <= 65535:
        raise ValueError("invalid peer address or port")
    return {"id": node, "name": name, "public_key": public_key,
            "tailscale_ip": str(ipaddress.ip_address(ip)), "port": port}


class PairingCodeManager:
    def __init__(self, node_id, node_name, public_key, *, ttl_seconds=60, max_attempts=5, clock=time.monotonic,
                 allowed_cidrs=None, extra_lan_cidrs=()):
        if (type(ttl_seconds) is not int or ttl_seconds < 1
                or type(max_attempts) is not int or max_attempts < 1):
            raise ValueError("TTL and attempts must be positive integers")
        parse_public_key(public_key)
        self._allowed_cidrs = None if allowed_cidrs is None else validate_pairing_cidrs(allowed_cidrs)
        self._extra_lan_cidrs = _parse_cidrs(extra_lan_cidrs)
        if any(not is_private_lan_network(network) for network in self._extra_lan_cidrs):
            raise ValueError("Extra pairing CIDRs must be private LAN")
        if self._allowed_cidrs is not None and self._extra_lan_cidrs:
            raise ValueError("Specify either allowed_cidrs or extra_lan_cidrs")
        self._local = {"id": _node(node_id), "name": _name(node_name), "public_key": public_key}
        self._ttl, self._attempts, self._clock = ttl_seconds, max_attempts, clock
        self._lock = threading.Lock()
        self._code = self._last_code = None
        self._challenge_id = None
        self._expires = 0
        self._failures = 0

    def issue(self) -> PairingChallenge:
        with self._lock:
            number = secrets.randbelow(1000000 if self._last_code is None else 999999)
            if self._last_code is not None and number >= int(self._last_code):
                number += 1
            self._code = self._last_code = f"{number:06d}"
            self._challenge_id = secrets.token_hex(16)
            self._expires = self._clock() + self._ttl
            self._failures = 0
            return PairingChallenge(self._code, self._ttl, self._challenge_id)

    def active(self):
        with self._lock:
            left = math.ceil(self._expires - self._clock())
            return PairingChallenge(self._code, left, self._challenge_id) if self._code is not None and left > 0 else None

    def cancel(self):
        with self._lock:
            self._code = None

    def redeem(self, code: str, peer: dict) -> dict:
        with self._lock:
            if self._code is None or self._clock() >= self._expires:
                self._code = None
                return {"paired": False, "error": "invalid_or_expired_code"}
            valid = isinstance(code, str) and _CODE.fullmatch(code) is not None
            if hmac.compare_digest(self._code, code if valid else "------"):
                try:
                    # Keep legacy tailnet descriptors eligible independently of TCP ingress.
                    networks = (*_TAILNET, *self._extra_lan_cidrs) if self._allowed_cidrs is None else self._allowed_cidrs
                    remote = validate_pairing_peer(peer, networks, min_port=1)
                    if remote["id"] == self._local["id"] or remote["public_key"] == self._local["public_key"]:
                        raise ValueError("peer must be distinct from local node")
                except ValueError:
                    error = "invalid_peer"
                else:
                    if self._clock() < self._expires:
                        self._code = None
                        return {"paired": True, "local": self._local.copy(), "peer": remote}
                    self._code = None
                    return {"paired": False, "error": "invalid_or_expired_code"}
            else:
                error = "invalid_or_expired_code"
            self._failures += 1
            if self._failures >= self._attempts:
                self._code = None
            return {"paired": False, "error": error}
