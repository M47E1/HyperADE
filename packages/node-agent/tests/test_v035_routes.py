import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote, urlencode

from hyperade_adapter_base import AdapterError
from hyperade_drop import DropError
from hyperade_git_diff import GitReadError
from hyperade_node_agent import NodeApp
from hyperade_node_agent.app import MAX_MEDIA
from hyperade_protocol import decode_json, encode_json

GIT = "/node/v1/agents/codex/git/"
DROP = "/node/v1/drop/"


class GitRoutes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = NodeApp.__new__(NodeApp)
        self.adapter = Mock()
        self.app._adapter = Mock(return_value=self.adapter)
        self.workspace_id = str(self.root / "Registered # workspace")
        self.root = Path(self.workspace_id)
        self.root.mkdir()
        self.adapter.list_workspaces.return_value = [dict(id=self.workspace_id, path=str(self.root), name="Registered")]

    def get(self, route, **params):
        status, _, raw = self.app.request("GET", GIT + route + "?" + urlencode(params), {}, None)
        return status, decode_json(raw)

    @patch("hyperade_node_agent.app.is_plain_local", return_value=True)
    def test_workspace_resolution_and_git_arguments(self, plain):
        with patch("hyperade_git_diff.workspace_summary", return_value={"is_git_repo": False}) as read:
            status, result = self.get("summary", workspace_id=self.workspace_id)
            self.assertEqual((status, result), (200, dict(is_git_repo=False, workspace_id=self.workspace_id,
                                                         workspace_name="Registered")))
            read.assert_called_once_with(self.root)
            plain.assert_called_once_with(self.root)
            self.adapter.list_workspaces.assert_called_once_with()
        with patch("hyperade_git_diff.workspace_diff", return_value={"diff": ""}) as read:
            self.assertEqual(self.get("diff", workspace_id=self.workspace_id, scope="unstaged", path="src/a.py",
                                      include_untracked="1"), (200, {"diff": "", "workspace_id": self.workspace_id}))
            read.assert_called_once_with(self.root, rel_path="src/a.py", scope="unstaged", include_untracked=True,
                                         max_bytes=262144)
            read.reset_mock()
            self.get("diff", workspace_id=self.workspace_id, path="")
            read.assert_called_once_with(self.root, rel_path=None, scope="all", include_untracked=False,
                                         max_bytes=262144)

    def test_invalid_queries_and_raw_workspace_rejected_before_git(self):
        for operation, params, status in (
            ("summary", {}, 400), ("summary", {"workspace_id": ""}, 400),
            ("summary", {"workspace_id": self.workspace_id, "path": str(self.root)}, 400),
            ("diff", {"scope": "all"}, 400), ("diff", {"workspace_id": self.workspace_id, "cwd": str(self.root)}, 400),
            ("diff", {"workspace_id": self.workspace_id, "scope": "HEAD"}, 400),
            ("diff", {"workspace_id": self.workspace_id, "include_untracked": "true"}, 400),
            ("summary", {"workspace_id": str(self.root.parent)}, 404),
        ):
            with self.subTest(operation=operation, params=params), patch("hyperade_git_diff.workspace_summary") as read, \
                    patch("hyperade_git_diff.workspace_diff") as diff:
                with self.assertRaises(AdapterError) as error:
                    self.get(operation, **params)
                self.assertEqual(error.exception.status, status)
                read.assert_not_called()
                diff.assert_not_called()
        with self.assertRaises(ValueError):
            self.app.request("GET", GIT + "summary?workspace_id=a&workspace_id=b", {}, None)
        with self.assertRaises(AdapterError) as error:
            self.app.request("POST", GIT + "summary?" + urlencode({"workspace_id": self.workspace_id}), {}, b"{}")
        self.assertEqual(error.exception.status, 404)

    def test_unsafe_paths_and_git_errors_are_sanitized(self):
        self.adapter.list_workspaces.return_value.append(dict(id="unsafe", name="Missing", path=str(self.root / "missing")))
        with patch("hyperade_node_agent.app.is_plain_local", return_value=False), \
                patch("hyperade_git_diff.workspace_summary") as read:
            with self.assertRaises(AdapterError) as error:
                self.get("summary", workspace_id="unsafe")
            self.assertEqual((error.exception.status, error.exception.code), (404, "not_found"))
            read.assert_not_called()
        for operation in ("summary", "diff"):
            with patch("hyperade_node_agent.app.is_plain_local", return_value=True), \
                    patch("hyperade_git_diff.workspace_" + operation, side_effect=GitReadError(str(self.root))):
                with self.assertRaises(AdapterError) as error:
                    self.get(operation, workspace_id=self.workspace_id)
                self.assertEqual((error.exception.status, error.exception.code), (500, "git_read_failed"))
                self.assertNotIn(str(self.root), str(error.exception))
        for path in ("../private.txt", r"C:\private.txt", "/outside.txt", ".git/config"):
            with self.subTest(path=path), patch("hyperade_node_agent.app.is_plain_local", return_value=True), \
                    self.assertRaises(AdapterError) as error:
                self.get("diff", workspace_id=self.workspace_id, path=path)
            self.assertEqual((error.exception.status, error.exception.code), (400, "invalid_request"))

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_real_git_diff_and_notification_credentials_redaction(self):
        def git(*args):
            subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=self.root, check=True, capture_output=True)

        git("init", "-q")
        (self.root / "page.txt").write_text("staged change\n", encoding="utf-8")
        (self.root / "notify.json").write_text("url with secret endpoint\n", encoding="utf-8")
        (self.root / ".token-01234567").write_text("private temporary value\n", encoding="utf-8")
        git("add", "--", "page.txt", "notify.json")
        query = {"workspace_id": self.workspace_id}
        self.assertTrue(self.get("summary", **query)[1]["is_git_repo"])
        status, result = self.get("diff", include_untracked="1", **query)
        self.assertEqual(status, 200)
        self.assertIn("+staged change", result["diff"])
        self.assertNotIn("secret endpoint", str(result))
        self.assertNotIn("private temporary value", str(result))
        self.assertTrue(result["redacted"])
        self.assertGreater(result["additions"], 0)
        status, result = self.get("diff", path="notify.json", **query)
        self.assertEqual((status, result["diff"], result["redacted"]), (200, "", True))


