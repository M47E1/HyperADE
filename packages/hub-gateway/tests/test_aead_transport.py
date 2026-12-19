"""Two-ended mesh transport tests. Only loopback sockets and disposable test identities."""

import hashlib
import io
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, nullcontext
from dataclasses import asdict
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hyperade_adapter_base import AdapterError, AgentEvent, utc_now
from hyperade_drop import HEADER_OFFSET, HEADER_SESSION
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.remote import PREFIX, CursorReset, RemoteNode, _Connection
from hyperade_mesh_auth import (
    ClientHandshake,
    ServerHello,
    SessionStore,
    StreamExhausted,
    aead,
    format_public_key,
    generate_keypair,
    sign_session_request,
)
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_node_agent.server import _Handler
from hyperade_protocol import decode_json, encode_json
from test_hub_gateway import running

HANDSHAKE = PREFIX + "/handshake"
V2 = HANDSHAKE + "/v2"
STATUS = PREFIX + "/status"
DROP = PREFIX + "/drop/"
JSON = {"Content-Type": "application/json"}
HAS_CRYPTO = aead.is_available()


class RecordingHandler(_Handler):
    def _route(self):
        self.server.seen.append((self.path, self.headers.get(aead.HEADER_STREAM_ID)))
        if self.path == V2 and self.server.reject_v2:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_error(self.server.reject_v2)
            return
        return super()._route()

    def _send(self, status, headers, data):
        if self._reply_session and self.server.plaintext:
            # Simulate stripping the encrypted envelope, including forged auth failures.
            self._reply_session = None
            status, headers, data = self.server.plaintext, JSON | {"X-HyperADE-Auth-Failed": "1"}, b'{"ok":true}'
        elif self._reply_session and self.server.override_status is not None:
            status, headers, data = self.server.override_status, {}, b""
        return super()._send(status, headers, data)

    def send_header(self, key, value):
        if key == aead.INNER_STATUS and self.server.tamper_inner_status is not None:
            value = self.server.tamper_inner_status
        if key in ("Content-Type", "Content-Length", "Content-Range", "Content-Disposition",
                   "Transfer-Encoding", aead.INNER_TYPE, aead.INNER_LENGTH, aead.INNER_STATUS):
            self.server.sent.append((self.path, key, value))
        return super().send_header(key, value)


class TransportFixture(unittest.TestCase):
    drop = False

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.seed, public = generate_keypair()
        seed, self.key = generate_keypair()
        options = {"data_dir": self.root, "adapters": {}, "private_seed": seed, "allowed_roots": (),
                   "drop_enabled": self.drop}
        if self.drop:
            self.app = NodeApp("desk", **options)
        else:
            # The socket-only cases do not depend on the OS directory-handle policy.
            with patch("hyperade_node_agent.app.is_plain_local", return_value=True):
                self.app = NodeApp("desk", **options)
        self.app.register_peer({"id": "client", "name": "Client", "public_key": format_public_key(public),
                                "tailscale_ip": "127.0.0.1", "port": 18089})
        server = NodeServer(self.app, port=0)
        server.RequestHandlerClass = RecordingHandler
        server.seen, server.sent = [], []
        server.reject_v2 = server.plaintext = server.override_status = server.tamper_inner_status = None
        self.server = self.stack.enter_context(running(server))
        self.peer = {"id": "desk", "name": "Desk", "public_key": self.app.public_key, "adapters": [],
                     "tailscale_ip": "127.0.0.1", "port": server.server_port}

    def client(self, **opts):
        client = RemoteNode(self.peer | opts, "client", self.seed, timeout=5)
        self.stack.callback(client.close)
        return client

    def raw(self, method, path, body, headers):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
            conn.request(method, path, body, headers)
            with conn.getresponse() as response:
                return response.status, response.headers, response.read()

    def paths(self):
        return [path for path, _ in self.server.seen]

    def post(self, client, path, value, expected=200):
        status, _, data = client.request("POST", path, JSON, encode_json(value))
        self.assertEqual(status, expected, data[:128])
        return decode_json(data)


