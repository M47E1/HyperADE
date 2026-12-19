"""Exercise the POSIX coordination paths on every platform, without signaling the test runner."""

import io
import signal
import sys
import unittest
from contextlib import redirect_stdout
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyperade_hub_gateway import __main__ as hub_cli
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import shutdown
from hyperade_node_agent import __main__ as node_cli
from hyperade_node_agent.server import NodeServer
from hyperade_ops_dx import launcher


class ShutdownTests(unittest.TestCase):
    def test_signal_closes_each_owner_outside_the_serving_thread(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            for command, server_type in (("hub", GatewayServer), ("up", GatewayServer), ("node", NodeServer)):
                with self.subTest(command=command, sig=sig), TemporaryDirectory() as data:
                    self.check_shutdown(command, server_type, sig, data)

    def check_shutdown(self, command, server_type, sig, data):
        stopped = Event()
        handlers, calls = {}, []
        node = Mock()

        def register(number, handler):
            handlers[number] = handler
            return signal.SIG_DFL

        def serve(server, **_):
            calls.append(("serve", current_thread(), server))
            handlers[sig](sig, None)
            if not stopped.wait(3):
                calls.append(("timeout",))

        def stop(server):
            calls.append(("shutdown", current_thread(), server))
            stopped.set()

        args = [command, "--data-dir", data]
        if command == "node":
            args += ["--port", "0"]
        else:
            args += ["--demo", "--isolated-token", "--listen", "127.0.0.1:0"]
        with (patch.object(shutdown, "os", SimpleNamespace(name="posix")),
              patch.object(shutdown.signal, "signal", side_effect=register),
              patch.object(server_type, "serve_forever", serve), patch.object(server_type, "shutdown", stop),
              patch.object(node_cli, "NodeApp", return_value=node), patch.object(sys, "argv", args),
              redirect_stdout(io.StringIO())):
            node.mesh_node_id, node.public_key = "local", "fixture"
            {"hub": hub_cli, "up": launcher, "node": node_cli}[command].main()
        self.assertEqual([call[0] for call in calls], ["serve", "shutdown"])
        self.assertIsNot(calls[0][1], calls[1][1])
        self.assertEqual(handlers, {signal.SIGINT: signal.SIG_DFL, signal.SIGTERM: signal.SIG_DFL})
        if command == "node":
            node.close.assert_called_once()
        else:
            hub = calls[0][2].gateway
            self.assertTrue(hub.closed.is_set())
            self.assertTrue(hub._instance_lock.closed)