class DropRouteMappingTests(unittest.TestCase):
    def test_shared_routes_require_drop_and_map_handoff_errors(self):
        app = NodeApp.__new__(NodeApp)
        app._drops = SimpleNamespace(directory=Path("drop"))
        body = b'{"filename":"file.txt"}'
        for action, fn in (("read", "read_drop_file"), ("handoff", "stage_drop_to_media")):
            for failure, status in ((FileNotFoundError("path"), 404), (ValueError("max_bytes exceeded"), 413),
                                    (ValueError("invalid filename"), 400), (PermissionError("path"), 403)):
                with self.subTest(action=action, status=status), \
                        patch(f"hyperade_node_agent.app.{fn}", side_effect=failure) as io:
                    with self.assertRaises((AdapterError, DropError)) as error:
                        app.request("POST", DROP + action, {}, body)
                    self.assertEqual(error.exception.status, status)
                    args = (app._drops.directory, "file.txt") if action == "read" else (app._drops.directory, "file.txt", app)
                    io.assert_called_once_with(*args, max_bytes=MAX_MEDIA)
        app._drops = None
        for action in ("read", "handoff"):
            with self.assertRaises(DropError) as error:
                app.request("POST", DROP + action, {}, body)
            self.assertEqual(error.exception.status, 403)


class DropRoutes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = NodeApp(data_dir=self.root / "node", drop_dir=self.root / "drop", adapters={})
        self.addCleanup(self.app.close)

    def post(self, action, **body):
        return self.app.request("POST", DROP + action, {"Content-Type": "application/json"}, encode_json(body))

    def test_read_and_stage_completed_drop(self):
        name, data = "报告 1.txt", b"report bytes"
        (self.app.drop_dir / name).write_bytes(data)
        status, headers, raw = self.post("read", filename=name)
        self.assertEqual((status, headers, raw), (200, {
            "Content-Type": "application/octet-stream", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-HyperADE-Media-Name": quote(name, safe=""), "X-HyperADE-Media-Mime": "text/plain",
        }, data))
        with patch.object(self.app, "save_media", wraps=self.app.save_media) as save:
            status, _, raw = self.post("handoff", filename=name)
            save.assert_called_once_with(name, data)
        saved = decode_json(raw)
        self.assertEqual((status, saved["name"], saved["size"], saved["mime"], saved["source_drop_name"]),
                         (201, name, len(data), "text/plain", name))
        self.assertEqual((self.root / "node" / "media" / saved["media_id"] / name).read_bytes(), data)
        self.assertEqual((self.app.drop_dir / name).read_bytes(), data)

    def test_read_and_stage_reject_unsafe_missing_oversize_and_disabled(self):
        (self.app.drop_dir / "directory.txt").mkdir()
        (self.app.drop_dir / "one.txt").write_bytes(b"one")
        os.link(self.app.drop_dir / "one.txt", self.app.drop_dir / "linked.txt")
        with (self.app.drop_dir / "large.txt").open("wb") as handle:
            handle.truncate(MAX_MEDIA + 1)
        for action in ("read", "handoff"):
            for name, status in (("missing.txt", 404), ("../file.txt", 400), (".env", 400), ("upload.part", 400),
                                 ("name\n.txt", 400), (None, 400), ("directory.txt", 403), ("linked.txt", 403),
                                 ("large.txt", 413)):
                with self.subTest(action=action, name=name), self.assertRaises((AdapterError, DropError)) as error:
                    self.post(action, filename=name)
                self.assertEqual(error.exception.status, status)
            with self.assertRaises(DropError) as error:
                self.post(action, filename="one.txt", path="arbitrary")
            self.assertEqual(error.exception.status, 400)
            with self.assertRaises(AdapterError) as error:
                self.app.request("POST", DROP + action + "?ignored=1", {}, b"{}")
            self.assertEqual(error.exception.status, 404)
        disabled = NodeApp(data_dir=self.root / "disabled", drop_enabled=False, adapters={})
        self.addCleanup(disabled.close)
        for action in ("read", "handoff"):
            with self.assertRaises(DropError) as error:
                disabled.request("POST", DROP + action, {}, b'{"filename":"one.txt"}')
            self.assertEqual(error.exception.status, 403)
