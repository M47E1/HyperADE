"""Stdlib JSON-RPC 2.0 MCP server with stdio (default) and loopback HTTP transports."""

from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import re
import select
import socket
import sys
from threading import BoundedSemaphore, Condition, Event, Lock, Thread, current_thread, local
import time
from urllib.parse import urlsplit

from hyperade_loopback_auth import HEADER_TOKEN, accepts
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES, decode_json, encode_json
from hyperade_protocol.listeners import BorrowedListener

from .tools import MAX_HANDOFF_BYTES, ToolError, ToolRegistry, validate_loopback_host

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "hyperade"
SERVER_VERSION = "1.0.1"
MAX_LINE_BYTES = MAX_HANDOFF_BYTES
MAX_DEFAULT_BYTES = DEFAULT_MAX_JSON_BYTES
MAX_ROOM_SEND_BYTES = 2 << 20  # Outer JSON may escape every byte of the 256 KiB message.
_CONTENT_LENGTH = re.compile(r"[0-9]{1,10}")
_HOST = re.compile(r"[A-Za-z0-9.\-\[\]:]+")
_VERSION = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SESSION_HEADER = re.compile(r"[\x21-\x7e]{1,256}")
_DEFAULT_SCOPE = "stdio"
_MAX_DRAIN_BYTES = 65536
_WORKER_JOIN_TIMEOUT = 5.0


def _json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _rpc_result(req_id, result: dict) -> bytes:
    return encode_json({"jsonrpc": "2.0", "id": req_id, "result": result})


def _rpc_error(req_id, code: int, message: str) -> bytes:
    return encode_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _tool_result(payload: dict, *, is_error: bool) -> dict:
    return {"content": [{"type": "text", "text": _json_text(payload)}], "structuredContent": payload, "isError": is_error}


def _valid_id(value) -> bool:
    return isinstance(value, str) or (isinstance(value, int) and type(value) is not bool)


def parse_http_bind(spec: str) -> tuple[str, int]:
    if not isinstance(spec, str):
        raise ValueError("Expected --http <host:port>")
    host, sep, port_s = spec.rpartition(":")
    if not sep or not port_s.isascii() or not port_s.isdecimal() or len(port_s) > 5 or int(port_s) > 65535:
        raise ValueError("Expected --http <host:port> with port in 0..65535")
    return validate_loopback_host(host), int(port_s)


