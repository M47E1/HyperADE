"""Exercise the in-process agent route against disposable workspaces."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from hyperade_adapter_base import AdapterError
from hyperade_git_ops.runner import Git, GitOpError
from hyperade_node_agent import NodeApp
from hyperade_node_agent import workspace_files


class Fixture(NodeApp):
    def __init__(self, root):
        self.root = root

    def list_workspaces(self, aid):
        if aid == "codex":
            return [{"id": "project", "path": str(self.root)}]
        return []


class WorkspaceFiles(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.root.mkdir()
        self.app = Fixture(self.root)

    def read(self, *, adapter="codex", workspace_id="project", **query):
        target = "/node/v1/agents/" + adapter + "/files?" + urlencode(dict(workspace_id=workspace_id, **query))
        status, _, raw = self.app.request("GET", target, {}, None)
        self.assertEqual(status, 200)
        self.assertLessEqual(len(raw), 256 << 10)
        result = json.loads(raw)
        self.assertNotIn(str(self.root), str(result))
        self.assertTrue(all(not Path(p).is_absolute() and "\\" not in p for p in result["files"]))
        return result

    def populate(self):
        for name in ("Top.ts", "src/Topic.py", "tests/other.py", ".env", "src/.ENV.local",
                     "stt.json", "src/STT.json", "key.pem", "bad.db", ".hyperade-private/hidden",
                     "node_modules/pkg/code", "nested/.git/config", "nested/.ssh/config", "receipts/file"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, *args], cwd=self.root,
                       env=env, capture_output=True, check=True, timeout=10)

    def test_non_git_ranking_and_filter(self):
        self.populate()
        self.assertEqual(self.read(q="ToP"), {"files": ["Top.ts", "src/Topic.py", "tests/other.py"], "truncated": False})
        self.assertEqual(self.read(limit=1, q="top"), {"files": ["Top.ts"], "truncated": True})
        self.assertEqual(self.read(q="stpy")["files"], ["src/Topic.py", "tests/other.py"])
        self.assertEqual(len(self.read()["files"]), 3)
        self.assertEqual(self.read(q="--")["files"], [])

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_git_tracked_untracked_ignored_and_unavailable(self):
        self.git("init", "--template=")
        self.populate()
        self.git("add", "--", "Top.ts", "stt.json", ".env")
        (self.root / ".gitignore").write_bytes(b"ignored\n")
        (self.root / "ignored").touch()
        self.assertEqual(self.read()["files"], [".gitignore", "src/Topic.py", "tests/other.py", "Top.ts"])
        self.assertFalse(self.read(q="--cached")["files"])
        with self.assertRaises(GitOpError):
            Git(self.root).run("ls-files", "-co", "--exclude-standard", "-z", "--", "injected")
        with patch("hyperade_git_ops.runner.shutil.which", return_value=None):
            self.assertIn("src/Topic.py", self.read()["files"])
        with patch("hyperade_git_ops.runner._LIMIT", 1):
            self.assertEqual(self.read(), {"files": [], "truncated": True})

    def test_links_and_index_entries_under_a_replaced_directory(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "hidden").touch()
        link = self.root / "alias"
        try:
            link.symlink_to(outside, target_is_directory=True)
            (self.root / "file-link").symlink_to(outside / "hidden")
        except OSError:
            if os.name != "nt":
                raise
            if not link.is_symlink():
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                               capture_output=True, check=True, timeout=10)
                self.addCleanup(link.rmdir)
        self.assertFalse(self.read()["files"])
        with patch.object(workspace_files, "_names", return_value=(["alias/hidden", "file-link"], False)):
            self.assertFalse(self.read()["files"])

    def test_scan_budget_counts_even_filtered_entries(self):
        class Ignored:
            name = ".env"

        def entries():
            yield from (Ignored() for _ in range(5000))
            self.fail("scandir advanced past 5000 entries")

        with patch.object(os, "scandir", return_value=nullcontext(entries())):
            self.assertEqual(self.read(), {"files": [], "truncated": True})

    def test_limits_and_encoded_reply_budget(self):
        for i in range(105):
            (self.root / str(i)).touch()
        self.assertEqual(len(self.read()["files"]), 40)
        self.assertEqual(len(self.read(limit=100)["files"]), 100)
        for query in (dict(q="z" * 201), dict(limit=0), dict(limit=101), dict(limit="-1"), dict(root=".")):
            with self.assertRaises(ValueError):
                self.read(**query)
        names = [("文" * 60 + "/") * 16 + str(i) for i in range(100)]
        with (patch.object(workspace_files, "_names", return_value=(names, False)),
              patch.object(workspace_files, "target_info", return_value=True)):
            result = self.read(limit=100)
            self.assertTrue(result["truncated"])
            self.assertTrue(80 < len(result["files"]) < 100)

    def test_unregistered_id_or_other_adapter(self):
        for args in (dict(workspace_id="missing"), dict(workspace_id=str(self.root.parent)), dict(adapter="agy-acp")):
            with self.assertRaises(AdapterError) as error:
                self.read(**args)
            self.assertEqual(error.exception.status, 404)
            self.assertNotIn(str(self.root), str(error.exception))
