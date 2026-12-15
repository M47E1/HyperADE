"""Ed25519 request signing for the low-frequency mesh control plane."""

import hashlib
import heapq
import ipaddress
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass

from . import ed25519

HEADER_NODE_ID = "X-HyperADE-Node-Id"
HEADER_TARGET_NODE = "X-HyperADE-Target-Node"
HEADER_TIMESTAMP = "X-HyperADE-Timestamp"
HEADER_NONCE = "X-HyperADE-Mesh-Nonce"
HEADER_SIGNATURE = "X-HyperADE-Signature"
_NODE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_METHOD = re.compile(r"[A-Z]+")
_TIMESTAMP = re.compile(r"[0-9]{1,16}")
_NONCE = re.compile(r"[0-9a-fA-F]{32}")
_SIGNATURE = re.compile(r"ed25519:([0-9a-fA-F]{128})")


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    node_id: str | None = None
    error: str | None = None


def _node(value):
    if not isinstance(value, str) or not _NODE.fullmatch(value):
        raise ValueError("invalid node ID")
    return value


def _header_fields(headers, names, *, optional=()):
    if not callable(getattr(headers, "items", None)):
        raise ValueError("expected request headers")
    fields = {name.lower(): None for name in (*names, *optional)}
    for name, value in headers.items():
        if not isinstance(name, str):
            raise ValueError("invalid header name")
        name = name.lower()
        if name in fields:
            if fields[name] is not None or not isinstance(value, str):
                raise ValueError("invalid or duplicate authentication header")
            fields[name] = value
    if any(fields[name.lower()] is None for name in names):
        raise ValueError("missing authentication header")
    return tuple(fields.values())


def _target(method, path):
    if not isinstance(method, str) or not _METHOD.fullmatch(method):
        raise ValueError("invalid method")
    if (not isinstance(path, str) or not path.startswith("/")
            or any(ord(c) <= 32 or ord(c) == 127 for c in path)):
        raise ValueError("invalid origin-form request target")
    return method, path


def _stamp_nonce(timestamp, nonce):
    stamp = str(int(time.time())) if timestamp is None else str(timestamp)
    nonce = secrets.token_hex(16) if nonce is None else nonce
    if not _TIMESTAMP.fullmatch(stamp) or not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
        raise ValueError("invalid timestamp or nonce")
    return stamp, nonce


def _fresh(timestamp, now, skew):
    return math.isfinite(now) and abs(now - int(timestamp)) <= skew


def _limits(skew, capacity):
    if type(skew) is not int or skew < 0 or type(capacity) is not int or capacity < 1:
        raise ValueError("invalid skew or replay capacity")


class _ReplayCache:
    def __init__(self, capacity):
        self._capacity = capacity
        self._entries = set()
        self._expiry = []
        self._lock = threading.Lock()
        self._high_water = -math.inf

    def admit(self, scope, nonce, expires, now):
        key = (scope, nonce.lower())
        with self._lock:
            now = max(now, self._high_water)
            if expires < now:
                return "clock_or_expiry"
            self._high_water = now
            while self._expiry and self._expiry[0][0] < now:
                _, old = heapq.heappop(self._expiry)
                self._entries.remove(old)
            if key in self._entries:
                return "replay"
            if len(self._entries) >= self._capacity:
                # Never evict a still-valid nonce just to accept new traffic.
                return "replay_cache_full"
            self._entries.add(key)
            heapq.heappush(self._expiry, (expires, key))
            return None


def _body_hash(body):
    if not isinstance(body, bytes):
        raise ValueError("body must be bytes")
    return hashlib.sha256(body).hexdigest()


def _canonical(method, path, timestamp, nonce, body, target_node_id=None):
    method, path = _target(method, path)
    domain = "hyperade-mesh-v1" if target_node_id is None else f"hyperade-mesh-v2\n{_node(target_node_id)}"
    return f"{domain}\n{method}\n{path}\n{timestamp}\n{nonce}\n{_body_hash(body)}".encode("utf-8")


def sign_request(node_id, private_seed, method, path, body=b"", *, timestamp=None, nonce=None,
                 target_node_id=None) -> dict[str, str]:
    node_id = _node(node_id)
    stamp, nonce = _stamp_nonce(timestamp, nonce)
    signature = ed25519.sign(private_seed, _canonical(method, path, stamp, nonce, body, target_node_id))
    headers = {HEADER_NODE_ID: node_id, HEADER_TIMESTAMP: stamp, HEADER_NONCE: nonce,
               HEADER_SIGNATURE: "ed25519:" + signature.hex()}
    if target_node_id is not None:
        headers[HEADER_TARGET_NODE] = target_node_id
    return headers


class MeshVerifier:
    def __init__(self, key_lookup, *, skew_seconds=60, max_nonces=4096, clock=time.time,
                 expected_node_id=None):
        _limits(skew_seconds, max_nonces)
        self._lookup, self._skew, self._clock = key_lookup, skew_seconds, clock
        self._expected = None if expected_node_id is None else _node(expected_node_id)
        self._replay = _ReplayCache(max_nonces)

    def verify(self, headers, method, path, body=b"") -> VerifyResult:
        try:
            node, stamp, nonce, signature, target = _header_fields(
                headers, (HEADER_NODE_ID, HEADER_TIMESTAMP, HEADER_NONCE, HEADER_SIGNATURE),
                optional=(HEADER_TARGET_NODE,))
            _node(node)
            if target is not None:
                _node(target)
            _stamp_nonce(stamp, nonce)
            match = _SIGNATURE.fullmatch(signature)
            if match is None:
                raise ValueError("invalid signature header")
        except ValueError:
            return VerifyResult(False, error="invalid_headers")
        if self._expected is not None and target != self._expected:
            return VerifyResult(False, error="wrong_target_node")
        if not _fresh(stamp, self._clock(), self._skew):
            return VerifyResult(False, error="timestamp_out_of_window")
        public = self._lookup(node)
        if public is None:
            return VerifyResult(False, error="unknown_node")
        try:
            message = _canonical(method, path, stamp, nonce, body, target)
        except ValueError:
            return VerifyResult(False, error="invalid_request")
        if not ed25519.verify(public, message, bytes.fromhex(match[1])):
            return VerifyResult(False, error="invalid_signature")
        now = self._clock()
        if not _fresh(stamp, now, self._skew):
            return VerifyResult(False, error="timestamp_out_of_window")
        error = self._replay.admit(public, nonce, int(stamp) + self._skew, now)
        return VerifyResult(not error, node if not error else None, error)


def is_allowed_ip(ip: str, allowed_cidrs=("127.0.0.0/8", "100.64.0.0/10")) -> bool:
    if not isinstance(ip, str) or "%" in ip:
        return False
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    networks = tuple(ipaddress.ip_network(cidr) for cidr in allowed_cidrs)
    return any(address in network for network in networks)