class NegotiationTests(TransportFixture):
    PROTECTED = (
        {}, {"transport": "loopback"}, {"transport": "tailscale", "tailscale_ip": "100.64.1.2"},
        {"transport": "reverse_tunnel"}, {"transport": "ssh"},
    )
    BLOCKED = (
        {"transport": "lan"}, {"transport": "unknown"}, {"require_encryption": True},
        {"transport": "ssh", "require_encryption": True}, {"tailscale_ip": "192.168.1.12"}, {"tailscale_ip": "fd01::1"},
        *({"transport": label, "tailscale_ip": "192.168.1.12"}
          for label in ("loopback", "tailscale", "ssh", "reverse_tunnel")),
        {"transport": "tailscale", "tailscale_ip": "fd01::1"},
        {"transport": "loopback", "tailscale_ip": "::ffff:10.0.0.1"},
        {"transport": "tailscale", "tailscale_ip": "127.0.0.1"},
        {"transport": "loopback", "tailscale_ip": "100.64.1.2"},
        {"transport": "ssh", "tailscale_ip": "100.64.1.2"},
    )

    def setUp(self):
        super().setUp()

        # Exercise the configured IP policy, but dial only the loopback fixture.
        def dial(peer, timeout, stopped):
            return _Connection(dict(peer, tailscale_ip="127.0.0.1"), timeout, stopped)

        self.stack.enter_context(patch("hyperade_hub_gateway.remote._Connection", dial))

    def test_missing_optional_backend_and_legacy_address_classification(self):
        with patch.object(aead, "is_available", return_value=False) if HAS_CRYPTO else nullcontext():
            for opts in self.BLOCKED:
                with self.subTest(opts=opts):
                    with self.assertRaises(AdapterError) as error:
                        self.client(**opts).refresh_adapters()
                    self.assertEqual((error.exception.status, error.exception.code), (501, "optional_crypto_required"))
            with closing(RemoteNode(self.peer, "client", self.seed, require_encryption=True)) as strict:
                with self.assertRaises(AdapterError) as error:
                    strict.refresh_adapters()
                self.assertEqual(error.exception.code, "optional_crypto_required")
            self.assertFalse(self.paths())
            status, _, body = self.raw("POST", V2, b"{}", JSON)
            self.assertEqual((status, decode_json(body)), (501, {"error": "optional_crypto_required"}))
            for opts in self.PROTECTED:
                client = self.client(**opts)
                client.refresh_adapters()
                self.assertEqual(client.store.get(client.sid).version, 1)
            expected = [V2] + [HANDSHAKE, STATUS] * len(self.PROTECTED)
            self.assertEqual(self.paths(), expected)
            client.require_encryption = True
            with self.assertRaises(AdapterError):
                client.refresh_adapters()
            self.assertEqual(self.paths(), expected)
            self.assertTrue(self.client(tailscale_ip="100.64.1.2")._allow_v1())
            self.assertTrue(self.client(tailscale_ip="fd7a:115c:a1e0::2")._allow_v1())

    def test_only_404_and_405_allow_fallback_on_protected_transports(self):
        # Simulate availability for negotiation only; the old peer never selects a cipher.
        with nullcontext() if HAS_CRYPTO else patch.object(aead, "is_available", return_value=True):
            for code in (404, 405):
                self.server.reject_v2 = code
                for opts in self.PROTECTED:
                    client = self.client(**opts)
                    client.refresh_adapters()
                    self.assertEqual(client.store.get(client.sid).version, 1)
                    self.assertEqual(self.paths()[-3:], [V2, HANDSHAKE, STATUS])
                for opts in self.BLOCKED:
                    with self.subTest(code=code, opts=opts):
                        before = len(self.paths())
                        with self.assertRaises(AdapterError) as error:
                            self.client(**opts).refresh_adapters()
                        self.assertEqual((error.exception.status, error.exception.code), (502, "encryption_required"))
                        self.assertEqual(self.paths()[before:], [V2])
            for code in (400, 401, 403, 500, 501):
                self.server.reject_v2 = code
                before = len(self.paths())
                with self.assertRaises((AdapterError, ValueError)):
                    self.client(transport="loopback").refresh_adapters()
                self.assertEqual(self.paths()[before:], [V2])

    def test_node_v1_handshake_requires_protected_tcp_source(self):
        def handshake(ip, version=1):
            def finish(sock, address):
                RecordingHandler(sock, (ip, address[1]), self.server)

            # Admit the simulated source at ingress; only v1 should be restricted further.
            self.app.allowed_cidrs = (ip,)
            hello = ClientHandshake("client", "desk", self.seed, self.key, SessionStore(), version=version)
            with patch.object(self.server, "finish_request", finish):
                status, _, body = self.raw("POST", HANDSHAKE if version == 1 else V2, encode_json(asdict(hello.hello)),
                                           JSON | {"X-Forwarded-For": "127.0.0.1"})
            return status, decode_json(body)

        for ip in ("192.168.1.2", "fd12::2", "::ffff:10.0.0.1", "203.0.113.2"):
            with self.subTest(ip=ip):
                self.assertEqual(handshake(ip), (403, {"error": "encryption_required"}))
        for ip in ("127.0.0.1", "::1", "100.64.1.2", "fd7a:115c:a1e0::2", "::ffff:127.0.0.1", "::ffff:100.64.1.2"):
            with self.subTest(ip=ip):
                self.assertEqual(handshake(ip)[0], 200)
        self.assertEqual(handshake("192.168.1.2", version=2)[0], 200 if HAS_CRYPTO else 501)

    def test_node_rejects_existing_v1_session_over_lan(self):
        self.app.allowed_cidrs = ("127.0.0.1", "192.168.1.2", "::ffff:10.0.0.1")
        hello = ClientHandshake("client", "desk", self.seed, self.key, SessionStore(), version=1)
        status, _, body = self.raw("POST", HANDSHAKE, encode_json(asdict(hello.hello)), JSON)
        self.assertEqual(status, 200)
        session = hello.finish(ServerHello(**decode_json(body)))
        for ip, expected in (("192.168.1.2", 403), ("::ffff:10.0.0.1", 403), ("127.0.0.1", 200)):
            def finish(sock, address, src=ip):
                RecordingHandler(sock, (src, address[1]), self.server)

            headers = sign_session_request(session, "GET", STATUS, b"") | {"X-Forwarded-For": "127.0.0.1"}
            with patch.object(self.server, "finish_request", finish):
                code, _, reply = self.raw("GET", STATUS, b"", headers)
            self.assertEqual(code, expected)
            if expected == 403:
                self.assertEqual(decode_json(reply)["error"], "encryption_required")
        # An unread POST body from LAN is also rejected before body consumption.
        post_headers = sign_session_request(session, "POST", PREFIX + "/pair/confirm", b"{}") | JSON
        with patch.object(self.server, "finish_request",
                          lambda s, a: RecordingHandler(s, ("192.168.1.2", a[1]), self.server)):
            code, _, reply = self.raw("POST", PREFIX + "/pair/confirm", b"{}", post_headers)
        self.assertEqual((code, decode_json(reply)["error"]), (403, "encryption_required"))

    def test_pinned_write_stops_after_stream_exhaustion_rekeys(self):
        client = self.client()
        pinned = client._session().session_id
        # Exhaustion during signing, after the session store returned a live session.
        with (patch("hyperade_hub_gateway.remote.sign_session_request", side_effect=StreamExhausted) as sign,
              self.assertRaises(AdapterError) as error):
            client.request("POST", PREFIX + "/pair/confirm", JSON, b"{}", expected_session=pinned)
        self.assertNotEqual(client.sid, pinned)
        self.assertEqual((error.exception.status, error.exception.code), (409, "node_changed"))
        sign.assert_called_once()
        self.assertNotIn(PREFIX + "/pair/confirm", self.paths())

    def test_distinct_strict_handshake_endpoints_and_replay(self):
        def hello(version):
            client = ClientHandshake("client", "desk", self.seed, self.key, SessionStore(), version=version)
            return asdict(client.hello)

        v1, v2 = hello(1), hello(2)
        self.assertEqual(self.raw("POST", HANDSHAKE, encode_json(v2), JSON)[0], 401)
        status, _, raw = self.raw("POST", HANDSHAKE, encode_json(v1), JSON)
        self.assertEqual((status, set(decode_json(raw))), (200, {"ephemeral", "signature", "ttl_seconds"}))
        if not HAS_CRYPTO:
            self.assertEqual(self.raw("POST", V2, encode_json(v2), JSON)[0], 501)
            return
        for bad in (v1, v2 | {"unexpected": True}, v2 | {"ciphers": []}, v2 | {"version": 1}):
            self.assertEqual(self.raw("POST", V2, encode_json(bad), JSON)[0], 401)
        status, _, raw = self.raw("POST", V2, encode_json(v2), JSON)
        self.assertEqual((status, set(decode_json(raw))),
                         (200, {"version", "ephemeral", "ttl_seconds", "cipher", "signature"}))
        self.assertEqual(self.raw("POST", V2, encode_json(v2), JSON)[0], 401)


