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
from hyperade_artifact_sandbox import policy as artifact_policy
from hyperade_drop import DropError
from hyperade_git_diff import GitReadError, is_sensitive_path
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

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_diff_accepts_only_proven_old_child_of_directory_replaced_by_file(self):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                            *args], cwd=self.root, env=env, timeout=10).decode().strip()

        git("init", "-q", "--template=")
        cfg = self.root / "cfg"
        cfg.mkdir()
        (cfg / "main.txt").write_bytes(b"public\n")
        (cfg / "secrets.json").write_bytes(b"private fixture\n")
        git("add", "-A")
        git("update-ref", "HEAD", git("commit-tree", git("write-tree"), "-m", "fixture"))
        (cfg / "secrets.json").unlink()
        (cfg / "main.txt").rename(self.root / "moving")
        cfg.rmdir()
        (self.root / "moving").rename(cfg)
        git("add", "-A")
        status, result = self.get("diff", workspace_id=self.workspace_id, path="cfg/main.txt")
        self.assertEqual((status, result["redacted"]), (200, False))
        self.assertEqual(result["diff"], "diff --git a/cfg/main.txt b/cfg\nrename from cfg/main.txt\nrename to cfg\n")
        with self.assertRaises(AdapterError) as error:
            self.get("diff", workspace_id=self.workspace_id, path="cfg/missing.txt")
        self.assertEqual((error.exception.status, error.exception.code), (400, "invalid_request"))

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_private_diff_paths_are_never_opened_or_forwarded(self):
        agents = ("codex", "claude")
        names = ("auth.json", ".credentials.json", "credentials.json", "oauth_creds.json",
                 *(f".{agent}/auth.json" for agent in agents), *(f".{agent}/notes" for agent in agents),
                 *(f".{agent}.json" for agent in agents), *(f".{agent}-cache/notes" for agent in agents),
                 f"state_{5}.sqlite", "state.db", "bridge.json", "tracker.json", "channels.json", ".gitconfig")
        paths = [*names, *("tracked/" + name for name in names)]
        for name in paths:
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"private-fixture\n")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        for args in (("init", "-q", "--template="), ("add", "-f", "--", "tracked")):
            subprocess.run(["git", *args], cwd=self.root, env=env, check=True, capture_output=True)
        query = dict(workspace_id=self.workspace_id, include_untracked="1")
        with patch("os.open", wraps=os.open) as opened:
            status, result = self.get("diff", **query)
            self.assertEqual((status, result["redacted"], result["diff"]), (200, True, ""))
            self.assertCountEqual([row["path"] for row in result["files"]], paths)
            self.assertTrue(all(row["redacted"] and not row["diff"] for row in result["files"]))
            self.assertNotIn("private-fixture", str(result))
            with patch("hyperade_git_diff.workspace_diff") as read:
                for name in paths:
                    with self.subTest(path=name):
                        status, result = self.get("diff", path=name, **query)
                        self.assertEqual((status, result["redacted"], result["diff"]), (200, True, ""))
                        self.assertEqual(result["workspace_id"], self.workspace_id)
                        row, = result["files"]
                        self.assertEqual((row["path"], row["redacted"], row["diff"]), (name, True, ""))
                        self.assertNotIn("private-fixture", str(result))
                        if "/" in name:
                            backslash_path = name.replace("/", "\\")
                            if os.name == "nt":
                                self.assertEqual(self.get("diff", path=backslash_path, **query), (status, result))
                            else:
                                with self.assertRaises(AdapterError) as error:
                                    self.get("diff", path=backslash_path, **query)
                                self.assertEqual((error.exception.status, error.exception.code),
                                                 (400, "invalid_request"))
                read.assert_not_called()
        protected = {self.root / name for name in paths}
        self.assertFalse(protected.intersection(self.root / call.args[0] for call in opened.call_args_list))

    def test_git_pre_read_policy_covers_artifact_sensitive_segments(self):
        for name in (*artifact_policy._PRIVATE, *("file" + suffix for suffix in artifact_policy._SECRETS),
                     ".env.prod", "state.db.backup", "cache.sqlite3-wal"):
            with self.subTest(name=name):
                self.assertTrue(artifact_policy.sensitive_segment(name))
                self.assertTrue(is_sensitive_path("dir/" + name.upper() + "/file"))
        self.assertFalse(artifact_policy.sensitive_segment(".gitconfig"))
        self.assertTrue(is_sensitive_path(".gitconfig"))

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_redacted_diff_checks_repository_not_just_git_marker(self):
        (self.root / ".git").mkdir()  # Not a repository.
        with patch("hyperade_git_diff.workspace_diff") as read:
            status, result = self.get("diff", workspace_id=self.workspace_id, path="auth.json")
        read.assert_not_called()
        self.assertEqual((status, result["redacted"], result["diff"]), (200, True, ""))
        self.assertEqual((result["git_available"], result["is_git_repo"]), (True, False))

    def test_redacted_diff_without_git_returns_complete_payload(self):
        with patch("hyperade_git_diff.reader.shutil.which", return_value=None), \
                patch("hyperade_git_diff.workspace_diff") as read:
            status, result = self.get("diff", workspace_id=self.workspace_id, path="auth.json")
        read.assert_not_called()
        redacted = dict(diff="", redacted=True, additions=0, deletions=0, binary=False, truncated=False)
        entry = dict(path="auth.json", orig_path=None, untracked=False, **redacted)
        self.assertEqual(status, 200)
        self.assertEqual(result, dict(workspace_id=self.workspace_id, scope="all", git_available=False,
                                      is_git_repo=False, files=[entry], **redacted))

    def test_diff_segment_guard_redacts_either_rename_side_and_rebuilds_totals(self):
        rows = [dict(path="hidden/a", diff="private-fixture", additions=7, binary=True),
                dict(path="visible", orig_path="hidden/b", diff="private-fixture", deletions=8),
                dict(path="safe", diff="public", additions=2, deletions=1)]
        payload = dict(files=rows, diff="private-fixturepublic", additions=9, deletions=9, binary=True)
        with patch("hyperade_node_agent.app.sensitive_segment", side_effect=lambda name: name == "hidden"), \
                patch("hyperade_git_diff.workspace_diff", return_value=payload) as read:
            status, single = self.get("diff", workspace_id=self.workspace_id, path="hidden/a")
            self.assertEqual((status, single["redacted"], single["diff"]), (200, True, ""))
            read.assert_not_called()
            status, result = self.get("diff", workspace_id=self.workspace_id)
        self.assertEqual((status, result["redacted"], result["diff"]), (200, True, "public"))
        self.assertEqual((result["additions"], result["deletions"], result["binary"]), (2, 1, False))
        self.assertNotIn("private-fixture", str(result))
        self.assertTrue(all(row["redacted"] and not row["diff"] for row in result["files"][:2]))

    def test_sensitive_directory_still_requires_a_valid_file_path(self):
        (self.root / "auth.json").mkdir()
        with patch("hyperade_git_diff.workspace_diff") as read, self.assertRaises(AdapterError) as error:
            self.get("diff", workspace_id=self.workspace_id, path="auth.json")
        self.assertEqual((error.exception.status, error.exception.code), (400, "invalid_request"))
        read.assert_not_called()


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
