"""Composer routes: private preferences, ingress ordering and a disposable STT peer."""

from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from hyperade_hub_gateway import stt
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer, Handler
from test_hub_gateway import AGENT, TOKEN, request, running

CONFIG = "/api/stt/config"
TRANSCRIBE = "/api/stt/transcribe"
TEMPLATES = "/api/templates"
FILES = AGENT + "/files?workspace_id=project"
AUDIO = {"Content-Type": "audio/webm;codecs=opus"}
LARGE = AUDIO | {"Content-Length": str((10 << 20) + 1)}
KEY = "fixture-secret"
BASE = "https://speech.example.test/v1"


class ComposerRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.stack.enter_context(patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError))
        self.hub = Gateway(data_dir=self.root, local_node=UnavailableNode())
        self.stack.callback(self.hub.close)
        self.primary = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)))

    def api(self, method, path, body=None, *, status=200, headers=None, server=None, auth=True):
        actual, _, raw = request((server or self.primary).server_port, method, path, body, headers, auth=auth)
        self.assertEqual(actual, status, (method, path, raw[:150]))
        self.assertNotIn(KEY.encode(), raw)
        return json.loads(raw)

    def config(self, **patch):
        return self.api("POST", CONFIG, patch)

    def test_templates_private_crud_and_limits(self):
        rows = self.api("GET", TEMPLATES)["templates"]
        self.assertEqual([r["trigger"] for r in rows], ["review", "explain", "tests", "summarize"])
        entry = dict(trigger="plan_2", label="Plan", body="字" * 2730 + "!!")
        for extra in (dict(body=entry["body"] + "!"), dict(trigger="review"), dict(trigger="bad/path"),
                      dict(trigger="z" * 33), dict(id="../other"), dict(extra="no")):
            self.api("POST", TEMPLATES, entry | extra, status=400)
        created = self.api("POST", TEMPLATES, entry)
        self.assertEqual(created, entry | dict(id=created["id"]))
        updated = created | {"label": "Updated"}
        self.assertEqual(self.api("POST", TEMPLATES, updated), updated)
        self.assertEqual(stt.ComposerStore(self.root).templates(), rows + [updated])
        delete = TEMPLATES + "/" + created["id"] + "/delete"
        self.api("POST", delete, {}, status=400)
        self.api("POST", delete)
        self.api("POST", delete, status=404)
        for i in range(46):
            self.api("POST", TEMPLATES, entry | dict(trigger=f"plan-{i}"))
        self.api("POST", TEMPLATES, entry, status=400)
        self.assertEqual(len(self.api("GET", TEMPLATES)["templates"]), 50)
        self.assertGreater((self.root / "templates.json").stat().st_size, 64 << 10)
        self.assertFalse((self.root / "config.json").exists())

    def test_disabled_by_default_and_key_scoped_to_origin(self):
        self.assertFalse(self.api("GET", CONFIG)["enabled"])
        self.api("POST", TRANSCRIBE, b"a", headers=AUDIO, status=409)
        self.assertTrue(self.config(enabled=True, base_url=BASE, api_key=KEY)["has_api_key"])
        public = self.api("GET", CONFIG)
        self.assertNotIn("api_key", public)
        self.assertTrue(public["has_api_key"])
        self.assertTrue(self.config(model="test")["has_api_key"])
        self.assertTrue(self.config(api_key="", base_url="https://SPEECH.example.test:443/v2")["has_api_key"])
        self.assertEqual(stt.ComposerStore(self.root)._config()["api_key"], KEY)
        self.assertFalse(self.config(api_key=None)["has_api_key"])
        self.config(api_key=KEY)
        self.assertFalse(self.config(base_url="https://other.example.test/v1", api_key="")["has_api_key"])
        self.assertTrue(self.config(base_url=BASE, api_key=KEY)["has_api_key"])
        self.config(base_url="https://other.example.test", api_key="replacement")
        self.assertEqual(stt.ComposerStore(self.root)._config()["api_key"], "replacement")
        self.config(base_url=BASE, api_key=KEY)
        self.assertFalse(self.config(base_url="https://speech.example.test:8080/v1")["has_api_key"])
        self.config(base_url="https://127.0.0.1:8080", allow_loopback=True, api_key=KEY)
        self.assertFalse(self.config(base_url="http://127.0.0.1:8080")["has_api_key"])
        private = self.root / ".hyperade-private" / "stt.json"
        self.assertTrue(private.is_file())
        if os.name != "nt":
            self.assertEqual(private.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(private.stat().st_mode & 0o777, 0o600)

    def test_ingress_precedes_body_and_size(self):
        host = "voice.example.test"
        verifier = Mock(clock=lambda: 0, verify_exp=lambda _: 100)
        tunnel = self.stack.enter_context(running(self.primary.tunnel_listener(0, host, verifier)))
        remote = {"Host": host, "Cf-Access-Jwt-Assertion": "fixture"}
        with patch.object(Handler, "_body", side_effect=AssertionError("read before authentication")):
            for method, path, body in (("GET", CONFIG, None), ("POST", CONFIG, {}), ("POST", TRANSCRIBE, b"x"),
                                       ("POST", TEMPLATES, {}), ("POST", TEMPLATES + "/abc/delete", None)):
                self.api(method, path, body, status=403, server=tunnel, auth=False, headers=remote)
            self.api("POST", TRANSCRIBE, headers=remote | LARGE, status=403, server=tunnel, auth=False)
            self.api("POST", TRANSCRIBE, headers=LARGE, status=401, auth=False)
            for auth in (True, False):
                bearer = {"Authorization": "Bearer scoped"}
                for path in (CONFIG, FILES, TEMPLATES):
                    self.api("GET", path, headers=bearer, auth=auth, status=403)
                self.api("POST", TRANSCRIBE, headers=bearer | LARGE, auth=auth, status=403)
                self.api("POST", CONFIG, {}, headers=bearer, auth=auth, status=403)
        self.api("POST", TRANSCRIBE, headers=LARGE, status=413)
        self.api("POST", TRANSCRIBE, b"x", headers={"Content-Type": "text/plain"}, status=415)
        self.api("POST", TRANSCRIBE, b"", headers=AUDIO, status=400)

    def test_demo_and_files_routing(self):
        path = "/api/nodes/local/agents/codex/files?workspace_id=a&q=src&limit=40"
        with patch.object(self.hub.local, "request", return_value=stt.reply({"files": ["src/a"], "truncated": False})) as get:
            self.assertEqual(self.api("GET", path)["files"], ["src/a"])
            self.assertEqual(get.call_args.args[1], "/node/v1/agents/codex/files?workspace_id=a&q=src&limit=40")
        self.hub.toggle_demo(True)
        self.assertEqual(self.api("GET", FILES), {"files": [], "truncated": False})
        for extra in ("&q=" + "x" * 201, "&limit=0", "&limit=101", "&limit=5&limit=7"):
            self.api("GET", FILES + extra, status=400)
        for path in (CONFIG, TRANSCRIBE, TEMPLATES, TEMPLATES + "/any/delete"):
            self.api("POST", path, status=409)
        self.assertFalse((self.root / "templates.json").exists())

    def test_url_policy_and_mixed_dns_before_connect(self):
        for url in ("http://speech.example.test", "https://127.0.0.1", "http://localhost", "https://[::1]",
                    "https://speech.example.test/?token=x", "https://a@b.test", "https://2130706433"):
            self.api("POST", CONFIG, dict(base_url=url), status=400)
        for host in ("10.0.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "[fc00::1]", "0.0.0.0",
                     "224.0.0.1", "127.0.0.2", "[::ffff:127.0.0.1]", "[fe80::1]", "[2002:7f00:1::]"):
            self.api("POST", CONFIG, dict(base_url="https://" + host, allow_loopback=True), status=400)
        for patch_data in (dict(enabled=1), dict(allow_loopback="yes"), dict(api_key="x\r\nbad"),
                           dict(model="x\r\n"), dict(extra="x")):
            self.api("POST", CONFIG, patch_data, status=400)
        self.config(enabled=True, base_url=BASE, api_key=KEY, allow_loopback=True)
        for forbidden in ("10.0.0.1", "127.0.0.1", "169.254.169.254", "224.0.0.10"):
            answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ("1.1.1.1", forbidden)]
            with (patch.object(socket, "getaddrinfo", return_value=answers),
                  patch.object(socket, "socket") as connect,
                  self.assertRaises(stt.AdapterError) as failure):
                self.hub.composer.transcribe(b"data", "audio/ogg")
            self.assertEqual(failure.exception.status, 502)
            connect.assert_not_called()

    def test_pinned_ip_and_tls_name(self):
        parts = stt._endpoint(BASE, False)
        address = ("1.1.1.1", 443)
        answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", address)]
        with (patch.object(socket, "getaddrinfo", return_value=answers) as dns,
              patch.object(socket, "socket") as raw, patch.object(stt.ssl, "create_default_context") as tls):
            conn = stt._connect(parts, False)
            conn.request("POST", "/v1/audio/transcriptions", b"x")
            conn.close()
            dns.assert_called_once()
            raw.return_value.connect.assert_called_once_with(address)
            tls.return_value.wrap_socket.assert_called_once_with(raw.return_value, server_hostname=parts.hostname)
            self.assertFalse(conn.auto_open)

    def test_localhost_checks_every_answer_and_can_use_an_ipv4_only_service(self):
        parts = stt._endpoint("http://localhost:8000", True)
        answers = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 8000, 0, 0)),
                   (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8000))]
        v6, v4 = Mock(), Mock()
        v6.connect.side_effect = ConnectionRefusedError
        with (patch.object(socket, "getaddrinfo", return_value=answers),
              patch.object(socket, "socket", side_effect=[v6, v4])):
            conn = stt._connect(parts, True)
            conn.close()
            v6.close.assert_called_once()
            v4.connect.assert_called_once_with(("127.0.0.1", 8000))
            answers.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 8000)))
            with self.assertRaises(ValueError):
                stt._connect(parts, True)

    def test_real_loopback_multipart_no_proxy_no_redirect_no_error_leak(self):
        received = []

        class Peer(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.path, self.headers, data))
                self.send_response(self.server.status)
                self.send_header("Location", "/redirected")
                self.end_headers()
                self.wfile.write(self.server.payload)

        peer = self.stack.enter_context(running(ThreadingHTTPServer(("127.0.0.1", 0), Peer)))
        peer.status, peer.payload = 200, b'{"text":"hello","extra":"ignored"}'
        url = f"http://127.0.0.1:{peer.server_port}/v1/"
        self.config(enabled=True, base_url=url, model="local-stt", api_key=KEY, allow_loopback=True)
        with patch.dict(os.environ, HTTP_PROXY="http://127.0.0.1:1", NO_PROXY=""):
            self.assertEqual(self.api("POST", TRANSCRIBE, b"voice", headers=AUDIO), {"text": "hello"})
        path, headers, body = received[-1]
        self.assertEqual(path, "/v1/audio/transcriptions")
        self.assertEqual(headers["Host"], f"127.0.0.1:{peer.server_port}")
        self.assertEqual(headers["Authorization"], "Bearer " + KEY)
        self.assertTrue(headers["Content-Type"].startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="model"\r\n\r\nlocal-stt\r\n', body)
        self.assertIn(b'name="file"; filename="audio.webm"\r\nContent-Type: audio/webm\r\n\r\nvoice', body)
        for status in (301, 302, 307, 308, 401, 500, 200):
            peer.status, peer.payload = status, json.dumps({"text": KEY}).encode()
            self.assertEqual(self.api("POST", TRANSCRIBE, b"x", headers=AUDIO, status=502), {"error": "stt_failed"})
        self.assertEqual(len(received), 8)
        peer.payload = json.dumps({"text": "x" * (256 << 10)}).encode()
        self.config(api_key=None)
        self.api("POST", TRANSCRIBE, b"record", headers={"Content-Type": "audio/wav"}, status=502)
        self.assertNotIn("Authorization", received[-1][1])
