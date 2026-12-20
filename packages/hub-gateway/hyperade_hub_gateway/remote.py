"""A pinned node identity, one handshake per session, and a bounded idle pool."""

import http.client
import math
import re
import socket
import time
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from threading import Event, Lock, Thread, Timer
from urllib.parse import quote, unquote

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox import response_headers, verify_proxy_headers
from hyperade_artifact_sandbox.policy import MAX_BYTES, attachment
from hyperade_drop.outbox import Download, download_headers
from hyperade_mesh_auth import (
    ClientHandshake,
    ServerHello,
    ServerHelloV2,
    SessionStore,
    StreamExhausted,
    aead,
    is_allowed_ip,
    parse_public_key,
    sign_session_request,
    validate_pairing_cidrs,
    validate_pairing_peer,
)
from hyperade_ops_dx.handoff import plan_cross_node_handoff
from hyperade_ops_dx.task_handoff import MAX_HANDOFF_REQUEST_BYTES
from hyperade_protocol import (
    ADAPTER_IDS,
    EVENT_VERSION,
    HEADERS,
    NodeCapabilities,
    NodeComputeInfo,
    decode_json,
    encode_json,
    validate_adapter_id,
    validate_agent_event,
    validate_ext_id,
    validate_ext_telemetry,
    validate_node_id,
)
from hyperade_protocol.validation import classify_peer_address

from .tailscale import TAILNET

PREFIX = "/node/v1"
JSON = "application/json"
SSE = "text/event-stream"
JSON_LIMIT = 4 << 20
MEDIA_LIMIT = 25 << 20
LEGACY_ADAPTERS = {"codex", "agy-acp", "claude-code"}
# Pairing stored the full built-in list as the discovery default, not a restriction.
V05_ADAPTERS = LEGACY_ADAPTERS | {"opencode", "gemini-cli", "kimi-code", "qwen-code", "pi-rpc", "dsh"}
V10_ADAPTERS = V05_ADAPTERS | {"goose", "auggie", "cline", "copilot"}
_PUBLIC_ERRORS = ("not_found", "auth_required", "conflict", "invalid_request", "unsupported",
                  "owner_loopback_required", "worktree_required_for_auto", "unsupported_policy", "request_policy_conflict",
                  "session_not_found", "session_unavailable", "thread_not_found", "adapter_retired", "unconfirmed_receipt",
                  "thread_busy", "stale_turn_seq", "git_read_failed", "unsafe_executable", "acp_probe_failed",
                  "agent_config_write_failed", "adapter_busy", "workspace_registry_full",
                  "git_ops_unavailable", "git_unavailable", "git_failed", "git_timeout", "git_output_limit",
                  "unsafe_git_config", "unsafe_git_command", "unsafe_path", "not_git_repository",
                  "invalid_checkpoint", "checkpoint_not_found", "checkpoint_conflict",
                  "sensitive_patch_file", "patch_sha256_mismatch", "repo_ref_mismatch", "patch_too_large",
                  "worktree_isolation_required", "payload_too_large", "turn_rejected",
                  "git_actions_local_only", "git_identity_required", "git_auth_required", "git_filter_required",
                  "detached_head",
                  "merge_conflict", "no_merge_in_progress", "merge_not_owned", "branch_changed",
                  "source_worktree_dirty", "nothing_to_merge",
                  "gh_unavailable", "gh_auth_required", "pr_failed",
                  "invalid_task_id", "invalid_base_ref", "invalid_target_ref", "invalid_worktreeinclude", "worktree_exists",
                  "worktree_locked", "worktree_slot_unavailable", "worktree_slot_in_use", "worktree_slots_exhausted",
                  "unmanaged_worktree", "dirty_worktree", "worktree_force_local_only")


def missing_session_message(message):
    """Exact adapter diagnostics only. A missing route, adapter or workspace is not a lost session."""
    return isinstance(message, str) and message.strip().casefold() in (
        "unknown acp session", "unknown thread", "claude code session not found",
        "pi session file is unavailable", "thread not found", "session not found")