@unittest.skipUnless(HAS_CRYPTO, "optional cryptography backend required")
class EncryptedTests(TransportFixture):
    def test_empty_get_mac_envelope_and_replay(self):
        client = self.client(transport="lan")
        session = client._session()
        self.assertEqual((self.paths(), session.version), ([V2], 2))
        auth = sign_session_request(session, "GET", STATUS)
        stream = int(auth[aead.HEADER_STREAM_ID])
        packet = session.frames("GET", STATUS, stream).seal(b"", final=True)
        self.assertEqual(len(packet), 21)
        headers = aead.outer_headers(auth, 0)
        bare = {k: v for k, v in auth.items() if k != aead.HEADER_STREAM_ID}
        self.assertEqual(self.raw("GET", STATUS, b"", bare)[0], 401)
        self.assertEqual(self.raw("GET", STATUS, b"", auth)[0], 401)
        status, incoming, raw = self.raw("GET", STATUS, packet, headers)
        self.assertEqual((status, incoming["Content-Type"], incoming[aead.INNER_TYPE]),
                         (200, aead.CONTENT_TYPE, "application/json"))
        self.assertNotIn(self.app.public_key.encode(), raw)
        response = session.frames("GET", STATUS, stream, status=200).reader(io.BytesIO(raw)).read()
        self.assertEqual(decode_json(response)["public_key"], self.app.public_key)
        status, incoming, _ = self.raw("GET", STATUS, packet, headers)
        self.assertEqual((status, incoming["Content-Type"]), (401, "application/json"))

    def test_mixed_sessions_rekey_metadata_and_revoke(self):
        legacy = self.client(transport="loopback")
        with patch.object(aead, "is_available", return_value=False):
            legacy.refresh_adapters()
        client = self.client(transport="loopback")
        client.refresh_adapters()
        client.refresh_adapters(metadata=True)
        self.assertEqual(self.paths(), [HANDSHAKE, STATUS, V2, STATUS, STATUS])
        self.assertEqual(legacy.store.get(legacy.sid).version, 1)
        first = client.sid
        client.store.get(first)._streams.next_stream_id = 1 << 60
        client.refresh_adapters()
        self.assertNotEqual(first, client.sid)
        old = client.sid
        self.app._sessions.revoke(old)
        client.refresh_adapters()
        self.assertNotEqual(old, client.sid)
        self.assertEqual(self.paths().count(V2), 3)
        self.assertEqual(client.request("DELETE", STATUS, {}, None)[0], 405)
        self.post(client, PREFIX + "/mesh/revoke", {"peer_id": "other"}, 403)
        self.assertTrue(client.revoke())
        for sid in (first, client.sid, legacy.sid):
            self.assertIsNone(self.app._sessions.get(sid))
        with self.assertRaises(ValueError):
            client.refresh_adapters()

    def test_plaintext_cannot_confirm_a_write_or_trigger_its_replay(self):
        client = self.client()
        client.refresh_adapters()
        path = PREFIX + "/pair/confirm"
        for index, status in enumerate((200, 403, 401), 1):
            self.server.plaintext = status
            with self.subTest(status=status), self.assertRaises(ValueError):
                self.post(client, path, {"challenge_id": "00" * 16})
            self.assertEqual(self.paths().count(path), index)
        gw = SimpleNamespace(remote={"desk": client})
        self.server.plaintext = 401
        before = self.paths().count(path)
        self.assertFalse(Gateway._confirm_remote_pair(gw, "desk", "00" * 16))
        self.assertEqual(self.paths().count(path), before + 1)

    def test_bodyless_statuses_wrap_authenticated_final_and_reject_tamper(self):
        client = self.client()
        client.refresh_adapters()
        for code in (204, 205, 304):
            self.server.sent.clear()
            self.server.override_status = code
            with self.subTest(code=code), client._signed("GET", STATUS, {}, None) as response:
                self.assertEqual((response.status, response.read()), (code, b""))
                self.assertNotIn(aead.INNER_STATUS, {k for k, _ in response.getheaders()})
                self.assertIn((STATUS, "Content-Length", "21"), self.server.sent)
                self.assertIn((STATUS, aead.INNER_STATUS, str(code)), self.server.sent)
        self.server.override_status = 204
        for forged in ("304", "200", "999", "0204"):
            self.server.tamper_inner_status = forged
            with self.subTest(forged=forged), self.assertRaises(ValueError):
                with client._signed("GET", STATUS, {}, None):
                    pass

    def test_sse_split_event_concurrent_streams_and_revocation_eof(self):
        client = self.client(transport="lan")
        self.stack.enter_context(patch.object(client, "schedule_adapters"))
        with self.assertRaises(CursorReset):
            next(client.events(100))
        text = "x" * (aead.MAX_PLAINTEXT + 10)
        self.app.events.publish("codex", AgentEvent(0, utc_now(), "desk", "codex", "turn.delta", {"text": text}, "t"))
        stream = client.events(0)
        self.stack.callback(stream.close)
        self.assertEqual(next(stream)["payload"]["text"], text)
        self.assertIn((PREFIX + "/events?since=0", "Transfer-Encoding", "chunked"), self.server.sent)
        self.assertIn((PREFIX + "/events?since=0", aead.INNER_TYPE, "text/event-stream"), self.server.sent)

        def request(index):
            if index % 2:
                self.post(client, PREFIX + "/pair/confirm", {"challenge_id": "01" * 16}, 409)
            else:
                self.assertEqual(client.request("GET", STATUS, {}, None)[0], 200)

        with ThreadPoolExecutor(5) as pool:
            list(pool.map(request, range(20)))
        self.assertTrue(client.revoke())
        self.assertIsNone(next(stream, None))  # A clean, authenticated FINAL, not just a socket close.
        ids = [int(stream_id) for path, stream_id in self.server.seen if path != V2]
        self.assertEqual(sorted(ids), list(range(1, 24)))
        self.assertEqual(self.paths().count(V2), 1)