class McpServer:
    """Protocol dispatcher shared by stdio and loopback HTTP transports."""

    def __init__(self, registry: ToolRegistry, *, version: str = SERVER_VERSION):
        self.registry = registry
        self.version = version
        self._lock = Lock()
        self._inflight: dict[tuple[object, str | int], Event] = {}

    def register_cancel(self, req_id, cancel_event: Event, *, scope: object = _DEFAULT_SCOPE) -> bool:
        key = (scope, req_id)
        with self._lock:
            if key in self._inflight:
                return False
            self._inflight[key] = cancel_event
            return True

    def unregister_cancel(self, req_id, cancel_event: Event, *, scope: object = _DEFAULT_SCOPE) -> None:
        key = (scope, req_id)
        with self._lock:
            if self._inflight.get(key) is cancel_event:
                self._inflight.pop(key, None)

    def cancel_request(self, req_id, *, scope: object = _DEFAULT_SCOPE) -> None:
        with self._lock:
            event = self._inflight.get((scope, req_id))
        if event is not None:
            event.set()

    def _cancel_inflight(self, *, scope: object | None = None) -> None:
        with self._lock:
            if scope is None:
                events = tuple(self._inflight.values())
            else:
                events = tuple(ev for (key_scope, _), ev in self._inflight.items() if key_scope == scope)
        for event in events:
            event.set()

    def cancel_all(self) -> None:
        self._cancel_inflight()
        self.registry.cancel_active()

    def parse_raw(self, raw: bytes) -> tuple[dict | None, bytes | None]:
        if len(raw) > MAX_LINE_BYTES:
            return None, _rpc_error(None, -32600, "Request exceeds size limit")
        try:
            msg = decode_json(raw, max_bytes=MAX_LINE_BYTES)
        except ValueError:
            return None, _rpc_error(None, -32700, "Parse error")
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return None, _rpc_error(None, -32600, "Invalid Request")
        if "id" in msg and not _valid_id(msg["id"]):
            return None, _rpc_error(None, -32600, "Invalid Request")
        if len(raw) > MAX_DEFAULT_BYTES:
            params = msg.get("params")
            name = params.get("name") if msg["method"] == "tools/call" and isinstance(params, dict) else None
            if name != "hyperade_apply_handoff" and not (
                    name == "hyperade_room_send" and self.registry._room_token and len(raw) <= MAX_ROOM_SEND_BYTES):
                return None, _rpc_error(msg["id"] if "id" in msg else None, -32600, "Request exceeds size limit")
        return msg, None

    def handle_message(self, msg: dict, *, cancel_event: Event | None = None,
                       scope: object = _DEFAULT_SCOPE) -> bytes | None:
        method = msg["method"]
        has_id = "id" in msg
        req_id = msg["id"] if has_id else None
        params = msg.get("params")
        if not has_id:
            if method == "notifications/cancelled" and isinstance(params, dict) and _valid_id(params.get("requestId")):
                self.cancel_request(params["requestId"], scope=scope)
            return None
        if method == "notifications/initialized":
            return None
        if method == "initialize":
            if params is not None and not isinstance(params, dict):
                return _rpc_error(req_id, -32602, "Invalid params")
            client_version = params.get("protocolVersion") if isinstance(params, dict) else None
            if client_version is not None and (not isinstance(client_version, str) or not _VERSION.fullmatch(client_version)):
                return _rpc_error(req_id, -32602, "Invalid protocolVersion")
            return _rpc_result(req_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": self.version},
            })
        if method == "ping":
            return _rpc_result(req_id, {})
        if method == "tools/list":
            if params is not None and not isinstance(params, dict):
                return _rpc_error(req_id, -32602, "Invalid params")
            return _rpc_result(req_id, {"tools": self.registry.list_tools()})
        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return _rpc_error(req_id, -32602, "Invalid params")
            arguments = {} if params.get("arguments") is None else params["arguments"]
            if not isinstance(arguments, dict):
                return _rpc_error(req_id, -32602, "Invalid params")
            try:
                result = self.registry.call(params["name"], arguments, cancel_event=cancel_event)
            except ToolError as exc:
                return _rpc_result(req_id, _tool_result(exc.to_dict(), is_error=True))
            except Exception:
                return _rpc_result(req_id, _tool_result(
                    {"error": "internal_error", "status": 500, "message": "Tool execution failed"}, is_error=True))
            return _rpc_result(req_id, _tool_result(result, is_error=False))
        return _rpc_error(req_id, -32601, "Method not found")

    def handle_raw(self, raw: bytes, *, cancel_event: Event | None = None) -> bytes | None:
        msg, err = self.parse_raw(raw)
        if err is not None:
            return err
        return self.handle_message(msg, cancel_event=cancel_event)


def _read_bounded_line(stream, limit: int) -> tuple[bytes | None, bool]:
    chunk = stream.readline(limit + 2)
    if not chunk:
        return None, False
    if chunk.endswith(b"\r\n"):
        body = chunk[:-2]
    elif chunk.endswith(b"\n"):
        body = chunk[:-1]
    elif len(chunk) == limit + 2:
        while True:
            discard = stream.readline(65536)
            if not discard or discard.endswith(b"\n"):
                break
        return b"", True
    else:
        body = chunk[:-1] if chunk.endswith(b"\r") else chunk
    if len(body) > limit:
        return b"", True
    return body, False


