"""Offline desktop, service, browser and distribution contracts."""

from configparser import ConfigParser
from contextlib import redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import ENV_TOKEN, verify_peer
from hyperade_ops_dx import desktop_entry as desktop, launcher

ROOT = Path(__file__).resolve().parents[3]


def ini(path):
    config = ConfigParser(interpolation=None, delimiters=("=",))
    config.optionxform = str
    config.read_string(path.read_text(encoding="utf-8"))
    return config


class IsolatedHome(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                         LOCALAPPDATA=str(self.home / "local"), XDG_STATE_HOME=str(self.home / "state"),
                         XDG_DATA_HOME=str(self.home / "data"), XDG_CONFIG_HOME=str(self.home / "config"))
        env.start()
        self.addCleanup(env.stop)
        self.script = self.home / "Some app & user's %F" / "hyperade.py"
        self.shortcut = self.home / "data/applications/hyperade.desktop"
        self.unit = self.home / "config/systemd/user/hyperade-hub.service"
        self.command = self.home / "Applications/HyperADE.command"
        self.plist = self.home / "Library/LaunchAgents/io.hyperade.hub.plist"


class DesktopTests(IsolatedHome):
    def invoke(self, platform, *args, status=0, script=None):
        output = io.StringIO()
        with (patch.object(sys, "platform", platform), redirect_stdout(output), redirect_stderr(output)):
            code = desktop.main(list(args), launcher=script or self.script)
        self.assertEqual(code, status, output.getvalue())
        return output.getvalue()

    def test_linux_idempotent_user_files_and_opt_in_remove(self):
        with patch.object(subprocess, "run") as run:
            self.invoke("linux", "install")
            self.assertFalse(self.unit.exists())
            first = self.shortcut.read_bytes()
            for _ in range(2):
                self.invoke("linux", "install", "--service")
                self.assertEqual(self.shortcut.read_bytes(), first)
            entry = ini(self.shortcut)["Desktop Entry"]
            self.assertEqual((entry["Name"], entry["Type"], entry["Terminal"]), ("HyperADE", "Application", "false"))
            line = entry["Exec"].replace("\\\\", "\\").replace("%%", "%")
            prefix = [sys.executable, "-I", "-S", "-B", str(self.script), "up"]
            self.assertEqual(shlex.split(line), [*prefix, "--app"])
            unit = ini(self.unit)
            self.assertEqual(unit["Install"]["WantedBy"], "default.target")
            self.assertEqual(shlex.split(unit["Service"]["ExecStart"].replace("%%", "%")), prefix)
            self.invoke("linux", "remove")
            self.assertTrue(self.unit.is_file())
            for _ in range(2):
                self.invoke("linux", "remove", "--service")
            self.assertFalse(self.shortcut.exists() or self.unit.exists())
            run.assert_not_called()

    def test_default_xdg_locations_and_linux_explicit_enable_only(self):
        with (patch.dict(os.environ, XDG_DATA_HOME="", XDG_CONFIG_HOME=""),
              patch("shutil.which", return_value="/bin/systemctl") as which, patch.object(subprocess, "run") as run):
            self.invoke("linux", "install", "--enable-service")
            which.assert_called_once_with("systemctl")
            run.assert_called_once_with(["/bin/systemctl", "--user", "enable", "--now", self.unit.name],
                                        check=True, shell=False)
            self.assertTrue((self.home / ".local/share/applications" / self.shortcut.name).is_file())
            self.assertTrue((self.home / ".config/systemd/user" / self.unit.name).is_file())
            self.assertFalse(any((self.home / rc).exists() for rc in (".bashrc", ".zshrc")))

    def test_port_is_part_of_shortcut_and_service_ownership(self):
        for platform, shortcut, service in (("linux", self.shortcut, self.unit), ("darwin", self.command, self.plist)):
            with self.subTest(platform=platform):
                self.invoke(platform, "install", "--service", "--port", "1024")
                original = shortcut.read_bytes(), service.read_bytes()
                listen = ["--listen", "127.0.0.1:1024"]
                if platform == "linux":
                    for line in (ini(shortcut)["Desktop Entry"]["Exec"], ini(service)["Service"]["ExecStart"]):
                        self.assertTrue(line.endswith(' "--listen" "127.0.0.1:1024"'))
                else:
                    self.assertEqual(shlex.split(shortcut.read_text().splitlines()[1])[-3:], ["--app", *listen])
                    self.assertEqual(plistlib.loads(original[1])["ProgramArguments"][-3:], ["up", *listen])
                for action in ("install", "remove"):
                    for args in ((), ("--port", "65535")):
                        self.assertIn("Refusing", self.invoke(platform, action, "--service", *args, status=2))
                        self.assertEqual((shortcut.read_bytes(), service.read_bytes()), original)
                self.invoke(platform, "remove", "--service", "--port", "1024")
                self.assertFalse(shortcut.exists() or service.exists())

    def test_invalid_ports_rejected_before_writes(self):
        for action in ("install", "remove"):
            for value in ("0", "1023", "65536", "1.5", "abc"):
                with self.subTest(action=action, port=value), self.assertRaises(SystemExit):
                    self.invoke("linux", action, "--port", value)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_omitted_port_preserves_legacy_bytes(self):
        command = [sys.executable, "-I", "-S", "-B", str(self.script)]
        self.invoke("linux", "install", "--service")
        for path, quote in ((self.shortcut, desktop._desktop_arg), (self.unit, desktop._unit_arg)):
            template = (ROOT / "packaging/linux" / path.name).read_text(encoding="utf-8")
            self.assertEqual(path.read_bytes(), template.replace("{{COMMAND}}", " ".join(map(quote, command))).encode())
        self.invoke("darwin", "install", "--service")
        expected = "#!/bin/sh\nexec " + shlex.join([*command, "up", "--app"]) + "\n"
        self.assertEqual(self.command.read_bytes(), expected.encode())
        agent = plistlib.loads((ROOT / "packaging/macos/io.hyperade.hub.plist.tmpl").read_bytes())
        agent["ProgramArguments"] = [*command, "up"]
        self.assertEqual(self.plist.read_bytes(), plistlib.dumps(agent))

    def test_macos_script_plist_and_explicit_bootstrap(self):
        self.script = self.home / "App <one> & user's $name" / "hyperade.py"
        expected = [sys.executable, "-I", "-S", "-B", str(self.script), "up"]
        with (patch("shutil.which", return_value="/bin/launchctl"), patch.object(subprocess, "run") as run,
              patch.object(os, "getuid", return_value=501, create=True)):
            self.invoke("darwin", "install")
            self.assertFalse(self.plist.exists())
            self.invoke("darwin", "install", "--service")
            agent = plistlib.loads(self.plist.read_bytes())
            self.assertEqual(agent["Label"], "io.hyperade.hub")
            self.assertEqual(agent["ProgramArguments"], expected)
            self.assertFalse(agent["RunAtLoad"] or agent["KeepAlive"])
            self.assertIn(b"&amp;", self.plist.read_bytes())
            lines = self.command.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], "#!/bin/sh")
            self.assertEqual(shlex.split(lines[1]), ["exec", *expected, "--app"])
            if os.name == "posix":
                self.assertTrue(os.access(self.command, os.X_OK))
            run.assert_not_called()
            self.invoke("darwin", "install", "--service", "--enable-service")
            run.assert_called_once_with(["/bin/launchctl", "bootstrap", "gui/501", str(self.plist)],
                                        check=True, shell=False)
            self.invoke("darwin", "install", "--service")
            self.assertTrue(plistlib.loads(self.plist.read_bytes())["RunAtLoad"])
            self.invoke("darwin", "remove", "--service")
            self.assertFalse(self.plist.exists() or self.command.exists())
            self.assertEqual(run.call_count, 1)

    def test_no_implicit_or_abbreviated_enable_or_unsupported_writes(self):
        with patch("shutil.which", return_value=None), patch.object(subprocess, "run") as run:
            for platform in ("linux", "darwin"):
                self.assertIn("not found", self.invoke(platform, "install", "--enable-service", status=2))
                with self.assertRaises(SystemExit):
                    self.invoke(platform, "install", "--enable")
            for platform in ("win32", "freebsd"):
                self.assertIn("unsupported", self.invoke(platform, "install", "--service", status=2))
            run.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_embedded_metacharacters_and_control_characters(self):
        script = self.home / 'one "$HOME" %n ; two' / "hyperade.py"
        with patch.object(sys, "platform", "linux"):
            entry, unit = desktop._entries(script, True)
            self.assertIn(r'one \\"\\$HOME\\" %%n ; two', entry.data.decode())
            self.assertIn(r'one \"$$HOME\" %%n ; two', unit.data.decode())
        with patch.object(sys, "platform", "darwin"):
            entry, agent = desktop._entries(script, True)
            self.assertEqual(shlex.split(entry.data.decode().splitlines()[1])[-3], str(script))
            self.assertEqual(plistlib.loads(agent.data)["ProgramArguments"][-2], str(script))
        for platform in ("linux", "darwin"):
            for name in ("bad\nExec=other", "bad\r", "bad\x00", "bad\x7f", "bad\t", ".."):
                with self.subTest(platform=platform, name=name):
                    self.invoke(platform, "install", "--service", script=self.home / name / "app", status=2)
        with patch.dict(os.environ, XDG_DATA_HOME="relative"):
            self.invoke("linux", "install", status=2)
        with patch.dict(os.environ, XDG_CONFIG_HOME=str(self.home / ("." + "codex") / "nested")):
            self.invoke("linux", "install", "--service", status=2)
        self.assertFalse(self.shortcut.exists() or self.command.exists())

    def test_preserve_edited_foreign_and_hard_linked_entries(self):
        self.invoke("linux", "install", "--service")
        self.unit.write_bytes(self.unit.read_bytes() + b"# manual edit\n")
        for action in ("install", "remove"):
            self.invoke("linux", action, "--service", status=2)
            self.assertTrue(self.shortcut.exists())
            self.assertTrue(self.unit.read_bytes().endswith(b"# manual edit\n"))
        (self.home / "alias").hardlink_to(self.shortcut)
        self.invoke("linux", "remove", status=2)
        self.assertTrue(self.shortcut.exists())
        self.command.parent.mkdir()
        self.command.write_bytes(b"unrelated")
        self.invoke("darwin", "install", status=2)
        self.invoke("darwin", "remove", status=2)
        self.assertEqual(self.command.read_bytes(), b"unrelated")

    def legacy_linux_unit(self):
        # v1.0.0:packaging/linux/hyperade-hub.service, independent of the current template.
        template = (b"[Unit]\nDescription=HyperADE Hub\n\n[Service]\nType=simple\n"
                    b"ExecStart={{COMMAND}} up\nRestart=on-failure\nRestartSec=5\nUMask=0077\n"
                    b"\n[Install]\nWantedBy=default.target\n")
        command = [sys.executable, "-I", "-S", "-B", str(self.script)]
        return template.replace(b"{{COMMAND}}", " ".join(map(desktop._unit_arg, command)).encode())

    def test_exact_legacy_services_upgrade_without_enabling_or_resetting_login(self):
        with patch.object(subprocess, "run") as run:
            self.invoke("linux", "install", "--service")
            current = self.unit.read_bytes()
            self.assertIn(b'Environment="PATH=', current)
            self.assertIn(b"StateDirectory=hyperade-service\nStateDirectoryMode=0700\n"
                          b"WorkingDirectory=%S/hyperade-service\n", current)
            self.unit.write_bytes(self.legacy_linux_unit())
            self.invoke("linux", "install", "--service")
            self.assertEqual(self.unit.read_bytes(), current)

            self.invoke("darwin", "install", "--service")
            agent = plistlib.loads(self.plist.read_bytes())
            self.assertTrue(agent["WorkingDirectory"])
            self.assertTrue(agent["EnvironmentVariables"]["PATH"])
            for enabled in (False, True):
                old = dict(agent, RunAtLoad=enabled)
                del old["WorkingDirectory"], old["EnvironmentVariables"]
                self.plist.write_bytes(plistlib.dumps(old))
                self.invoke("darwin", "install", "--service")
                self.assertEqual(self.plist.read_bytes(), plistlib.dumps(dict(agent, RunAtLoad=enabled)))
            run.assert_not_called()

    def test_edited_legacy_service_is_not_owned_even_with_matching_launcher(self):
        for platform, path in (("linux", self.unit), ("darwin", self.plist)):
            with self.subTest(platform=platform), patch.object(sys, "platform", platform):
                shortcut, service = desktop._entries(self.script, True)
                path.parent.mkdir(parents=True)
                if platform == "darwin":
                    edited = plistlib.dumps(dict(plistlib.loads(service.legacy), KeepAlive=True))
                else:
                    edited = self.legacy_linux_unit().replace(b"RestartSec=5", b"RestartSec=6")
                path.write_bytes(edited)
                for action in ("install", "remove"):
                    self.assertIn("Refusing", self.invoke(platform, action, "--service", status=2))
                    self.assertEqual(path.read_bytes(), edited)
                    self.assertFalse(shortcut.path.exists())

    def test_linked_ancestor_and_linked_file_are_never_followed(self):
        other = self.home / "other"
        other.mkdir()
        try:
            (self.home / "data").symlink_to(other, target_is_directory=True)
            (self.home / "Library").symlink_to(other, target_is_directory=True)
            self.command.parent.mkdir()
            self.command.symlink_to(other / "missing")
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation not permitted")
        for action in ("install", "remove"):
            self.invoke("linux", action, "--service", status=2)
            self.invoke("darwin", action, status=2)
        self.assertTrue(self.command.is_symlink())
        self.command.unlink()
        self.invoke("darwin", "install", "--service", status=2)
        self.assertEqual(list(other.iterdir()), [])


