"""A pinned node identity, one handshake per session, and a bounded idle pool."""

import http.client
import ipaddress
import math
import re
import socket
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from threading import Event, Lock, Thread, Timer
from urllib.parse import quote, unquote

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox import response_headers, verify_proxy_headers
from hyperade_artifact_sandbox.policy import MAX_BYTES, sensitive_segment
from hyperade_drop.outbox import ATTACHMENT, download_headers, valid_name
from hyperade_drop.protocol import MAX_FILE, DownloadBody, DropError, range_bounds
from hyperade_mesh_auth import (
    ClientHandshake,
    ServerHello,
    SessionStore,
    is_allowed_ip,
    parse_public_key,
    sign_session_request,
    validate_pairing_cidrs,
    validate_pairing_peer,
)
from hyperade_ops_dx.handoff import plan_cross_node_handoff
from hyperade_protocol import (
    ADAPTER_IDS,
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

from .tailscale import TAILNET

PREFIX = "/node/v1"
JSON = "application/json"
SSE = "text/event-stream"
JSON_LIMIT = 4 << 20
MEDIA_LIMIT = 25 << 20
DROP_CHUNK_TIMEOUT = 90
LEGACY_ADAPTERS = {"codex", "agy-acp", "claude-code"}
_PUBLIC_ERRORS = ("not_found", "auth_required", "conflict", "invalid_request", "unsupported",
                  "thread_busy", "stale_turn_seq", "git_read_failed", "unsafe_executable", "acp_probe_failed",
                  "agent_config_write_failed", "adapter_busy")
_WORKTREE_ERRORS = ("forbidden", "git_failed", "git_timeout", "git_unavailable", "git_output_limit",
                    "worktree_exists", "workspace_registry_full", "adapter_retired", "git_ops_unavailable",
                    "worktree_baseline_unavailable")
_CHECKPOINT_ERRORS = ("forbidden", "git_failed", "git_timeout", "git_unavailable", "git_output_limit",
                      "git_ops_unavailable", "invalid_checkpoint", "restore_incomplete", "adapter_retired")
GIT_ACTION_SUFFIX = r"/agents/[^/]+/git/(stage|unstage|discard(?:/undo)?|commit|merge(?:/abort)?|push|pr(?:/status)?)"
GIT_ACTION_ROUTE = re.compile(GIT_ACTION_SUFFIX)
GIT_REMOTE_WRITES = {"push", "pr"}
_GIT_ACTION_ERRORS = ("forbidden", "git_failed", "git_timeout", "git_output_limit", "git_ops_unavailable",
                      "dirty_worktree", "target_branch_mismatch", "nothing_to_commit", "merge_conflict",
                      "no_merge_in_progress", "discard_incomplete", "git_remote_local_only",
                      "git_actions_disabled_in_demo", "detached_head", "gh_unavailable", "invalid_pr_response",
                      "adapter_retired", "git_filter_unsupported", "git_auth_required", "merge_owner_mismatch",
                      "invalid_checkpoint", "invalid_git_output", "restore_incomplete")


def _conflict_paths(paths):
    try:
        from hyperade_git_ops import action_path_allowed
    except ImportError:
        return []  # Keep the error code even without the local projection policy.
    return [p for p in paths if action_path_allowed(p)]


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
    def __init__(self, peer, node_id, seed, *, timeout=25, max_idle=4, on_connection_change=None):
        self.peer, self.node_id, self.seed = peer.copy(), node_id, seed
        # Registry adapter IDs are a routing policy, not installation evidence.
        self.adapters = {}
        self.extensions = {}
        self.drop_enabled = False
        self.capabilities: NodeCapabilities = {}
        self.compute: NodeComputeInfo | None = None
        self.rtt_ms: float | None = None
        self.connected = False
        self._connection_epoch = 0
        self._on_connection_change = on_connection_change
        configured = set(peer["adapters"])
        self.allowlist = None if configured in (LEGACY_ADAPTERS, set(ADAPTER_IDS)) else configured
        self.key, self.store, self.sid = parse_public_key(peer["public_key"]), SessionStore(max_sessions=1), ""
        self._session_lock, self._pool_lock = Lock(), Lock()
        self._idle, self._active, self.stopped = [], set(), Event()
        self.timeout, self.max_idle = timeout, max_idle
        self._refresh_lock, self._snapshot_lock, self._next_refresh = Lock(), Lock(), 0
        self._refresh_running, self._refresh_requested = False, None

    @contextmanager
    def _exchange(self, method, target, body=None, headers=None, *, pool=True, timeout=None):
        conn = None
        with self._pool_lock:
            if self.stopped.is_set():
                raise ConnectionError("Remote client is closed")
            while pool and self._idle:
                stamp, candidate = self._idle.pop()
                if time.monotonic() - stamp <= 15:
                    conn = candidate
                    break
                candidate.close()
            if conn is None:
                conn = _Connection(self.peer, self.timeout if timeout is None else timeout, self.stopped)
            self._active.add(conn)
        timer = Timer(timeout, conn.interrupt) if timeout is not None else None
        if timer:
            timer.daemon = True
            timer.start()
        reused = False
        try:
            if body is not None and not isinstance(body, bytes):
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
                if reused and not self.stopped.is_set() and len(self._idle) < self.max_idle:
                    self._idle.append((time.monotonic(), conn))
                else:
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
    def _signed(self, method, target, headers, body, *, binding=None, pool=True, timeout=None):
        session = self._session()
        for attempt in range(2):
            auth = (sign_session_request(session, method, target, **binding) if binding else
                    sign_session_request(session, method, target, body or b""))
            with self._exchange(method, target, body, headers | auth, pool=pool, timeout=timeout) as response:
                if attempt or response.status != 401 or response.headers.get("X-HyperADE-Auth-Failed") != "1":
                    yield response
                    return
                _bounded(response, 4096)
            session = self._session(session.session_id)

    def _download(self, target, headers):
        with ExitStack() as stack:
            # Separate socket: never pool a client-aborted or partly consumed download.
            response = stack.enter_context(self._signed("GET", target, headers, None, pool=False))
            status = response.status
            if status not in (200, 206, 416):
                return reply({"error": "node_request_failed"}, status if 400 <= status <= 599 else 502)
            incoming = response.headers

            def one(key, default=None):
                values = incoming.get_all(key, [])
                if len(values) > 1:
                    raise ValueError("Duplicate download header")
                return values[0] if values else default

            disposition = one("Content-Disposition", "")
            if (not disposition.startswith(ATTACHMENT) or len(disposition) > 820
                    or one("Transfer-Encoding") is not None or one("Content-Encoding") is not None):
                raise ValueError("Unsafe download response")
            name = unquote(disposition[len(ATTACHMENT):], errors="strict")
            if not valid_name(name, sensitive_segment):
                raise ValueError("Invalid download filename")
            safe = download_headers(name)
            if any(one(key) != value for key, value in safe.items()):
                raise ValueError("Invalid download headers")
            length = one("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,12}", length) or (length := int(length)) > MAX_FILE:
                raise ValueError("Invalid download length")

            requested, received = headers.get("Range"), one("Content-Range", "")
            if requested is None:
                if status != 200 or received:
                    raise ValueError("Unexpected download range")
            else:
                match = re.fullmatch(r"bytes (?:[0-9]{1,12}-[0-9]{1,12}|\*)/([0-9]{1,12})", received)
                if not match or (total := int(match[1])) > MAX_FILE:
                    raise ValueError("Invalid download range")
                try:
                    start, end = range_bounds(requested, total)
                except DropError:
                    expected = (416, 0, f"bytes */{total}")
                else:
                    expected = (206, end - start, f"bytes {start}-{end - 1}/{total}")
                if (status, length, received) != expected:
                    raise ValueError("Unexpected download range")
                safe["Content-Range"] = received
            if status == 416:
                return status, safe, b""
            return status, safe, DownloadBody(length, response.read, stack.pop_all().close)

    def request(self, method, target, headers, body, *, binding=None, metadata=False):
        if method == "GET" and target.startswith(PREFIX + "/drop/download/"):
            return self._download(target, headers)
        health = re.fullmatch(PREFIX + r"/agents/([^/]+)/health", target.partition("?")[0]) if method == "GET" else None
        if health:
            validate_adapter_id(health[1])
            target = PREFIX + "/status"
        kind = target.split("?")[0].split("/")[4] if target.startswith(PREFIX + "/artifacts/") else None
        if metadata:
            # Reuse the SSE session, but never make SSE wait on a metadata handshake or socket.
            session = self.store.get(self.sid)
            if session is None:
                raise ValueError("Metadata requires a live session")
            auth = sign_session_request(session, method, target, b"")
            exchange = self._exchange(method, target, headers=headers | auth, pool=False, timeout=3)
        elif method == "POST" and target == PREFIX + "/drop/chunk":
            exchange = self._signed(method, target, headers, body, binding=binding,
                                    pool=False, timeout=DROP_CHUNK_TIMEOUT)
        else:
            exchange = self._signed(method, target, headers, body, binding=binding)
        with exchange as response:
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
                error = "node_request_failed"
                hint = None
                worktree = re.fullmatch(PREFIX + r"/agents/[^/]+/worktrees(?:/[^/]+)?", target.partition("?")[0])
                checkpoint = re.fullmatch(PREFIX + r"/agents/[^/]+/threads/[^/]+/checkpoints(?:/[^/]+/(?:diff|restore))?",
                                          target.partition("?")[0])
                git_action = GIT_ACTION_ROUTE.fullmatch(target.partition("?")[0].removeprefix(PREFIX))
                if _media(response) == JSON:
                    try:
                        value = decode_json(raw, max_bytes=JSON_LIMIT)
                        if isinstance(value, dict) and (value.get("error") in _PUBLIC_ERRORS
                                or worktree and value.get("error") in _WORKTREE_ERRORS
                                or checkpoint and value.get("error") in _CHECKPOINT_ERRORS
                                or git_action and value.get("error") in _GIT_ACTION_ERRORS):
                            error = value["error"]
                            if (checkpoint or git_action and git_action[1] == "discard/undo") and error == "restore_incomplete":
                                seq = value.get("pre_restore_seq")
                                if type(seq) is int and 0 < seq < 10**10:
                                    return reply({"error": error, "pre_restore_seq": seq}, status)
                            if git_action and status == 409:
                                if git_action[1] == "merge" and error == "merge_conflict":
                                    paths = value.get("conflicts")
                                    if isinstance(paths, list) and len(paths) <= 50:
                                        return reply({"error": error, "conflicts": _conflict_paths(paths)}, status)
                                if git_action[1] == "discard" and error == "discard_incomplete":
                                    seq = value.get("pre_discard_seq")
                                    if type(seq) is int and 0 < seq < 10**10:
                                        return reply({"error": error, "pre_discard_seq": seq}, status)
                            if error == "acp_probe_failed":
                                hint = ("ACP 尚未登录，请先在目标节点登录" if value.get("message") ==
                                        "ACP 尚未登录，请先在目标节点登录" else "ACP 握手失败或超时")
                        if worktree and method == "DELETE" and status == 409 and isinstance(value, dict):
                            paths = value.get("dirty_paths")
                            if (value.get("error") == "dirty_worktree" and isinstance(paths, list) and 0 < len(paths) <= 50
                                    and all(isinstance(p, str) and 0 < len(p) <= 4096 and "\0" not in p
                                            and not re.match(r"[/\\]|[A-Za-z]:", p)
                                            and all(part not in ("", ".", "..") for part in p.split("/")) for p in paths)):
                                return reply({"error": "dirty_worktree", "dirty_paths": paths}, status)
                    except ValueError:
                        pass
                return reply({"error": error, **({"message": hint} if hint else {})}, status)
            if _media(response) != JSON:
                raise ValueError("Expected node JSON")
            value = decode_json(_bounded(response, JSON_LIMIT), max_bytes=JSON_LIMIT)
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
        with self._snapshot_lock:
            self._refresh_adapters(metadata)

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
        self.drop_enabled = value.get("drop_enabled") is True
        self.capabilities = snapshot_capabilities(value.get("capabilities"))
        self.compute = snapshot_compute(value.get("compute"))
        with self._pool_lock:
            if self.connected and self._connection_epoch == epoch:
                self.rtt_ms = rtt_ms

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
                except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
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
                self._connection_epoch += 1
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
            with self._signed("GET", target, {"Accept": SSE}, None, pool=False) as response:
                if response.status == 409:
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
            except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
                pass

        worker = Thread(target=notify, daemon=True)
        worker.start()
        worker.join(timeout=2.5)
        return succeeded.is_set()

    def close(self):
        with self._pool_lock:
            self.stopped.set()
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


def pair_remote_node(tailscale_ip, port, code, local_peer, *, allowed_cidrs=None, mutual_node=None):
    """Pair with a tailnet address by default, or an explicitly allowed safe prefix."""
    networks = validate_pairing_cidrs(TAILNET if allowed_cidrs is None else allowed_cidrs)
    if (not is_allowed_ip(tailscale_ip, networks) or type(port) is not int or not 1024 <= port <= 65535
            or not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code)):
        raise ValueError("Expected an allowed pairing IP, node port and six-digit code")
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