def reply(data, status=200):
    return status, {"Content-Type": JSON, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}, encode_json(data)


def adapter_allowlist(adapters):
    configured = set(adapters)
    return None if configured in (LEGACY_ADAPTERS, V05_ADAPTERS, V10_ADAPTERS, set(ADAPTER_IDS)) else configured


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


def valid_media_mime(mime):
    token = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}"
    return isinstance(mime, str) and re.fullmatch(f"{token}/{token}", mime) is not None


def drop_media_name(encoded):
    if not isinstance(encoded, str) or not 0 < len(encoded) <= 3072 or not encoded.isascii():
        raise ValueError("Invalid Drop response filename")
    name = unquote(encoded, errors="strict")
    if quote(name, safe="") != encoded:
        raise ValueError("Invalid Drop response filename encoding")
    return name


def snapshot_capabilities(value) -> NodeCapabilities:
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in ("compute", "agents", "drop", "telemetry") if type(value.get(key)) is bool}


def snapshot_compute(value) -> NodeComputeInfo | None:
    if not isinstance(value, dict):
        return None

    def label(item):
        return isinstance(item, str) and 0 < len(item) <= 256 and item.isprintable()

    info = {}
    for key in ("provider", "gpu_name", "model_id"):
        item = value.get(key)
        if label(item):
            info[key] = item
    for key in ("vram_used_mb", "vram_total_mb"):
        item = value.get(key)
        if type(item) is int and 0 <= item < 2**53:
            info[key] = item
    rate = value.get("tok_s")
    if (type(rate) is int and 0 <= rate < 2**53
            or type(rate) is float and math.isfinite(rate) and rate >= 0):
        info["tok_s"] = rate
    ready = value.get("openai_proxy_ready")
    if type(ready) is bool:
        info["openai_proxy_ready"] = ready
    consumers = value.get("bound_consumers")
    if isinstance(consumers, list) and len(consumers) <= 64 and all(map(label, consumers)):
        info["bound_consumers"] = consumers.copy()
    return info or None


class _Connection(http.client.HTTPConnection):
    """Keep a socket reference so close can wake an active response reader."""
    def __init__(self, peer, timeout, stopped):
        super().__init__(peer["tailscale_ip"], peer["port"], timeout=min(timeout, 2))
        self.stopped, self.read_timeout, self.active_socket = stopped, timeout, None
        self._socket_lock = Lock()
        self.interrupted = False

    def connect(self):
        if self.stopped.is_set() or self.interrupted:
            raise ConnectionError("Remote client is closed")
        super().connect()
        with self._socket_lock:
            if self.stopped.is_set() or self.interrupted:
                self.close()
                raise ConnectionError("Remote client is closed")
            self.active_socket = self.sock
            self.sock.settimeout(self.read_timeout)

    def interrupt(self):
        with self._socket_lock:
            self.interrupted = True
            sock, self.active_socket = self.active_socket, None
            if sock is None:
                return
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