class AppTests(IsolatedHome):
    def test_browser_priority_discrete_arguments_and_fallback(self):
        url = "http://127.0.0.1:1234/?ticket=" + "b" * 64
        for choice in ("google-chrome", "microsoft-edge", "brave-browser", None):
            with (self.subTest(choice=choice), patch.object(sys, "platform", "linux"),
                  patch.dict(os.environ, {ENV_TOKEN: "a" * 64}), patch("shutil.which") as which,
                  patch.object(subprocess, "Popen") as spawn, patch.object(subprocess, "run") as fallback):
                browser = Mock()
                which.side_effect = lambda name: "/bin/my browser" if name == choice else None
                launcher._browse(url, browser, app=True)
                fallback.assert_not_called()
                names = [call.args[0] for call in which.call_args_list]
                self.assertEqual(names[0], "google-chrome")
                if choice in ("brave-browser", None):
                    self.assertLess(names.index("microsoft-edge"), names.index("brave-browser"))
                if choice:
                    spawn.assert_called_once()
                    self.assertEqual(spawn.call_args.args[0], ["/bin/my browser", "--app=" + url])
                    self.assertIs(spawn.call_args.kwargs["shell"], False)
                    self.assertEqual(spawn.call_args.kwargs["stderr"], subprocess.DEVNULL)
                    self.assertNotIn(ENV_TOKEN, spawn.call_args.kwargs["env"])
                    browser.assert_not_called()
                else:
                    browser.assert_called_once_with(url)
                    spawn.assert_not_called()

    def test_default_browser_isolated_for_open_and_app_fallback(self):
        token = "a" * 64
        url = "http://127.0.0.1:1234/?ticket=" + "b" * 64

        def invoke(*args, **kwargs):
            self.assertEqual(os.environ[ENV_TOKEN], token)  # Even while spawning the child.
            return SimpleNamespace(returncode=0)

        for app, executable in ((False, None), (True, None), (True, "/bin/chrome")):
            with (self.subTest(app=app, executable=executable), patch.dict(os.environ, {ENV_TOKEN: token}),
                  patch("webbrowser.open") as default, patch("shutil.which", return_value=executable),
                  patch.object(subprocess, "Popen", side_effect=OSError) as spawn,
                  patch.object(subprocess, "run", side_effect=invoke) as run):
                launcher._browse(url, default if executable else None, app=app)
                default.assert_not_called()
                self.assertEqual(spawn.called, bool(executable))
                run.assert_called_once()
                argv, options = run.call_args.args[0], run.call_args.kwargs
                self.assertEqual(argv[0], sys.executable)
                self.assertIn("webbrowser.open(sys.stdin.read())", argv[-1])
                self.assertNotIn("ticket=", " ".join(argv))
                self.assertEqual(options["input"], url)
                self.assertNotIn(ENV_TOKEN, options["env"])
                self.assertIs(options["shell"], False)
                self.assertEqual(options["timeout"], 15)
                self.assertEqual((options["stdout"], options["stderr"]), (subprocess.DEVNULL,) * 2)

    def test_reuse_checks_verified_mode_before_requesting_a_ticket(self):
        token = "a" * 64
        for demo, health in ((True, b'{"demo_mode":false}'), (False, b'{"demo_mode":true}'),
                             (True, b'{"demo_mode":1}'), (True, b'{}')):
            with (self.subTest(demo=demo, health=health), patch("hyperade_loopback_auth.current", return_value=token),
                  patch("hyperade_loopback_auth.verify_peer", return_value=health) as proof,
                  patch("http.client.HTTPConnection") as conn, patch.object(launcher, "_browse") as browse,
                  patch("hyperade_hub_gateway.gateway.Gateway") as create, redirect_stderr(io.StringIO()) as err):
                args = ["--app", "--listen", launcher.DEFAULT_LISTEN]
                self.assertEqual(launcher.main(args + (["--demo"] if demo else [])), 2)
                self.assertIn("expected demo mode" if demo else "expected live mode", err.getvalue())
                proof.assert_called_once_with(conn.return_value, token, host=launcher.DEFAULT_LISTEN)
                conn.return_value.request.assert_not_called()
                conn.return_value.close.assert_called_once()
                create.assert_not_called()
                browse.assert_not_called()

    def test_real_hub_reused_without_duplicate_startup(self):
        token = "a" * 64
        from hyperade_hub_gateway.paths import default_data_dir
        hub = Gateway(data_dir=default_data_dir(), demo=True)
        with GatewayServer(("127.0.0.1", 0), hub, token=token) as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                listen = f"127.0.0.1:{server.server_port}"
                log = io.StringIO()
                with (patch("hyperade_loopback_auth.current", return_value=token),
                      patch("hyperade_loopback_auth.verify_peer", wraps=verify_peer) as proof,
                      patch("hyperade_hub_gateway.gateway.Gateway") as create,
                      patch.object(launcher, "resolve_web_dist", return_value=None),
                      patch("shutil.which", return_value=None),
                      patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0)) as browser,
                      redirect_stdout(log), redirect_stderr(log)):
                    self.assertEqual(launcher.main(["--app", "--demo", "--listen", listen]), 0)
                    create.assert_not_called()
                    proof.assert_called_once()
                    browser.assert_called_once()
                url = urlsplit(browser.call_args.kwargs["input"])
                self.assertEqual(url.netloc, listen)
                self.assertRegex(url.query, r"^ticket=[a-f0-9]{64}$")
                self.assertNotIn(token, log.getvalue() + url.query)
                self.assertNotIn("ticket=", log.getvalue())
                conn = http.client.HTTPConnection(listen, timeout=2)
                try:
                    conn.request("GET", "/?" + url.query)
                    with conn.getresponse() as response:
                        self.assertEqual(response.status, 302)
                finally:
                    conn.close()
                self.assertTrue(worker.is_alive())
            finally:
                server.shutdown()
                worker.join(timeout=2)

    def test_configured_address_and_stale_credential(self):
        config = self.home / "nodes.json"
        config.write_text(json.dumps({"schema": 1, "nodes": [], "hub": {
            "ingress_mode": "tailscale-direct", "listen": "127.0.0.1:6171"}}), encoding="utf-8")
        args = SimpleNamespace(config=config, listen=None, data_dir=self.home, demo=False)
        with (patch("hyperade_loopback_auth.current", return_value="a" * 64),
              patch.object(launcher, "mint_loopback_ticket", side_effect=ConnectionRefusedError()) as mint):
            browser = Mock()
            self.assertIsNone(launcher._reuse_app(args, browser))
            mint.assert_called_once_with("127.0.0.1", 6171, "a" * 64, expected_demo=False)
            browser.assert_not_called()

    def test_no_credential_never_trusts_an_occupied_port(self):
        args = SimpleNamespace(listen=launcher.DEFAULT_LISTEN, data_dir=self.home)
        with (patch("hyperade_loopback_auth.current", side_effect=FileNotFoundError()),
              patch("hyperade_ops_dx.doctor._port_in_use", return_value=True) as probe,
              self.assertRaisesRegex(RuntimeError, "Cannot verify")):
            launcher._reuse_app(args, Mock())
        probe.assert_called_once_with("127.0.0.1", 18089)

    def test_fail_closed_and_redact_peer_and_browser_errors(self):
        secret = "c" * 64
        for result in (http.client.BadStatusLine(secret), secret):
            log = io.StringIO()
            with (patch("hyperade_loopback_auth.current", return_value="a" * 64),
                  patch.object(launcher, "mint_loopback_ticket", side_effect=[result]),
                  patch("hyperade_hub_gateway.gateway.Gateway") as gateway, patch("shutil.which", return_value=None),
                  patch.object(subprocess, "run", side_effect=OSError("ticket=" + secret)) as browser,
                  redirect_stdout(log), redirect_stderr(log)):
                self.assertEqual(launcher.main(["--app", "--listen", launcher.DEFAULT_LISTEN]), 2)
                gateway.assert_not_called()
                self.assertEqual(browser.call_count, int(result == secret))
            self.assertNotIn(secret, log.getvalue())
            self.assertNotIn("ticket=", log.getvalue())

    def test_no_listener_starts_foreground_and_opens_app(self):
        stop, log = Event(), io.StringIO()
        stop.set()
        with (patch("shutil.which", return_value="/bin/chrome"), patch.object(subprocess, "Popen") as spawn,
              patch.object(launcher, "Event", return_value=stop), patch("hyperade_loopback_auth.current") as current,
              redirect_stdout(log), redirect_stderr(log)):
            self.assertEqual(launcher.main(["--app", "--demo", "--listen", "127.0.0.1:0", "--isolated-token"]), 0)
            current.assert_not_called()
            self.assertRegex(spawn.call_args.args[0][1], r"^--app=http://127\.0\.0\.1:\d+/\?ticket=[a-f0-9]{64}$")
        self.assertNotIn("ticket=", log.getvalue())

    @unittest.skipUnless(os.name == "posix", "POSIX credential directory modes")
    def test_first_login_creates_private_state_before_gateway(self):
        stop = Event()
        stop.set()
        with (patch("shutil.which", return_value=None),
              patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0)) as browser,
              patch.object(launcher, "Event", return_value=stop), redirect_stdout(io.StringIO())):
            self.assertEqual(launcher.main(["--app", "--demo", "--listen", "127.0.0.1:0"]), 0)
        browser.assert_called_once()
        state = self.home / "state/hyperade"
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)
        self.assertEqual((state / "loopback.token").stat().st_mode & 0o777, 0o600)