@unittest.skipUnless(HAS_CRYPTO, "optional cryptography backend required")
class EncryptedDropTests(TransportFixture):
    drop = True

    @staticmethod
    def chunk(sid, offset, data):
        digest = hashlib.sha256(data).hexdigest()
        headers = {HEADER_SESSION: sid, HEADER_OFFSET: str(offset), "Content-Length": str(len(data)),
                   "Content-Type": "application/octet-stream", "X-HyperADE-Content-SHA256": digest}
        metadata = encode_json({"session_id": sid, "offset": offset, "length": len(data), "content_sha256": digest})
        return headers, {"metadata_sha256": hashlib.sha256(metadata).hexdigest()}

    def test_streamed_chunks_range_and_empty_416(self):
        client = self.client(transport="lan")
        data = bytes(range(256)) * 4096
        spec = {"name": "mesh.bin", "size": len(data)}
        sid = self.post(client, DROP + "init", spec, 201)["session_id"]
        for offset in (0, len(data) // 2):
            part = data[offset:offset + len(data) // 2]
            headers, binding = self.chunk(sid, offset, part)
            status, _, raw = client.request("POST", DROP + "chunk", headers, io.BytesIO(part), binding=binding)
            self.assertEqual((status, decode_json(raw)["received"]), (200, offset + len(part)))
        self.post(client, DROP + "finish", {"session_id": sid}, 201)
        item = self.app.outbox.share({"source": "drop", "name": spec["name"]}, allow_drop=True)
        target = DROP + "download/" + item["share_id"]
        for byte_range, want, expected in ((None, 200, data), ("bytes=31-400000", 206, data[31:400001]),
                                           ("bytes=2000000-", 416, b"")):
            request = {"Range": byte_range} if byte_range else {}
            status, headers, download = client.request("GET", target, request, None)
            result = io.BytesIO()
            with download.stack:
                download.write_to(result.write)
            self.assertEqual((status, download.length, result.getvalue()), (want, len(expected), expected))
            outer = {key: value for path, key, value in self.server.sent if path == target}
            self.assertEqual(outer["Content-Type"], aead.CONTENT_TYPE)
            self.assertEqual(int(outer[aead.INNER_LENGTH]), len(expected))
            self.assertGreater(int(outer["Content-Length"]), len(expected))
            self.assertEqual(outer["Content-Disposition"], headers["Content-Disposition"])
            if want == 206:
                self.assertEqual(headers["Content-Range"], f"bytes 31-400000/{len(data)}")
        self.assertEqual(client.request("DELETE", DROP + "outbox/" + item["share_id"], {}, None)[0], 200)

    def test_upload_and_range_download_while_event_stream_is_open(self):
        client = self.client(transport="lan")
        self.stack.enter_context(patch.object(client, "schedule_adapters"))
        self.app.events.publish("codex", AgentEvent(0, utc_now(), "desk", "codex", "turn.started", {}, "t"))
        events = client.events(0)
        self.stack.callback(events.close)
        self.assertEqual(next(events)["seq"], 1)
        data = b"transport" * 65536
        (self.app.outbox.directory / "source.bin").write_bytes(data)
        item = self.app.outbox.share({"source": "outbox", "name": "source.bin"})
        sid = self.post(client, DROP + "init", {"name": "copy.bin", "size": len(data)}, 201)["session_id"]
        headers, binding = self.chunk(sid, 0, data)
        with ThreadPoolExecutor(3) as pool:
            upload = pool.submit(client.request, "POST", DROP + "chunk", headers, io.BytesIO(data), binding=binding)
            download = pool.submit(client.request, "GET", DROP + "download/" + item["share_id"],
                                   {"Range": "bytes=1-"}, None)
            refresh = pool.submit(client.refresh_adapters, metadata=True)
            status, _, stream = download.result(timeout=8)
            received = io.BytesIO()
            with stream.stack:
                stream.write_to(received.write)
            self.assertEqual((status, received.getvalue()), (206, data[1:]))
            self.assertEqual(upload.result(timeout=8)[0], 200)
            refresh.result(timeout=8)
        self.post(client, DROP + "finish", {"session_id": sid}, 201)
        self.assertEqual((self.app.drop_dir / "copy.bin").read_bytes(), data)
        self.assertTrue(client.revoke())
        self.assertIsNone(next(events, None))
        self.assertEqual(self.paths().count(V2), 1)
        ids = [int(stream_id) for path, stream_id in self.server.seen if path != V2]
        self.assertEqual(sorted(ids), list(range(1, 8)))

    def test_uncommitted_drop_rewinds_on_truncation_tag_failure_or_tail(self):
        client = self.client()
        data = b"chunk" * 30000
        sid = self.post(client, DROP + "init", {"name": "test.bin", "size": len(data)}, 201)["session_id"]
        session = client.store.get(client.sid)
        path = DROP + "chunk"
        for failure in ("missing", "tag", "tail"):
            headers, binding = self.chunk(sid, 0, data)
            auth = sign_session_request(session, "POST", path, **binding)
            stream = int(auth[aead.HEADER_STREAM_ID])
            cipher = session.frames("POST", path, stream)
            wire = cipher.seal(data[:65536]) + cipher.seal(data[65536:])
            if failure != "missing":
                wire += cipher.seal(b"", final=True)
                wire = wire + b"x" if failure == "tail" else wire[:-1] + bytes([wire[-1] ^ 1])
            headers = aead.outer_headers(headers | auth, len(data)) | {"Content-Length": str(len(wire))}
            status, incoming, raw = self.raw("POST", path, wire, headers)
            self.assertEqual((status, incoming["Content-Type"]), (400, aead.CONTENT_TYPE))
            error = session.frames("POST", path, stream, status=status).reader(io.BytesIO(raw)).read()
            self.assertIn("error", decode_json(error))
            self.assertEqual(self.post(client, DROP + "status", {"session_id": sid})["received"], 0)
