import json
import os
import shutil
import stat
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from hyperade_git_diff import GitReadError, is_sensitive_path, workspace_diff, workspace_summary
from hyperade_git_diff.policy import FILE_ATTRIBUTE_REPARSE_POINT, relative_path
from hyperade_git_diff.reader import _Git, _safe, _similar_moves, _tracked_stats, _untracked_patch

_GIT = shutil.which("git.exe" if os.name == "nt" else "git")


def _cleanup_repo(temp):
    for _ in range(3):
        try:
            return temp.cleanup()
        except PermissionError:
            time.sleep(0.1)
    temp.cleanup()


@unittest.skipUnless(_GIT, "Git executable not available")
class GitDiffTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="hyperade-git-diff-")
        self.addCleanup(_cleanup_repo, temp)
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

    def test_live_separator_is_host_metadata_not_a_git_path_rewrite(self):
        separator = "\\" if os.name == "nt" else "/"
        self.assertEqual(self.diff()["path_separator"], separator)
        self.init()
        self.write("docs/one two.txt", "café\n")
        self.write("docs/.env", "private\n")
        for path, redacted in (("docs/one two.txt", False), ("docs/.env", True)):
            with self.subTest(path=path):
                result = self.diff(path)
                self.assertEqual(result["path_separator"], separator)
                entry, = result["files"]
                self.assertEqual(entry["path"], path)
                self.assertEqual(entry["redacted"], redacted)
                if redacted:
                    self.assertEqual(result["diff"], "")
                else:
                    self.assertIn("+café\n", result["diff"])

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
        modified = (".env", "secret.key", "ordinary.txt", "secrets.json", "sub/Secrets.JSON")
        for name in (*modified, "rename.pem"):
            self.write(name, "fixture-before-" + name + "\n")
        self.snapshot()
        for name in modified:
            self.write(name, "fixture-after-" + name + "\n")
        self.git("mv", "--", "rename.pem", "after.txt")
        self.write("new.token", "untracked private fixture\n")
        self.write("ext-data/demo/secrets.json", "untracked private fixture\n")
        private = (".env", "secret.key", "after.txt", "new.token", "secrets.json", "sub/Secrets.JSON",
                   "ext-data/demo/secrets.json")
        summary = {f["path"]: f for f in self.summary()["files"]}
        full = self.diff(include_untracked=True)
        files = {f["path"]: f for f in full["files"]}
        for name in private:
            self.assertTrue(summary[name]["redacted"])
            self.assertEqual((files[name]["redacted"], files[name]["diff"],
                              files[name]["additions"], files[name]["deletions"]), (True, "", 0, 0))
        self.assertEqual(files["after.txt"]["orig_path"], "rename.pem")
        self.assertEqual(full["diff"], files["ordinary.txt"]["diff"])
        self.assertNotIn("fixture-before-rename", full["diff"])
        self.assertNotIn("fixture-after-.env", full["diff"])
        self.assertNotIn("fixture-after-secret", full["diff"])
        self.assertIn("+fixture-after-ordinary", full["diff"])
        for name in private:
            direct = self.diff(name)
            self.assertTrue(direct["redacted"])
            self.assertEqual((direct["diff"], direct["additions"], direct["deletions"]), ("", 0, 0))

    def test_rename_from_secrets_json_redacts_ordinary_destination(self):
        self.init()
        self.write("secrets.json", "private fixture\n")
        self.snapshot()
        self.git("mv", "--", "secrets.json", "ordinary.json")
        self.assertFalse(is_sensitive_path("ordinary.json"))
        row, = self.summary()["files"]
        self.assertEqual((row["path"], row["orig_path"], row["redacted"]), ("ordinary.json", "secrets.json", True))
        for result in (self.diff(), self.diff(include_untracked=True),
                       self.diff("secrets.json"), self.diff("ordinary.json")):
            self.assertTrue(result["redacted"])
            self.assertEqual((result["diff"], result["additions"], result["deletions"]), ("", 0, 0))
        self.write("ordinary.json", "private fixture\nworking edit\n")
        edited, = self.diff("ordinary.json")["files"]
        self.assertEqual((edited["orig_path"], edited["redacted"], edited["diff"]), ("secrets.json", True, ""))
        run = _Git.run

        def checked(git, *args, **options):
            self.assertNotIn("--find-renames", args)
            if "--numstat" in args or "--patch" in args:
                self.assertNotIn("ordinary.json", args)
            return run(git, *args, **options)

        for selected in (None, "ordinary.json"):
            with self.subTest(selected=selected), patch.object(_Git, "run", checked):
                result = self.diff(selected, scope="unstaged")
                row, = result["files"]
                self.assertEqual(row["path"], "ordinary.json")
                for item in (result, row):
                    self.assertEqual((item["redacted"], item["diff"], item["additions"], item["deletions"]),
                                     (True, "", 0, 0))

    def test_rename_edit_stage_from_restricted_stays_redacted_across_scopes(self):
        cases = {
            "multiline": ("secrets.json", "ordinary.json",
                          "".join(f"secret-line-{i}\n" for i in range(10)),
                          "".join(f"secret-line-{i}\n" for i in range(9)) + "secret-edited\n",
                          "totally rewritten public-looking text\n"),
            "single_line": ("secrets.json", "ordinary.json",
                            '{"api_key": "sk-1234567890abcdef"}\n',
                            '{"api_key": "sk-1234567890abcdef", "moved": true}\n',
                            "completely replaced working edit\n"),
            "single_line_region": ("secrets.json", "ordinary.json",
                                   '{"api_key": "sk-1234567890abcdef"}\n',
                                   '{"api_key": "sk-1234567890abcdef", "region": "test-us-east-1"}\n',
                                   "completely replaced working edit\n"),
            "single_line_large_wrapper": ("secrets.json", "ordinary.json",
                                          '{"api_key": "sk-1234567890abcdef"}\n',
                                          '{"pad": "' + ("p" * 20000) + '", "api_key": "sk-1234567890abcdef", "region": "test-us-east-1"}\n',
                                          "completely replaced working edit\n"),
            "binary": ("secret.key", "ordinary.bin",
                       b"\x00\x01binary-secret-" + bytes(range(128)),
                       b"\x00\x01binary-secret-" + bytes(range(128)) + b"\x02",
                       b"\x00\x02replaced-working"),
        }
        for label, (src, dst, initial, staged_edit, work_edit) in cases.items():
            with self.subTest(case=label):
                repo = self.root / label
                repo.mkdir()
                self.root, self.cwd = repo, repo
                try:
                    self.init()
                    self.write(src, initial)
                    self.write("public.txt", "before\n")
                    self.snapshot()
                    self.git("mv", "--", src, dst)
                    self.write(dst, staged_edit)
                    self.git("add", "--", dst)
                    self.write("public.txt", "after\n")
                    self.git("add", "--", "public.txt")

                    run = _Git.run

                    def checked(git, *args, **options):
                        if "--find-renames" in args:
                            paths = args[args.index("--") + 1:]
                            self.assertNotIn(src, paths)
                            self.assertNotIn(dst, paths)
                        if "--numstat" in args or "--patch" in args:
                            paths = args[args.index("--") + 1:]
                            self.assertNotIn(dst, paths)
                        return run(git, *args, **options)

                    with patch.object(_Git, "run", checked):
                        summary = {row["path"]: row for row in self.summary()["files"]}
                        self.assertEqual((summary[dst]["orig_path"], summary[dst]["redacted"]), (src, True))
                        for scope in ("all", "staged"):
                            for selected in (None, dst, src):
                                result = self.diff(selected, scope=scope)
                                target = src if selected == src else dst
                                row = next(f for f in result["files"] if f["path"] == target)
                                expected_orig = None if selected == src else src
                                self.assertEqual((row["orig_path"], row["redacted"], row["diff"],
                                                  row["additions"], row["deletions"]), (expected_orig, True, "", 0, 0))
                                self.assertTrue(result["redacted"])
                                if selected is None:
                                    self.assertIn("+after\n", result["diff"])
                                    self.assertNotIn("secret", result["diff"])
                                    self.assertNotIn("sk-123456", result["diff"])
                                else:
                                    self.assertEqual((result["diff"], result["additions"], result["deletions"]),
                                                     ("", 0, 0))

                        # Rewrite destination in working tree after staging the rename+edit.
                        self.write(dst, work_edit)
                        for scope in ("unstaged", "all"):
                            for selected in (None, dst):
                                result = self.diff(selected, scope=scope)
                                row = next(f for f in result["files"] if f["path"] == dst)
                                self.assertEqual((row["redacted"], row["diff"], row["additions"], row["deletions"]),
                                                 (True, "", 0, 0))
                                self.assertTrue(result["redacted"])
                                if scope == "all":
                                    self.assertEqual(row["orig_path"], src)
                finally:
                    self.root = repo.parent
                    self.cwd = repo.parent

    def test_rename_edit_stage_from_symlink_and_ambiguous_copies_stay_redacted(self):
        self.init()
        target = "private/target/credential/path"
        blob = subprocess.check_output(
            [_GIT, "hash-object", "-w", "--stdin"], cwd=self.root, env=self.env,
            input=target.encode(), timeout=10).decode().strip()
        self.git("update-index", "--add", "--cacheinfo", "120000", blob, "old-link")
        self.write("secrets.json", "".join(f"line-{i}\n" for i in range(10)))
        self.git("add", "--", "secrets.json")
        self.git("update-ref", "HEAD", self.git("commit-tree", self.git("write-tree"), "-m", "symlink fixture"))
        self.git("rm", "--cached", "--", "old-link")
        self.write("link-copy.txt", target + "\nextra\n")
        self.git("rm", "--", "secrets.json")
        self.write("copy1.json", "".join(f"line-{i}\n" for i in range(9)) + "one\n")
        self.write("copy2.json", "".join(f"line-{i}\n" for i in range(9)) + "two\n")
        self.git("add", "--all", "--")

        staged = {row["path"]: row for row in self.diff(scope="staged")["files"]}
        self.assertEqual((staged["link-copy.txt"]["orig_path"], staged["link-copy.txt"]["redacted"],
                          staged["link-copy.txt"]["diff"]), ("old-link", True, ""))
        for name in ("copy1.json", "copy2.json"):
            self.assertEqual((staged[name]["orig_path"], staged[name]["redacted"], staged[name]["diff"]),
                             (None, True, ""))
        self.write("link-copy.txt", "rewritten later\n")
        for scope in ("unstaged", "all"):
            result = self.diff("link-copy.txt", scope=scope)
            self.assertEqual((result["redacted"], result["diff"]), (True, ""))

    def test_exact_copy_does_not_shield_edited_copy_from_redaction(self):
        self.init()
        secret = '{"api_key": "sk-1234567890abcdef"}\n'
        edited = '{"api_key": "sk-1234567890abcdef", "region": "test-us-east-1"}\n'
        public = "".join(f"public line {i}\n" for i in range(10))
        self.write("secrets.json", secret)
        self.write("normal-old.txt", public + "before\n")
        self.snapshot()
        self.git("rm", "--", "secrets.json")
        self.write("verbatim.json", secret)
        self.write("edited.json", edited)
        self.git("mv", "--", "normal-old.txt", "normal-new.txt")
        self.write("normal-new.txt", public + "after\n")
        self.git("add", "--all", "--")

        summary = {row["path"]: row for row in self.summary()["files"]}
        self.assertTrue(summary["verbatim.json"]["redacted"])
        self.assertTrue(summary["edited.json"]["redacted"])
        self.assertFalse(summary["normal-new.txt"]["redacted"])
        for scope in ("staged", "all"):
            result = self.diff(scope=scope)
            rows = {row["path"]: row for row in result["files"]}
            for name in ("verbatim.json", "edited.json"):
                self.assertEqual((rows[name]["redacted"], rows[name]["diff"],
                                  rows[name]["additions"], rows[name]["deletions"]), (True, "", 0, 0))
            self.assertEqual((rows["normal-new.txt"]["orig_path"], rows["normal-new.txt"]["redacted"],
                              rows["normal-new.txt"]["additions"], rows["normal-new.txt"]["deletions"]),
                             ("normal-old.txt", False, 1, 1))
            self.assertNotIn("sk-123456", result["diff"])
            self.assertIn("-before\n+after\n", result["diff"])
        self.write("edited.json", "totally replaced later\n")
        for scope in ("unstaged", "all"):
            result = self.diff("edited.json", scope=scope)
            self.assertEqual((result["redacted"], result["diff"],
                              result["additions"], result["deletions"]), (True, "", 0, 0))

    def test_restricted_rename_does_not_count_as_exact_for_rename_limit(self):
        self.init()
        public = "".join(f"public line {i}\n" for i in range(10))
        self.write("secrets.json", '{"api_key": "sk-1234567890abcdef"}\n')
        self.write("normal-old.txt", public + "before\n")
        self.snapshot()
        self.git("mv", "--", "secrets.json", "ordinary.json")
        self.write("ordinary.json", '{"api_key": "sk-1234567890abcdef", "region": "test-us-east-1"}\n')
        self.git("mv", "--", "normal-old.txt", "normal-new.txt")
        self.write("normal-new.txt", public + "after\n")
        self.git("add", "--all", "--")
        self.git("config", "diff.renameLimit", "1")
        result = self.diff(scope="staged")
        rows = {row["path"]: row for row in result["files"]}
        self.assertEqual((rows["ordinary.json"]["redacted"], rows["ordinary.json"]["diff"]), (True, ""))
        self.assertEqual((rows["normal-new.txt"]["orig_path"], rows["normal-new.txt"]["redacted"],
                          rows["normal-new.txt"]["additions"], rows["normal-new.txt"]["deletions"]),
                         (None, False, 11, 0))
        self.assertEqual((rows["normal-old.txt"]["orig_path"], rows["normal-old.txt"]["redacted"],
                          rows["normal-old.txt"]["additions"], rows["normal-old.txt"]["deletions"]),
                         (None, False, 0, 11))
        self.assertNotIn("sk-123456", result["diff"])

    def test_unstaged_filesystem_rename_edit_is_redacted_for_untracked_and_single_file(self):
        self.init()
        secret = '{"api_key": "sk-1234567890abcdef"}\n'
        edited = '{"api_key": "sk-1234567890abcdef", "region": "test-us-east-1"}\n'
        self.write("secrets.json", secret)
        self.snapshot()
        (self.root / "secrets.json").rename(self.root / "edited.json")
        self.write("edited.json", edited)
        self.write("notes.txt", "ordinary draft\n")

        summary = {row["path"]: row for row in self.summary()["files"]}
        self.assertTrue(summary["edited.json"]["redacted"])
        self.assertFalse(summary["notes.txt"]["redacted"])
        for scope in ("all", "unstaged", "staged"):
            direct = self.diff("edited.json", scope=scope)
            row, = direct["files"]
            self.assertEqual((row["untracked"], row["redacted"], row["diff"],
                              row["additions"], row["deletions"]), (True, True, "", 0, 0))
            self.assertTrue(direct["redacted"])
            self.assertNotIn("sk-123456", direct["diff"])
        for scope in ("all", "unstaged"):
            full = self.diff(scope=scope, include_untracked=True)
            rows = {row["path"]: row for row in full["files"]}
            self.assertEqual((rows["edited.json"]["untracked"], rows["edited.json"]["redacted"],
                              rows["edited.json"]["diff"], rows["edited.json"]["additions"],
                              rows["edited.json"]["deletions"]), (True, True, "", 0, 0))
            self.assertEqual((rows["notes.txt"]["untracked"], rows["notes.txt"]["redacted"],
                              rows["notes.txt"]["additions"]), (True, False, 1))
            self.assertIn("+ordinary draft\n", full["diff"])
            self.assertNotIn("sk-123456", full["diff"])
        notes = self.diff("notes.txt")
        self.assertEqual((notes["redacted"], notes["additions"]), (False, 1))
        self.assertIn("+ordinary draft\n", notes["diff"])

    def test_unborn_unstaged_rename_from_staged_restricted_is_redacted(self):
        self.init()
        self.write("secrets.json", '{"api_key": "sk-unborn-1234567890"}\n')
        self.git("add", "--", "secrets.json")
        (self.root / "secrets.json").rename(self.root / "edited.json")
        self.write("edited.json", '{"api_key": "sk-unborn-1234567890", "region": "test-us-east-1"}\n')
        direct = self.diff("edited.json")
        self.assertEqual((direct["redacted"], direct["diff"], direct["additions"]), (True, "", 0))
        self.assertNotIn("sk-unborn", direct["diff"])

    def test_structured_moves_survive_formatting_trimming_and_index_replacement(self):
        self.init()
        public = "DEBUG=1\n" + "# shared defaults\n" * 40
        cases = {
            "secrets.json": ("pretty.json", '{"api_key":"fixture"}', '{\n  "api_key": "fixture"\n}\n'),
            ".env": ("settings.ini", "API_KEY=fixture-env\n", "API_KEY = fixture-env\n"),
            ".env.local": ("short.txt", public + "ACCESS_TOKEN=fixture-short\n", "fixture-short\n"),
            "service.key": ("last.ini", public + "PASSWORD=fixture-last\n", "PASSWORD=fixture-last\n"),
        }
        for name, (_, source, _) in cases.items():
            self.write(name, source)
        self.snapshot()
        for name, (dest, _, edited) in cases.items():
            (self.root / name).rename(self.root / dest)
            self.write(dest, edited)
        self.write("defaults.ini", public)
        targets = {dest for dest, _, _ in cases.values()}

        def verify(scope):
            result = self.diff(scope=scope, include_untracked=True)
            rows = {f["path"]: f for f in result["files"]}
            self.assertNotIn("fixture", str(result))
            for dest in targets:
                self.assertTrue(rows[dest]["redacted"])
                direct = self.diff(dest, scope=scope)
                self.assertEqual((direct["redacted"], direct["diff"], direct["additions"], direct["deletions"]),
                                 (True, "", 0, 0))
            if "defaults.ini" in rows:
                self.assertFalse(rows["defaults.ini"]["redacted"])
                self.assertIn("+DEBUG=1", rows["defaults.ini"]["diff"])

        verify("all")  # Untracked OS moves, before git add.
        self.git("add", "-A")
        summary = {f["path"]: f["redacted"] for f in self.summary()["files"]}
        self.assertTrue(all(summary[p] for p in targets))
        self.assertFalse(summary["defaults.ini"])
        verify("staged")
        verify("all")
        for dest in targets:
            self.write(dest, "replacement\n")
        verify("unstaged")
        verify("all")

    def test_public_git_pair_and_exact_copy_do_not_consume_restricted_evidence(self):
        self.init()
        template = "template\n" * 80
        key = "API_KEY=fixture-pair\n"
        self.write(".env", key)
        self.write("public-old", template)
        self.write("existing", "before\n")
        self.snapshot()
        self.git("mv", ".env", "exact")
        self.git("mv", "public-old", "edited")
        self.write("edited", template + key)
        self.write("existing", "before\n" + key)
        self.git("add", "-A")
        self.assertIn("public-old\tedited", self.git("diff", "--cached", "-M", "--name-status"))
        for scope in ("staged", "all", "unstaged"):
            if scope == "unstaged":
                for name in ("exact", "edited", "existing"):
                    self.write(name, "new\n")
            result = self.diff(scope=scope)
            self.assertNotIn("fixture-pair", str(result))
            rows = {f["path"]: f for f in result["files"]}
            for name in ("exact", "edited", "existing"):
                self.assertEqual((rows[name]["redacted"], rows[name]["diff"]), (True, ""))

    def test_index_only_source_protects_a_tracked_edit_and_an_untracked_move(self):
        self.init()
        self.write("existing", "before\n")
        self.snapshot()
        self.write(".env", "API_KEY=index-fixture\n")
        self.git("add", ".env")
        (self.root / ".env").rename(self.root / "untracked")
        self.write("existing", "API_KEY = index-fixture\n")
        self.write("untracked", "index-fixture\n")
        for result in (self.summary(), self.diff(include_untracked=True),
                       self.diff(scope="unstaged", include_untracked=True)):
            rows = {f["path"]: f for f in result["files"]}
            self.assertTrue(rows["untracked"]["redacted"] and rows["existing"]["redacted"])
            self.assertNotIn("index-fixture", str(result))

    def test_collision_rename_metadata_survives_binary_and_oversized_content(self):
        self.init()
        self.git("config", "core.filemode", "false")
        cases = {"bin": b"\0binary fixture\n", "large": b"large fixture\n" * 82000, "invalid": b"\xff\n"}
        for name, data in cases.items():
            self.write(name, data)
        self.snapshot()
        for name in cases:
            self.git("mv", name, "moving")
            (self.root / name).mkdir()
            self.git("mv", "moving", name + "/file")
            if name == "large":
                self.write(name + "/file", cases[name] + b"edited\n")
                self.git("add", name + "/file")
            self.git("update-index", "--chmod=+x", "--", name + "/file")
        for name in cases:
            with self.subTest(name=name):
                path = name + "/file"
                expected = (f"diff --git a/{name} b/{path}\nold mode 100644\nnew mode 100755\n"
                            f"rename from {name}\nrename to {path}\n")
                result = self.diff(path, scope="staged")
                row, = result["files"]
                self.assertEqual((row["redacted"], row["orig_path"], row["diff"]), (False, name, expected))
                self.assertEqual((result["binary"], result["truncated"]), (name != "large", name == "large"))
                self.assertEqual((result["additions"], result["deletions"], result["diff"]), (0, 0, expected))
                clipped = self.diff(name, scope="staged", max_bytes=19)
                self.assertEqual((clipped["truncated"], clipped["diff"]), (True, expected[:19]))

    def test_collision_rename_with_working_append_keeps_staged_identity_not_replacements(self):
        self.init()
        self.git("config", "core.filemode", "false")
        cases = {"cfg": b"x\0y", "large": b"large fixture\n" * 82000}
        for name, data in cases.items():
            self.write(name, data)
        self.snapshot()
        for name, data in cases.items():
            path = name + "/file"
            self.git("mv", name, "moving")
            (self.root / name).mkdir()
            self.git("mv", "moving", path)
            self.git("update-index", "--chmod=+x", "--", path)
            self.write(path, data + b"appended\n")
        for name in cases:
            with self.subTest(name=name):
                path = name + "/file"
                row, = self.diff(path, scope="all")["files"]
                self.assertEqual((row["orig_path"], row["redacted"]), (name, False))
                self.assertEqual(row["diff"], f"diff --git a/{name} b/{path}\nold mode 100644\nnew mode 100755\n"
                                              f"rename from {name}\nrename to {path}\n")
                self.assertEqual((row["binary"], row["truncated"]), (name == "cfg", name == "large"))
                self.write(path, b"unrelated replacement\n")
                row, = self.diff(path, scope="all")["files"]
                self.assertIsNone(row["orig_path"])
                self.assertIn("+unrelated replacement", row["diff"])

    def test_structured_credentials_do_not_claim_public_endpoints_or_placeholders(self):
        self.init()
        header = "-----BEGIN PRIVATE KEY-----"
        endpoint = "https://public.example.invalid/docs"
        dsn = "postgres://user:pass@host/db"
        placeholder = "${PLACEHOLDER}"
        self.write(".env", f"SERVICE_URL={endpoint}\nBACKEND={dsn}\nTOKEN={placeholder}\n"
                           f"JWT_SIGNING=fixture-sign\nTLS_CERT=fixture-cert\n{header}\n")
        self.snapshot()
        (self.root / ".env").unlink()
        self.write("guide.ini", f"LINK={endpoint}\nTEMPLATE={placeholder}\n")
        for name, value in (("db", dsn), ("sign", "fixture-sign"), ("cert", "fixture-cert"), ("pem", header)):
            self.write(name, value + "\n")
        self.git("add", "-A")
        diff = self.diff(scope="staged")
        files = {row["path"]: row["redacted"] for row in diff["files"]}
        self.assertEqual(files, {".env": True, "db": True, "sign": True, "cert": True, "pem": True, "guide.ini": False})
        self.assertIn(endpoint, diff["diff"])
        self.assertNotIn(dsn, diff["diff"])

    def test_crlf_collision_append_verifies_the_entire_normalized_staged_prefix(self):
        self.init()
        self.git("config", "core.autocrlf", "true")
        self.git("config", "core.filemode", "false")
        # The first 1 MiB block ends between CR and LF.
        data = b"X" + b"123456\r\n" * 160000
        self.write("cfg", data)
        self.snapshot()
        self.git("mv", "cfg", "moving")
        (self.root / "cfg").mkdir()
        self.git("mv", "moving", "cfg/file")
        self.git("update-index", "--chmod=+x", "--", "cfg/file")
        self.assertEqual(int(self.git("cat-file", "-s", ":cfg/file")), len(data.replace(b"\r\n", b"\n")))
        self.write("cfg/file", data + b"append\r\n")
        row, = self._diff_without_prefix_pathspec("cfg/file", scope="all")["files"]
        self.assertEqual((row["orig_path"], row["redacted"], row["truncated"]), ("cfg", False, True))
        self.assertEqual(row["diff"], "diff --git a/cfg b/cfg/file\nold mode 100644\nnew mode 100755\n"
                                      "rename from cfg\nrename to cfg/file\n")
        self.write("cfg/file", data[:-8] + b"different tail\r\n")
        self.assertIsNone(self.diff("cfg/file")["files"][0]["orig_path"])

    def test_schema_keys_and_generic_words_do_not_protect_unrelated_fields(self):
        self.init()
        keys = ("primary", "foreign", "cache", "partition", "group", "order", "index")
        fields = ["name", "email", "type", "id", "key"] + [key + "-column" for key in keys]
        self.write(".env", "SORT_KEY=name\nACCESS_TOKEN=type\nAPI_KEY=fixture\n" +
                   "".join(f"{key.upper()}_KEY={key}-column\n" for key in keys))
        self.snapshot()
        (self.root / ".env").unlink()
        self.write("fields.json", json.dumps({"columns": fields}))
        self.write("actual.txt", "fixture\n")
        self.git("add", "-A")
        for view in (self.summary(), self.diff(scope="staged")):
            flags = {row["path"]: row["redacted"] for row in view["files"]}
            self.assertEqual(flags, {".env": True, "fields.json": False, "actual.txt": True})
            self.assertNotIn("fixture", str(view))
        self.assertIn("columns", self.diff("fields.json")["diff"])

    def test_staged_replacement_displaces_only_the_old_blob(self):
        self.init()
        self.write(".env", "TOKEN=previous-fixture\n")
        self.snapshot()
        self.write(".env", "TOKEN=current-fixture\n")
        self.write("settings.ini", "TOKEN = previous-fixture\n")
        self.write("guide.ini", "TOKEN = current-fixture\n")
        self.git("add", "-A")
        for view in (self.summary(), self.diff(scope="staged"), self.diff()):
            flags = {f["path"]: f["redacted"] for f in view["files"]}
            self.assertEqual(flags, {".env": True, "settings.ini": True, "guide.ini": False})
            self.assertNotIn("previous-fixture", str(view))

    def test_numeric_credentials_need_the_same_field_not_a_body_majority(self):
        self.init()
        self.write(".env", "API_TOKEN=123456\nTENANT=example-west\nBUCKET=export-data\n"
                           "REQUIRE_PASSWORD=true\nENABLE_KEY=1\nACCESS_TOKEN=80\n")
        self.snapshot()
        (self.root / ".env").unlink()
        self.write("settings.ini", 'API_TOKEN = "123456"\n')
        self.write("public.json", '{"count": 123456, "enabled": true, "limit": 1, "port": 80}\n')
        self.git("add", "-A")
        for view in (self.summary(), self.diff(scope="staged")):
            flags = {f["path"]: f["redacted"] for f in view["files"]}
            self.assertEqual(flags, {".env": True, "settings.ini": True, "public.json": False})
        self.assertNotIn("API_TOKEN", self.diff()["diff"])

    def test_template_values_do_not_match_even_on_identical_credential_keys(self):
        self.init()
        cases = [("API_KEY", v) for v in ("${API_KEY}", "changeme", "none", "null", "example")]
        cases += [("TOKEN", "off"), ("SORT_KEY", "created_at")]
        for i, (key, value) in enumerate(cases):
            self.write(f".env.{i}", f"{key}={value}\n")
        self.snapshot()
        for i, (key, value) in enumerate(cases):
            (self.root / f".env.{i}").unlink()
            self.write(f"{i}/config.example.json", json.dumps({key.lower(): value}))
            self.write(f"{i}/settings.ini", f'{key} = "{value}"\n')
        self.git("add", "-A")
        for view in (self.summary(), self.diff(scope="staged")):
            flags = {f["path"]: f["redacted"] for f in view["files"]}
            for i, (_, value) in enumerate(cases):
                with self.subTest(value=value):
                    self.assertFalse(flags[f"{i}/config.example.json"])
                    self.assertFalse(flags[f"{i}/settings.ini"])

    def test_pass_is_a_credential_component_not_a_substring(self):
        self.init()
        self.write(".env", "DB_PASS=fixture-db\nPASS=fixture-auth\nBYPASS=direct\nCOMPASS=north\n")
        self.snapshot()
        (self.root / ".env").unlink()
        self.write("db.ini", "DB_PASS = fixture-db\nDEBUG=1\n")
        self.write("auth.txt", "fixture-auth\n")
        self.write("public.ini", "BYPASS=direct\nCOMPASS=north\n")
        self.git("add", "-A")
        diff = self.diff(scope="staged")
        self.assertEqual({f["path"]: f["redacted"] for f in diff["files"]},
                         {".env": True, "db.ini": True, "auth.txt": True, "public.ini": False})
        self.assertNotIn("fixture", diff["diff"])
        self.assertIn("+COMPASS=north", diff["diff"])

    def test_reverse_formatted_move_hides_the_public_deletion(self):
        self.init()
        self.write("settings.ini", "DB_PASSWORD=reverse-fixture\n")
        self.write("obsolete", "unrelated deletion\n")
        self.snapshot()
        self.git("mv", "settings.ini", ".env")
        self.write(".env", 'DB_PASSWORD = "reverse-fixture"\n')
        self.git("rm", "obsolete")
        self.git("add", ".env")
        for view in (self.summary(), self.diff(scope="staged"), self.diff()):
            rows = {f["path"]: f for f in view["files"]}
            self.assertTrue(rows[".env"]["redacted"])
            self.assertFalse(rows["obsolete"]["redacted"])
            self.assertNotIn("reverse-fixture", str(view))
            if "settings.ini" in rows:
                self.assertTrue(rows["settings.ini"]["redacted"])
            else:
                self.assertEqual(rows[".env"]["orig_path"], "settings.ini")
        direct = self.diff("settings.ini", scope="staged")
        self.assertEqual((direct["redacted"], direct["diff"], direct["deletions"]), (True, "", 0))

    def test_untracked_evidence_extends_beyond_patch_preview(self):
        self.init()
        self.write(".env", "API_KEY=fixture\n")
        self.snapshot()
        (self.root / ".env").unlink()
        prefix = b"#" + b"x" * (1 << 20) + b"\n"
        self.write("retained.ini", prefix + b"API_KEY = fixture\n")
        self.write("public.ini", prefix + b"DEBUG=1\n")
        self.write("oversized", b"x" * ((16 << 20) + 1))
        for result in (self.summary(), self.diff(include_untracked=True)):
            files = {row["path"]: row["redacted"] for row in result["files"]}
            self.assertEqual(files, {".env": True, "retained.ini": True, "public.ini": False, "oversized": True})
        self.assertTrue(self.diff("retained.ini")["redacted"])

    def test_partial_private_move_distinguishes_equal_stats_and_follows_the_index(self):
        self.init()
        key, debug = b"API_KEY=fixture\n", b"DEBUG=1\n"
        public = b"service_name=example\nrequest_timeout=30\nfeature_enabled=true\nlog_level=information\n"
        self.assertEqual((len(key + debug), len(key + public), len(public.splitlines())), (24, 99, 4))
        self.write(".env", key + debug)
        self.snapshot()
        self.git("mv", ".env", "settings.ini")
        self.write("settings.ini", key + public)
        self.write("example.ini", debug + public)
        self.git("add", "-A")
        self.assertEqual(self.git("diff", "--cached", "-M25%", "--name-status").splitlines(),
                         ["D\t.env", "A\texample.ini", "A\tsettings.ini"])
        # Both files retain one line, add four and delete one. Only one retains the private field.
        for name in ("settings.ini", "example.ini"):
            self.assertEqual(self.git("diff", "--numstat", "HEAD:.env", ":" + name, "--").split()[:2], ["4", "1"])
        summary = {f["path"]: f["redacted"] for f in self.summary()["files"]}
        self.assertEqual(summary, {".env": True, "settings.ini": True, "example.ini": False})

        def verify(scope):
            result = self.diff(scope=scope)
            rows = {f["path"]: f for f in result["files"]}
            direct = self.diff("settings.ini", scope=scope)
            self.assertEqual(direct["files"], [rows["settings.ini"]])
            for item in (rows["settings.ini"], direct):
                self.assertEqual((item["redacted"], item["diff"], item["additions"], item["deletions"]),
                                 (True, "", 0, 0))
            self.assertNotIn("API_KEY", str(result))
            self.assertFalse(rows["example.ini"]["redacted"])
            self.assertEqual(result["diff"], rows["example.ini"]["diff"])
            self.assertIn("+DEBUG=", result["diff"])
            self.assertEqual((result["additions"], result["deletions"]), (1, 1) if scope == "unstaged" else (5, 0))

        verify("all")
        verify("staged")
        self.write("settings.ini", public)
        self.write("example.ini", b"DEBUG=0\n" + public)
        verify("unstaged")
        verify("all")

    def test_collision_rename_binary_and_oversized_preserve_metadata_and_normal_fidelity(self):
        self.init()
        # Binary collision rename with mode change.
        self.write("cfg/main.bin", b"hdr\x00payload")
        self.write("cfg/secrets.json", "private sibling\n")
        self.snapshot()
        self.git("mv", "--", "cfg/main.bin", "moving")
        (self.root / "cfg/secrets.json").unlink()
        (self.root / "cfg").rmdir()
        self.git("mv", "--", "moving", "cfg")
        self.git("update-index", "--chmod=+x", "--", "cfg")
        expected = ("diff --git a/cfg/main.bin b/cfg\n"
                    "old mode 100644\nnew mode 100755\n"
                    "rename from cfg/main.bin\nrename to cfg\n")
        binary = self._diff_without_prefix_pathspec("cfg", scope="staged")
        self.assertEqual((binary["binary"], binary["truncated"], binary["diff"],
                          binary["additions"], binary["deletions"]), (True, False, expected, 0, 0))
        empty = self._diff_without_prefix_pathspec("cfg", scope="staged", max_bytes=0)
        self.assertEqual((empty["binary"], empty["truncated"], empty["diff"]), (True, True, ""))

        # Oversized text collision rename with mode change.
        self.write("dir/large.txt", "abcdef" * 20)
        self.snapshot()
        self.git("mv", "--", "dir/large.txt", "moving")
        (self.root / "dir").rmdir()
        self.git("mv", "--", "moving", "dir")
        self.git("update-index", "--chmod=+x", "--", "dir")
        with patch("hyperade_git_diff.reader._UNTRACKED_LIMIT", 32):
            large = self.diff("dir", scope="staged")
        self.assertEqual((large["binary"], large["truncated"], large["additions"], large["deletions"]),
                         (False, True, 0, 0))
        self.assertEqual(large["diff"], ("diff --git a/dir/large.txt b/dir\n"
                                         "old mode 100644\nnew mode 100755\n"
                                         "rename from dir/large.txt\nrename to dir\n"))

        # Normal unrestricted rename + edit + stage retains expected metadata and diff.
        body = "".join(f"public line {i}\n" for i in range(10))
        self.write("before.txt", body + "old\n")
        self.snapshot()
        self.git("mv", "--", "before.txt", "after.txt")
        self.write("after.txt", body + "new\n")
        self.git("add", "--", "after.txt")
        normal = self.diff("after.txt", scope="staged")
        row, = normal["files"]
        self.assertEqual((row["orig_path"], row["redacted"], row["additions"], row["deletions"]),
                         ("before.txt", False, 1, 1))
        self.assertIn("rename from before.txt\nrename to after.txt\n", row["diff"])
        self.assertIn("-old\n+new\n", row["diff"])

    def test_unstaged_edits_inherit_indirect_origin_without_hiding_public_changes(self):
        self.init()
        self.write("ordinary.txt", "link target\n")
        self.write("public.txt", "before\n")
        blob = self.git("hash-object", "-w", "ordinary.txt")
        self.git("update-index", "--add", "--cacheinfo", "120000", blob, "old-link")
        self.git("update-ref", "HEAD", self.git("commit-tree", self.git("write-tree"), "-m", "link fixture"))
        self.git("add", "--all", "--")
        self.write("ordinary.txt", "link target\nedited\n")
        self.write("public.txt", "after\n")
        result = self.diff(scope="unstaged")
        rows = {row["path"]: row for row in result["files"]}
        self.assertTrue(rows["ordinary.txt"]["redacted"])
        self.assertFalse(rows["public.txt"]["redacted"])
        self.assertEqual(result["diff"], rows["public.txt"]["diff"])
        self.assertEqual((result["additions"], result["deletions"]), (1, 1))

    def test_similarity_reads_only_unpaired_public_files_in_summary_and_diff(self):
        self.init()
        private = {"ordinary.json": "secrets.json", "after.txt": "rename.pem"}
        for name in private.values():
            self.write(name, f"private fixture {name}\n")
        base = "".join(f"public line {n}\n" for n in range(12))
        self.write("old.txt", base + "before\n")
        self.write("removed.key", "private fixture removed\n")
        self.snapshot()
        for dest, source in private.items():
            self.git("mv", "--", source, dest)
        self.git("mv", "--", "old.txt", "new.txt")
        self.write("new.txt", base + "after\n")
        (self.root / "removed.key").unlink()
        self.write("new.token", "private fixture added\n")
        self.git("add", "--all", "--")
        run = _Git.run
        similarity = []

        def checked(git, *args, **options):
            if args[0] == "status":
                self.assertIn("--no-renames", args)
            if "--find-renames" in args or "--renames" in args:
                paths = args[args.index("--") + 1:]
                self.assertCountEqual(paths, ["old.txt", "new.txt"])
                if "--raw" in args:
                    similarity.append(paths)
            return run(git, *args, **options)

        for read in (self.summary, self.diff):
            similarity.clear()
            with self.subTest(read=read.__name__), patch.object(_Git, "run", checked):
                result = read()
                self.assertTrue(similarity)
                rows = {f["path"]: f for f in result["files"]}
                for dest, source in private.items():
                    self.assertEqual((rows[dest]["orig_path"], rows[dest]["redacted"]), (source, True))
                    self.assertNotIn(source, rows)
                public = rows["new.txt"]
                self.assertEqual((public["orig_path"], public["redacted"]), ("old.txt", False))
                self.assertNotIn("private fixture", str(result))
                if "diff" in result:
                    self.assertEqual((result["additions"], result["deletions"]), (1, 1))
                    self.assertIn("+after\n", result["diff"])
                else:
                    self.assertEqual((public["index_status"], result["counts"]["staged"]), ("R", 5))

    def test_identity_paths_are_redacted_before_open_or_patch(self):
        self.init()
        agents = ("codex", "claude")
        names = ("auth.json", ".credentials.json", "credentials.json", "oauth_creds.json",
                 *(f".{agent}/auth.json" for agent in agents), *(f".{agent}/notes" for agent in agents),
                 *(f".{agent}.json" for agent in agents), *(f".{agent}-cache/notes" for agent in agents),
                 f"state_{5}.sqlite", "state.db", "bridge.json", "tracker.json", "channels.json", ".gitconfig")
        tracked = ["tracked/" + name for name in names]
        for path in tracked:
            self.write(path, "private-fixture-before\n")
        self.snapshot()
        paths = [*tracked, *names]
        for path in paths:
            self.write(path, "private-fixture-after\n")

        git = _Git(self.root, 15)
        with patch("hyperade_git_diff.reader.target_info") as info, \
                patch("hyperade_git_diff.reader.workspace_path") as workspace, patch("os.open") as opened:
            for path in paths:
                self.assertFalse(_safe(git, path), path)
                entry = dict(path=path, diff="", redacted=False)
                _untracked_patch(git, entry, 3, 1024)
                self.assertEqual((entry["redacted"], entry["diff"]), (True, ""), path)
            info.assert_not_called()
            workspace.assert_not_called()
            opened.assert_not_called()

        with patch("os.open", wraps=os.open) as opened:
            summary = self.summary()
            self.assertCountEqual([row["path"] for row in summary["files"]], paths)
            self.assertTrue(all(row["redacted"] and "diff" not in row for row in summary["files"]))
            self.assertNotIn("diff", summary)
            self.assertNotIn("private-fixture", str(summary))
            full = self.diff(include_untracked=True)
            self.assertCountEqual([row["path"] for row in full["files"]], paths)
            self.assertCountEqual([row["path"] for row in full["files"] if row["untracked"]], names)
            self.assertEqual((full["redacted"], full["diff"]), (True, ""))
            self.assertNotIn("private-fixture", str(full))
            for row in full["files"]:
                with self.subTest(path=row["path"]):
                    self.assertEqual((row["redacted"], row["diff"]), (True, ""))
                    direct = self.diff(row["path"])
                    self.assertEqual((direct["redacted"], direct["diff"]), (True, ""))
                    self.assertNotIn("private-fixture", str(direct))
        protected = {self.root / name for name in paths}
        self.assertFalse(protected.intersection(self.root / call.args[0] for call in opened.call_args_list))

    def test_mixed_tracked_stats_and_patches_only_pass_validated_paths(self):
        self.init()
        public = "ordinary file.txt"
        private = ("sub/auth.json", "bridge.json", "state.db.backup")
        for version in ("base", "index", "working"):
            self.write(public, version + "\n")
            for path in private:
                self.write(path, "private-fixture-" + version + "\n")
            if version == "base":
                self.snapshot()
            elif version == "index":
                self.git("add", "--all", "--")

        popen = subprocess.Popen
        calls = []

        def checked(argv, **kwargs):
            self.assertTrue(set(private).isdisjoint(argv))
            for flag in ("--numstat", "--patch"):
                if flag in argv:
                    self.assertEqual(argv[argv.index("--") + 1:], [public])
                    calls.append(flag)
            return popen(argv, **kwargs)

        for scope in ("all", "staged", "unstaged"):
            calls.clear()
            with self.subTest(scope=scope), patch("subprocess.Popen", checked):
                result = self.diff(scope=scope)
                self.assertCountEqual(calls, ["--numstat", "--patch"])
                self.assertTrue(result["redacted"])
                self.assertEqual((result["additions"], result["deletions"]), (1, 1))
                self.assertIn(public, result["diff"])
                self.assertNotIn("private-fixture", str(result))

    def test_numstat_batches_bound_quoted_utf16_and_keep_renames_together(self):
        prefix = "name with spaces " + "\U0001f310" * 60
        entries = {(f"{prefix}new{i}", None): dict(additions=0, deletions=0) for i in range(240)}
        entries["dest", "source"] = dict(additions=0, deletions=0)
        entries[prefix + "new", prefix + "old"] = dict(additions=0, deletions=0)
        batches = []

        def run(*args):
            cmd = subprocess.list2cmdline([*git.command, *args])
            self.assertLess(len(cmd.encode("utf-16-le")) // 2, 32767)
            paths = args[args.index("--") + 1:]
            self.assertTrue(paths)
            if "--find-renames" in args:
                if paths == ("source", "dest"):
                    return 0, b"0\t2\tsource\0" b"1\t0\tdest\0", False
                self.assertEqual(paths, (prefix + "old", prefix + "new"))
                return 0, f"1\t2\t\0{paths[0]}\0{paths[1]}\0".encode(), False
            self.assertIn("--no-renames", args)
            batches.append(paths)
            rows = [f"1\t2\t{path}\0" for path in paths]
            return 0, "".join(rows).encode(), False

        git = SimpleNamespace(command=["git", "-c", "filter.test.clean=" + "x" * 4096], run=run)
        _tracked_stats(git, ("--cached",), entries)
        self.assertGreater(len(batches), 1)
        self.assertTrue(all(row == dict(additions=1, deletions=2) for row in entries.values()))

    def test_similarity_batches_pair_across_quoted_utf16_command_lines(self):
        prefix = "spaces " + "\U0001f310" * 50
        expected = {f"{prefix}new{i:03}": f"{prefix}old{299-i:03}" for i in range(300)}
        batches = []

        def run(*args):
            cmd = subprocess.list2cmdline([*git.command, *args])
            self.assertLess(len(cmd.encode("utf-16-le")) // 2, 32767)
            self.assertIn("--find-renames", args)
            paths = set(args[args.index("--") + 1:])
            self.assertTrue(paths.intersection(expected) and paths.intersection(expected.values()))
            batches.append(paths)
            records = [f":100644 100644 1111 2222 R080\0{old}\0{new}\0"
                       for new, old in expected.items() if {new, old} <= paths]
            return 0, "".join(records).encode(), False

        git = SimpleNamespace(command=["git", "-c", "filter.test.clean=" + "x" * 4096], run=run)
        self.assertEqual(_similar_moves(git, ("--cached",), set(expected), set(expected.values())), expected)
        self.assertGreater(len(batches), 1)

    def test_rename_limit_keeps_filtered_additions_and_deletions_separate(self):
        self.init()
        ordinary = "".join(f"public line {i}\n" for i in range(12))
        private = "".join(f"private-fixture {i}\n" for i in range(12))
        self.write("old.txt", ordinary + "before\n")
        self.write("auth.json", private + "before\n")
        self.snapshot()
        self.git("mv", "--", "old.txt", "new.txt")
        self.git("mv", "--", "auth.json", "bridge.json")
        self.write("new.txt", ordinary + "after\n")
        self.write("bridge.json", private + "after\n")
        self.git("add", "--all", "--")

        # The full candidate set exceeds the limit; filtering the private pair
        # first would let Git turn two independent records into a rename.
        for limit, expected in (("1", {"new.txt": (None, 13, 0), "old.txt": (None, 0, 13)}),
                                ("10", {"new.txt": ("old.txt", 1, 1)})):
            self.git("config", "diff.renameLimit", limit)
            with self.subTest(limit=limit):
                summary = {row["path"]: row["orig_path"] for row in self.summary()["files"] if not row["redacted"]}
                self.assertEqual(summary, {name: stats[0] for name, stats in expected.items()})
                result = self.diff(scope="staged")
                self.assertTrue(result["redacted"])
                self.assertNotIn("private-fixture", str(result))
                public = {row["path"]: row for row in result["files"] if not row["redacted"]}
                self.assertEqual(public.keys(), expected.keys())
                for name, (old, added, deleted) in expected.items():
                    row = public[name]
                    self.assertEqual((row["orig_path"], row["additions"], row["deletions"]), (old, added, deleted))
                    hunk = row["diff"].split("\n@@")[-1].splitlines()[1:]
                    self.assertEqual((sum(s.startswith("+") for s in hunk), sum(s.startswith("-") for s in hunk)),
                                     (added, deleted))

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
        if os.name == "nt":
            self.assertIn("+ok", self.diff("nested\\file.txt")["diff"])
        else:
            self.write(r"nested\file.txt", "literal\n")
            with self.assertRaises(ValueError):
                self.diff(r"nested\file.txt")
            self.assertIn("+ok", self.diff("nested/file.txt")["diff"])
            self.assertNotIn("literal", self.diff()["diff"])

    def _diff_without_prefix_pathspec(self, path, **kwargs):
        run = _Git.run

        def checked(git, *args, **options):
            if "--numstat" in args or "--patch" in args or "--find-renames" in args:
                paths = args[args.index("--") + 1:]
                self.assertTrue(paths)
                self.assertNotIn("cfg", paths)
                self.assertFalse(any(map(is_sensitive_path, paths)))
            return run(git, *args, **options)

        with patch.object(_Git, "run", checked):
            return self.diff(path, **kwargs)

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
                result = self._diff_without_prefix_pathspec(path)
                entry = next(row for row in result["files"] if row["path"] == "cfg")
                self.assertEqual((entry["additions"], entry["deletions"]), (1, 0))
                self.assertEqual((result["additions"], result["deletions"]), (1, 0))
                self.assertEqual(entry["diff"], "diff --git a/cfg b/cfg\nnew file mode 100644\n"
                                                "--- /dev/null\n+++ b/cfg\n@@ -0,0 +1 @@\n+replacement\n")
                self.assertEqual(result["diff"], entry["diff"])
                for excluded in (marker, "cfg/.env", "second line", "cfg/ordinary.txt", "old child"):
                    self.assertNotIn(excluded, result["diff"])

        self.write("cfg", "working\n界")
        staged = self._diff_without_prefix_pathspec("cfg", scope="staged")
        self.assertIn("+replacement", staged["diff"])
        working = self._diff_without_prefix_pathspec("cfg")
        self.assertEqual((working["additions"], working["deletions"]), (2, 0))
        self.assertIn("+working\n+界\n\\ No newline at end of file\n", working["diff"])
        cap = working["diff"].encode().index("界".encode()) + 1
        clipped = self._diff_without_prefix_pathspec("cfg", max_bytes=cap)
        self.assertTrue(clipped["truncated"])
        self.assertEqual(clipped["diff"], working["diff"].encode()[:cap - 1].decode())
        self.assertEqual(clipped["additions"], 2)

        self.write("cfg", b"binary\0bytes")
        self.git("add", "--", "cfg")
        binary = self._diff_without_prefix_pathspec("cfg", scope="staged")
        self.assertEqual((binary["binary"], binary["diff"], binary["additions"]), (True, "", 0))

    def test_file_replaced_by_directory_reads_only_deleted_blob(self):
        self.init()
        self.write("cfg", "old text\nlast line")
        self.snapshot()
        (self.root / "cfg").unlink()
        self.write("cfg/.env", "private-fixture\n")
        self.git("add", "--all", "--")
        for path in ("cfg", None):
            with self.subTest(path=path), patch("os.open", wraps=os.open) as opened:
                result = self._diff_without_prefix_pathspec(path, scope="staged")
                self.assertFalse(any((self.root / call.args[0]).is_relative_to(self.root / "cfg")
                                     for call in opened.call_args_list))
                self.assertEqual((result["additions"], result["deletions"]), (0, 2))
                self.assertEqual(result["diff"], "diff --git a/cfg b/cfg\ndeleted file mode 100644\n"
                                                 "--- a/cfg\n+++ /dev/null\n@@ -1,2 +0,0 @@\n"
                                                 "-old text\n-last line\n\\ No newline at end of file\n")
                self.assertNotIn("private-fixture", str(result))
                self.assertEqual(result["redacted"], path is None)
        with patch("hyperade_git_diff.reader._UNTRACKED_LIMIT", 8):
            capped = self._diff_without_prefix_pathspec("cfg")
        self.assertEqual((capped["truncated"], capped["diff"]), (True, ""))
        self.write("plain/file", "normal directory")
        with self.assertRaises(ValueError):
            self.diff("plain")

    def test_rename_into_same_named_directory_uses_only_the_two_blobs(self):
        self._check_collision_rename("cfg", "cfg/main.txt")

    def test_rename_out_of_directory_with_restricted_sibling_reads_no_children(self):
        self._check_collision_rename("cfg/main.txt", "cfg")

    def _check_collision_rename(self, old, new):
        self.init()
        common = "unchanged line\n" * 8
        self.write(old, common + "-- before\n")
        if new == "cfg":
            self.write("cfg/secrets.json", "private sibling\n")
        self.snapshot()
        self.git("mv", "--", old, "moving")
        if new == "cfg":
            (self.root / "cfg/secrets.json").unlink()
            (self.root / "cfg").rmdir()
        else:
            (self.root / "cfg").mkdir()
        self.git("mv", "--", "moving", new)
        self.git("add", "--all", "--")
        header = f"diff --git a/{old} b/{new}\nrename from {old}\nrename to {new}\n"

        def verify(selected, expected, counts):
            result = self._diff_without_prefix_pathspec(selected)
            row, = (f for f in result["files"] if f["path"] == new)
            self.assertEqual((row["orig_path"], row["redacted"], row["diff"]), (old, False, expected))
            self.assertEqual((row["additions"], row["deletions"]), counts)
            self.assertEqual((result["additions"], result["deletions"]), counts)
            self.assertEqual(result["diff"], expected)
            self.assertEqual(result["redacted"], selected is None and new == "cfg")
            self.assertNotIn("private sibling", str(result))

        for selected in (None, old, new):
            with self.subTest(selected=selected, version="exact"):
                verify(selected, header, (0, 0))
        self.write(new, common + "++ after\n界")
        changed = (header + f"--- a/{old}\n+++ b/{new}\n@@ -6,4 +6,5 @@\n" + " unchanged line\n" * 3
                   + "--- before\n+++ after\n+界\n\\ No newline at end of file\n")
        verify(old, changed, (2, 1))  # Working bytes have no stored blob.
        self.git("add", "--", new)
        for selected in (None, old, new):
            with self.subTest(selected=selected, version="staged edit"):
                verify(selected, changed, (2, 1))
        cap = changed.encode().index("界".encode()) + 1
        clipped = self._diff_without_prefix_pathspec(new, scope="staged", max_bytes=cap)
        self.assertEqual((clipped["truncated"], clipped["diff"]), (True, changed.encode()[:cap - 1].decode()))
        self.assertEqual((clipped["additions"], clipped["deletions"]), (2, 1))
        empty = self._diff_without_prefix_pathspec(old, max_bytes=0)
        self.assertEqual((empty["truncated"], empty["diff"], empty["additions"], empty["deletions"]), (True, "", 2, 1))
        self.git("update-index", "--chmod=+x", "--", new)
        executable = self._diff_without_prefix_pathspec(old, scope="staged")
        modes = "old mode 100644\nnew mode 100755\n"
        self.assertEqual(executable["diff"], changed.replace("rename from", modes + "rename from", 1))
        self.assertEqual((executable["additions"], executable["deletions"]), (2, 1))
        with self.assertRaises(ValueError):
            self.diff("cfg/not-a-child" if new == "cfg" else "cfg/main.txt/not-a-child")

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
        entries = [(f"{n}/" + "界" * 2000, None, "?", "?", None) for n in range(900)]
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
    def test_separator_policy_and_redaction(self):
        for system in ("posix", "nt"):
            with self.subTest(system=system), patch.object(os, "name", system):
                self.assertTrue(is_sensitive_path(r"docs\.env\file"))
                if system == "nt":
                    self.assertEqual(relative_path(r"docs\note"), "docs/note")
                    self.assertFalse(is_sensitive_path(r"docs\note"))
                else:
                    with self.assertRaises(ValueError):
                        relative_path(r"docs\note")
                    self.assertTrue(is_sensitive_path(r"docs\note"))

    def test_sensitive_components(self):
        for name in (".git/config", "nested/.SSH/config", ".gnupg/data", ".env", ".env.local",
                     "secrets.json", "sub/Secrets.JSON", "ext-data/demo/secrets.json", "Secrets.JSON. ",
                     "config/nodes.json", "config/NOTIFY.json", "config/SETUP.json", "nested/.TOKEN-001",
                     f"state_{5}.sqlite-wal", "nested/data.SQLITE3", "State.DB-journal", "AUTH.JSON.bak",
                     "Sub\\Credentials.Json. \\child", *(f".{agent}.json.bak" for agent in ("codex", "claude")),
                     "x.key", "x.pem", "x.token", "x.pfx", "x.db", "x.db-wal", "x.db-shm", "x.lock",
                     "nested\\id_rsa.pub", "id_ed25519_backup", "node_modules/docs", ".scratch/results",
                     "nested/receipts/data"):
            with self.subTest(name=name):
                self.assertTrue(is_sensitive_path(name))
        for name in ("dotenv.txt", "keyboard.py", "docs/ssh.txt", "ordinary.py"):
            self.assertFalse(is_sensitive_path(name))
