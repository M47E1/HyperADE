from contextlib import ExitStack
from ipaddress import ip_address
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from hyperade_adapter_base import EventHub
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode, create_local_node, launch_workspace
from hyperade_hub_gateway.server import GatewayServer, Handler
from test_hub_gateway import TOKEN, directory_link, request, running

ROUTE = "/api/local/open-workspace"
BODY = {"workspace_id": "project", "target": "vscode"}


class OpenWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.project = root / "project & notes"
        self.project.mkdir()
        events = EventHub("local", "codex")
        adapter = Mock(id="codex", display_name="Codex", capabilities={"workspaces": True})
        adapter.health.return_value = {"online": True}
        adapter.stream_events, adapter.close = events.stream, events.close
        self.rows = [{"id": "project", "path": str(self.project)}]
        adapter.list_workspaces.return_value = self.rows
        hub = Gateway(data_dir=root, local_node=create_local_node(root, adapters={"codex": adapter}))
        self.server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)))
        self.launch = self.stack.enter_context(patch("hyperade_hub_gateway.server.launch_workspace"))

    def post(self, status, body=BODY, server=None, **kwargs):
        actual, _, raw = request((server or self.server).server_port, "POST", ROUTE, body, **kwargs)
        self.assertEqual(actual, status, raw)
        return json.loads(raw)

    def test_only_exact_unambiguous_local_ids(self):
        for unknown in ("unknown", str(self.project)):
            self.assertEqual(self.post(404, dict(BODY, workspace_id=unknown)), {"error": "not_found"})
        self.post(400, dict(BODY, path=str(self.project)))
        self.post(400, dict(BODY, target="notepad"))
        self.rows.append({"id": "project", "path": str(self.project.parent)})
        self.post(404)
        with directory_link(self.project.parent / "link", self.project):
            self.rows[:] = [{"id": "project", "path": str(self.project.parent / "link")}]
            self.post(404)
        self.launch.assert_not_called()

    def test_tunnel_remote_mobile_and_unauthenticated_requests_never_launch(self):
        tunnel = self.stack.enter_context(running(self.server.tunnel_listener(0, "phone.example.test", Mock())))
        denied = self.post(403, server=tunnel, auth=False, headers={"Host": tunnel.tunnel_host})
        self.assertEqual(denied, {"error": "forbidden"})
        with patch.object(Handler, "_ingress", return_value=ip_address("100.64.0.2")):
            self.assertEqual(self.post(403, auth=False), denied)
        for headers in ({"Forwarded": "for=127.0.0.1"}, {"User-Agent": "iPhone"}, {"Sec-CH-UA-Mobile": "?1"}):
            self.assertEqual(self.post(403, headers=headers), denied)
        self.post(401, auth=False)
        self.launch.assert_not_called()

    def test_allowlist_uses_registered_directory(self):
        for target in ("vscode", "cursor", "antigravity", "terminal", "explorer"):
            self.assertEqual(self.post(200, dict(BODY, target=target)), {"ok": True})
            self.launch.assert_called_with(target, self.project)
        self.launch.side_effect = FileNotFoundError()
        self.assertEqual(self.post(503, dict(BODY, target="antigravity")), {"error": "launch_failed"})

    def test_open_capability_requires_embedded_node(self):
        def capability():
            status, _, raw = request(self.server.server_port, "GET", "/api/mesh/state")
            self.assertEqual(status, 200)
            return json.loads(raw)["can_open_workspace"]

        hub = self.server.gateway
        self.assertTrue(capability())
        with patch.object(hub, "local", UnavailableNode()):
            self.assertFalse(capability())
            self.post(404)
        self.launch.assert_not_called()

    def test_mode_change_during_lookup_invalidates_launch_even_after_return_to_live(self):
        hub = self.server.gateway

        def lookup(_):
            hub.toggle_demo(True)
            if restore:
                hub.toggle_demo(False)
            return self.project

        with patch.object(hub.local, "workspace_path", side_effect=lookup):
            for restore in (True, False):
                self.assertEqual(self.post(403), {"error": "forbidden"})
        self.launch.assert_not_called()

    def test_mode_round_trip_during_body_read_is_rejected(self):
        from hyperade_hub_gateway.server import Handler

        hub = self.server.gateway
        orig_body = Handler._body

        def flipped_body(handler, limit):
            raw = orig_body(handler, limit)
            hub.toggle_demo(True)
            hub.toggle_demo(False)
            return raw

        with patch.object(Handler, "_body", flipped_body):
            self.assertEqual(self.post(403), {"error": "forbidden"})
        self.launch.assert_not_called()