def serve_stdio(server: McpServer, *, stdin=None, stdout=None, stop_event: Event | None = None) -> None:
    """Serve newline-delimited JSON-RPC 2.0 on stdin/stdout; cancel approvals on EOF."""
    reader = sys.stdin.buffer if stdin is None else stdin
    writer = sys.stdout.buffer if stdout is None else stdout
    write_turn = Condition()
    issued = serving = 0
    broken = False
    threads_lock = Lock()
    workers: set[Thread] = set()
    slots = BoundedSemaphore(16)
    disconnect = Event()
    scope = _DEFAULT_SCOPE
    if stop_event is not None and stop_event.is_set():
        return

    def write_frame(data: bytes) -> bool:
        nonlocal issued, serving, broken
        frame = data + b"\n"
        # A ticket owns stdout through flush, not the mutex. EOF cancels calls
        # but must still drain their replies; only a failed write poisons stdout.
        with write_turn:
            ticket = issued
            issued += 1
            write_turn.wait_for(lambda: broken or ticket == serving)
            if broken:
                return False
        sent = False
        try:
            while frame:
                count = writer.write(frame)
                if count is None or count == len(frame):
                    break
                if not 0 < count < len(frame):
                    raise OSError("Incomplete stdio write")
                frame = memoryview(frame)[count:]
            writer.flush()
            sent = True
        except (OSError, ValueError):
            disconnect.set()
        finally:
            with write_turn:
                broken = not sent
                serving += 1
                write_turn.notify_all()
        if not sent:
            server._cancel_inflight(scope=scope)  # The reader may still be blocked on stdin.
        return sent

    def run_call(msg: dict, req_cancel: Event):
        try:
            reply = server.handle_message(msg, cancel_event=req_cancel, scope=scope)
            if reply is not None:
                write_frame(reply)
        finally:
            server.unregister_cancel(msg["id"], req_cancel, scope=scope)
            with threads_lock:
                workers.discard(current_thread())
            slots.release()

    try:
        while not disconnect.is_set() and (stop_event is None or not stop_event.is_set()):
            try:
                line, too_large = _read_bounded_line(reader, MAX_LINE_BYTES)
            except OSError:
                break
            if line is None:
                break
            if too_large:
                if not write_frame(_rpc_error(None, -32600, "Request exceeds size limit")):
                    break
                continue
            if not line.strip():
                continue
            msg, err = server.parse_raw(line)
            if err is not None:
                if not write_frame(err):
                    break
                continue
            if "id" in msg and msg["method"] == "tools/call":
                req_cancel = Event()
                if not server.register_cancel(msg["id"], req_cancel, scope=scope):
                    if not write_frame(_rpc_error(msg["id"], -32600, "Duplicate in-flight request id")):
                        break
                    continue
                if disconnect.is_set():
                    req_cancel.set()
                if not slots.acquire(blocking=False):
                    server.unregister_cancel(msg["id"], req_cancel, scope=scope)
                    if not write_frame(_rpc_error(msg["id"], -32000, "Too many concurrent requests")):
                        break
                    continue
                worker = Thread(target=run_call, args=(msg, req_cancel), daemon=True)
                with threads_lock:
                    workers.add(worker)
                try:
                    worker.start()
                except BaseException:
                    with threads_lock:
                        workers.discard(worker)
                    server.unregister_cancel(msg["id"], req_cancel, scope=scope)
                    slots.release()
                    raise
            else:
                reply = server.handle_message(msg, scope=scope)
                if reply is not None and not write_frame(reply):
                    break
    finally:
        disconnect.set()
        server._cancel_inflight(scope=scope)
        deadline = time.monotonic() + 5.0
        while True:
            with threads_lock:
                remaining_workers = tuple(workers)
            if not remaining_workers:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                break
            remaining_workers[0].join(timeout=left)
        server.registry.cancel_active()


