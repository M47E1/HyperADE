"""Only expected client disconnects bypass the server error reporter."""

import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from hyperade_hub_gateway.server import GatewayServer


class GatewayDisconnectTests(unittest.TestCase):
    def setUp(self):
        # Exercise the handler without binding a listener or creating a session.
        self.server = GatewayServer.__new__(GatewayServer)
        self.request = object()
        self.address = ("127.0.0.1", 12345)

    def report(self, error):
        try:
            raise error
        except Exception:
            self.server.handle_error(self.request, self.address)

    def test_client_disconnects_are_silent(self):
        with patch.object(ThreadingHTTPServer, "handle_error") as report:
            for error in (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                with self.subTest(error=error):
                    self.report(error())
                    report.assert_not_called()

    def test_server_errors_keep_default_reporting(self):
        with patch.object(ThreadingHTTPServer, "handle_error") as report:
            self.report(RuntimeError("server error"))
            report.assert_called_once_with(self.request, self.address)
