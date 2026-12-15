"""Short-lived, single-use pairing codes for an authenticated transport."""

import hmac
import ipaddress
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

from .ed25519 import parse_public_key
from .signing import _node, is_allowed_ip

_CODE = re.compile(r"[0-9]{6}")
_TAILNET = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")


@dataclass(frozen=True)
class PairingChallenge:
    code: str = field(repr=False)
    expires_in: int


def _name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 64
            or value != value.strip() or not value.isprintable()):
        raise ValueError("invalid node name")
    return value


def _peer(peer):
    if not isinstance(peer, dict):
        raise ValueError("invalid peer descriptor")
    node = _node(peer.get("id"))
    name = _name(peer.get("name"))
    public_key = peer.get("public_key")
    parse_public_key(public_key)
    ip, port = peer.get("tailscale_ip"), peer.get("port")
    if not is_allowed_ip(ip, _TAILNET) or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid peer address or port")
    return {"id": node, "name": name, "public_key": public_key,
            "tailscale_ip": str(ipaddress.ip_address(ip)), "port": port}


class PairingCodeManager:
    def __init__(self, node_id, node_name, public_key, *, ttl_seconds=60, max_attempts=5, clock=time.monotonic):
        if (type(ttl_seconds) is not int or ttl_seconds < 1
                or type(max_attempts) is not int or max_attempts < 1):
            raise ValueError("TTL and attempts must be positive integers")
        parse_public_key(public_key)
        self._local = {"id": _node(node_id), "name": _name(node_name), "public_key": public_key}
        self._ttl, self._attempts, self._clock = ttl_seconds, max_attempts, clock
        self._lock = threading.Lock()
        self._code = self._last_code = None
        self._expires = 0
        self._failures = 0

    def issue(self) -> PairingChallenge:
        with self._lock:
            number = secrets.randbelow(1000000 if self._last_code is None else 999999)
            if self._last_code is not None and number >= int(self._last_code):
                number += 1
            self._code = self._last_code = f"{number:06d}"
            self._expires = self._clock() + self._ttl
            self._failures = 0
            return PairingChallenge(self._code, self._ttl)

    def redeem(self, code: str, peer: dict) -> dict:
        with self._lock:
            if self._code is None or self._clock() >= self._expires:
                self._code = None
                return {"paired": False, "error": "invalid_or_expired_code"}
            valid = isinstance(code, str) and _CODE.fullmatch(code) is not None
            if hmac.compare_digest(self._code, code if valid else "------"):
                try:
                    remote = _peer(peer)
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