class DistributionTests(IsolatedHome):
    def test_source_and_packaged_dispatch_and_templates(self):
        command = [sys.executable, "-I", "-B", "-S", "-X", "utf8"]
        bundle = self.home / "portable"
        subprocess.run([*command, str(ROOT / "scripts/package_portable.py"), str(bundle), "--commercial",
                        "--allow-demo-only"], capture_output=True, check=True, timeout=30)
        for relative in ("linux/hyperade.desktop", "linux/hyperade-hub.service", "macos/io.hyperade.hub.plist.tmpl"):
            self.assertEqual((bundle / "packaging" / relative).read_bytes(), (ROOT / "packaging" / relative).read_bytes())
        for script in (ROOT / "scripts/hyperade.py", bundle / "hyperade.py"):
            def help_text(*args):
                return subprocess.check_output([*command, str(script), *args, "--help"], timeout=15, text=True)
            self.assertIn("hub,node,demo,up,doctor,ext,mcp,desktop", help_text())
            self.assertIn("--enable-service", help_text("desktop", "install"))
            self.assertIn("--service", help_text("desktop", "remove"))
        formula = (ROOT / "packaging/homebrew/hyperade.rb.tmpl").read_text(encoding="utf-8")
        for item in ("{{VERSION}}", "{{SHA256}}", "commercial-portable.tar.gz", 'license "MIT"',
                     'depends_on "python@3.12"', "test do"):
            self.assertIn(item, formula)

    def test_offline_installer_requires_tag_and_valid_digest_before_unpack(self):
        installer = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        payload = installer.split("<<'PY'\n")[1].rsplit("\nPY", 1)[0]
        fake = {"fcntl": SimpleNamespace(flock=lambda *_: None, LOCK_EX=2, LOCK_NB=4)} if os.name == "nt" else {}
        name = "HyperADE-v1.2.3-portable.tar.gz"
        (self.home / name).write_bytes(b"corrupt")
        (self.home / "SHA256SUMS.txt").write_text("0" * 64 + "  " + name + "\n", encoding="ascii")
        with (patch.dict(sys.modules, fake), patch("urllib.request.urlopen", side_effect=AssertionError("network")),
              patch.object(sys, "argv", ["install.sh", "--from-dir", str(self.home)]), redirect_stderr(io.StringIO())):
            with self.assertRaises(SystemExit) as err:
                exec(compile(payload, "install.sh", "exec"), {})
            self.assertEqual(err.exception.code, 2)
            sys.argv.extend(["--version", "v1.2.3"])
            with self.assertRaisesRegex(SystemExit, "SHA-256 mismatch"):
                exec(compile(payload, "install.sh", "exec"), {})
        self.assertFalse((self.home / ".local/bin/hyperade").exists())

    def test_ci_matrix_and_posix_smoke_block(self):
        # Check this workflow's block structure and literal indentation, not a general YAML parser.
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("\t", ci)
        core = ci.split("\njobs:\n  python-core:\n")[1].split("\n  web-ui:\n")[0]
        matrix, steps = core.split("\n    steps:\n")
        for runner in ("ubuntu", "macos", "windows"):
            self.assertRegex(matrix, rf"(?m)^          - os: {runner}-latest\n            python: '3\.\d+'$")
        run = steps.split("        shell: bash\n        run: |\n")[1]
        self.assertTrue(all(not line or line.startswith(" " * 10) for line in run.splitlines()))
        smoke = run.split('if [[ "$RUNNER_OS" == Linux || "$RUNNER_OS" == macOS ]]; then')[1]
        self.assertTrue(smoke.rstrip().endswith("fi"))
        self.assertIn("$RUNNER_TEMP", smoke)
        self.assertNotRegex(smoke, r"\$\{?TMPDIR[\"}/]")
        self.assertRegex(smoke, r'"\$\{python_cmd\[@\]\}" .*scripts/build_node_pyz\.py --output .*\.pyz')
        self.assertIn('node.pyz" --help', smoke)
        self.assertIn("bash -n scripts/install.sh", smoke)
        subshell = smoke.split("\n            (\n")[1].split("\n            )\n")[0]
        setup, install = subshell.split('export HOME="$smoke/home"')
        self.assertIn('py_dir=$("${python_cmd[@]}"', setup)
        self.assertIn("os.path.dirname(sys.executable)", setup)
        self.assertIn('py_version=$("${python_cmd[@]}" --version)', setup)
        self.assertLess(setup.index('test -x "$py_dir/python3"'), setup.index('PATH="$py_dir:$PATH"'))
        self.assertEqual(install.count("sh scripts/install.sh --from-dir"), 2)
        checks = install.split("sh scripts/install.sh --from-dir")[0]
        self.assertIn('test "$(command -v python3)" = "$py_dir/python3"', checks)
        self.assertIn('test "$(python3 --version)" = "$py_version"', checks)
        self.assertIn("SHA256SUMS.txt", smoke)
        self.assertNotIn("--enable-service", smoke)