class McpHttpServer(BorrowedListener, ThreadingHTTPServer):
    request_queue_size = 32
    daemon_threads = True

    def __init__(self, address: tuple[str, int], mcp: McpServer):
        if getattr(getattr(mcp, "registry", None), "_room_token", None):
            raise ValueError("Room-scoped MCP servers only support stdio transport")
        host, port = address
        host = validate_loopback_host(host)
        self.mcp = mcp
        self.bound_host = host
        self.shutdown_event = Event()
        self._slots = BoundedSemaphore(32)
        self._slot_lock = Lock()
        self._local = local()
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), _McpHttpHandler, borrowed=False)

    def verify_request(self, request, client_address):
        if self.shutdown_event.is_set():
            return False
        peer = ipaddress.ip_address(client_address[0])
        peer = getattr(peer, "ipv4_mapped", None) or peer
        return peer.is_loopback and super().verify_request(request, client_address)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def claim_slot(self):
        claim = getattr(self._local, "claim_slot", None)
        return claim() if claim is not None else (lambda: None)

    def process_request_thread(self, request, client_address):
        refs = [1]

        def release():
            with self._slot_lock:
                refs[0] -= 1
                if refs[0] == 0:
                    self._slots.release()

        def claim():
            with self._slot_lock:
                refs[0] += 1
            return release

        self._local.claim_slot = claim
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._local.claim_slot = None
            release()

    def server_close(self):
        self.shutdown_event.set()
        try:
            self.mcp.cancel_all()
        finally:
            super().server_close()


