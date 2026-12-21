import json
import unittest
from contextlib import ExitStack
from email.message import Message
from http.client import HTTPConnection
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from hyperade_hub_gateway import server
from hyperade_hub_gateway.gateway import Gateway
from test_hub_gateway import TOKEN, request, running


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(TemporaryDirectory())
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            self.hub = Gateway(data_dir=folder)
        self.port = stack.enter_context(running(server.GatewayServer(
            ("127.0.0.1", 0), self.hub, token=TOKEN))).server_port

    def test_document_recovery_never_authenticates(self):
        for method, path in (("GET", "/"), ("GET", "/index.html"), ("HEAD", "/")):
            headers = {"Accept": "application/xhtml+xml, text/html;q=0.8"}
            if path == "/":
                headers["Sec-Fetch-Dest"] = "document"
                headers["Sec-Fetch-Mode"] = " Navigate "
            status, h, body = request(self.port, method, path, headers=headers, auth=False)
            self.assertEqual(status, 401)
            self.assertEqual(h["Content-Type"], "text/html; charset=utf-8")
            self.assertEqual(h["Cache-Control"], "no-store")
            self.assertEqual(h["Connection"], "close")
            self.assertEqual(h["Referrer-Policy"], "no-referrer")
            self.assertEqual(h["X-Content-Type-Options"], "nosniff")
            self.assertEqual(h["Content-Security-Policy"],
                             "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'")
            self.assertNotIn("Set-Cookie", h)
            if method == "HEAD":
                self.assertEqual(body, b"")
                self.assertGreater(int(h["Content-Length"]), 0)
            else:
                for text in ("401 authentication_required", "托盘", "system tray", "hyperade up --open"):
                    self.assertIn(text, body.decode())
                self.assertNotRegex(body.decode().lower(), r"<script|src=|href=|url\(|border-(left|inline-start)")

    def test_multiple_accept_fields_but_only_one_destination(self):
        handler = object.__new__(server.Handler)
        handler.command, handler.path, handler.headers = "GET", "/", Message()
        handler.headers["Accept"] = "application/json"
        handler.headers["Accept"] = "text/html"
        handler.headers["Sec-Fetch-Dest"] = "document"
        self.assertTrue(handler._html_navigation())
        handler.headers["Sec-Fetch-Dest"] = "empty"
        self.assertFalse(handler._html_navigation())

    def test_duplicate_fetch_mode_is_not_navigation(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest("GET", "/")
        conn.putheader("Accept", "text/html")
        conn.putheader("Sec-Fetch-Mode", "navigate")
        conn.putheader("Sec-Fetch-Mode", "navigate")
        conn.endheaders()
        with conn.getresponse() as response:
            self.assertEqual(response.status, 401)
            self.assertEqual(response.headers.get_content_type(), "application/json")
            self.assertEqual(json.loads(response.read()), {"error": "authentication_required"})

    def test_non_documents_and_bad_ticket_stay_json(self):
        for method, path, extra in (
            ("GET", "/api/events", {}), ("GET", "/assets/a.js", {}), ("POST", "/", {}),
            ("GET", "/", {"Accept": "application/json"}), ("GET", "/", {"Accept": "text/html; q=0.00, */*"}),
            ("GET", "/", {"Sec-Fetch-Dest": "empty"}), ("GET", "/?ticket=invalid", {}),
            ("GET", "/", {"Sec-Fetch-Mode": "cors"}), ("GET", "/", {"Sec-Fetch-Mode": "same-origin"}),
            ("GET", "/", {"Sec-Fetch-Mode": "no-cors"}),
        ):
            with self.subTest(method=method, path=path, extra=extra):
                status, h, body = request(self.port, method, path, auth=False, headers={"Accept": "text/html"} | extra)
                self.assertEqual(status, 401)
                self.assertEqual(h.get_content_type(), "application/json")
                self.assertEqual(json.loads(body), {"error": "invalid_ticket" if "ticket" in path else "authentication_required"})

    def test_update_result_and_bounded_fallback(self):
        path = "/api/system/update/check?force=1"
        result = {"status": "ok", "current_version": "1.0.0"}
        with patch.object(self.hub.updater, "check", return_value=result) as check:
            self.assertEqual(json.loads(request(self.port, "GET", path)[2]), result)
            self.assertTrue(check.call_args.kwargs["force"])
        release = Event()
        self.addCleanup(release.set)
        with patch.object(server, "_UPDATE_CHECK_TIMEOUT", 0.03), patch.object(
                self.hub.updater, "check", side_effect=lambda **kw: release.wait(2)) as blocked:
            status, _, body = request(self.port, "GET", path)
            worker, _ = self.hub.updater._pending_check
            self.assertEqual(request(self.port, "GET", path)[2], body)
            self.assertIs(self.hub.updater._pending_check[0], worker)
            release.set()
            worker.join(1)
            blocked.assert_called_once()
            self.assertIsNone(self.hub.updater._pending_check)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), dict(status="offline", current_version=server.__version__, latest_version=None,
                                               update_available=False, deployment_mode="unknown", sha256_status="unavailable",
                                               asset=None, timed_out=True))
