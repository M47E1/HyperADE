"""Bounded HTTP/1.1 transport for NodeApp."""

import hashlib
import hmac
import re
import socket
from contextlib import nullcontext
from http.client import LineTooLong
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from threading import TIMEOUT_MAX, BoundedSemaphore
from time import monotonic

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_drop import ChunkInput, DropError
from hyperade_drop.outbox import Download
from hyperade_drop.protocol import BUFFER_SIZE, MAX_CHUNK
from hyperade_mesh_auth import HEADER_MAC, HEADER_SESSION_ID, TAILNET_CIDRS, aead, is_allowed_ip
from hyperade_ops_dx.task_handoff import HANDOFF_LIMITS
from hyperade_protocol import (
    DEFAULT_MAX_JSON_BYTES, EVENT_TYPES, EVENT_VERSION, HEADERS, HEARTBEAT_INTERVAL, LEGACY_EVENT_TYPES, encode_json,
)
from hyperade_protocol.constants import OUTBOX_DELETE_PATH, WORKTREE_DELETE_PATH
from hyperade_protocol.listeners import BorrowedListener, tailnet_ipv4

from .app import MAX_MEDIA
from .routes import chunk_args, dispatch, json_body, json_reply, number, public_route, split_target


class _TransportAuthError(AdapterError):
    def __init__(self):
        super().__init__(401, "unauthorized", "Authentication failed")


def _node_id(app):
    return getattr(app, "mesh_node_id", app.node_id)


class _HeaderBudget:
    def __init__(self, stream):
        self.stream, self.remaining = stream, 16 << 10

    def readline(self, limit):
        line = self.stream.readline(min(limit, self.remaining + 1))
        self.remaining -= len(line)
        if self.remaining < 0:
            raise LineTooLong("header section")
        return line

class _CheckedChunk(ChunkInput):
    def __init__(self, stream, sock, size, digest):
        super().__init__(stream, sock, size)
        self.digest, self.hasher = digest, hashlib.sha256()

    def read(self, limit):
        block = super().read(limit)
        self.hasher.update(block)
        if not self.remaining and not hmac.compare_digest(self.hasher.hexdigest(), self.digest):
            # Raise before giving DropSessionStore the last block; it rewinds any prior writes.
            raise DropError(400, "Chunk digest mismatch")
        return block

