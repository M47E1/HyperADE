"""Instance lifetime, recovery exclusion and listener admission."""

import http.client
import io
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from hyperade_hub_gateway import __main__ as cli
from hyperade_hub_gateway import gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import HEADER_TOKEN
from hyperade_loopback_auth.fs import InstanceBusy
from test_hub_gateway import TOKEN, request, running


class InstanceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name).resolve() / "hub"

    def test_duplicate_gateway_and_hub_cli_never_enter_live_recovery(self):
        with (closing(gateway.Gateway(data_dir=self.data, local_node=UnavailableNode())) as hub,
              running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server,
              patch.object(gateway, "StateStore") as store,
              patch.object(gateway.Automations, "reconcile_stale_runs") as recover,
              patch.object(gateway.inbox, "cancel_stale_mcp") as cancel):
            with self.assertRaises(InstanceBusy):
                gateway.Gateway(data_dir=self.data, demo=True)
            for port in (server.server_port, 18089 if server.server_port != 18089 else 18090):
                args = ["hub", "--data-dir", str(self.data), "--listen", f"127.0.0.1:{port}", "--isolated-token"]
                with (self.subTest(port=port), patch.object(sys, "argv", args),
                      redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as failure):
                    cli.main()
                self.assertEqual(failure.exception.code, 2)
                self.assertIn("already using this data directory", error.getvalue())
            store.assert_not_called()
            recover.assert_not_called()
            cancel.assert_not_called()
            self.assertEqual(request(server.server_port, "GET", "/api/health")[0], 200)

    def test_hub_and_demo_reject_protected_locations_before_creating_any_state(self):
        with (patch.object(gateway, "ensure_state_dir") as mkdir, patch.object(cli, "ensure_state_dir") as shared,
              patch.object(gateway, "instance_lock") as lock, patch.object(gateway, "read_registry") as read):
            for demo in (True, False):
                for agent in ("claude", "CODEX"):
                    protected = self.data.parent / ("." + agent)
                    for option, path in (("data_dir", protected / "hub"), ("config", protected / "nodes.json"),
                                         ("config", self.data.parent / "auth.json"), ("web_dist", protected)):
                        settings = {"data_dir": self.data, option: path}
                        with self.subTest(demo=demo, agent=agent, option=option):
                            with self.assertRaisesRegex(PermissionError, "Protected startup location"):
                                gateway.Gateway(**settings, demo=demo)
                            args = ["hub", "--data-dir", str(self.data), "--" + option.replace("_", "-"), str(path)]
                            with (patch.object(sys, "argv", args + (["--demo"] if demo else [])),
                                  redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as failure):
                                cli.main()
                            self.assertEqual(failure.exception.code, 2)
                            self.assertIn("Protected startup location", error.getvalue())
            for operation in (mkdir, shared, lock, read):
                operation.assert_not_called()
            self.assertFalse(self.data.exists())

    def test_excludes_other_process_even_in_demo_and_releases_on_close(self):
        with closing(gateway.Gateway(data_dir=self.data, demo=True)):
            script = Path(__file__).resolve().parents[3] / "scripts/hyperade.py"
            result = subprocess.run([sys.executable, "-B", "-S", "-X", "utf8", script, "demo",
                                     "--isolated-token", "--data-dir", self.data, "--listen", "127.0.0.1:0"],
                                    timeout=10, capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(b"already using this data directory", result.stderr)
            self.assertNotIn(b"Traceback", result.stderr)
        with closing(gateway.Gateway(data_dir=self.data, demo=True)):
            pass

    def test_early_and_recovery_failures_release_the_lock(self):
        with (patch.object(gateway, "ThemeStore", side_effect=ValueError("early")),
              self.assertRaisesRegex(ValueError, "early")):
            gateway.Gateway(data_dir=self.data)
        with (patch.object(gateway.Automations, "reconcile_stale_runs", side_effect=ValueError("late")),
              self.assertRaisesRegex(ValueError, "late")):
            gateway.Gateway(data_dir=self.data)
        with closing(gateway.Gateway(data_dir=self.data, local_node=UnavailableNode())) as hub:
            self.assertIsNotNone(hub.store)

    def test_timed_close_keeps_instance_through_live_open_recovery_and_last_store_close(self):
        for stage in ("open", "recover"):
            started, proceed, closing_store, finish = (Event() for _ in range(4))
            store_type = gateway.StateStore

            def block():
                started.set()
                self.assertTrue(proceed.wait(5))

            def construct(data):
                if stage == "open":
                    block()
                return store_type(data)

            original_close = store_type.close

            def close_store(store):
                closing_store.set()
                self.assertTrue(finish.wait(5))
                original_close(store)

            with (self.subTest(stage=stage), closing(gateway.Gateway(data_dir=self.data, demo=True)) as hub,
                  patch.object(gateway, "StateStore", side_effect=construct) as opened,
                  patch.object(store_type, "close", autospec=True, side_effect=close_store) as closed,
                  patch.object(hub.automations, "reconcile_stale_runs", side_effect=block),
                  ThreadPoolExecutor(2) as pool):
                switch = pool.submit(hub.toggle_demo, False)
                try:
                    self.assertTrue(started.wait(3))
                    pool.submit(hub.close, timeout=0.01).result(timeout=2)
                    hub.close()
                    with self.assertRaises(InstanceBusy):
                        gateway.Gateway(data_dir=self.data)
                    proceed.set()
                    self.assertTrue(closing_store.wait(3))
                    with self.assertRaises(InstanceBusy):
                        gateway.Gateway(data_dir=self.data)
                finally:
                    proceed.set()
                    finish.set()
                with self.assertRaises(gateway.AdapterError):
                    switch.result(timeout=3)
                opened.assert_called_once()
                closed.assert_called_once()
            with closing(gateway.Gateway(data_dir=self.data, demo=True)):
                pass

    def test_sse_quota_leaves_health_available_and_releases_on_error_and_disconnect(self):
        with (closing(gateway.Gateway(data_dir=self.data, demo=True)) as hub,
              patch.object(gateway, "HEARTBEAT_INTERVAL", 0.05),
              running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server):
            port = server.server_port
            slots = server._sse_slots
            # Reserve all but one of the 40 streams without starting 39 idle threads.
            for _ in range(39):
                self.assertTrue(server._slots.acquire(blocking=False))
                self.assertTrue(slots.acquire(blocking=False))

            def open_stream():
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as client:
                    client.request("GET", "/api/events", headers={HEADER_TOKEN: TOKEN})
                    return client.getresponse()  # Connection: close; the response owns the socket.

            self.assertEqual(request(port, "GET", "/api/events?since=99")[0], 409)
            with open_stream() as stream:
                self.assertEqual(stream.status, 200)
                with open_stream() as extra:
                    self.assertEqual(extra.status, 503)
                self.assertEqual(request(port, "GET", "/api/health", auth=False)[0], 200)
            self.assertTrue(slots.acquire(timeout=3))
            slots.release()
            with open_stream() as replacement:
                self.assertEqual(replacement.status, 200)
