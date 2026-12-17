import json
import os
import shutil
import stat
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from hyperade_git_diff import GitReadError, checkpoint_tree_diff, is_sensitive_path, workspace_diff, workspace_summary
from hyperade_git_diff.policy import FILE_ATTRIBUTE_REPARSE_POINT
from hyperade_git_diff.reader import _Git

_GIT = shutil.which("git.exe" if os.name == "nt" else "git")
_TEMP_PARENT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(_GIT, "Git executable not available")
class GitDiffTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="test-repo-", dir=_TEMP_PARENT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cwd = self.root
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, LC_ALL="C",
                        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")

    def git(self, *args):
        return subprocess.check_output([_GIT, *args], cwd=self.cwd, env=self.env, timeout=10,
                                       stdin=subprocess.DEVNULL, stderr=subprocess.PIPE).strip().decode()

    def init(self):
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/test-branch")
        self.git("config", "core.autocrlf", "false")

    def write(self, path, text):
        full = self.root / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(text.encode() if isinstance(text, str) else text)

    def snapshot(self):
        self.git("add", "--all", "--")
        tree = self.git("write-tree")
        commit = self.git("commit-tree", tree, "-m", "Test fixture")
        self.git("update-ref", "HEAD", commit)
        return commit

    def summary(self, **kwargs):
        return workspace_summary(self.root, timeout=15, **kwargs)

    def diff(self, path=None, **kwargs):
        return workspace_diff(self.root, path, timeout=15, **kwargs)

    def test_non_repo_and_unavailable_git(self):
        self.assertFalse(self.summary()["is_git_repo"])
        self.assertTrue(self.summary()["git_available"])
        self.assertEqual(self.diff()["files"], [])
        with patch("hyperade_git_diff.reader.shutil.which", return_value=None):
            self.assertFalse(self.summary()["git_available"])
        self.init()
        (self.root / "nested").mkdir()
        self.assertFalse(workspace_summary(self.root / "nested")["is_git_repo"])

    def test_checkpoint_diff_uses_historical_blobs_and_fails_closed(self):
        self.init()
        self.write(".gitattributes", "*.bin diff\n")
        self.write("public.txt", "base\n")
        before = self.snapshot()
        self.write("public.txt", "visible historical change\n")
        self.write(".env", "private-path-fixture\n")
        self.write("settings.txt", "AUTH_TOKEN=private-content-fixture\n")
        self.write("image.bin", b"\0private-binary-fixture")
        self.write("huge.txt", b"x" * 300000)
        after = self.snapshot()
        self.write("public.txt", "different live content\n")
        self.write("settings.txt", "clean live content\n")
        git = _Git(self.root, 15)
        self.assertTrue(git.prepare())
        diff = checkpoint_tree_diff(self.root, lambda args: git.run(*args)[:2],
                                    self.git("rev-parse", before + "^{tree}"),
                                    self.git("rev-parse", after + "^{tree}"))
        self.assertIn("+visible historical change", diff["diff"])
        self.assertNotIn("different live content", str(diff))
        self.assertNotIn("private-", str(diff))
        rows = {row["path"]: row for row in diff["files"]}
        self.assertTrue(rows[None]["redacted"])
        self.assertTrue(rows["settings.txt"]["redacted"])
        self.assertTrue(rows["image.bin"]["binary"])
        self.assertTrue(rows["huge.txt"]["truncated"])

    def test_checkpoint_diff_preserves_file_to_directory_transition(self):
        self.init()
        self.write("slot", "historical file\n")
        before = self.snapshot()
        (self.root / "slot").unlink()
        self.write("slot/nested.txt", "new child\n")
        after = self.snapshot()
        git = _Git(self.root, 15)
        self.assertTrue(git.prepare())
        base, target = (self.git("rev-parse", commit + "^{tree}") for commit in (before, after))
        forward = checkpoint_tree_diff(self.root, lambda args: git.run(*args)[:2], base, target)
        self.assertIn("-historical file", forward["diff"])
        self.assertIn("+new child", forward["diff"])
        (self.root / "slot/nested.txt").unlink()
        (self.root / "slot").rmdir()
        self.write("slot", "now a regular file\n")
        reverse = checkpoint_tree_diff(self.root, lambda args: git.run(*args)[:2], target, base)
        self.assertIn("-new child", reverse["diff"])
        self.assertIn("+historical file", reverse["diff"])

    def test_checkpoint_diff_keeps_mode_only_patch(self):
        self.init()
        self.write("script.txt", "same text\n")
        before = self.snapshot()
        self.git("update-index", "--chmod=+x", "--", "script.txt")
        after = self.git("write-tree")
        git = _Git(self.root, 15)
        self.assertTrue(git.prepare())
        diff = checkpoint_tree_diff(self.root, lambda args: git.run(*args)[:2],
                                    self.git("rev-parse", before + "^{tree}"), after)
        self.assertEqual(diff["files_changed"], 1)
        self.assertEqual((diff["additions"], diff["deletions"]), (0, 0))
        self.assertIn("old mode 100644\nnew mode 100755\n", diff["diff"])

    def test_unborn_all_reads_final_view_once(self):
        self.init()
        self.write("first.txt", "index\n")
        self.git("add", "--", "first.txt")
        self.write("first.txt", "working\n")
        self.write("extra.txt", "untracked\n")
        summary = self.summary(max_files=1)
        self.assertTrue(summary["unborn"])
        self.assertIsNone(summary["head"])
        self.assertEqual(summary["branch"], "test-branch")
        self.assertTrue(summary["dirty"])
        self.assertTrue(summary["truncated"])
        self.assertEqual(summary["counts"], dict(staged=1, unstaged=1, untracked=1, conflicted=0))
        self.assertIn("+index", self.diff(scope="staged")["diff"])
        self.assertIn("-index", self.diff(scope="unstaged")["diff"])
        all_changes = self.diff()
        self.assertEqual([f["path"] for f in all_changes["files"]], ["first.txt"])
        self.assertIn("+working", all_changes["diff"])
        self.assertNotIn("index\n", all_changes["diff"])
        self.assertEqual(all_changes["additions"], 1)

    def test_scopes_counts_and_read_only_index(self):
        self.init()
        self.write("example.txt", "a\nb\nc\n")
        head = self.snapshot()
        self.write("example.txt", "a\nstaged\nc\n")
        self.git("add", "--", "example.txt")
        self.write("example.txt", "a\nworking\nc\n")
        index = self.root / ".git" / "index"
        before = index.read_bytes(), index.stat().st_mtime_ns
        self.assertEqual(self.summary()["head"], head)
        for scope, added, removed in (("all", "working", "b"), ("staged", "staged", "b"),
                                       ("unstaged", "working", "staged")):
            with self.subTest(scope=scope):
                result = self.diff("example.txt", scope=scope, context_lines=0)
                self.assertIn(f"+{added}\n", result["diff"])
                self.assertIn(f"-{removed}\n", result["diff"])
                self.assertEqual((result["additions"], result["deletions"]), (1, 1))
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)

    def test_rename_dash_unicode_and_literal_patterns(self):
        self.init()
        self.write("old name.txt", "rename\n")
        self.write("-n", "before\n")
        self.write("item[5].txt", "x\n")
        self.write("item5.txt", "other\n")
        self.snapshot()
        self.git("mv", "--", "old name.txt", "新 名.txt")
        self.write("-n", "after\n")
        self.write("item[5].txt", "literal\n")
        self.write("item5.txt", "not selected\n")
        by_path = {item["path"]: item for item in self.summary()["files"]}
        self.assertEqual(by_path["新 名.txt"]["orig_path"], "old name.txt")
        self.assertEqual(by_path["新 名.txt"]["index_status"], "R")
        for select in ("old name.txt", "新 名.txt"):
            change, = self.diff(select, scope="staged")["files"]
            self.assertEqual((change["path"], change["orig_path"]), ("新 名.txt", "old name.txt"))
            self.assertIn("rename to 新 名.txt", change["diff"].replace('"', ''))
        self.assertIn("+after", self.diff("-n")["diff"])
        patch_text = self.diff("item[5].txt")["diff"]
        self.assertIn("+literal", patch_text)
        self.assertNotIn("not selected", patch_text)

    def test_binary_and_untracked_text(self):
        self.init()
        self.write("binary.bin", b"a\x00b")
        self.snapshot()
        self.write("binary.bin", b"x\x00y")
        self.write("new file.txt", "中文\nteil")
        self.write("new.bin", b"prefix\x00suffix")
        binary = self.diff("binary.bin")
        self.assertTrue(binary["binary"])
        self.assertEqual((binary["additions"], binary["deletions"]), (0, 0))
        self.assertNotIn("GIT binary patch", binary["diff"])
        self.assertNotIn("new file.txt", [f["path"] for f in self.diff()["files"]])
        for result in (self.diff("new file.txt"), self.diff(include_untracked=True)):
            entry = next(f for f in result["files"] if f["path"] == "new file.txt")
            self.assertTrue(entry["untracked"])
            self.assertEqual(entry["additions"], 2)
            self.assertIn("--- /dev/null\n+++ b/new file.txt\n", entry["diff"])
            self.assertIn("+中文\n+teil\n\\ No newline at end of file\n", entry["diff"])
        untracked_binary = self.diff("new.bin")
        self.assertTrue(untracked_binary["binary"])
        self.assertEqual(untracked_binary["diff"], "")

    def test_sensitive_direct_full_and_rename(self):
        self.init()
        for name in (".env", "secret.key", "ordinary.txt", "rename.pem"):
            self.write(name, "fixture-before-" + name + "\n")
        self.snapshot()
        for name in (".env", "secret.key", "ordinary.txt"):
            self.write(name, "fixture-after-" + name + "\n")
        self.git("mv", "--", "rename.pem", "after.txt")
        self.write("new.token", "untracked private fixture\n")
        full = self.diff(include_untracked=True)
        files = {f["path"]: f for f in full["files"]}
        for name in (".env", "secret.key", "after.txt", "new.token"):
            self.assertEqual((files[name]["redacted"], files[name]["diff"],
                              files[name]["additions"], files[name]["deletions"]), (True, "", 0, 0))
        self.assertEqual(files["after.txt"]["orig_path"], "rename.pem")
        self.assertNotIn("fixture-before-rename", full["diff"])
        self.assertNotIn("fixture-after-.env", full["diff"])
        self.assertNotIn("fixture-after-secret", full["diff"])
        self.assertIn("+fixture-after-ordinary", full["diff"])
        for name in (".env", "secret.key", "new.token", "after.txt"):
            direct = self.diff(name)
            self.assertTrue(direct["redacted"])
            self.assertEqual((direct["diff"], direct["additions"], direct["deletions"]), ("", 0, 0))
        self.assertTrue({f["path"]: f for f in self.summary()["files"]}["after.txt"]["redacted"])

    def test_notification_credentials_do_not_consume_patch_budget(self):
        self.init()
        credential = "a-runtime/notify.json"
        temporary = "a-runtime/.token-private-temp"
        ordinary = "z-normal.txt"
        self.write(credential, ("secret-in-notification-setting-" + "s" * 1024 + "\n") * 58)
        self.write(temporary, "secret-in-private-temp\n")
        self.write(ordinary, ("normal-change-" + "n" * 1024 + "\n") * 226 + "normal patch ends here\n")
        self.git("add", "--", credential, temporary, ordinary)
        result = self.diff(max_bytes=256 << 10)
        files = {row["path"]: row for row in result["files"]}
        for name in (credential, temporary):
            self.assertEqual((files[name]["redacted"], files[name]["diff"], files[name]["additions"]), (True, "", 0))
        self.assertEqual(result["diff"], files[ordinary]["diff"])
        self.assertGreater(len(result["diff"].encode()), 225 << 10)
        self.assertTrue(result["diff"].endswith("+normal patch ends here\n"))
        self.assertFalse(result["truncated"])

    def test_path_traversal_and_unsafe_names(self):
        self.init()
        for rel in ("", ".", "..", "../file", "nested\\..\\file", "/file", "C:relative", "C:/absolute",
                    "\\server\\share", "a\0b", "line\nbreak", ".git", "outer/.GiT/config", "file.txt:stream",
                    "nested//file", "a/CON.txt", "file. "):
            with self.subTest(rel=rel), self.assertRaises(ValueError):
                self.diff(rel)
        with self.assertRaises(ValueError):
            workspace_summary(str(self.root / ".."))
        self.write("nested/file.txt", "ok\n")
        self.assertIn("+ok", self.diff("nested\\file.txt")["diff"])

    def test_directory_replaced_by_file_does_not_include_child_patches_or_stats(self):
        self.init()
        marker = "fixture-not-for-output"
        self.write("cfg/.env", f"{marker}\nsecond line\n")
        self.write("cfg/ordinary.txt", "old child\n")
        self.snapshot()
        (self.root / "cfg/.env").unlink()
        (self.root / "cfg/ordinary.txt").unlink()
        (self.root / "cfg").rmdir()
        self.write("cfg", "replacement\n")
        self.git("add", "--all", "--")
        for path in ("cfg", None):
            with self.subTest(path=path):
                result = self.diff(path)
                entry = next(row for row in result["files"] if row["path"] == "cfg")
                self.assertEqual((entry["additions"], entry["deletions"]), (1, 0))
                self.assertEqual((result["additions"], result["deletions"]), (1, 0))
                self.assertIn("diff --git a/cfg b/cfg\n", entry["diff"])
                self.assertIn("+replacement", result["diff"])
                for excluded in (marker, "cfg/.env", "second line", "cfg/ordinary.txt", "old child"):
                    self.assertNotIn(excluded, result["diff"])

    def test_patch_header_allows_literal_space_followed_by_b_directory(self):
        self.init()
        self.write("config b/option.txt", "before\n")
        self.snapshot()
        self.write("config b/option.txt", "++ b//keep this content\n")
        result = self.diff("config b/option.txt")
        self.assertIn("diff --git a/config b/option.txt b/config b/option.txt\n", result["diff"])
        self.assertIn("+++ b//keep this content\n", result["diff"])
        self.assertEqual((result["additions"], result["deletions"]), (1, 1))

    def test_batch_stats_at_default_timeout_and_skip_patches_when_budget_is_gone(self):
        self.init()
        for n in range(60):
            self.write(f"staged-{n:02}.txt", "a\nb\n")
        self.git("add", "--all", "--")
        run = _Git.run
        for budget in (0, 1):
            with self.subTest(budget=budget):
                commands = []

                def log_run(git, *args, **kwargs):
                    commands.append(args)
                    return run(git, *args, **kwargs)

                with patch.object(_Git, "run", log_run):
                    result = workspace_diff(self.root, scope="staged", max_bytes=budget)
                self.assertEqual(sum("--numstat" in args for args in commands), 1)
                self.assertEqual(sum("--patch" in args for args in commands), budget)
                self.assertEqual(len(result["files"]), 60)
                self.assertEqual((result["additions"], result["deletions"]), (120, 0))
                self.assertTrue(all(row["additions"] == 2 and row["truncated"] for row in result["files"]))
                self.assertEqual(len(result["diff"].encode("utf-8")), budget)
                self.assertTrue(result["truncated"])

    def test_real_symlink_paths(self):
        self.init()
        self.write("safe/regular.txt", "do not follow\n")
        try:
            (self.root / "link.txt").symlink_to(self.root / "safe" / "regular.txt")
            (self.root / "dir-link").symlink_to(self.root / "safe", target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Symlink privilege unavailable ({type(exc).__name__})")
        with self.assertRaises(ValueError):
            self.diff("link.txt")
        with self.assertRaises(ValueError):
            self.diff("dir-link/regular.txt")
        with self.assertRaises(ValueError):
            workspace_summary(self.root / "dir-link")
        files = {f["path"]: f for f in self.diff(include_untracked=True)["files"]}
        self.assertTrue(files["link.txt"]["redacted"])
        self.assertEqual(files["link.txt"]["diff"], "")

    def test_simulated_reparse_bits_on_file_and_workspace(self):
        self.init()
        self.write("target.txt", "content\n")
        original_lstat = Path.lstat
        for flagged, mode in ((self.root / "target.txt", stat.S_IFREG), (self.root, stat.S_IFDIR)):
            def flagged_lstat(path):
                if path == flagged:
                    return SimpleNamespace(st_mode=mode, st_file_attributes=FILE_ATTRIBUTE_REPARSE_POINT)
                return original_lstat(path)

            with patch.object(Path, "lstat", flagged_lstat), self.assertRaisesRegex(ValueError, "Indirect"):
                self.diff("target.txt")

    def test_json_budget_truncates_large_lists_and_keeps_summary_counts(self):
        self.init()
        entries = [(f"{n}/" + "界" * 2000, None, "?", "?") for n in range(900)]
        with patch("hyperade_git_diff.reader._status", return_value=("main", entries)), \
                patch("hyperade_git_diff.reader._safe", return_value=False):
            summary = self.summary()
            diff = self.diff(include_untracked=True)
        self.assertEqual(summary["counts"]["untracked"], len(entries))
        for result in (summary, diff):
            self.assertTrue(result["truncated"])
            self.assertGreater(len(result["files"]), 0)
            self.assertLess(len(result["files"]), 200)
            self.assertEqual([r["path"] for r in result["files"]], [e[0] for e in entries[:len(result["files"])]])
            self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 1 << 20)
        self.assertTrue(diff["redacted"])

    def test_json_budget_counts_escaped_patch_twice_without_splitting_unicode(self):
        self.init()
        self.write("controls.txt", ("界" + "\x01" * 6) * 28000)
        result = self.diff("controls.txt")
        row, = result["files"]
        self.assertTrue(row["truncated"] and result["truncated"])
        self.assertIn("界", row["diff"])
        self.assertNotIn("�", row["diff"])
        self.assertEqual(result["diff"], row["diff"])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 1 << 20)

    def test_utf8_byte_cap_and_context(self):
        self.init()
        self.write("utf.txt", "a\n")
        self.snapshot()
        self.write("utf.txt", "界" * 200 + "\n")
        full = self.diff("utf.txt", context_lines=0)
        pos = full["diff"].encode().index("界".encode())
        capped = self.diff("utf.txt", max_bytes=pos + 4, context_lines=0)
        self.assertTrue(capped["truncated"])
        self.assertEqual(capped["diff"], full["diff"].encode()[:pos + 3].decode("utf-8"))
        self.assertEqual(capped["additions"], 1)
        self.assertEqual(self.diff("utf.txt", max_bytes=0)["diff"], "")
        self.write("utf-new.txt", "界" * 50)
        extra = self.diff("utf-new.txt", max_bytes=80)
        self.assertTrue(extra["truncated"])
        self.assertNotIn("�", extra["diff"])
        self.assertLessEqual(len(extra["diff"].encode()), 80)
        combined = self.diff(include_untracked=True, max_bytes=80)
        self.assertLessEqual(len(combined["diff"].encode()), 80)

    def test_disables_filters_and_inherited_git_environment(self):
        self.init()
        self.write("target.txt", "base\n")
        self.snapshot()
        self.write(".gitattributes", "*.txt filter=local diff=local\n")
        self.write("target.txt", "change\n")
        for name, value in (("filter.local.process", "absent-filter-command"),
                            ("filter.local.clean", "absent-filter-command"), ("filter.local.required", "true"),
                            ("diff.local.command", "absent-diff-command"),
                            ("diff.local.textconv", "absent-converter"),
                            ("core.fsmonitor", "absent-monitor")):
            self.git("config", name, value)
        with patch.dict(os.environ, {"GIT_DIR": "not the repository", "GIT_INDEX_FILE": "not the index",
                                     "GIT_EXTERNAL_DIFF": "absent-diff-command"}):
            self.assertTrue(self.summary()["dirty"])
            self.assertIn("+change", self.diff("target.txt")["diff"])
        with self.assertRaises(GitReadError):
            workspace_summary(self.root, timeout=1e-10)


class SensitivePathsTests(unittest.TestCase):
    def test_sensitive_components(self):
        for name in (".git/config", "nested/.SSH/config", ".gnupg/data", ".env", ".env.local",
                     "config/nodes.json", "config/NOTIFY.json", "config/SETUP.json", "nested/.TOKEN-001", "state_5.sqlite-wal", "nested/data.SQLITE3",
                     "x.key", "x.pem", "x.token", "x.pfx", "x.db", "x.db-wal", "x.db-shm", "x.lock",
                     "nested\\id_rsa.pub", "id_ed25519_backup", "node_modules/docs", ".scratch/results",
                     "nested/receipts/data"):
            with self.subTest(name=name):
                self.assertTrue(is_sensitive_path(name))
        for name in ("dotenv.txt", "keyboard.py", "docs/ssh.txt", "ordinary.py"):
            self.assertFalse(is_sensitive_path(name))
