"""Bounded HTTP/1.1 transport for NodeApp."""

import hashlib
import hmac
import re
from http.client import LineTooLong
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from threading import BoundedSemaphore
from urllib.parse import parse_qs, unquote

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox import ArtifactMissing
from hyperade_drop import HEADER_OFFSET, HEADER_SESSION, ChunkInput, DropError
from hyperade_drop.protocol import validate_chunk_headers, validate_session_id
from hyperade_mesh_auth import HEADER_MAC, HEADER_SESSION_ID, is_allowed_ip
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES, decode_json, encode_json

from .app import MAX_MEDIA

_PREFIX = "/node/v1/"

def _query(raw):
    if not raw:
        return {}
    parsed = parse_qs(raw, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=4)
    if any(len(values) != 1 for values in parsed.values()):
        raise ValueError("Duplicate query parameter")
    return {key: values[0] for key, values in parsed.items()}

def _number(value, digits=10):
    if not re.fullmatch(rf"[0-9]{{1,{digits}}}", value):
        raise ValueError("Invalid decimal field")
    return int(value)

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
        super().__init__(stream, sock, size, timeout=15)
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

    def _send(self, status, data, headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, value):
        headers = {"Content-Type": "application/json", "Cache-Control": "no-store"}
        if self.close_connection:
            headers["Connection"] = "close"
        self._send(status, encode_json(value), headers)

    def _authorize(self, body=b"", *, content_fallback=None, **binding):
        app = self.server.app
        if binding or HEADER_MAC in self.headers or HEADER_SESSION_ID in self.headers:
            verify = app.mac_verifier.verify
            result = verify(self.headers, self.command, self.path, body, **binding)
            if content_fallback is not None and result.error == "invalid_mac":
                result = verify(self.headers, self.command, self.path, body, content_sha256=content_fallback)
        else:
            result = app.mesh_verifier.verify(self.headers, self.command, self.path, body)
        if not result.ok:
            raise AdapterError(401, "unauthorized", "Authentication failed")

    def _chunk(self, query):
        headers = self.headers
        sid, offset, size = validate_chunk_headers(headers.get(HEADER_SESSION), headers.get(HEADER_OFFSET),
                                                   headers.get("Content-Length"), headers.get("Content-Type"), None)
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
            self._authorize(metadata_sha256=hashlib.sha256(metadata).hexdigest(), content_fallback=digest)
        return self.server.app.drop_chunk(sid, offset, size, _CheckedChunk(self.rfile, self.connection, size, digest))

    def _stream(self, since):
        self.send_response(200)
        for key, value in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-store"),
                           ("X-Accel-Buffering", "no"), ("Transfer-Encoding", "chunked")):
            self.send_header(key, value)
        self.end_headers()
        try:
            for event in self.server.app.stream_events(since):
                frame = (b": heartbeat\n\n" if event is None else
                         f"id: {event.seq}\n".encode("ascii") + b"data: " + encode_json(event.to_dict()) + b"\n\n")
                self.wfile.write(f"{len(frame):x}\r\n".encode("ascii") + frame + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
        except (OSError, ValueError):
            self.close_connection = True

    def _agent(self, parts, query, payload):
        app = self.server.app
        match self.command, parts:
            case "GET", [aid, "threads"] if query.keys() <= {"cursor", "limit"}:
                limit = _number(query.get("limit", "40"), 3)
                if not 1 <= limit <= 200:
                    raise ValueError("Invalid thread limit")
                return app.list_threads(aid, cursor=query.get("cursor"), limit=limit)
            case "GET", [aid, "workspaces"] if not query:
                return app.list_workspaces(aid)
            case "GET", [aid, "health"] if not query:
                return app.agent_health(aid)
            case "GET", [aid, "threads", tid] if not query:
                return app.get_thread(aid, tid)
            case "POST", [aid, "turns"] if not query:
                return app.start_turn(aid, payload)
            case "POST", [aid, "threads", tid, ("steer" | "stop") as action] if not query:
                text = payload.get("text", "")
                if payload.keys() - {"text"} or not isinstance(text, str):
                    raise ValueError("Expected optional text")
                return app.steer_or_stop(aid, tid, action, text)
            case "POST", [aid, "threads", tid, "approve"] if not query:
                if payload.keys() != {"request_id", "decision"} or not isinstance(payload["request_id"], str):
                    raise ValueError("Expected request_id and decision")
                return app.answer_approval(aid, tid, payload["request_id"], payload["decision"])
        raise AdapterError(404, "not_found", "Unknown route")

    def _route(self):
        app = self.server.app
        path, _, raw_query = self.path.partition("?")
        if not path.startswith(_PREFIX):
            raise AdapterError(404, "not_found", "Unknown route")
        parts = [unquote(p, errors="strict") for p in path[len(_PREFIX):].split("/")]
        query = _query(raw_query)
        post = self.command == "POST"
        length = _number(self.headers.get("Content-Length", "0"))
        if (not post and length) or any(not p or any(ord(c) < 32 for c in p) for p in parts):
            raise ValueError("Invalid request target or body")
        if post and parts == ["drop", "chunk"]:
            return self._json(*self._chunk(query))
        media = post and parts == ["media"] and not query
        public = not query and (parts == ["health"] if not post else parts in (["pair"], ["handshake"]))
        if length > (MAX_MEDIA if media else DEFAULT_MAX_JSON_BYTES):
            raise DropError(413, "Body exceeds size limit")
        if media and self.headers.get("Content-Type", "").lower() != "application/octet-stream":
            raise DropError(415, "Expected application/octet-stream")
        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            raise ValueError("Incomplete body")
        if not public:
            self._authorize(body)
        if media:
            return self._json(201, app.save_media(self.headers.get("X-HyperADE-Media-Name"), body))
        payload = decode_json(body) if body else {}
        if not isinstance(payload, dict):
            raise AdapterError(400, "invalid_request", "Expected a JSON object")
        if public and not post:
            return self._json(200, app.health())
        if public and parts == ["pair"]:
            if payload.keys() != {"code", "peer"}:
                raise ValueError("Expected pairing code and peer")
            peer, ip = payload["peer"], ip_address(self.client_address[0])
            if not ip.is_loopback and (not isinstance(peer, dict) or peer.get("tailscale_ip") != str(ip)):
                peer = None
            reply = app.redeem_pairing_code(payload["code"], peer)
            return self._json(200 if reply["paired"] else 403, reply)
        if public and parts == ["handshake"]:
            try:
                return self._json(200, app.accept_handshake(payload))
            except (ValueError, TypeError):
                raise AdapterError(401, "unauthorized", "Handshake rejected") from None
        if len(parts) >= 3 and parts[0] == "agents":
            value = self._agent(parts[1:], query, payload)
            return self._json(200, {"ok": True} if value is None else value)
        if not post and parts == ["events"] and not query.keys() - {"since"}:
            return self._stream(_number(query.get("since", "0"), 20))
        if not post and not query and len(parts) == 3 and parts[0] == "artifacts":
            return self._send(200, *app.read_artifact(*parts[1:]))
        match post, parts:
            case False, ["drop", "recent"] if not query:
                return self._json(200, app.drop_recent())
            case True, ["drop", "init"] if not query:
                return self._json(*app.drop_init(payload))
            case True, ["drop", ("finish" | "cancel") as op] if not query:
                call = app.drop_finish if op == "finish" else app.drop_cancel
                return self._json(*call(validate_session_id(payload)))
        raise AdapterError(404, "not_found", "Unknown route")

    def do_GET(self):
        try:
            self._route()
        except AdapterError as exc:
            self._reject(exc.status, exc.code, exc.message)
        except DropError as exc:
            self._reject(exc.status, "request_rejected", exc.message)
        except ArtifactMissing:
            self._reject(404, "not_found", "Artifact unavailable")
        except ValueError:
            self._reject(400, "invalid_request", "Invalid request")
        except TimeoutError:
            self._reject(408, "timeout", "Body read timed out")
        except ConnectionError:
            self.close_connection = True
        except OSError:
            self._reject(500, "io_error", "Node I/O error")

    do_POST = do_GET

    def _reject(self, status, code, message):
        self.close_connection = True
        self._json(status, {"error": code, "message": message})

class NodeServer(ThreadingHTTPServer):
    def __init__(self, app, host="127.0.0.1", port=18090):
        self.app, self._slots = app, BoundedSemaphore(64)
        super().__init__((host, port), _Handler)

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
            self.app.close()