class _McpHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, *_):
        pass

    def _one(self, name: str, default=None):
        values = self.headers.get_all(name, [])
        if len(values) > 1:
            raise ValueError("Duplicate header")
        return values[0] if values else default

    def _send_bytes(self, status: int, body: bytes, *, content_type: str | None = "application/json") -> None:
        self.send_response(status)
        if content_type is not None:
            self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _deny(self, status: int, code: str) -> None:
        if (not getattr(self, "_body_consumed", False)
                and self.command == "POST" and "Transfer-Encoding" not in self.headers):
            with suppress(OSError, ValueError):
                raw_len = self._one("Content-Length", "0")
                if _CONTENT_LENGTH.fullmatch(raw_len) and 0 < int(raw_len) <= 65536:
                    self._body_consumed = True
                    self.rfile.read(int(raw_len))
        self.close_connection = True
        with suppress(OSError):
            self._send_bytes(status, encode_json({"error": code}))

    def _check_origin(self) -> bool:
        srv = self.server
        host = self._one("Host", "")
        if not host or not _HOST.fullmatch(host):
            return False
        lower = host.lower()
        bound = srv.server_address[0]
        addr = f"[{bound}]" if ":" in bound else bound
        port = srv.server_port
        allowed_hosts = {f"{addr}:{port}", f"localhost:{port}"}
        if lower not in allowed_hosts:
            return False
        site = self._one("Sec-Fetch-Site")
        if site not in (None, "none", "same-origin"):
            return False
        origin = self._one("Origin")
        if origin is not None and origin not in (f"http://{host}", f"https://{host}"):
            return False
        return True

    def _peer_disconnected(self) -> bool:
        sock = self.connection
        if sock is None:
            return True
        try:
            ready, _, errored = select.select([sock], [], [sock], 0.05)
        except (OSError, ValueError):
            return True
        if errored:
            return True
        if not ready:
            return False
        old = sock.gettimeout()
        try:
            sock.settimeout(0.05)
            while True:
                remaining = _MAX_DRAIN_BYTES - self._drained
                if remaining <= 0:
                    return True
                chunk = sock.recv(min(4096, remaining))
                if chunk == b"":
                    return True
                self._drained += len(chunk)
                if self._drained >= _MAX_DRAIN_BYTES:
                    return True
                more, _, err = select.select([sock], [], [sock], 0)
                if err:
                    return True
                if not more:
                    return False
        except (TimeoutError, BlockingIOError):
            return False
        except OSError:
            return True
        finally:
            with suppress(OSError):
                sock.settimeout(old)

    def _handle(self) -> None:
        srv: McpHttpServer = self.server
        self._body_consumed = False
        try:
            if self._one("Transfer-Encoding") is not None:
                return self._deny(400, "transfer_encoding_not_supported")
            url = urlsplit(self.path)
            if url.scheme or url.netloc or url.query or url.fragment:
                return self._deny(400, "invalid_request")
            if not self._check_origin():
                return self._deny(403, "forbidden")
            if url.path not in ("/mcp", "/"):
                return self._deny(404, "not_found")
            if self.command != "POST":
                return self._deny(405, "method_not_allowed")
            try:
                expected = srv.mcp.registry.hub.load_token()
            except (OSError, ValueError, UnicodeDecodeError):
                return self._deny(401, "unauthorized")
            candidate = self._one(HEADER_TOKEN)
            if not accepts(expected, candidate):
                return self._deny(401, "unauthorized")
            ctype = self._one("Content-Type", "").partition(";")[0].strip().lower()
            if ctype != "application/json":
                return self._deny(415, "unsupported_media")
            raw_len = self._one("Content-Length")
            if raw_len is None or not _CONTENT_LENGTH.fullmatch(raw_len):
                return self._deny(400, "invalid_content_length")
            size = int(raw_len)
            if size > MAX_LINE_BYTES:
                return self._deny(413, "payload_too_large")
            session_id = self._one("Mcp-Session-Id")
            if session_id is not None and not _SESSION_HEADER.fullmatch(session_id):
                return self._deny(400, "invalid_request")
            self._body_consumed = True
            raw = self.rfile.read(size)
            if len(raw) != size:
                return self._deny(400, "incomplete_body")
            scope = ("http-session", session_id) if session_id is not None else ("http-req", object())
            msg, err = srv.mcp.parse_raw(raw)
            if err is not None:
                return self._send_bytes(200, err)
            if not ("id" in msg and msg["method"] == "tools/call"):
                reply = srv.mcp.handle_message(msg, scope=scope)
                if reply is None:
                    self._send_bytes(202, b"", content_type=None)
                else:
                    self._send_bytes(200, reply)
                return
            req_id = msg["id"]
            req_cancel = Event()
            self.close_connection = True
            if not srv.mcp.register_cancel(req_id, req_cancel, scope=scope):
                return self._send_bytes(200, _rpc_error(req_id, -32600, "Duplicate in-flight request id"))
            self._drained = 0
            outcome: dict[str, bytes | None] = {}
            release_slot = srv.claim_slot()

            def work():
                try:
                    outcome["reply"] = srv.mcp.handle_message(msg, cancel_event=req_cancel, scope=scope)
                finally:
                    srv.mcp.unregister_cancel(req_id, req_cancel, scope=scope)
                    release_slot()

            worker = Thread(target=work, daemon=True)
            try:
                worker.start()
            except BaseException:
                srv.mcp.unregister_cancel(req_id, req_cancel, scope=scope)
                release_slot()
                raise
            disconnected = False
            while worker.is_alive():
                started = time.monotonic()
                if srv.shutdown_event.is_set() or self._peer_disconnected():
                    disconnected = True
                    req_cancel.set()
                    break
                elapsed = time.monotonic() - started
                if elapsed < 0.05:
                    worker.join(timeout=0.05 - elapsed)
            worker.join(timeout=_WORKER_JOIN_TIMEOUT)
            if disconnected or srv.shutdown_event.is_set():
                return
            reply = outcome.get("reply")
            if reply is None:
                self._send_bytes(202, b"", content_type=None)
            else:
                self._send_bytes(200, reply)
        except ValueError:
            self._deny(400, "invalid_request")
        except OSError:
            self.close_connection = True

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_OPTIONS = _handle


def serve_http(server: McpServer, host: str, port: int) -> McpHttpServer:
    """Create and return a loopback-bound MCP HTTP server (caller serves & closes)."""
    return McpHttpServer((host, port), server)
