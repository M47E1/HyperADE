"""A pinned node identity, one handshake per session, and a bounded idle pool."""

import http.client
import ipaddress
import re
import time
from contextlib import contextmanager
from dataclasses import asdict
from threading import Lock

from hyperade_artifact_sandbox import response_headers, verify_proxy_headers
from hyperade_artifact_sandbox.policy import MAX_BYTES
from hyperade_mesh_auth import (
    ClientHandshake,
    ServerHello,
    SessionStore,
    is_allowed_ip,
    parse_public_key,
    sign_session_request,
)
from hyperade_protocol import (
    decode_json,
    encode_json,
    validate_agent_event,
    validate_node_id,
)

from .tailscale import TAILNET

PREFIX = "/node/v1"
JSON = "application/json"
SSE = "text/event-stream"
JSON_LIMIT = 4 << 20
_PUBLIC_ERRORS = ("not_found", "auth_required", "conflict", "invalid_request", "unsupported")


def reply(data, status=200):
    return status, {"Content-Type": JSON, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}, encode_json(data)


def _bounded(response, limit):
    size = response.length
    if size is not None and (size < 0 or size > limit):
        raise ValueError("Response exceeds budget")
    data = response.read(limit + 1)
    if len(data) > limit or (size is not None and size != len(data)):
        raise ValueError("Invalid response length")
    return data


def _media(response):
    return response.headers.get_content_type() if response.headers.get("Content-Type") else ""