class RemoteNode:
    def __init__(self, peer, node_id, seed, *, timeout=25, max_idle=4, on_connection_change=None,
                 require_encryption=False):
        self.peer, self.node_id, self.seed = peer.copy(), node_id, seed
        self.require_encryption = require_encryption
        # Registry adapter IDs are a routing policy, not installation evidence.
        self.adapters = {}
        self.snapshot_instance_id = None
        self.extensions = {}
        self.drop_enabled = False
        self.capabilities: NodeCapabilities = {}
        self.compute: NodeComputeInfo | None = None
        self.rtt_ms: float | None = None
        self.connected = False
        self._connection_epoch = 0
        self._on_connection_change = on_connection_change
        self.allowlist = adapter_allowlist(peer["adapters"])
        self.key, self.store, self.sid = parse_public_key(peer["public_key"]), SessionStore(max_sessions=1), ""
        self._session_lock, self._pool_lock = Lock(), Lock()
        self._flight = None
        self._idle, self._active, self.stopped = [], set(), Event()
        self.timeout, self.max_idle = timeout, max_idle
        self._refresh_lock, self._snapshot_lock, self._next_refresh = Lock(), Lock(), 0
        self._refresh_running, self._refresh_requested = False, None

    def close_idle(self):
        with self._pool_lock:
            idle, self._idle = self._idle, []
        for _, conn in idle:
            conn.close()

    def set_require_encryption(self, required):
        # Fence an old offer and any open plaintext SSE/requests without retiring the peer.
        with self._pool_lock, self._session_lock:
            if self.require_encryption == required:
                return
            self.require_encryption = required
            if required:
                self._invalidate_flight()
                session = self.store.get(self.sid)
                if session and session.version != 2:
                    self.store.revoke(self.sid)
                for conn in self._active:
                    if conn.mesh_version != 2:
                        conn.interrupt()

    @contextmanager
    def _exchange(self, method, target, body=None, headers=None, version=2, *, pool=True, timeout=None):
        conn = None
        with self._pool_lock:
            if self.stopped.is_set():
                raise ConnectionError("Remote client is closed")
            if version != 2 and not self._allow_v1():
                raise AdapterError(502, "encryption_required", "Mesh encryption is required")
            while pool and self._idle:
                stamp, candidate = self._idle.pop()
                if time.monotonic() - stamp <= 15:
                    conn = candidate
                    break
                candidate.close()
            if conn is None:
                conn = _Connection(self.peer, self.timeout if timeout is None else timeout, self.stopped)
            conn.mesh_version = version
            self._active.add(conn)
        timer = Timer(timeout, conn.interrupt) if timeout is not None else None
        if timer:
            timer.daemon = True
            timer.start()
        reused = False
        try:
            if hasattr(body, "seek"):
                body.seek(0)
            conn.request(method, target, body, headers or {})
            with conn.getresponse() as response:
                yield response
                reused = pool and response.isclosed() and conn.sock is not None
        finally:
            if timer:
                timer.cancel()
            with self._pool_lock:
                self._active.discard(conn)
                if reused and not conn.interrupted and not self.stopped.is_set() and len(self._idle) < self.max_idle:
                    self._idle.append((time.monotonic(), conn))
                else:
                    conn.close()

    def _allow_v1(self):
        if self.require_encryption or self.peer.get("require_encryption"):
            return False
        try:
            actual = classify_peer_address(self.peer.get("tailscale_ip"))
        except ValueError:
            return False
        transport = self.peer.get("transport", actual)  # Legacy registries omit transport.
        return (actual == "loopback" and transport in ("loopback", "ssh", "reverse_tunnel")
                or actual == "tailscale" and transport in ("tailscale", "reverse_tunnel"))

    def _handshake(self):
        # finish() inserts into its store. Never let an obsolete offer evict the live key.
        store = SessionStore(max_sessions=1)
        available = aead.is_available()
        if not available and not self._allow_v1():
            raise AdapterError(501, "optional_crypto_required", "Mesh encryption requires cryptography")
        for version in ((2, 1) if available else (1,)):
            hello = ClientHandshake(self.node_id, self.peer["id"], self.seed, self.key, store, version=version)
            path = PREFIX + ("/handshake/v2" if version == 2 else "/handshake")
            with self._exchange("POST", path, encode_json(asdict(hello.hello)), {"Content-Type": JSON},
                                version) as response:
                if version == 2 and response.status in (404, 405):
                    if not self._allow_v1():
                        raise AdapterError(502, "encryption_required", "Node does not support mesh encryption")
                    continue
                if version == 2 and response.status == 501:
                    raise AdapterError(501, "optional_crypto_required", "Node encryption requires cryptography")
                if response.status != 200 or _media(response) != JSON:
                    raise ValueError("Handshake rejected")
                reply_type = ServerHelloV2 if version == 2 else ServerHello
                session = hello.finish(reply_type(**decode_json(_bounded(response, 4096))))
                if session.version != version:
                    raise AdapterError(502, "encryption_required", "Unexpected mesh session version")
                return store, session

    def _live_session(self):
        session = self.store.get(self.sid)
        if session and (session.version == 2 or self._allow_v1()):
            return session

    def _invalidate_flight(self):
        # Under _session_lock. A cursor reset alone does not revoke an established session.
        if self._flight is not None:
            self._flight.set_exception(ConnectionError("Handshake interrupted"))
            self._flight = None

    def _session(self, rejected=None, *, metadata=False):
        with self._session_lock:
            if self.stopped.is_set():
                raise ConnectionError("Remote client is closed")
            if rejected is not None and rejected == self.sid:
                self.store.revoke(self.sid)
            session = self._live_session()
            if session is not None or metadata:
                return session
            flight = self._flight
            leader = flight is None
            if leader:
                self._flight = flight = Future()
                epoch, previous = self._connection_epoch, self.sid
        if leader:
            try:
                store, session = self._handshake()
            except BaseException as exc:
                with self._session_lock:
                    if self._flight is flight:
                        self._flight = None
                        flight.set_exception(exc)
                raise
            with self._session_lock:
                if self._flight is flight:
                    if self.stopped.is_set() or epoch != self._connection_epoch or previous != self.sid:
                        self._invalidate_flight()
                    else:
                        self.store, self.sid = store, session.session_id
                        self._flight = None
                        flight.set_result(session)
        # Signed requests need the very same stream allocator; wait without either lock.
        session = flight.result()
        with self._session_lock:
            if self.stopped.is_set() or self._live_session() is not session:
                raise ConnectionError("Remote session changed")
            return session

    @contextmanager
    def _signed(self, method, target, headers, body, *, binding=None, pool=True, expected_session=None, metadata=False):
        # Metadata reuses the SSE session but must never keep the pump waiting on a handshake.
        session = self._session(metadata=metadata)
        if session is None:
            raise ValueError("Metadata requires a live session")
        chunk = method == "POST" and target.partition("?")[0] == PREFIX + "/drop/chunk"
        timeout = 3 if metadata else 90 if chunk else None
        for attempt in range(2):
            if expected_session is not None and session.session_id != expected_session:
                raise AdapterError(409, "node_changed", "Target session changed")
            try:
                auth = sign_session_request(session, method, target, **(binding or {"body": body or b""}))
            except StreamExhausted:
                if metadata or attempt:
                    raise
                session = self._session(session.session_id)
                continue
            outgoing, data = headers | auth, body
            if session.version == 2:
                stream_id = int(auth[aead.HEADER_STREAM_ID])
                if hasattr(body, "seek"):
                    body.seek(0)
                    length = int(headers["Content-Length"])
                else:
                    length = len(body or b"")
                outgoing = aead.outer_headers(outgoing, length)
                data = session.frames(method, target, stream_id).encode(body or b"", length)
            # A pooled control socket would retain its shorter timeout.
            with self._exchange(method, target, data, outgoing, session.version,
                                pool=pool and timeout is None, timeout=timeout) as response:
                failed = response.status == 401 and response.headers.get("X-HyperADE-Auth-Failed") == "1"
                if session.version == 2:
                    if _media(response) == aead.CONTENT_TYPE:
                        status = aead.inner_status(response.status, response.headers)
                        cipher = session.frames(method, target, stream_id, status=status)
                        yield aead.Response(response, cipher, status=status)
                        return
                    # A plaintext error can invalidate a session, never authenticate a result or replay a write.
                    if failed:
                        with self._session_lock:
                            if self.sid == session.session_id:
                                self.store.revoke(session.session_id)
                    if not failed or method != "GET" or attempt or metadata:
                        raise ValueError("Expected encrypted mesh response")
                elif attempt or metadata or not failed:
                    yield response
                    return
                _bounded(response, 4096)
            # A pinned write must never be replayed against a restarted node.
            if expected_session is not None:
                raise AdapterError(409, "node_changed", "Target session expired")
            session = self._session(session.session_id)

    def _download(self, target, headers):
        with ExitStack() as stack:
            response = stack.enter_context(self._signed("GET", target, headers, None, pool=False))
            if response.status not in (200, 206, 416):
                if isinstance(response, aead.Response):
                    _bounded(response, JSON_LIMIT)
                status = response.status if 400 <= response.status <= 599 else 502
                return reply({"error": "not_found" if status == 404 else "node_request_failed"}, status)
            incoming = response.headers
            disposition = incoming.get("Content-Disposition", "")
            name = drop_media_name(disposition.removeprefix("attachment; filename*=UTF-8''"))
            total = (incoming.get("Content-Length", "") if response.status == 200
                     else incoming.get("Content-Range", "").rpartition("/")[2])
            if incoming.get_all("Content-Disposition") != [attachment(name)] or not re.fullmatch(r"[0-9]{1,20}", total):
                raise ValueError("Invalid download metadata")
            status, safe, _, length = download_headers(name, int(total), headers.get("Range"))
            if (status != response.status or "Transfer-Encoding" in incoming or "Content-Encoding" in incoming
                    or incoming.get_all("Content-Length") != [str(length)]
                    or incoming.get_all("Content-Range") != ([safe["Content-Range"]] if status != 200 else None)):
                raise ValueError("Invalid download framing")
            # Only locally constructed attachment headers cross the browser boundary.
            return status, safe, Download(stack.pop_all(), response, length)

    def request(self, method, target, headers, body, *, binding=None, metadata=False, expected_session=None):
        if method == "GET" and target.startswith(PREFIX + "/drop/download/"):
            return self._download(target, headers)
        health = re.fullmatch(PREFIX + r"/agents/([^/]+)/health", target.partition("?")[0]) if method == "GET" else None
        if health:
            validate_adapter_id(health[1])
            target = PREFIX + "/status"
        kind = target.split("?")[0].split("/")[4] if target.startswith(PREFIX + "/artifacts/") else None
        with self._signed(method, target, headers, body, binding=binding, expected_session=expected_session, metadata=metadata) as response:
            if method == "POST" and target == PREFIX + "/drop/read" and response.status == 200:
                incoming = response.headers
                names = incoming.get_all("X-HyperADE-Media-Name", [])
                mimes = incoming.get_all("X-HyperADE-Media-Mime", [])
                lengths = incoming.get_all("Content-Length", [])
                transfer = incoming.get_all("Transfer-Encoding", [])
                if (_media(response) != "application/octet-stream" or len(incoming.get_all("Content-Type")) != 1
                        or incoming.get_all("Content-Encoding", []) not in ([], ["identity"])
                        or transfer not in ([], ["chunked"]) or len(lengths) > 1
                        or lengths and (transfer or not re.fullmatch(r"[0-9]{1,10}", lengths[0]))
                        or len(names) != 1 or len(mimes) != 1 or not valid_media_mime(mimes[0])):
                    raise ValueError("Invalid Drop response headers")
                name = drop_media_name(names[0])
                plan_cross_node_handoff(self.peer["id"], self.node_id, name, 0)
                safe = {"Content-Type": "application/octet-stream", "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff", "X-HyperADE-Media-Name": names[0],
                        "X-HyperADE-Media-Mime": mimes[0]}
                return 200, safe, _bounded(response, MEDIA_LIMIT)
            if target.startswith(PREFIX + "/ext/"):
                # Paired nodes can return bytes, but cannot set hub cookies,
                # redirect browsers, or execute content under the hub origin.
                status = response.status
                if not 200 <= status <= 599 or response.headers.get("Content-Encoding") not in (None, "identity"):
                    raise ValueError("Invalid extension response")
                headers = {"Content-Type": response.headers.get("Content-Type", "application/octet-stream"),
                           "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                           "Content-Security-Policy": "sandbox; default-src 'none'"}
                for key, val in response.getheaders():
                    if (key.lower().startswith("x-") and not key.lower().startswith("x-hyperade-")
                            and key.lower() not in {"x-content-type-options", "x-accel-redirect"}
                            and re.fullmatch(r"[A-Za-z0-9-]+", key) and re.fullmatch(r"[\x20-\x7e\xa0-\xff]*", val)):
                        headers[key] = val
                if not re.fullmatch(r"[\x20-\x7e]+", headers["Content-Type"]):
                    raise ValueError("Invalid extension response media type")
                return status, headers, _bounded(response, JSON_LIMIT)
            if kind is not None and response.status == 200:
                if not verify_proxy_headers(kind, response.getheaders()) or response.headers.get("Content-Encoding"):
                    raise ValueError("Unsafe artifact response")
                safe = response_headers(kind, response.headers["Content-Type"], response.headers["Content-Disposition"])
                return 200, safe, _bounded(response, MAX_BYTES[kind])
            if not 200 <= response.status < 300:
                raw = _bounded(response, JSON_LIMIT)
                status = response.status if 400 <= response.status <= 599 else 502
                safe = {"error": "node_request_failed"}
                if _media(response) == JSON:
                    try:
                        value = decode_json(raw, max_bytes=JSON_LIMIT)
                        if not isinstance(value, dict):
                            return reply(safe, status)
                        for key in ("executed", "action_completed"):
                            if type(value.get(key)) is bool:
                                safe[key] = value[key]
                        error = value.get("error")
                        if error in _PUBLIC_ERRORS:
                            safe["error"] = error
                            if (method == "POST" and status == 404 and error == "not_found"
                                    and re.fullmatch(PREFIX + r"/agents/[^/]+/turns", target)
                                    and (value.get("session_missing") is True
                                         or missing_session_message(value.get("message")))):
                                return reply(dict(safe, session_missing=True), status)
                            seq = value.get("pre_restore_seq")
                            if method == "POST" and target.endswith("/restore") and type(seq) is int and seq > 0:
                                return reply(dict(safe, pre_restore_seq=seq), status)
                            if method == "POST" and status == 409 and target.endswith("/git/merge") and error == "merge_conflict":
                                paths = value.get("conflicts")
                                if isinstance(paths, list) and all(isinstance(p, str) for p in paths[:100]):
                                    return reply(dict(safe, conflicts=paths[:100]), status)
                            if method == "POST" and target.endswith("/git/discard") and error == "checkpoint_conflict":
                                oid = value.get("checkpoint_id")
                                if isinstance(oid, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid):
                                    return reply(dict(safe, checkpoint_id=oid), status)
                            if ((error == "dirty_worktree" and method == "DELETE"
                                 or error == "source_worktree_dirty" and method == "POST" and target.endswith("/git/merge"))
                                    and status == 409):
                                paths = value.get("dirty_paths")
                                if isinstance(paths, list) and all(isinstance(p, str) for p in paths[:50]):
                                    return reply(dict(safe, dirty_paths=paths[:50]), status)
                            if error == "acp_probe_failed":
                                safe["message"] = ("ACP 尚未登录，请先在目标节点登录" if value.get("message") ==
                                                   "ACP 尚未登录，请先在目标节点登录" else "ACP 握手失败或超时")
                    except ValueError:
                        pass
                return reply(safe, status)
            if _media(response) != JSON:
                raise ValueError("Expected node JSON")
            prepare = method == "POST" and target == PREFIX + "/handoff/prepare"
            limit = MAX_HANDOFF_REQUEST_BYTES if prepare else JSON_LIMIT
            value = decode_json(_bounded(response, limit), max_bytes=limit)
            if health:
                self._validate_snapshot(value)
                value = value["adapters"].get(health[1])
                if not isinstance(value, dict):
                    return reply({"error": "not_found"}, 404)
            return reply(value, response.status)

    def _validate_snapshot(self, value):
        if (not isinstance(value, dict) or value.get("node_id") != self.peer["id"] or
                value.get("public_key") != self.peer["public_key"] or not isinstance(value.get("adapters"), dict)):
            raise ValueError("Invalid peer adapter snapshot")

    def refresh_adapters(self, *, metadata=False):
        # A full refresh may own the snapshot lock while negotiating a session.
        if metadata and self._session(metadata=True) is None:
            raise ValueError("Metadata requires a live session")
        with self._snapshot_lock:
            return self._refresh_adapters(metadata)

    def _refresh_adapters(self, metadata):
        with self._pool_lock:
            epoch = self._connection_epoch
        started = time.perf_counter()
        status, _, raw = self.request("GET", PREFIX + "/status", {}, None, metadata=metadata)
        rtt_ms = round((time.perf_counter() - started) * 1000, 1)
        if status != 200:
            raise ValueError("Node status unavailable")
        value = decode_json(raw, max_bytes=JSON_LIMIT)
        self._validate_snapshot(value)
        adapters = {}
        for aid, row in value["adapters"].items():
            try:
                validate_adapter_id(aid)
            except ValueError:
                continue
            if isinstance(row, dict) and (self.allowlist is None or aid in self.allowlist):
                adapters[aid] = dict(row, id=aid)
        extensions = {}
        received = value.get("extensions")
        if isinstance(received, dict):
            for ext_id, snapshot in received.items():
                try:
                    validate_ext_id(ext_id)
                    extensions[ext_id] = validate_ext_telemetry(snapshot)
                except (ValueError, TypeError):
                    continue
        self.adapters, self.extensions = adapters, extensions
        self.snapshot_instance_id = value.get("instance_id")
        self.drop_enabled = value.get("drop_enabled") is True
        self.capabilities = snapshot_capabilities(value.get("capabilities"))
        self.compute = snapshot_compute(value.get("compute"))
        with self._pool_lock:
            if self.connected and self._connection_epoch == epoch:
                self.rtt_ms = rtt_ms
        return self.snapshot_instance_id, adapters

    def schedule_adapters(self, *, force=False, changed=None):
        with self._refresh_lock:
            if self.stopped.is_set() or (not force and time.monotonic() < self._next_refresh):
                return
            if self._refresh_running:
                if force:
                    self._refresh_requested = changed
                return
            self._refresh_running, self._next_refresh = True, time.monotonic() + 15

        def refresh(callback):
            while True:
                try:
                    self.refresh_adapters(metadata=True)
                    if callback is not None:
                        callback()
                except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException, AdapterError):
                    pass
                with self._refresh_lock:
                    callback, self._refresh_requested = self._refresh_requested, None
                    if callback is None or self.stopped.is_set():
                        self._refresh_running = False
                        return

        Thread(target=refresh, args=(changed,), daemon=True).start()

    def _set_connected(self, connected):
        with self._pool_lock:
            if self.stopped.is_set():
                return False
            changed = self.connected != connected
            self.connected = connected
            if changed:
                with self._session_lock:
                    self._connection_epoch += 1
                    self._invalidate_flight()
            if not connected:
                self.rtt_ms = None
                for _, conn in self._idle:
                    conn.close()
                self._idle.clear()
        # The gateway takes its own lock; never call it under the pool lock.
        if changed and self._on_connection_change is not None:
            self._on_connection_change(self, connected)
        return True

    def events(self, since):
        target = PREFIX + "/events" + (f"?since={since}" if since is not None else "")
        try:
            headers = {"Accept": SSE, HEADERS["event_version"]: EVENT_VERSION}
            with self._signed("GET", target, headers, None, pool=False) as response:
                if response.status == 409:
                    if isinstance(response, aead.Response):
                        _bounded(response, JSON_LIMIT)
                    with self._session_lock:
                        self._invalidate_flight()
                    raise CursorReset()
                if response.status != 200 or _media(response) != SSE:
                    raise ValueError("Expected node SSE")
                if not self._set_connected(True):
                    return
                self.schedule_adapters()
                fields, size = [], 0
                while not self.stopped.is_set():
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
        finally:
            self._set_connected(False)

    def revoke(self):
        succeeded = Event()

        def notify():
            try:
                with self._signed("POST", PREFIX + "/mesh/revoke", {"Content-Type": JSON},
                                  encode_json({"peer_id": self.node_id}), pool=False) as response:
                    if response.status == 200 and _media(response) == JSON:
                        value = decode_json(_bounded(response, 4096))
                        if isinstance(value, dict) and value.get("revoked") is True:
                            succeeded.set()
            except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, AdapterError):
                pass

        worker = Thread(target=notify, daemon=True)
        worker.start()
        worker.join(timeout=2.5)
        return succeeded.is_set()

    def close(self):
        with self._pool_lock:
            with self._session_lock:
                self.stopped.set()
                self._invalidate_flight()
            self.connected = False
            self.rtt_ms = None
            for conn in self._active:
                conn.interrupt()
            for _, conn in self._idle:
                conn.close()
            self._idle.clear()