class LauncherTests(unittest.TestCase):
    project = Path("project & notes")

    @patch("hyperade_hub_gateway.local._spawn_external")
    @patch("hyperade_hub_gateway.local.find_cli", side_effect=lambda name, **kwargs: name)
    def test_editor_argv(self, find, spawn):
        for target, exe in (("vscode", "code"), ("cursor", "cursor"), ("antigravity", "antigravity")):
            launch_workspace(target, self.project)
            spawn.assert_called_with([exe, str(self.project)])

    @patch("sys.platform", "darwin")
    @patch("hyperade_hub_gateway.local._spawn_external")
    @patch("hyperade_hub_gateway.local.find_cli", side_effect=lambda name, **kw: str(kw["fallback_paths"][-1]))
    def test_macos_app_bundle_fallbacks(self, find, spawn):
        for target, binary in (("vscode", "Visual Studio Code.app/Contents/Resources/app/bin/code"),
                               ("cursor", "Cursor.app/Contents/Resources/app/bin/cursor"),
                               ("antigravity", "Antigravity.app/Contents/MacOS/Antigravity")):
            launch_workspace(target, self.project)
            spawn.assert_called_with([str(Path("/Applications") / binary), str(self.project)])

    @patch("sys.platform", "win32")
    @patch.dict(os.environ, {"LOCALAPPDATA": "local", "ProgramFiles": "programs"})
    @patch("hyperade_hub_gateway.local._spawn_external")
    @patch("hyperade_hub_gateway.local.find_cli", return_value=None)
    def test_missing_antigravity_never_substitutes_agent(self, find, spawn):
        with self.assertRaises(FileNotFoundError):
            launch_workspace("antigravity", self.project)
        find.assert_called_once_with("antigravity", windows_suffixes=(".exe",), fallback_paths=[
            Path("local/Programs/Antigravity/Antigravity.exe"), Path("programs/Antigravity/Antigravity.exe")])
        spawn.assert_not_called()

    @patch("hyperade_hub_gateway.local._spawn_external")
    def test_system_launchers_keep_path_separate_from_commands(self, spawn):
        with patch("sys.platform", "win32"), patch("hyperade_hub_gateway.local.find_cli", return_value="wt"):
            launch_workspace("terminal", self.project)
            spawn.assert_called_with(["wt", "-d", "."], cwd=self.project)
        with patch("sys.platform", "darwin"):
            launch_workspace("terminal", self.project)
            spawn.assert_called_with(["open", "-a", "Terminal", str(self.project)])
            launch_workspace("explorer", self.project)
            spawn.assert_called_with(["open", str(self.project)])
        with patch("sys.platform", "linux"):
            launch_workspace("explorer", self.project)
            spawn.assert_called_with(["xdg-open", str(self.project)])

    @patch("sys.platform", "linux")
    @patch.dict(os.environ, {"PATH": "/usr/bin", "HYPERADE_LOOPBACK_TOKEN": "private", "HYPERADE_SESSION": "s"}, clear=True)
    @patch("subprocess.Popen")
    @patch("hyperade_hub_gateway.local.find_cli", side_effect=[None, None, "/usr/bin/xterm", None, None, None])
    def test_linux_uses_only_discovered_terminals_in_clean_session(self, find, spawn):
        launch_workspace("terminal", self.project)
        self.assertEqual(find.call_args_list, [call("x-terminal-emulator"), call("gnome-terminal"), call("xterm")])
        with self.assertRaises(FileNotFoundError):
            launch_workspace("terminal", self.project)
        spawn.assert_called_once_with(["/usr/bin/xterm"], cwd=self.project, env={"PATH": "/usr/bin"}, start_new_session=True)

    @patch("sys.platform", "win32")
    @patch.dict(os.environ, {"SystemRoot": "system", "HYPERADE_LOOPBACK_TOKEN": "private"}, clear=True)
    @patch.multiple(subprocess, CREATE_BREAKAWAY_FROM_JOB=0x01000000, CREATE_NEW_PROCESS_GROUP=0x200,
                    CREATE_NEW_CONSOLE=0x10, create=True)
    @patch("hyperade_hub_gateway.local.find_cli", return_value=None)
    @patch("subprocess.Popen", side_effect=[PermissionError(), Mock()])
    def test_windows_breakaway_and_denied_fallback_preserve_console_and_clean_env(self, spawn, find):
        launch_workspace("terminal", self.project)
        cmd = [os.path.join("system", "System32", "cmd.exe"), "/d"]
        env = {"SYSTEMROOT" if os.name == "nt" else "SystemRoot": "system"}
        self.assertEqual(spawn.call_args_list, [
            call(cmd, cwd=self.project, env=env, creationflags=flags)
            for flags in (0x01000210, 0x210)])

    def test_shell_job_allows_only_explicit_breakaway(self):
        job = (Path(__file__).resolve().parents[2] / "desktop-shell-win/HubJob.cs").read_text(encoding="utf-8")
        self.assertIn("Flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK", job)
        self.assertNotIn("SILENT_BREAKAWAY", job)