class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout, disable_nagle_algorithm = 15, True
    _request_session = _reply_session = None
    _sending = False

    def log_message(self, *_args):
        pass  # Never log signed targets or request credentials.

    def handle_expect_100(self):
        self.send_error(417)
        return False

    def parse_request(self):
        if not is_allowed_ip(self.client_address[0], self.server.app.allowed_cidrs):
            self.requestline, self.request_version, self.command = "", "HTTP/1.1", None
            self.send_error(403)
            return False
        stream, self.rfile = self.rfile, _HeaderBudget(self.rfile)
        try:
            if not super().parse_request():
                return False
        finally:
            self.rfile = stream
        headers = self.headers.items()
        if (self.request_version != "HTTP/1.1" or not self.path.startswith("/")
                or self.path != self.requestline.split()[1]
                or re.search(r"[^!-~]|[#\\]", self.path)
                or self.headers.defects or len({key.lower() for key, _ in headers}) != len(headers)
                or any(re.search(r"[\x00-\x08\x0a-\x1f\x7f]", value) for _, value in headers)
                or "Transfer-Encoding" in self.headers or "Expect" in self.headers):
            self.send_error(400)
            return False
        return True

    def _send(self, status, headers, data):
        if self.close_connection:
            headers = dict(headers, Connection="close")
        if self._reply_session is not None:
            download = isinstance(data, Download)
            with data.stack if download else nullcontext():
                length = data.length if download else len(data)
                block_size = BUFFER_SIZE if download else aead.MAX_PLAINTEXT
                wire_status = 200 if status in aead.BODYLESS_STATUSES else status
                headers = aead.outer_headers(headers, length, block_size=block_size, status=status)
                cipher = self._reply_session.frames(self.command, self.path, self._stream_id, status=status)
                self._sending = True
                self.send_response(wire_status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                for frame in cipher.encode(data.stream if download else data, length, block_size=block_size,
                                           verify=data.verify if download else None):
                    self.wfile.write(frame)
            return
        if isinstance(data, Download):
            return data.send(self, status, headers)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, value):
        self._send(*json_reply(status, value))

    def _allows_v1_source(self):
        ip = ip_address(self.client_address[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return ip.is_loopback or is_allowed_ip(str(ip), TAILNET_CIDRS)

    def _open_body(self, length, limit):
        sid = self.headers.get(HEADER_SESSION_ID)
        session = self.server.app._sessions.get(sid) if sid else None
        if session is None or session.version == 1:
            if aead.HEADER_STREAM_ID in self.headers or self.headers.get("Content-Type") == aead.CONTENT_TYPE:
                raise _TransportAuthError()
            if session is not None and not self._allows_v1_source():
                raise AdapterError(403, "encryption_required", "Mesh encryption is required on LAN")
            return self.rfile
        try:
            self._stream_id = aead.parse_stream_id(self.headers.get(aead.HEADER_STREAM_ID))
            self.headers = aead.inner_headers(self.headers)
        except ValueError:
            raise _TransportAuthError() from None
        inner = number(self.headers["Content-Length"]) if "Content-Length" in self.headers else None
        if length > limit + (1 << 20) or inner is not None and inner > limit:
            raise DropError(413, "Body exceeds size limit")
        self._request_session = session
        cipher = session.frames(self.command, self.path, self._stream_id)
        return cipher.reader(self.rfile, wire_length=length, length=inner)

    def _authorize(self, body=b"", *, legacy_diagnostics=False, **binding):
        app = self.server.app
        if legacy_diagnostics and HEADER_MAC not in self.headers and HEADER_SESSION_ID not in self.headers:
            result = app.mesh_verifier.verify(self.headers, self.command, self.path, body)
        else:
            result = app.mac_verifier.verify(self.headers, self.command, self.path, body, **binding)
        if not result.ok:
            raise _TransportAuthError()
        # Never encrypt a rejection for an unverified or replayed stream ID.
        self._reply_session = self._request_session
        return result.node_id

    def _chunk(self, query, source):
        headers = self.headers
        sid, offset, size = chunk_args(headers)
        digest = headers.get("X-HyperADE-Content-SHA256", "")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Expected a lowercase SHA-256 chunk digest")
        fields = {"session_id": sid, "offset": offset, "length": size}
        if query:
            if query != {k: str(v) for k, v in fields.items()}:
                raise ValueError("Signed chunk query must match the chunk headers")
            self._authorize(content_sha256=digest)
        else:
            metadata = encode_json(dict(fields, content_sha256=digest))
            self._authorize(metadata_sha256=hashlib.sha256(metadata).hexdigest())
        return self.server.app.drop_chunk(sid, offset, size, _CheckedChunk(source, self.connection, size, digest))

    def _stream(self, since, session_id, peer):
        app = self.server.app
        parent = peer in getattr(app, "_ephemeral_peers", ())

        def revoked():
            return self.server.listener_closed.is_set() or app._sessions.get(session_id) is None

        try:
            supported = self.headers.get(HEADERS["event_version"]) == EVENT_VERSION
            frames = app.events.frames(since, HEARTBEAT_INTERVAL, stop_when=revoked,
                                       event_types=EVENT_TYPES if supported else LEGACY_EVENT_TYPES)
        except AdapterError as exc:
            self.close_connection = True
            return self._json(exc.status, {"error": exc.code})
        headers = {"Content-Type": "text/event-stream", "Cache-Control": "no-store",
                   "X-Accel-Buffering": "no", "Transfer-Encoding": "chunked"}
        cipher = None
        if self._reply_session is not None:
            cipher = self._reply_session.frames(self.command, self.path, self._stream_id, status=200)
            headers = aead.outer_headers(headers, None)
        self._sending = True
        self.send_response(200)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()

        def send_chunk(data):
            self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")

        if parent:
            self.server.last_parent_frame = monotonic()
        try:
            if cipher:
                # Authenticate the subscription immediately, even on an idle event bus.
                send_chunk(cipher.seal(b""))
            for frame in frames:
                if revoked():
                    break
                if frame is None:
                    frame = b"event: heartbeat\ndata: " + encode_json(
                        {"type": "heartbeat", "seq": 0, "ts": utc_now(), "node_id": _node_id(app),
                         "adapter_id": "codex", "payload": {}}) + b"\n\n"
                if cipher:
                    for offset in range(0, len(frame), aead.MAX_PLAINTEXT):
                        send_chunk(cipher.seal(frame[offset:offset + aead.MAX_PLAINTEXT]))
                else:
                    send_chunk(frame)
                if parent:
                    self.server.last_parent_frame = monotonic()
            if revoked():
                self.close_connection = True
            if cipher:
                send_chunk(cipher.seal(b"", final=True))
            self.wfile.write(b"0\r\n\r\n")
        except (OSError, ValueError):
            self.close_connection = True

    def _route(self):
        app = self.server.app
        invalid_delete = self.command == "DELETE" and not (
            re.fullmatch("/node/v1" + WORKTREE_DELETE_PATH, self.path.partition("?")[0])
            or re.fullmatch("/node/v1" + OUTBOX_DELETE_PATH, self.path)
        )
        if invalid_delete and aead.HEADER_STREAM_ID not in self.headers:
            raise AdapterError(405, "method_not_allowed", "Unsupported deletion")
        parts, query = split_target(self.path)
        post = self.command == "POST"
        length = number(self.headers.get("Content-Length", "0"))
        chunk = post and parts == ["drop", "chunk"]
        media = post and parts == ["media"] and not query
        public = public_route(self.command, parts, query)
        limit = MAX_CHUNK if chunk else MAX_MEDIA if media else DEFAULT_MAX_JSON_BYTES
        if post and not query and len(parts) == 2 and parts[0] == "handoff":
            limit = HANDOFF_LIMITS.get(parts[1], limit)
        source = self.rfile if public else self._open_body(length, limit)
        if chunk:
            return self._json(*self._chunk(query, source))
        if self._request_session is not None:
            body = source.read((min(length, limit) if post else 0) + 1)
            if len(body) > limit:
                raise DropError(413, "Body exceeds size limit")
            if not post and body:
                raise ValueError("Unexpected body")
        else:
            if not post and length:
                raise ValueError("Unexpected body")
            if length > limit:
                raise DropError(413, "Body exceeds size limit")
            body = source.read(length) if length else b""
            if len(body) != length:
                raise ValueError("Incomplete body")
        if public and not post:
            return self._json(200, dict(app.public_health(), node_id=_node_id(app)))
        if public and parts == ["pair"]:
            payload = json_body(body)
            if payload.keys() not in ({"code", "peer"}, {"code", "peer", "mutual_node"}):
                raise ValueError("Expected pairing code and peer")
            peer, ip = payload["peer"], ip_address(self.client_address[0])
            mutual = payload.get("mutual_node")
            descriptors = (peer, mutual) if "mutual_node" in payload else (peer,)
            if (not ip.is_loopback and any(not isinstance(row, dict) or row.get("tailscale_ip") != str(ip)
                                          for row in descriptors)) or ("mutual_node" in payload and mutual is None):
                peer = None
            options = {"mutual_node": mutual} if "mutual_node" in payload else {}
            reply = app.redeem_pairing_code(payload["code"], peer, **options)
            return self._json(200 if reply["paired"] else 403, reply)
        if public and parts[0] == "handshake":
            if parts == ["handshake", "v2"]:
                if not aead.is_available():
                    return self._json(501, {"error": "optional_crypto_required"})
                accept = getattr(app, "accept_handshake_v2", None)
                if accept is None:
                    return self._json(404, {"error": "not_found"})
            else:
                if not self._allows_v1_source():
                    return self._json(403, {"error": "encryption_required"})
                accept = app.accept_handshake
            payload = json_body(body)
            try:
                return self._json(200, accept(payload))
            except (ValueError, TypeError):
                raise _TransportAuthError() from None
        diagnostics = not post and not query and len(parts) == 3 and parts[0] == "agents" and parts[2] == "health"
        # Only the existing adapter health diagnostic can use legacy signatures.
        peer = self._authorize(body, legacy_diagnostics=True) if diagnostics else self._authorize(body)
        if invalid_delete:
            raise AdapterError(405, "method_not_allowed", "Unsupported deletion")
        if post and parts == ["pair", "confirm"] and not query:
            payload = json_body(body)
            challenge_id = payload.get("challenge_id")
            if (payload.keys() != {"challenge_id"} or not isinstance(challenge_id, str)
                    or not re.fullmatch(r"[0-9a-f]{32}", challenge_id)):
                raise ValueError("Invalid pairing confirmation")
            return self._json(200, app.confirm_pairing(peer, challenge_id))
        if not post and parts == ["status"] and not query:
            return self._json(200, dict(app.health(), node_id=_node_id(app)))
        session_id = self.headers.get(HEADER_SESSION_ID)
        if not post and parts == ["events"] and not query.keys() - {"since"}:
            return self._stream(number(query["since"], 20) if "since" in query else None, session_id, peer)
        return self._send(*dispatch(app, self.command, parts, query, self.headers, body,
                                    remote_peer=peer, remote_session=session_id, borrowed=self.server.borrowed))

    def do_GET(self):
        # One handler can serve multiple requests, including handshakes, on a pooled connection.
        self._request_session = self._reply_session = None
        self._sending = False
        try:
            self._route()
        except AdapterError as exc:
            self._reject(exc.status, exc.code, exc.message, transport_auth=isinstance(exc, _TransportAuthError))
        except DropError as exc:
            self._reject(exc.status, "request_rejected", exc.message)
        except ValueError:
            self._reject(400, "invalid_request", "Invalid request")
        except TimeoutError:
            self._reject(408, "timeout", "Body read timed out")
        except ConnectionError:
            self.close_connection = True
        except OSError:
            self._reject(500, "io_error", "Node I/O error")

    do_POST = do_DELETE = do_GET

    def _reject(self, status, code, message, *, transport_auth=False):
        self.close_connection = True
        if self._sending:
            # Headers (and potentially a frame nonce) have already been used.
            return
        status, headers, body = json_reply(status, {"error": code, "message": message})
        if transport_auth:
            headers["X-HyperADE-Auth-Failed"] = "1"
        try:
            self._send(status, headers, body)
        except OSError:
            pass

class NodeServer(BorrowedListener, ThreadingHTTPServer):
    def __init__(self, app, host="127.0.0.1", port=18090, *, owns_app=True):
        if not owns_app and (not tailnet_ipv4(host) or type(port) is not int or not 1024 <= port <= 65535):
            raise ValueError("Embedded Node requires a Tailscale IPv4 and a valid port")
        self.app, self._slots = app, BoundedSemaphore(64)
        self.last_parent_frame = 0.0
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), _Handler, borrowed=not owns_app)

    def shutdown_after_grace(self, seconds, stop_requested=None):
        deadline = monotonic() + seconds
        while not self.listener_closed.is_set():
            # Only the SSH wrapper permits a reattached, authenticated Hub
            # event stream to renew the lease after the original stdin EOF.
            if stop_requested:
                deadline = max(deadline, self.last_parent_frame + seconds)
            remaining = deadline - monotonic()
            if remaining <= 0 or (stop_requested and stop_requested()):
                self.shutdown()
                return
            self.listener_closed.wait(min(remaining, .25 if stop_requested else TIMEOUT_MAX))

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def server_close(self):
        try:
            super().server_close()
        finally:
            if self.borrowed:
                self.app.events.wake()
            else:
                self.app.close()
