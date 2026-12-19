"""Node route integration with real adapters and isolated, scripted CLI peers."""

import json
import os
from pathlib import Path
from subprocess import run
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hyperade_adapter_base import AdapterError, AgentEvent, RoomMcpLaunch, utc_now
from hyperade_node_agent.app import NodeEventBus
from hyperade_node_agent.routes import dispatch
from hyperade_adapter_agy_acp import AgyAcpAdapter
from hyperade_adapter_claude_code import ClaudeCodeAdapter
from hyperade_adapter_codex import CodexAdapter
from hyperade_node_agent import NodeApp
from test_agy_acp_adapter import FakeAcp
from test_claude_code_adapter import MockProcess
from test_codex_adapter import FakeCodex

PNG = b"\x89PNG\r\n\x1a\n"
HDR = {"Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": "sample.data"}


class AgentTurnRoutesTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.parent = self.root / "projects"
        self.parent.mkdir()
        self.app = self.app_with_adapters()

    def app_with_adapters(self):
        self.codex_peer, self.acp_peer, self.claude_calls = FakeCodex(str(self.parent)), FakeAcp(), []
        self.acp_peer.image = True
        calls = self.claude_calls

        def spawn(argv, *, cwd, **_):
            child = MockProcess(argv[argv.index("--session-id") + 1])
            calls.append((argv, cwd, child))
            return child

        adapters = {
            "codex": CodexAdapter(exe=str(Path(sys.executable).resolve()), codex_home=self.root, workspace_roots=(self.parent,),
                                  spawn=self.codex_peer.spawn, timeout=2),
            "agy-acp": AgyAcpAdapter(exe=str(Path(sys.executable).resolve()), app_data_dir=self.root, workspace_roots=(self.parent,),
                                     spawn=self.acp_peer.spawn, timeout=2, prompt_timeout=2),
            "claude-code": ClaudeCodeAdapter(cli_path=str(Path(sys.executable).resolve()), projects_dir=self.root / "claude",
                                             default_cwd=self.parent, spawn=spawn),
        }
        app = NodeApp(data_dir=self.root / "state", adapters=adapters, private_seed=b"x" * 32, drop_enabled=False)
        self.addCleanup(app.close)
        return app

    def request(self, method, path, body=None, headers=None):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        status, _, raw = self.app.request(method, "/node/v1" + path, headers or {}, body)
        return status, json.loads(raw)

    def rejection(self, status, code, method, path, body):
        with self.assertRaises(AdapterError) as exc:
            self.request(method, path, body)
        self.assertEqual((exc.exception.status, exc.exception.code), (status, code))

    def test_room_only_local_keyword_never_header_query_or_json(self):
        private = self.root / ".hyperade-private"
        private.mkdir(mode=0o700)
        launch = RoomMcpLaunch("localhost", 1234, str(private / "opaque.token"))
        route = ["agents", "claude-code", "turns"]
        body = b'{"prompt":"user","request_id":"one"}'
        for options in ({"remote_peer": "peer"}, {"borrowed": True}, {"remote_session": "opaque"}):
            with self.assertRaises(AdapterError) as error:
                dispatch(self.app, "POST", route, {}, {}, body, room_mcp=launch, **options)
            self.assertEqual(error.exception.status, 403)
        for name in ("room_mcp", "Room-MCP", "X-HyperADE-Room-MCP", "x_hyperade_room_mcp"):
            with self.assertRaises(AdapterError):
                dispatch(self.app, "POST", route, {}, {name: "x"}, body)
            with self.assertRaises(AdapterError):
                dispatch(self.app, "POST", route, {name: ""}, {}, body)
            with self.assertRaises(AdapterError):
                dispatch(self.app, "POST", route, {}, {}, json.dumps({"prompt": "bad", name: None}).encode())
        with self.assertRaises(AdapterError):
            dispatch(self.app, "POST", route, {}, {}, body, room_mcp={})
        self.assertFalse(self.claude_calls)
        result = dispatch(self.app, "POST", route, {}, {}, body, room_mcp=launch)
        self.assertEqual(result, dispatch(self.app, "POST", route, {}, {}, body, room_mcp=launch))
        self.assertNotIn(b"opaque.token", result[2])
        self.assertEqual(len(self.claude_calls), 1)
        self.assertIn("--strict-mcp-config", self.claude_calls[0][0])

    def test_large_terminal_preserves_conflicting_evidence(self):
        bus = NodeEventBus("local")
        proof = dict(turn_id="t", turnId="t", seat_epoch=7, room_epoch=2, turn_seq=4,
                     request_id="r", node_instance_id="n", initial_thread_id="initial", status="completed")
        for kind in ("turn.completed", "turn.failed", "turn.stopped"):
            payload = dict(proof, text="x" * (600 << 10), error="too long" * 1024)
            bus.publish("codex", AgentEvent(1, utc_now(), "local", "codex", kind, payload, "thread"))
        reader = bus.stream(heartbeat_seconds=0.1)
        for kind in ("turn.completed", "turn.failed", "turn.stopped"):
            got = next(reader)
            self.assertEqual(got.type, kind)
            self.assertEqual({k: got.payload[k] for k in proof}, proof)
            self.assertTrue(got.payload["truncated"])
            self.assertNotIn("text", got.payload)

    def test_workspace_models_and_upload_reach_each_native_adapter(self):
        _, image = self.request("POST", "/media", PNG, HDR)
        _, note = self.request("POST", "/media", b"summary", HDR | {"X-HyperADE-Media-Name": "note.png"})
        _, large = self.request("POST", "/media", PNG + b"x" * (2 << 20), HDR)
        known = {"codex": ("gpt-5.4", "xhigh"), "agy-acp": ("choice", "high"), "claude-code": ("opus", "max")}
        for aid, (model, effort) in known.items():
            with self.subTest(adapter=aid):
                base = f"/agents/{aid}"
                status, health = self.request("GET", base + "/health")
                self.assertEqual(status, 200)
                self.assertEqual(health["steer_mode"], "native" if aid == "codex" else "restart")
                self.assertEqual(self.app.health()["adapters"][aid], health)
                status, models = self.request("GET", base + "/models")
                self.assertEqual(status, 200)
                self.assertIn(models["default_model"], {row["id"] for row in models["models"]})
                self.assertIn(effort, models["efforts"])
                self.assertFalse(self.codex_peer.argv if aid == "codex" else
                                 self.acp_peer.argv if aid == "agy-acp" else self.claude_calls)
                _, roots = self.request("GET", base + "/workspaces")
                name = "new-" + aid
                status, workspace = self.request("POST", base + "/workspaces",
                                                 {"name": name, "parent_id": roots[0]["id"]})
                self.assertEqual(status, 201)
                self.assertEqual(workspace, {"id": workspace["id"], "name": name, "path": str(self.parent / name),
                                             "git_initialized": False})
                self.assertTrue((self.parent / name).is_dir())
                _, listed = self.request("GET", base + "/workspaces")
                self.assertIn(workspace["id"], {row["id"] for row in listed})
                files = [image["media_id"], note["media_id"]] + ([large["media_id"]] if aid == "agy-acp" else [])
                status, receipt = self.request("POST", base + "/turns", {"prompt": "Check this", "media_ids": files,
                                              "workspace_id": workspace["id"], "model": model, "effort": effort})
                self.assertEqual(status, 200)
                self.assertTrue(receipt["thread_id"])
                if aid == "codex":
                    call = next(msg["params"] for msg in self.codex_peer.received if msg.get("method") == "turn/start")
                    self.assertEqual((call["cwd"], call["model"], call["effort"]), (workspace["path"], model, effort))
                    self.assertEqual(len(call["input"]), 2)
                    self.assertIn(note["name"], call["input"][0]["text"])
                    self.assertEqual(call["input"][1]["type"], "localImage")
                    self.assertEqual(Path(call["input"][1]["path"]).read_bytes(), PNG)
                elif aid == "agy-acp":
                    conn = self.app._adapter(aid).client.conn
                    conn.call("session/set_config_option", {"sessionId": receipt["thread_id"]}, 2)  # FIFO barrier
                    calls = self.acp_peer.received
                    self.assertEqual(next(m["params"]["cwd"] for m in calls if m.get("method") == "session/new"),
                                     workspace["path"])
                    self.assertEqual([m["params"]["value"] for m in calls if "value" in m.get("params", {})],
                                     [model, effort])
                    prompt = next(m["params"]["prompt"] for m in calls if m.get("method") == "session/prompt")
                    self.assertIn(note["name"], prompt[0]["text"])
                    self.assertIn(large["media_id"], prompt[0]["text"])
                    self.assertEqual(prompt[1:], [{"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}])
                else:
                    argv, cwd, child = self.claude_calls[0]
                    child.wait(timeout=2)
                    self.assertEqual((cwd, argv[-4:]), (workspace["path"], ["--model", model, "--effort", effort]))
                    self.assertIn(b"[Attached files]", child.prompt)
                    self.assertIn(b"sample.data", child.prompt)
                    self.assertIn(b"note.png", child.prompt)

    def test_persisted_workspace_safe_names_and_git(self):
        path = "/agents/codex/workspaces"
        for payload in ({"name": x} for x in ("../outside", "a/b", "a\\b", ".", "..", "a\x7f", "a.",
                                              "a ", "CON.txt", "PRN", "AUX", "NUL", "COM9", "LPT1", ".ssh", ".ENV-test")):
            self.rejection(400, "invalid_request", "POST", path, payload)
        for payload in ({"name": "new", "git_init": 1}, {"name": "new", "path": "outside"},
                        {"name": "new", "parent_id": "missing"}):
            self.rejection(400, "invalid_request", "POST", path, payload)
        status, created = self.request("POST", path, {"name": "git-check", "git_init": True})
        self.assertEqual(status, 201)
        self.assertEqual(created["git_initialized"], (Path(created["path"]) / ".git").is_dir())
        if self.git_available():
            self.assertTrue(created["git_initialized"])
        with patch("hyperade_node_agent.storage.find_cli", return_value=None):
            status, receipt = self.request("POST", path, {"name": "no-git", "git_init": True})
            self.assertEqual((status, receipt["git_initialized"]), (201, False))
        self.rejection(409, "already_exists", "POST", path, {"name": "git-check"})
        self.app.close()
        self.app = self.app_with_adapters()
        self.assertIn(created["id"], {row["id"] for row in self.request("GET", path)[1]})
        self.assertEqual(self.request("POST", "/agents/codex/turns",
                                      {"prompt": "Use saved workspace", "workspace_id": created["id"]})[0], 200)

    @staticmethod
    def git_available():
        from hyperade_adapter_base.discovery import find_cli

        git = find_cli("git", windows_suffixes=(".exe",))
        return bool(git and os.path.isabs(git) and (os.name != "nt" or git.lower().endswith(".exe")))

    def test_workspace_and_media_reject_linked_directories(self):
        link = self.root / "linked-root"
        self.make_link(link, self.parent)
        adapter = self.app._adapter("codex")
        with patch.object(adapter, "list_workspaces", return_value=[{"id": "linked", "path": str(link)}]):
            self.rejection(400, "invalid_request", "POST", "/agents/codex/workspaces",
                           {"name": "blocked", "parent_id": "linked"})
            self.assertFalse((self.parent / "blocked").exists())
        self.make_link(self.app.data_dir / "media" / "upload-link", self.parent)
        self.rejection(404, "media_not_found", "POST", "/agents/codex/turns",
                       {"prompt": "Look", "media_ids": ["upload-link"]})

    def make_link(self, link, target):
        if os.name == "nt":
            run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(link.unlink)

    def test_media_rejects_untrusted_ids_client_paths_and_hardlinks(self):
        route = "/agents/claude-code/turns"
        for key in ("../outside", "%2f", "a/b", "a\\b", "a\x7f"):
            self.rejection(400, "invalid_request", "POST", route, {"prompt": "Look", "media_ids": [key]})
        self.rejection(404, "media_not_found", "POST", route, {"prompt": "Look", "media_ids": ["upload-missing"]})
        self.rejection(400, "invalid_request", "POST", route, {"prompt": "Look", "attachments": [{"path": str(self.root)}]})
        _, image = self.request("POST", "/media", PNG, HDR)
        path = self.app.data_dir / "media" / image["media_id"] / image["name"]
        extra = path.with_name("extra")
        extra.touch()
        self.rejection(404, "media_not_found", "POST", route, {"prompt": "Look", "media_ids": [image["media_id"]]})
        extra.unlink()
        try:
            os.link(path, self.root / "extra-link")
        except OSError as exc:
            self.skipTest(f"Hard links unavailable: {exc}")
        self.rejection(404, "media_not_found", "POST", route, {"prompt": "Look", "media_ids": [image["media_id"]]})
        self.assertFalse(self.claude_calls)

    def test_media_decodes_utf8_and_percent_filename(self):
        from urllib.parse import quote
        from hyperade_drop import DropError
        encoded = quote("项目 截图 100%.png", safe="")
        status, uploaded = self.request("POST", "/media", PNG, {
            "Content-Type": "application/octet-stream",
            "X-HyperADE-Media-Name": encoded,
        })
        self.assertEqual(status, 201)
        self.assertEqual(uploaded["name"], "项目 截图 100%.png")
        with self.assertRaises(DropError) as bad:
            self.app.request("POST", "/node/v1/media", {
                "Content-Type": "application/octet-stream",
                "X-HyperADE-Media-Name": "%FF.png",
            }, PNG)
        self.assertEqual(bad.exception.status, 400)