class CursorReset(Exception):
    pass


def validate_reverse_peer(value, address, *identities):
    peer = validate_pairing_peer(value, (address,))
    if any(peer["id"] == own["id"] or peer["public_key"] == own["public_key"] for own in identities):
        raise ValueError("Reverse peer must use a distinct identity")
    return peer


def check_pairing_transport(address, require_encryption):
    if require_encryption:
        if not aead.is_available():
            raise AdapterError(501, "optional_crypto_required", "Mesh encryption requires cryptography")
        # /pair precedes the signed session. Only the tailnet protects this HTTP exchange.
        if classify_peer_address(address) != "tailscale":
            raise AdapterError(403, "encryption_required", "Plaintext LAN pairing is disabled")


def pair_remote_node(tailscale_ip, port, code, local_peer, *, allowed_cidrs=None, mutual_node=None,
                     require_encryption=False):
    """Pair with a tailnet address by default, or an explicitly allowed safe prefix."""
    networks = validate_pairing_cidrs(TAILNET if allowed_cidrs is None else allowed_cidrs)
    if (not is_allowed_ip(tailscale_ip, networks) or type(port) is not int or not 1024 <= port <= 65535
            or not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code)):
        raise ValueError("Expected an allowed pairing IP, node port and six-digit code")
    check_pairing_transport(tailscale_ip, require_encryption)
    basic = {"code": code, "peer": local_peer}

    def exchange(payload):
        conn = http.client.HTTPConnection(tailscale_ip, port, timeout=5)
        try:
            conn.request("POST", PREFIX + "/pair", encode_json(payload), {"Content-Type": JSON})
            with conn.getresponse() as response:
                return response.status, decode_json(_bounded(response, 8192))
        finally:
            conn.close()

    status, data = exchange(basic if mutual_node is None else dict(basic, mutual_node=mutual_node))
    if mutual_node is not None and status == 400 and data == {"error": "invalid_request", "message": "Invalid request"}:
        # The legacy server rejects extra fields before redeeming the code.
        status, data = exchange(basic)
    if not isinstance(data, dict):
        raise ValueError("Pairing rejected")
    if status in (403, 409) and data.get("error") in ("peer_key_conflict", "node_id_already_registered"):
        raise AdapterError(409, data["error"], "Peer identity conflicts with a registered node")
    if (status not in (200, 201) or data.get("paired") is not True
            or ("peer" in data and data["peer"] != local_peer) or not isinstance(data.get("local"), dict)):
        raise ValueError("Pairing rejected")
    node = validate_pairing_peer(dict(data["local"], tailscale_ip=tailscale_ip, port=port), networks)
    if node["id"] == local_peer["id"] or node["public_key"] == local_peer["public_key"]:
        raise ValueError("Peer must be distinct")
    if mutual_node is not None:
        mutual = data.get("mutual", False)
        if type(mutual) is not bool or mutual != ("reverse_peer" in data):
            raise ValueError("Invalid mutual pairing response")
        if mutual:
            reverse = validate_reverse_peer(data["reverse_peer"], tailscale_ip, local_peer, mutual_node, node)
            node.update(mutual=True, reverse_peer=reverse)
            confirmation = data.get("confirmation_id")
            if isinstance(confirmation, str) and re.fullmatch(r"[0-9a-f]{32}", confirmation):
                node["confirmation_id"] = confirmation
        else:
            node["mutual"] = False
    return node