class RemoteNode:
    def __init__(self, peer, node_id, seed, *, timeout=25, max_idle=4):
        self.peer, self.node_id, self.seed = peer.copy(), node_id, seed
        self.key, self.store, self.sid = parse_public_key(peer["public_key"]), SessionStore(max_sessions=1), ""
        self._session_lock, self._pool_lock = Lock(), Lock()
        self._idle, self._closed, self.timeout, self.max_idle = [], False, timeout, max_idle

    @contextmanager
    def _exchange(self, method, target, body=None, headers=None, *, pool=True):
        if self._closed:
            raise ConnectionError("Remote client is closed")
        conn = None
        if pool:
            with self._pool_lock:
                while self._idle:
                    stamp, candidate = self._idle.pop()
                    if time.monotonic() - stamp <= 15:
                        conn = candidate
                        break
                    candidate.close()
        if conn is None:
            conn = http.client.HTTPConnection(self.peer["tailscale_ip"], self.peer["port"], timeout=self.timeout)
        if body is not None and not isinstance(body, bytes):
            body.seek(0)
        try:
            conn.request(method, target, body, headers or {})
            with conn.getresponse() as response:
                yield response
                if pool and response.isclosed() and conn.sock is not None:
                    with self._pool_lock:
                        if not self._closed and len(self._idle) < self.max_idle:
                            self._idle.append((time.monotonic(), conn))
                            conn = None
        finally:
            if conn is not None:
                conn.close()

    def _session(self, rejected=None):
        with self._session_lock:
            if rejected is not None and rejected == self.sid:
                self.store.revoke(self.sid)
            session = self.store.get(self.sid)
            if session is None:
                hello = ClientHandshake(self.node_id, self.peer["id"], self.seed, self.key, self.store)
                with self._exchange("POST", PREFIX + "/handshake", encode_json(asdict(hello.hello)),
                                    {"Content-Type": JSON}) as response:
                    if response.status != 200 or _media(response) != JSON:
                        raise ValueError("Handshake rejected")
                    session = hello.finish(ServerHello(**decode_json(_bounded(response, 4096))))
                self.sid = session.session_id
            return session

    @contextmanager
    def _signed(self, method, target, headers, body, *, binding=None, pool=True):
        session = self._session()
        for attempt in range(2):
            auth = (sign_session_request(session, method, target, **binding) if binding else
                    sign_session_request(session, method, target, body or b""))
            with self._exchange(method, target, body, headers | auth, pool=pool) as response:
                if attempt or response.status != 401 or response.headers.get("X-HyperADE-Auth-Failed") != "1":
                    yield response
                    return
                _bounded(response, 4096)
            session = self._session(session.session_id)

    def request(self, method, target, headers, body, *, binding=None):
        health = re.fullmatch(PREFIX + r"/agents/([a-z0-9-]+)/health", target.partition("?")[0]) if method == "GET" else None
        if health:
            target = PREFIX + "/health"  # Wave 3A exposes all adapter health in one node-wide snapshot.
        kind = target.split("?")[0].split("/")[4] if target.startswith(PREFIX + "/artifacts/") else None
        with self._signed(method, target, headers, body, binding=binding) as response:
            if kind is not None and response.status == 200:
                if not verify_proxy_headers(kind, response.getheaders()) or response.headers.get("Content-Encoding"):
                    raise ValueError("Unsafe artifact response")
                safe = response_headers(kind, response.headers["Content-Type"], response.headers["Content-Disposition"])
                return 200, safe, _bounded(response, MAX_BYTES[kind])
            if not 200 <= response.status < 300:
                raw = _bounded(response, JSON_LIMIT)
                status = response.status if 400 <= response.status <= 599 else 502
                error = "node_request_failed"
                if _media(response) == JSON:
                    try:
                        value = decode_json(raw, max_bytes=JSON_LIMIT)
                        if isinstance(value, dict) and value.get("error") in _PUBLIC_ERRORS:
                            error = value["error"]
                    except ValueError:
                        pass
                return reply({"error": error}, status)
            if _media(response) != JSON:
                raise ValueError("Expected node JSON")
            value = decode_json(_bounded(response, JSON_LIMIT), max_bytes=JSON_LIMIT)
            if health:
                value = value["adapters"].get(health[1])
                if value is None:
                    return reply({"error": "not_found"}, 404)
            return reply(value, response.status)

    def events(self, since):
        target = PREFIX + "/events" + (f"?since={since}" if since is not None else "")
        with self._signed("GET", target, {"Accept": SSE}, None, pool=False) as response:
            if response.status == 409:
                raise CursorReset()
            if response.status != 200 or _media(response) != SSE:
                raise ValueError("Expected node SSE")
            fields, size = [], 0
            while not self._closed:
                line = response.readline((1 << 20) + 1)
                if not line:
                    return
                size += len(line)
                if size > 1 << 20:
                    raise ValueError("Node SSE frame too large")
                if line in (b"\n", b"\r\n"):
                    if fields:
                        yield validate_agent_event(decode_json(b"\n".join(fields)))
                    fields, size = [], 0
                elif line.startswith(b"data:"):
                    fields.append(line[5:].strip())

    def close(self):
        with self._pool_lock:
            self._closed = True
            for _, conn in self._idle:
                conn.close()
            self._idle.clear()


class CursorReset(Exception):
    pass


def pair_remote_node(tailscale_ip, port, code, local_peer):
    if (not is_allowed_ip(tailscale_ip, TAILNET) or type(port) is not int or not 1024 <= port <= 65535
            or not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code)):
        raise ValueError("Expected a tailnet IP, node port and six-digit code")
    conn = http.client.HTTPConnection(tailscale_ip, port, timeout=5)
    try:
        conn.request("POST", PREFIX + "/pair", encode_json({"code": code, "peer": local_peer}),
                     {"Content-Type": JSON})
        with conn.getresponse() as response:
            data = decode_json(_bounded(response, 8192))
            if (response.status not in (200, 201) or data.get("paired") is not True
                    or ("peer" in data and data["peer"] != local_peer)):
                raise ValueError("Pairing rejected")
            node = data["local"]
            validate_node_id(node["id"])
            parse_public_key(node["public_key"])
            if node["id"] == local_peer["id"] or node["public_key"] == local_peer["public_key"]:
                raise ValueError("Peer must be distinct")
            return {"id": node["id"], "name": node["name"], "public_key": node["public_key"],
                    "tailscale_ip": str(ipaddress.ip_address(tailscale_ip)), "port": port}
    finally:
        conn.close()
