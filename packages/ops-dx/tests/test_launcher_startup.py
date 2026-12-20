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

from hyperade_hub_gateway.assets import AssetCache
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.paths import STARTUP_HEADER, default_data_dir
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import ENV_TOKEN, HEADER_TOKEN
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
        web = patch.object(launcher, "resolve_web_dist", return_value=None)
        web.start()
        self.addCleanup(web.stop)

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

    def test_cache_rejection_reports_before_desktop_bind_or_browser(self):
        dist = self.root / "web"
        dist.mkdir()
        (dist / "index.html").write_bytes(b"x" * ((8 << 20) + 1))
        with (patch("hyperade_hub_gateway.server.GatewayServer") as bind,
              patch.object(launcher, "_browse") as browse,
              self.assertLogs("hyperade_hub_gateway.gateway", level="WARNING") as log):
            text = self.invoke(*self.args, "--web-dist", str(dist), "--parent-stdin", "--isolated-token", status=2)
        self.assertIn("unsafe /index.html", text)
        self.assertIn("unsafe /index.html", " ".join(log.output))
        self.assertNotIn(str(self.root), text)
        bind.assert_not_called()
        browse.assert_not_called()

    def test_cached_entry_must_survive_the_budget_but_keeps_normal_urls(self):
        dist = self.root / "web"
        (dist / "assets").mkdir(parents=True)
        index = dist / "index.html"
        index.write_bytes(b'<script src="./assets/app%20one.js?v=2#boot"></script>')
        (dist / "assets/app one.js").write_bytes(b"ready()")
        cache = AssetCache(dist)
        self.assertIsNone(launcher.web_cache_error(cache))
        self.assertEqual(cache.get("/", {})[2], index.read_bytes())
        full = {f"/{i}": cache.files["/assets/app one.js"] for i in range(8190)}
        with patch.dict(cache.files, full):
            self.assertIn("budget", launcher.web_cache_error(cache))
        del cache.files["/assets/app one.js"]  # On disk but not admitted to the cache.
        self.assertIn("budget", launcher.web_cache_error(cache))
        index.write_bytes(b"\xff")
        self.assertIn("Invalid", launcher.web_cache_error(AssetCache(dist)))

    def test_demo_missing_assets_warns_without_disabling_api(self):
        with patch("hyperade_hub_gateway.paths.DEFAULT_WEB", self.root / "absent"):
            text = self.invoke(*self.args, "--isolated-token", "--listen", "127.0.0.1:0")
        self.assertIn("Web UI unavailable", text)
        self.assertIn("Hub listening:", text)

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

    def test_default_app_does_not_attach_by_address_or_ignore_effective_web_root(self):
        dist = self.root / "custom-web"
        dist.mkdir()
        (dist / "index.html").write_text("test", encoding="utf-8")
        default = default_data_dir()
        with (patch.object(launcher, "_browse") as browse, patch.object(launcher, "resolve_web_dist", return_value=None)):
            for data, web in ((self.data, None), (self.data, dist), (default, dist)):
                self.data = data
                with (self.subTest(default=data == default, web=web is not None),
                      self.running(web_dist=web) as server, patch.object(server.browser, "issue") as issue):
                    self.assertEqual(default.exists(), data == default)
                    text = self.invoke("--demo", "--app", "--listen", f"127.0.0.1:{server.server_port}", status=2)
                    self.assertIn("configuration mismatch", text)
                    self.assertEqual(default.exists(), data == default)
                    issue.assert_not_called()
            browse.assert_not_called()

    def test_launcher_checks_bound_interface_and_port_without_changing_plain_tickets(self):
        with self.running() as server, patch.object(launcher, "_browse") as browse:
            port = server.server_port
            # Keep the real test listener private while modelling the server's bind scope.
            for address in (("0.0.0.0", port), ("127.0.0.2", port), ("127.0.0.1", port - 1)):
                with (self.subTest(address=address), patch.object(server, "server_address", address),
                      patch.object(server.browser, "issue") as issue):
                    for option in ("--open", "--app"):
                        text = self.invoke(*self.args, option, "--listen", f"127.0.0.1:{port}", status=2)
                        self.assertIn("--listen", text)
                    issue.assert_not_called()
            browse.assert_not_called()
            with patch.object(server, "server_address", ("0.0.0.0", port)):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                try:
                    conn.request("POST", "/api/browser/ticket", headers={HEADER_TOKEN: TOKEN})
                    with conn.getresponse() as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(len(response.read()), 64)
                finally:
                    conn.close()

    def test_auto_selected_web_and_startup_extension_environment_must_match(self):
        dist = self.root / "auto-web"
        dist.mkdir()
        (dist / "index.html").write_text("test", encoding="utf-8")
        with (self.running(web_dist=dist) as server, patch.object(launcher, "_browse") as browse,
              patch.object(launcher, "resolve_web_dist", return_value=dist)):
            args = [*self.args, "--app", "--listen", f"127.0.0.1:{server.server_port}"]
            self.invoke(*args)
            with (patch.dict(os.environ, HYPERADE_EXT_DIRS=str(self.root / "changed")),
                  patch.object(server.browser, "issue") as issue):
                self.assertIn("configuration mismatch", self.invoke(*args, status=2))
                issue.assert_not_called()
            browse.assert_called_once()

    def test_post_rechecks_mode_epoch_registry_and_probe_before_signing(self):
        send = http.client.HTTPConnection.request
        receive = http.client.HTTPConnection.getresponse

        def request(conn, method, path, **kwargs):
            if method == "POST" and path == "/api/browser/ticket":
                self.assertIn(STARTUP_HEADER, kwargs["headers"])
                hub = server.gateway
                if change == "listener":
                    server.server_address = ("0.0.0.0", server.server_port)
                elif change == "registry":
                    with hub.lock:
                        hub.registry["hub"]["listen"] = "127.0.0.1:6215"
                elif change == "missing":
                    del kwargs["headers"][STARTUP_HEADER]
                else:
                    hub.toggle_demo(True)
                    if change == "roundtrip":
                        hub.toggle_demo(False)
            return send(conn, method, path, **kwargs)

        def getresponse(conn):
            response = receive(conn)
            statuses.append(response.status)
            return response

        for change in ("mode", "roundtrip", "registry", "listener", "missing"):
            statuses = []
            with (self.subTest(change=change), self.running(demo=False) as server,
                  patch.object(launcher, "_browse") as browse, patch.object(server.browser, "issue") as issue,
                  patch.object(http.client.HTTPConnection, "request", request),
                  patch.object(http.client.HTTPConnection, "getresponse", getresponse)):
                text = self.invoke("--open", "--listen", f"127.0.0.1:{server.server_port}",
                                   "--data-dir", str(self.data), status=2)
                self.assertEqual(statuses[-1], 409)
                self.assertIn("mode or configuration changed", text)
                issue.assert_not_called()
                browse.assert_not_called()

    def test_protected_paths_are_rejected_before_probe_or_start(self):
        with (patch("hyperade_hub_gateway.paths.read_registry") as read,
              patch("hyperade_loopback_auth.current") as credential,
              patch("hyperade_hub_gateway.gateway.Gateway") as create,
              patch.object(launcher, "resolve_web_dist") as resolve):
            for agent in ("codex", "Claude"):
                protected = self.root / ("." + agent)
                for flag in ("--data-dir", "--config", "--web-dist", "--ext-dir"):
                    path = protected / ("nodes.json" if flag == "--config" else "state")
                    for extra in ([], ["--open"], ["--app"]):
                        with self.subTest(agent=agent, flag=flag, extra=extra):
                            text = self.invoke(*self.args, flag, str(path), *extra, status=2)
                            self.assertIn("Protected startup location", text)
                with patch.dict(os.environ, LOCALAPPDATA=str(protected), XDG_STATE_HOME=str(protected)):
                    self.assertIn("Protected startup location", self.invoke(*self.args, "--app", status=2))
                self.assertFalse(protected.exists())
            read.assert_not_called()
            credential.assert_not_called()
            create.assert_not_called()
            resolve.assert_not_called()
