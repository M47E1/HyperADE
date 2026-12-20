import http.client
import io
import json
import os
from pathlib import Path
import socket
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from hyperade_drop.fs import Directory
from hyperade_drop.protocol import TEMP_PREFIX, DropError
from hyperade_loopback_auth import ENV_TOKEN, verify_peer
from hyperade_node_agent import NodeApp
from hyperade_node_agent.storage import resolve_media
from hyperade_ops_dx import doctor, handoff, launcher
from hyperade_ops_dx.handoff import plan_cross_node_handoff, read_drop_file, stage_drop_to_media


class IsolatedFiles(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def symlink(self, link, target, *, directory=False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks are not available to this test user")


class DoctorTests(IsolatedFiles):
    def test_probes_are_read_only_and_report_matches_real_schema(self):
        dist = self.root / "packages/web-ui/dist"
        dist.mkdir(parents=True)
        (dist / "index.html").write_text("<p>test</p>", encoding="utf-8")
        paths = {name: f"/bin/{name}" for name in ("git", "codex", "pi")}
        which = Mock(side_effect=paths.get)
        status = {"Self": {"TailscaleIPs": ["100.64.10.2"]}, "Peer": {
            "1": {"TailscaleIPs": ["100.64.10.3"], "Online": True},
            "2": {"TailscaleIPs": ["100.64.10.4"], "Online": False},
        }}
        runner = Mock(return_value=SimpleNamespace(stdout=json.dumps(status).encode()))
        port_probe = Mock(return_value=True)
        report = doctor.run_doctor(repo_root=self.root, listen="[::1]:32123", which=which,
                                   runner=runner, port_probe=port_probe)
        self.assertTrue(report["ok"])
        self.assertEqual(report["git"], {"available": True, "path": paths["git"]})
        self.assertEqual(report["tailscale"], {"available": True, "self_ip": "100.64.10.2",
                                               "peer_count": 2, "online_peers": 1})
        self.assertEqual([row["id"] for row in report["adapters"]], [aid for aid, _ in doctor.ADAPTERS])
        self.assertEqual([row["command"] for row in report["adapters"] if row["available"]], ["codex", "pi"])
        self.assertEqual([call.args[0] for call in which.call_args_list], ["git", *(cmd for _, cmd in doctor.ADAPTERS)])
        self.assertEqual(report["web_ui"], {"built": True, "path": str(dist), "index_html": str(dist / "index.html")})
        self.assertEqual(report["listen"], {"host": "::1", "port": 32123, "in_use": True})
        dimensions = report["dimensions"]
        self.assertEqual(dimensions["runtime"]["status"], "ready")
        self.assertTrue(dimensions["runtime"]["web_ui_assets_ok"])
        self.assertEqual(dimensions["listen"]["status"], "in_use")
        self.assertFalse(dimensions["listen"]["ok"])
        self.assertEqual(dimensions["agents"]["available"], ["codex", "pi-rpc"])
        self.assertEqual(dimensions["agents"]["available_count"], 2)
        runner.assert_called_once_with(["tailscale", "status", "--json"], capture_output=True, check=True, timeout=3.0)
        port_probe.assert_called_once_with("::1", 32123)
        formatted = doctor.format_doctor_report(report)
        for phrase in ("ready", "codex", "online", "another --listen address", "Runtime:", "Listen:", "Agents:"):
            self.assertIn(phrase, formatted)
        self.assertEqual(json.loads(json.dumps(report)), report)

    def test_runtime_ready_with_no_clis_no_crypto_and_unverified_listener(self):
        (self.root / "index.html").touch()
        with patch("importlib.util.find_spec", return_value=None) as spec:
            report = doctor.run_doctor(web_dist=self.root, which=lambda _: None,
                                       runner=Mock(side_effect=FileNotFoundError), port_probe=Mock(side_effect=OSError))
        spec.assert_called_with("cryptography")
        self.assertTrue(report["ok"])
        dimensions = report["dimensions"]
        self.assertFalse(dimensions["runtime"]["crypto_available"])
        self.assertFalse(dimensions["runtime"]["git_available"])
        self.assertEqual(dimensions["listen"]["status"], "unverified")
        self.assertFalse(dimensions["listen"]["ok"])
        self.assertIn("manually", dimensions["listen"]["hints"][0])
        agents = dimensions["agents"]
        self.assertEqual((agents["ok"], agents["status"], agents["available_count"]), (False, "none", 0))
        self.assertEqual(agents["missing_count"], agents["total_count"])
        self.assertIn("Settings → Agents & ACP", agents["hints"][0])
        self.assertIn("PATH", doctor.format_doctor_report(report))

    def test_broken_entry_is_distinct_from_absent_build(self):
        dist = self.root / "web-dist"
        dist.mkdir()
        (dist / "index.html").write_text('<script type="module" src="/assets/start.js?v=2#x"></script>')
        self.assertIsNone(launcher.resolve_web_dist(repo_root=self.root))
        with patch("importlib.util.find_spec", return_value=object()):
            report = doctor.run_doctor(repo_root=self.root, which=lambda _: None, listen="127.0.0.1:0",
                                       runner=Mock(side_effect=FileNotFoundError))
        self.assertFalse(report["ok"])
        runtime = report["dimensions"]["runtime"]
        self.assertEqual(runtime["status"], "not_ready")
        self.assertTrue(runtime["crypto_available"])
        self.assertTrue(runtime["web_ui_built"])
        self.assertFalse(runtime["web_ui_assets_ok"])
        self.assertEqual(runtime["missing_assets"], ["assets/start.js"])
        self.assertEqual(report["dimensions"]["listen"]["status"], "available")
        output = doctor.format_doctor_report(report)
        self.assertIn("assets/start.js", output)
        self.assertIn("Crypto dependency (cryptography): detected", output)
        self.assertIn("no TCP listener detected", output)
        self.assertNotIn("not built", output)

    def test_validate_entry_scripts_and_search_past_broken_dist(self):
        dist = self.root / "web-dist"
        dist.mkdir()
        index = dist / "index.html"
        self.assertEqual(launcher.validate_web_dist(dist), ["index.html"])
        for html in ("", "<p>test</p>", """<!-- <script src="ghost.js"></script> -->
                <div src="not-a-script.js"></div><script>1</script>
                <noscript><script src="fallback.js"></script></noscript>
                <script>const example = '<script src="example.js">';</script>
                <script src="//cdn.invalid/a.js"></script><script src="https://cdn.invalid/x"></script>
                <script src="HTTP://cdn.invalid/b"></script><script src="data:text/javascript,0"></script>
                <script src="blob:abc"></script>"""):
            index.write_text(html)
            self.assertEqual(launcher.validate_web_dist(dist), [])
        index.write_text("""<SCRIPT data-src="fake" src='./app%20main.js#x'></SCRIPT>
                            <script src="%2e%2e/outside.js"></script><script src=dir.js></script>""")
        (dist / "app main.js").write_bytes(b"x")
        (self.root / "outside.js").write_bytes(b"x")
        (dist / "dir.js").mkdir()
        self.assertEqual(launcher.validate_web_dist(dist), ["../outside.js", "dir.js"])
        dev = self.root / "packages/web-ui/dist"
        dev.mkdir(parents=True)
        (dev / "index.html").touch()
        self.assertEqual(launcher.resolve_web_dist(repo_root=self.root), dev)

    def test_unreadable_entry_and_index_are_rejected(self):
        index, script = self.root / "index.html", self.root / "entry.js"
        index.write_text('<script src="/entry.js"></script>')
        script.write_bytes(b"x")
        original = Directory.open_read
        for blocked in (index, script):
            def limited(parent, name):
                if parent.path / name == blocked:
                    raise PermissionError()
                return original(parent, name)
            with patch.object(Directory, "open_read", limited):
                self.assertEqual(launcher.validate_web_dist(self.root), [blocked.name])
                self.assertIsNone(launcher.resolve_web_dist(self.root, repo_root=self.root))

    def test_empty_script_rejected_in_raw_temp_path(self):
        with TemporaryDirectory() as home:
            dist = Path(home)
            (dist / "index.html").write_text('<noscript><script src="skip.js"></script></noscript>'
                                             '<script src="entry.js"></script>')
            script = dist / "entry.js"
            script.touch()
            self.assertEqual(launcher.validate_web_dist(dist), ["entry.js"])
            script.write_bytes(b"x")
            self.assertEqual(launcher.validate_web_dist(dist), [])

    @unittest.skipUnless(os.name == "nt", "Windows junctions only")
    def test_junction_rejected_at_root_ancestor_and_script_directory(self):
        import _winapi

        dist = self.root / "web-dist"
        real = self.root / "real"
        (real / "nested").mkdir(parents=True)
        (real / "index.html").touch()
        (real / "nested/index.html").touch()
        (real / "entry.js").write_bytes(b"x")
        try:
            _winapi.CreateJunction(str(real), str(dist))
        except (OSError, AttributeError) as exc:
            self.skipTest(f"Cannot create a junction: {exc}")
        self.assertEqual(launcher.validate_web_dist(dist), ["index.html"])
        self.assertIsNone(launcher.resolve_web_dist(repo_root=self.root))
        self.assertEqual(launcher.validate_web_dist(dist / "nested"), ["index.html"])
        (self.root / "index.html").write_text('<script src="web-dist/entry.js"></script>')
        self.assertEqual(launcher.validate_web_dist(self.root), ["web-dist/entry.js"])

    def test_index_and_script_must_be_single_link_files(self):
        index = self.root / "index.html"
        index.write_text('<script src="main.js"></script>')
        script = self.root / "main.js"
        script.write_bytes(b"x")
        alias = self.root / "alias"
        for entry in (index, script):
            try:
                alias.hardlink_to(entry)
            except OSError as exc:
                self.skipTest(f"Cannot create a hard link: {exc}")
            self.assertEqual(launcher.validate_web_dist(self.root), [entry.name])
            alias.unlink()
        self.assertEqual(launcher.validate_web_dist(self.root), [])

    def test_out_of_tree_script_symlink_rejected(self):
        dist = self.root / "web-dist"
        dist.mkdir()
        (dist / "index.html").write_text('<script src="entry.js"></script>')
        target = self.root / "external.js"
        target.write_bytes(b"x")
        self.symlink(dist / "entry.js", target)
        self.assertEqual(launcher.validate_web_dist(dist), ["entry.js"])

    def test_linked_script_is_rejected_even_inside_dist(self):
        (self.root / "index.html").write_text('<script src="alias.js"></script>')
        script = self.root / "entry.js"
        script.write_bytes(b"x")
        self.symlink(self.root / "alias.js", script)
        self.assertEqual(launcher.validate_web_dist(self.root), ["alias.js"])

    def test_default_port_probe_only_connects_to_ip_literals(self):
        with patch.object(doctor.socket, "socket") as factory:
            for host in ("0.0.0.0", "::"):
                self.assertIsNone(doctor._port_in_use(host, 12345))
            handle = factory.return_value.__enter__.return_value
            handle.connect_ex.return_value = 0
            self.assertTrue(doctor._port_in_use("::1", 12345))
            factory.assert_called_once_with(socket.AF_INET6, socket.SOCK_STREAM)
            handle.settimeout.assert_called_once_with(0.15)
            handle.connect_ex.assert_called_once_with(("::1", 12345))
            handle.bind.assert_not_called()
            handle.send.assert_not_called()
            handle.sendall.assert_not_called()
            with self.assertRaises(ValueError):
                doctor._port_in_use("example.invalid", 12345)
        with self.assertRaises(ValueError):
            launcher.parse_listen("127.0.0.1:65536")

    def test_missing_web_and_json_cli(self):
        report = doctor.run_doctor(repo_root=self.root, which=lambda _: None, port_probe=lambda *_: False,
                                   runner=Mock(side_effect=FileNotFoundError))
        self.assertFalse(report["ok"])
        self.assertFalse(report["web_ui"]["built"])
        self.assertFalse(report["tailscale"]["available"])
        self.assertTrue(any("npm run build" in warning and "--demo" in warning for warning in report["warnings"]))
        with patch.object(doctor, "run_doctor", return_value=report), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(doctor.main(["--json"]), 1)
        self.assertEqual(json.loads(out.getvalue()), report)

    def test_default_adapter_lookup_uses_launcher_suffix_policy_and_falls_back(self):
        detected = {"claude": "cli/claude.ps1", "pi": "cli/pi.cmd", "codex": "cli/codex.exe"}
        opts = dict(repo_root=self.root, listen="127.0.0.1:0", runner=Mock(side_effect=FileNotFoundError))
        with (patch("hyperade_adapter_base.discovery.find_cli",
                    side_effect=lambda name, **kw: detected.get(name)) as find_cli,
              patch.object(doctor.shutil, "which", return_value="cli/git.exe") as generic):
            report = doctor.run_doctor(**opts)
            generic.assert_called_once_with("git")
        expected = {
            "claude": (".exe", ".cmd", ".ps1"), "dsh": (".exe", ".cmd", ".ps1"),
            "pi": (".exe", ".cmd", ".bat", ".ps1"), "gemini": (".exe", ".cmd", ".bat", ".ps1"),
            "opencode": (".exe", ".cmd", ".bat", ".ps1"), "kimi": (".exe", ".cmd", ".bat", ".ps1"),
            "qwen": (".exe", ".cmd", ".bat", ".ps1"), "codex": None, "agy": None,
            "goose": (".exe", ".cmd", ".bat", ".ps1"), "auggie": (".exe", ".cmd", ".bat", ".ps1"),
            "cline": (".exe", ".cmd", ".bat", ".ps1"), "copilot": (".exe", ".cmd", ".bat", ".ps1"),
        }
        self.assertEqual({call.args[0]: call.kwargs["windows_suffixes"] for call in find_cli.call_args_list},
                         expected)
        self.assertEqual({row["command"]: row["path"] for row in report["adapters"] if row["available"]}, detected)
        with (patch.dict("sys.modules", {"hyperade_adapter_base.discovery": None}),
              patch.object(doctor.shutil, "which", side_effect=detected.get) as generic):
            fallback = doctor.run_doctor(**opts)
        self.assertEqual(fallback["adapters"], report["adapters"])
        self.assertEqual([call.args[0] for call in generic.call_args_list], ["git", *(cmd for _, cmd in doctor.ADAPTERS)])

    def test_web_search_order(self):
        explicit = self.root / "custom"
        sibling = self.root / "web-dist"
        dev = self.root / "packages/web-ui/dist"
        for dist in (explicit, sibling, dev):
            dist.mkdir(parents=True)
            (dist / "index.html").touch()
        self.assertEqual(launcher.resolve_web_dist(explicit, repo_root=self.root), explicit)
        self.assertEqual(launcher.resolve_web_dist(repo_root=self.root), sibling)
        (sibling / "index.html").unlink()
        self.assertEqual(launcher.resolve_web_dist(repo_root=self.root), dev)


class LauncherTests(IsolatedFiles):
    def args(self, **changes):
        args = dict(demo=True, isolated_token=True, listen="127.0.0.1:0", data_dir=self.root / "state",
                    config=None, web_dist=None, open=False, qr=False, qr_host=None, qr_svg=None)
        return SimpleNamespace(**(args | changes))

    def test_real_browser_ticket_claim_and_shutdown(self):
        stop, log = Event(), io.StringIO()
        token = "a" * 64

        def open_browser(url):
            try:
                parsed = urlsplit(url)
                self.assertRegex(parsed.query, r"^ticket=[0-9a-f]{64}$")
                self.assertNotIn(token, url)
                conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=2)
                try:
                    conn.request("GET", f"/?{parsed.query}")
                    with conn.getresponse() as response:
                        self.assertEqual((response.status, response.getheader("Location")), (302, "/"))
                        cookie = response.getheader("Set-Cookie").split(";", 1)[0]
                        response.read()
                    conn.request("GET", "/", headers={"Cookie": cookie})
                    with conn.getresponse() as response:
                        self.assertEqual(response.status, 200)
                        self.assertTrue(response.read())
                finally:
                    conn.close()
            finally:
                stop.set()

        browser = Mock(side_effect=open_browser)
        with (patch.dict(os.environ, {ENV_TOKEN: token}),
              patch("hyperade_loopback_auth.auth.write_private", side_effect=AssertionError("Persistent token write")),
              patch("hyperade_loopback_auth.verify_peer", wraps=verify_peer) as proof):
            result = launcher.run_up(self.args(open=True), open_browser=browser, stop_event=stop, out=log)
        proof.assert_called_once()
        self.assertEqual(proof.call_args.args[1], token)
        browser.assert_called_once_with(result["open_url"])
        self.assertNotIn("ticket=", log.getvalue())
        with socket.socket() as probe:
            probe.settimeout(0.2)
            self.assertNotEqual(probe.connect_ex((result["host"], result["port"])), 0)

    def test_up_passes_environment_and_repeated_flags_to_extension_loader(self):
        dirs = tuple(self.root / name for name in ("env-first", "env-second", "cli-first", "cli-second"))
        dist = self.root / "web-dist"
        dist.mkdir()
        (dist / "index.html").write_text("<!doctype html>", encoding="utf-8")
        env = {ENV_TOKEN: "a" * 64, "HYPERADE_EXT_DIRS": os.pathsep.join(map(str, dirs[:2]))}
        stop = Event()
        stop.set()
        # Exercise startup through Gateway; isolate the filesystem work done by the loader.
        with (patch.dict(os.environ, env),
              patch("hyperade_hub_gateway.extensions.ExtensionRegistry.load") as load,
              patch.object(launcher, "Event", return_value=stop),
              redirect_stdout(io.StringIO())):
            launcher.run_up(self.args(demo=True), stop_event=stop)
            load.assert_not_called()

            launcher.run_up(self.args(demo=False, web_dist=dist), stop_event=stop)
            hub_dirs = [call.args[0] for call in load.call_args_list if call.args[1] == "hub"]
            node_dirs = [call.args[0] for call in load.call_args_list if call.args[1] == "node"]
            self.assertEqual(hub_dirs, [(d,) for d in dirs[:2]])
            self.assertEqual(node_dirs, [(d,) for d in dirs[:2]])

            load.reset_mock()
            self.assertEqual(launcher.main(["--isolated-token", "--listen", "127.0.0.1:0",
                                            "--data-dir", str(self.root / "state"),
                                            "--web-dist", str(dist),
                                            "--ext-dir", str(dirs[2]), "--ext-dir", str(dirs[3])]), 0)
            hub_dirs = [call.args[0] for call in load.call_args_list if call.args[1] == "hub"]
            node_dirs = [call.args[0] for call in load.call_args_list if call.args[1] == "node"]
            self.assertEqual(hub_dirs, [(d,) for d in dirs])
            self.assertEqual(node_dirs, [(d,) for d in dirs])

    def test_no_built_web_dist_fails_before_gateway_starts(self):
        with patch.object(launcher, "resolve_web_dist", return_value=None):
            with self.assertRaisesRegex(RuntimeError, r"npm run build.*--demo"):
                launcher.run_up(self.args(demo=False))
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(launcher.main(["--isolated-token", "--listen", "127.0.0.1:0"]), 2)
            self.assertIn("--demo", err.getvalue())
        self.assertFalse((self.root / "state").exists())

    def test_ipv6_loopback_denied_before_ticket_exchange_by_default(self):
        with patch.object(launcher, "mint_loopback_ticket") as mint:
            with self.assertRaisesRegex(RuntimeError, r"::1/128.*allowed_cidrs"):
                launcher.run_up(self.args(listen="[::1]:0", open=True))
        mint.assert_not_called()

    def test_qr_with_real_isolated_hub(self):
        config = self.root / "config.json"
        config.write_text(json.dumps({"schema": 1, "hub": {"ingress_mode": "cloudflare-access"}, "nodes": []}),
                          encoding="utf-8")
        stop = Event()
        stop.set()
        for cloudflare in (False, True):
            with self.subTest(cloudflare=cloudflare):
                out = io.StringIO()
                svg = self.root / f"phone-{cloudflare}.svg"
                args = self.args(qr=True, qr_host="100.100.10.2", qr_svg=svg, config=config if cloudflare else None)
                with patch.object(launcher, "mint_loopback_ticket") as mint:
                    result = launcher.run_up(args, stop_event=stop, out=out)
                mint.assert_not_called()
                self.assertEqual(result["qr_url"], f"http://100.100.10.2:{result['port']}/")
                text = svg.read_text(encoding="utf-8")
                self.assertIn("<svg", text)
                self.assertIn(result["qr_url"], text)
                self.assertNotIn("?ticket=", text + out.getvalue())
                self.assertIn("listening on loopback only", out.getvalue())
                self.assertEqual("require Cloudflare Access authentication" in out.getvalue(), cloudflare)
        with self.assertRaisesRegex(ValueError, "--qr-host"):
            launcher.run_up(self.args(qr=True), stop_event=stop, out=io.StringIO())

    def test_non_loopback_uses_clean_urls_without_connecting_to_tailnet(self):
        with patch("hyperade_hub_gateway.server.GatewayServer") as server_class:
            server_class.return_value.server_port = 32001
            stop, browser, out = Event(), Mock(), io.StringIO()
            stop.set()
            with patch.object(launcher, "mint_loopback_ticket") as mint:
                result = launcher.run_up(self.args(listen="100.100.10.2:0", open=True, qr=True),
                                         open_browser=browser, stop_event=stop, out=out)
            browser.assert_called_once_with("http://100.100.10.2:32001/")
            self.assertEqual(result["qr_url"], result["open_url"])
            self.assertNotIn("loopback only", out.getvalue())
            self.assertNotIn("403 ingress_denied", out.getvalue())
            mint.assert_not_called()
            server_class.return_value.server_close.assert_called_once()

    def test_ingress_warnings_for_disallowed_lan_and_tailnet_ipv6(self):
        stop = Event()
        stop.set()
        with patch("hyperade_hub_gateway.server.GatewayServer") as server_class:
            server_class.return_value.server_port = 32001
            for host, authority in (("192.168.20.2", "192.168.20.2"),
                                    ("fd7a:115c:a1e0::42", "[fd7a:115c:a1e0::42]")):
                for bind in (True, False):
                    with self.subTest(host=host, bind=bind):
                        out = io.StringIO()
                        args = (self.args(listen=f"{authority}:0") if bind else
                                self.args(listen="100.100.10.2:0", qr=True, qr_host=host))
                        result = launcher.run_up(args, stop_event=stop, out=out)
                        label = "Bind IP" if bind else "--qr-host"
                        warning, = [w for w in result["warnings"] if "403 ingress_denied" in w]
                        self.assertIn(f"{label} {host} is outside allowed_cidrs", warning)
                        self.assertIn("client source IP", warning)
                        self.assertIn(warning, out.getvalue())
            config = self.root / "lan.json"
            config.write_text(json.dumps({"schema": 1, "hub": {"ingress_mode": "tailscale-direct",
                "allowed_cidrs": ["192.168.20.0/24", "fd7a:115c:a1e0::/48"]}, "nodes": []}), encoding="utf-8")
            result = launcher.run_up(self.args(listen="192.168.20.2:0", qr=True, qr_host="fd7a:115c:a1e0::42",
                                               config=config), stop_event=stop, out=io.StringIO())
            self.assertFalse(any("403 ingress_denied" in warning for warning in result["warnings"]))

    def test_ingress_authorities_and_rejected_inputs(self):
        self.assertEqual(launcher.build_ingress_url("::1", 123), "http://[::1]:123/")
        self.assertEqual(launcher.build_ingress_url("fd7a:115c:a1e0::2", 123, scheme="https"),
                         "https://[fd7a:115c:a1e0::2]:123/")
        for host in ("127.0.0.2", "10.1.2.3", "172.31.4.5", "192.168.2.3", "100.100.10.2"):
            self.assertEqual(launcher.build_ingress_url(host, 65535), f"http://{host}:65535/")
        for host in ("localhost", "0.0.0.0", "8.8.8.8", "169.254.1.1", "fd00::1", "::1%4", "127.0.0.1/a"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                launcher.build_ingress_url(host, 123)
        for port in (0, 65536, "123", True):
            with self.subTest(port=port), self.assertRaises(ValueError):
                launcher.build_ingress_url("127.0.0.1", port)
        with self.assertRaises(ValueError):
            launcher.mint_loopback_ticket("100.100.10.2", 123, "a" * 64)

    def test_qr_refuses_links_without_touching_targets(self):
        target = self.root / "original.svg"
        target.write_text("original", encoding="utf-8")
        link = self.root / "link.svg"
        self.symlink(link, target)
        with self.assertRaises(OSError):
            launcher._save_qr(link, "<svg/>")
        self.assertEqual(target.read_text(encoding="utf-8"), "original")
        self.assertEqual(set(self.root.iterdir()), {link, target})
        directory_link = self.root / "alias"
        self.symlink(directory_link, self.root, directory=True)
        with self.assertRaises(OSError):
            launcher._save_qr(directory_link / "new.svg", "<svg/>")
        self.assertFalse((self.root / "new.svg").exists())


class HandoffTests(IsolatedFiles):
    def setUp(self):
        super().setUp()
        self.drop, self.vault = self.root / "drop", self.root / "vault"
        self.drop.mkdir()
        self.vault.mkdir()
        self.raw = b"\x89PNG\r\n\x1a\n" + b"example"
        (self.drop / "sample.dat").write_bytes(self.raw)

    def test_raw_vault_and_node_app_round_trip(self):
        app = NodeApp(data_dir=self.root / "node", drop_dir=self.drop, adapters={}, private_seed=b"a" * 32)
        self.addCleanup(app.close)
        for target, vault in ((self.vault, self.vault), (app, self.root / "node" / "media")):
            with self.subTest(target=target), patch.object(app, "save_media", wraps=app.save_media) as save_media:
                result = stage_drop_to_media(self.drop, "sample.dat", target)
                if target is app:
                    save_media.assert_called_once_with("sample.dat", self.raw)
                else:
                    save_media.assert_not_called()
                self.assertTrue(result["media_id"].startswith("upload-"))
                self.assertEqual({k: v for k, v in result.items() if k != "media_id"},
                                 {"name": "sample.dat", "size": len(self.raw), "mime": "image/png",
                                  "source_drop_name": "sample.dat"})
                attachment = resolve_media(vault, result["media_id"])
                self.assertEqual(attachment["mime"], result["mime"])
                self.assertEqual(Path(attachment["path"]).read_bytes(), self.raw)
        self.assertEqual((self.drop / "sample.dat").read_bytes(), self.raw)

    def test_safety_rejections_and_size_bound(self):
        for name in ("../sample.dat", "..\\sample.dat", ".env", "foo.key", "secret.PEM",
                     TEMP_PREFIX + "rx.part", "unfinished.part", "sample.lnk", "x\x85.txt"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                stage_drop_to_media(self.drop, name, self.vault)
        with self.assertRaisesRegex(ValueError, "max_bytes"):
            read_drop_file(self.drop, "sample.dat", max_bytes=len(self.raw) - 1)
        self.assertEqual(read_drop_file(self.drop, "sample.dat", max_bytes=len(self.raw)),
                         ("sample.dat", self.raw, "image/png"))
        self.assertFalse(any(self.vault.iterdir()))

    def test_type_sniffing_prefers_magic(self):
        for i, (suffix, raw, mime) in enumerate((
            (".pdf", b"GIF89a", "image/gif"), (".dat", b"RIFFabcdWEBP", "image/webp"),
            (".txt", b"\xff\xd8\xff", "image/jpeg"), (".md", b"# title", "text/markdown"),
            (".HTML", b"<p>text</p>", "text/html"), (".other", b"123", "application/octet-stream"),
        )):
            name = f"sample-{i}{suffix}"
            (self.drop / name).write_bytes(raw)
            self.assertEqual(read_drop_file(self.drop, name), (name, raw, mime))

    def test_raw_vault_and_node_quotas(self):
        with self.assertRaises(DropError) as err:
            stage_drop_to_media(self.drop, "sample.dat", self.vault, max_total_bytes=len(self.raw) - 1)
        self.assertEqual(err.exception.status, 413)
        self.assertFalse(any(self.vault.iterdir()))
        stage_drop_to_media(self.drop, "sample.dat", self.vault, max_files=1, max_total_bytes=len(self.raw))
        for cap in ({"max_files": 1}, {"max_total_bytes": len(self.raw) * 2 - 1}):
            with self.subTest(cap=cap), self.assertRaises(DropError):
                stage_drop_to_media(self.drop, "sample.dat", self.vault, **cap)
        self.assertEqual(len(list(self.vault.iterdir())), 1)
        app = NodeApp(data_dir=self.root / "node", drop_dir=self.drop, adapters={}, private_seed=b"a" * 32)
        self.addCleanup(app.close)
        with patch("hyperade_node_agent.app.MAX_MEDIA_FILES", 1):
            stage_drop_to_media(self.drop, "sample.dat", app)
            with self.assertRaises(DropError):
                stage_drop_to_media(self.drop, "sample.dat", app)

    def test_vault_quota_uses_authoritative_link_count_not_enumeration(self):
        first = stage_drop_to_media(self.drop, "sample.dat", self.vault, max_files=2)
        real_scandir = os.scandir
        enumerated = []

        @contextmanager
        def windows_scandir(scan_path):
            with real_scandir(scan_path) as entries:
                def simulate(entry):
                    info = entry.stat(follow_symlinks=False)
                    fake_stat = Mock(return_value=SimpleNamespace(st_mode=info.st_mode, st_nlink=0,
                                                                  st_size=info.st_size))
                    enumerated.append(fake_stat)
                    return SimpleNamespace(name=entry.name, stat=fake_stat)
                yield map(simulate, entries)

        with patch.object(handoff.os, "scandir", side_effect=windows_scandir):
            second = stage_drop_to_media(self.drop, "sample.dat", self.vault, max_files=2)
            with self.assertRaises(DropError) as err:
                stage_drop_to_media(self.drop, "sample.dat", self.vault, max_files=2)
        self.assertEqual(err.exception.status, 413)
        self.assertNotEqual(first["media_id"], second["media_id"])
        self.assertTrue(enumerated)
        for fake_stat in enumerated:
            fake_stat.assert_not_called()

    def test_rejects_hard_links(self):
        try:
            os.link(self.drop / "sample.dat", self.drop / "hard.dat")
        except (OSError, NotImplementedError):
            self.skipTest("Hard links are not available to this test user")
        with self.assertRaises(PermissionError):
            read_drop_file(self.drop, "hard.dat")

    def test_rejects_symlinks_in_drop_and_vault(self):
        self.symlink(self.drop / "link.txt", self.drop / "sample.dat")
        linked_dir = self.root / "alias"
        self.symlink(linked_dir, self.drop, directory=True)
        for directory, name in ((self.drop, "link.txt"), (linked_dir, "sample.dat")):
            with self.subTest(directory=directory, name=name), self.assertRaises(OSError):
                read_drop_file(directory, name)
        with self.assertRaises(PermissionError):
            stage_drop_to_media(self.drop, "sample.dat", linked_dir)
        self.symlink(self.vault / "unsafe", self.drop, directory=True)
        with self.assertRaises(PermissionError):
            stage_drop_to_media(self.drop, "sample.dat", self.vault)

    def test_handoff_plan_is_deterministic_and_bounded(self):
        local = plan_cross_node_handoff("node-a", "node-a", "report.md", 0)
        remote = plan_cross_node_handoff("node-a", "node-b", "report.md", 10, max_bytes=10)
        self.assertEqual(local["mode"], "local_stage")
        self.assertFalse(local["requires_relay"])
        self.assertNotIn("source_drop_path", local)
        self.assertEqual(remote, {"mode": "remote_relay", "requires_relay": True, "source_node_id": "node-a",
                                  "target_node_id": "node-b", "filename": "report.md", "size": 10,
                                  "target_media_path": "media/{media_id}/report.md",
                                  "source_drop_path": "drop/report.md"})
        for values in (("INVALID", "node-b", "report.md", 1), ("node-a", "../b", "report.md", 1),
                       ("node-a", "b", ".env", 1), ("node-a", "b", "temp.part", 1),
                       ("node-a", "b", "file", True), ("node-a", "b", "file", 1.0),
                       ("node-a", "b", "file", -1), ("node-a", "b", "file", 11)):
            with self.subTest(values=values), self.assertRaises(ValueError):
                plan_cross_node_handoff(*values, max_bytes=10)
