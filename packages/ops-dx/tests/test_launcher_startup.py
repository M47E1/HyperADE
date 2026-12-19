"""Foreground Hub startup and verified browser reuse with synthetic credentials."""

import http.client
import io
import json
import os
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import ENV_TOKEN
from hyperade_ops_dx import launcher


TOKEN = "ac" * 32


class StartupTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.stop = Event()
        self.stop.set()
        self.args = ["--demo", "--data-dir", str(self.data)]
        env = patch.dict(os.environ, {ENV_TOKEN: TOKEN, "LOCALAPPDATA": str(self.root),
                                     "XDG_STATE_HOME": str(self.root), "HYPERADE_EXT_DIRS": ""})
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, *options, status=0):
        output = io.StringIO()
        with (patch.object(launcher, "Event", return_value=self.stop),
              redirect_stdout(output), redirect_stderr(output)):
            result = launcher.main(list(options))
        text = output.getvalue()
        self.assertEqual(result, status, text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("ticket=", text)
        return text

    @contextmanager
    def running(self, *, demo=True, **options):
        hub = Gateway(data_dir=self.data, demo=demo, local_node=UnavailableNode(), **options)
        with (GatewayServer(("127.0.0.1", 0), hub, token=TOKEN) as server,
              patch("hyperade_loopback_auth.current", return_value=TOKEN),
              patch("shutil.which", return_value=None),
              patch("hyperade_hub_gateway.gateway.StateStore", side_effect=AssertionError("second store"))):
            worker = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            worker.start()
            try:
                yield server
            finally:
                server.shutdown()
                worker.join(timeout=2)

    def test_plain_up_guides_user_and_browser_false_is_actionable_without_leaks(self):
        args = [*self.args, "--isolated-token", "--listen", "127.0.0.1:0"]
        with patch.object(launcher, "mint_loopback_ticket") as mint:
            text = self.invoke(*args)
            self.assertIn("requires authentication", text)
            self.assertIn("hyperade up --open", text)
            mint.assert_not_called()
        with patch("subprocess.run", return_value=SimpleNamespace(returncode=1)) as browser:
            text = self.invoke(*args, "--open", status=2)
        self.assertIn("Configure a default browser", text)
        ticket = urlsplit(browser.call_args.kwargs["input"]).query.split("=")[1]
        self.assertNotIn(ticket, text)

    def test_open_and_app_get_fresh_usable_tickets_on_verified_socket(self):
        with (self.running() as server, patch.object(launcher, "_browse") as browse,
              patch("hyperade_hub_gateway.gateway.Gateway", side_effect=AssertionError("second Hub"))):
            tickets = set()
            for option in ("--open", "--app"):
                text = self.invoke(*self.args, "--listen", f"127.0.0.1:{server.server_port}", option)
                url = urlsplit(browse.call_args.args[0])
                self.assertEqual(browse.call_args.kwargs["app"], option == "--app")
                self.assertEqual(url.port, server.server_port)
                self.assertRegex(url.query, r"^ticket=[0-9a-f]{64}$")
                self.assertNotIn(url.query[7:], text)
                tickets.add(url.query)
                for status in (302, 401):
                    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=2)
                    try:
                        conn.request("GET", "/?" + url.query)
                        with conn.getresponse() as response:
                            self.assertEqual(response.status, status)
                    finally:
                        conn.close()
            self.assertEqual(len(tickets), 2)

    def test_live_reuse_matches_explicit_config_and_duplicate_precedes_missing_ui(self):
        config = self.root / "custom.json"
        config.write_text(json.dumps({"schema": 1, "nodes": [], "hub": {"ingress_mode": "tailscale-direct"}}))
        args = ["--data-dir", str(self.data), "--config", str(config)]
        with (self.running(demo=False, config=config) as server, patch.object(launcher, "_browse") as browse,
              patch.object(launcher, "resolve_web_dist", return_value=None)):
            self.invoke(*args, "--listen", f"127.0.0.1:{server.server_port}", "--open")
            for extra in ([], ["--open"], ["--app"]):
                text = self.invoke(*args, "--listen", "127.0.0.1:0", *extra, status=2)
                self.assertIn("already using this data directory", text)
            browse.assert_called_once()

    def test_duplicate_or_mismatched_options_never_issue_a_ticket(self):
        with (self.running() as server, patch.object(server.browser, "issue") as issue,
              patch.object(launcher, "_browse") as browse):
            listen = ["--listen", f"127.0.0.1:{server.server_port}"]
            for address in (listen, ["--listen", "127.0.0.1:0"]):
                text = self.invoke(*self.args, *address, status=2)
                self.assertIn("already using this data directory", text)
            for option in ("--open", "--app"):
                args = [option, *listen, "--data-dir", str(self.data)]
                self.assertIn("expected live mode", self.invoke(*args, status=2))
                for flag in ("--data-dir", "--config", "--ext-dir", "--web-dist"):
                    text = self.invoke(*args, "--demo", flag, str(self.root / "different"), status=2)
                    self.assertIn("configuration mismatch", text)
                with patch("hyperade_loopback_auth.current", return_value="00" * 32):
                    self.assertIn("verification", self.invoke(*args, "--demo", status=2))
            (self.data / "nodes.json").write_text(json.dumps({
                "schema": 1, "hub": {"ingress_mode": "cloudflare-access"}, "nodes": []}), encoding="utf-8")
            self.assertIn("configuration mismatch", self.invoke(*self.args, *listen, "--open", status=2))
            issue.assert_not_called()
            browse.assert_not_called()
