import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hyperade_git_ops import GitOpError, Worktrees
from hyperade_git_ops.runner import _git_env

GIT = shutil.which("git.exe" if os.name == "nt" else "git")


@unittest.skipUnless(GIT, "Git is required for the real worktree tests")
class WorktreeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo, self.data = self.root / "repo with spaces", self.root / "data"
        self.repo.mkdir()
        self.data.mkdir()
        self.git("init", "--template=", "-b", "main")
        (self.repo / "tracked.txt").write_bytes(b"base\n")
        self.git("add", "--", "tracked.txt")
        self.commit("base")

    def git(self, *args, cwd=None):
        return subprocess.run([GIT, "-c", "core.hooksPath=" + os.devnull, *args], cwd=cwd or self.repo,
                              env=_git_env(), shell=False, timeout=10, check=True, capture_output=True).stdout

    def commit(self, msg, cwd=None):
        return self.git("-c", "user.name=Worktree Test", "-c", "user.email=test@example.invalid", "commit", "-m", msg, cwd=cwd)

    def ops(self, workspace=None):
        return Worktrees(workspace or self.repo, self.data)

    def assert_error(self, status, code, action, *args, **kwargs):
        with self.assertRaises(GitOpError) as ctx:
            action(*args, **kwargs)
        exc = ctx.exception
        self.assertEqual((exc.status, exc.code), (status, code))
        return exc

    def test_create_list_divergence_and_clean_delete(self):
        entry = self.ops().create("clean-1", "main")
        path = Path(entry["path"])
        self.assertEqual((entry["branch"], entry["head"]), ("hyperade/clean-1", self.git("rev-parse", "HEAD").decode().strip()))
        self.assertEqual(path.parent.parent, self.data / "worktrees")
        (self.repo / "main.txt").touch()
        self.git("add", "--", "main.txt")
        self.commit("advance primary")
        (path / "worktree.txt").touch()
        self.git("add", "--", "worktree.txt", cwd=path)
        self.commit("advance worktree", cwd=path)
        main, row = self.ops(path).list()
        self.assertEqual((main["branch"], main["is_hyperade"]), ("main", False))
        self.assertEqual((row["branch"], row["dirty"], row["dirty_count"], row["ahead"], row["behind"]),
                         ("hyperade/clean-1", False, 0, 1, 1))
        self.assertTrue(self.ops(path).delete("clean-1")["removed"])
        self.assertFalse(path.exists())
        self.assertEqual(self.git("branch", "--list", "hyperade/clean-1").strip(), b"hyperade/clean-1")

    def test_dirty_rejected_with_bounded_paths_then_explicit_force_deletes_branch(self):
        row = self.ops().create()
        name, path = row["task_id"], Path(row["path"])
        self.assertRegex(name, r"^[a-z0-9][a-z0-9_-]{0,47}$")
        (path / "tracked.txt").write_text("edited", encoding="utf-8")
        for i in range(53):
            (path / f"new-{i:02}.txt").touch()
        info = self.ops().list()[1]
        self.assertEqual((info["dirty"], info["dirty_count"]), (True, 54))
        error = self.assert_error(409, "dirty_worktree", self.ops().delete, name, delete_branch=True)
        self.assertEqual(error.details["dirty_paths"], ["tracked.txt", *(f"new-{i:02}.txt" for i in range(49))])
        self.assertTrue(path.exists())
        self.assertTrue(self.ops().delete(name, force=True, delete_branch=True)["branch_deleted"])
        self.assertFalse(path.exists())
        self.assertEqual(self.git("branch", "--list", row["branch"]), b"")

    def test_main_outside_root_and_non_managed_branch_are_forbidden(self):
        external = self.root / "external"
        self.git("worktree", "add", "-b", "hyperade/external", "--", str(external))
        managed = self.ops().create("renamed")
        self.git("branch", "-m", "ordinary", cwd=Path(managed["path"]))
        for force in (False, True):
            for name in ("main", "external", "renamed"):
                with self.subTest(force=force, name=name):
                    self.assert_error(403, "forbidden", self.ops().delete, name, force=force, delete_branch=True)
        self.assertTrue(external.is_dir())
        self.assertTrue(Path(managed["path"]).is_dir())
        self.assertTrue((self.repo / "tracked.txt").is_file())

    def test_includes_are_plain_explicit_non_overwriting_and_env_opt_in(self):
        (self.repo / "nested").mkdir()
        for name in ("nested/notes.txt", ".env", ".env.dev", ".envlocal", "fixture.sqlite-wal"):
            (self.repo / name).write_text("local data", encoding="utf-8")
        (self.repo / "tracked.txt").write_text("not committed", encoding="utf-8")
        (self.repo / ".ssh").mkdir()
        (self.repo / ".ssh" / "fixture").write_text("blocked", encoding="utf-8")
        denied = [".git/config", ".ssh/fixture", "fixture.sqlite-wal", "nested/../tracked.txt", "/absolute",
                  "nested", "C:/outside", "nul.txt", "tracked.txt", "nested/*.txt"]
        (self.repo / ".worktreeinclude").write_text("\n".join(["# comment", "", "nested/notes.txt", *denied,
                                                                ".env", ".env.dev", ".envlocal"]), encoding="utf-8")
        row = self.ops().create("include")
        self.assertEqual(row["copied_files"], ["nested/notes.txt"])
        self.assertEqual(row["skipped_files"], denied + [".env", ".env.dev", ".envlocal"])
        self.assertEqual((Path(row["path"]) / "tracked.txt").read_bytes(), b"base\n")
        row = self.ops().create("include-env", allow_env_include=True)
        self.assertEqual(row["copied_files"], ["nested/notes.txt", ".env", ".env.dev", ".envlocal"])
        self.assertEqual(row["skipped_files"], denied)
        self.assertEqual((Path(row["path"]) / ".env.dev").read_text(encoding="utf-8"), "local data")

    def test_edited_ignored_include_is_dirty_even_when_git_status_is_empty(self):
        (self.repo / ".gitignore").write_bytes(b"local.txt\n")
        self.git("add", "--", ".gitignore")
        self.commit("ignore local copy")
        (self.repo / "local.txt").write_bytes(b"original")
        (self.repo / ".worktreeinclude").write_bytes(b"local.txt\n")
        created = self.ops().create("ignored-copy")
        path = Path(created["path"])
        baseline = path.with_name("ignored-copy.includes.json")
        self.assertEqual(created["copied_files"], ["local.txt"])
        self.assertTrue(baseline.is_file())
        self.assertFalse(self.ops().list()[1]["dirty"])

        # Same length: this must be detected by the digest, not just stat size.
        (path / "local.txt").write_bytes(b"modified")
        self.assertEqual(self.git("status", "--porcelain", cwd=path), b"")
        row = self.ops().list()[1]
        self.assertEqual((row["dirty"], row["dirty_count"]), (True, 1))
        error = self.assert_error(409, "dirty_worktree", self.ops().delete, "ignored-copy")
        self.assertEqual(error.details["dirty_paths"], ["local.txt"])
        self.assertEqual((path / "local.txt").read_bytes(), b"modified")
        self.assertTrue(self.ops().delete("ignored-copy", force=True)["removed"])
        self.assertFalse(baseline.exists())

    def test_staged_gitlink_update_and_removal_are_dirty_without_submodule_checkout(self):
        old = self.git("rev-parse", "HEAD").decode().strip()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{old},module")
        self.commit("add gitlink")
        new = self.git("rev-parse", "HEAD").decode().strip()
        path = Path(self.ops().create("gitlinks")["path"])
        self.assertFalse((path / "module" / ".git").exists())
        self.assertFalse(self.ops().list()[1]["dirty"])

        for args in (("--add", "--cacheinfo", f"160000,{new},module"), ("--force-remove", "--", "module")):
            self.git("update-index", *args, cwd=path)
            self.assertEqual(self.git("status", "--porcelain", "--ignore-submodules=all", cwd=path), b"")
            row = self.ops().list()[1]
            self.assertEqual((row["dirty"], row["dirty_count"]), (True, 1))
            error = self.assert_error(409, "dirty_worktree", self.ops().delete, "gitlinks")
            self.assertEqual(error.details["dirty_paths"], ["module"])

        self.git("update-index", "--add", "--cacheinfo", f"160000,{old},module", cwd=path)
        self.assertTrue(self.ops().delete("gitlinks")["removed"])

    def test_linked_include_and_destination_root_are_forbidden(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file.txt").write_text("kept outside", encoding="utf-8")
        link = self.repo / "linked"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                           shell=False, timeout=10, check=True, capture_output=True)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(outside, target_is_directory=True)
            (self.repo / "file-link").symlink_to(outside / "file.txt")
        (self.repo / ".worktreeinclude").write_text("linked/file.txt\nfile-link\n", encoding="utf-8")
        row = self.ops().create("test-links")
        self.assertEqual(row["copied_files"], [])
        self.assertEqual(row["skipped_files"], ["linked/file.txt", "file-link"])
        dest = self.data / "worktrees" / "unsafe"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(dest), str(outside)],
                           shell=False, timeout=10, check=True, capture_output=True)
            self.addCleanup(dest.rmdir)
        else:
            dest.symlink_to(outside, target_is_directory=True)
        self.assert_error(403, "forbidden", Worktrees, self.repo, dest)
        self.assertEqual((outside / "file.txt").read_text(encoding="utf-8"), "kept outside")

    def test_runner_ref_and_config_validation_and_checkout_filters_disabled(self):
        self.assert_error(400, "invalid_request", self.ops().create, "x", "--help")
        self.assert_error(400, "invalid_request", self.ops().create, "../x")
        self.assert_error(400, "invalid_request", self.ops().create, "x", "missing")
        self.assert_error(403, "forbidden", self.ops().git._run, "config", "--global", "user.name", "blocked")
        self.assert_error(403, "forbidden", self.ops().git._run, "config", "--system", "core.hooksPath", "blocked")
        self.assert_error(403, "forbidden", self.ops().git._run, "config", "core.hooksPath", "blocked")
        with patch.dict(os.environ, {"GIT_DIR": "not-the-repo", "GIT_SSH_COMMAND": "unused", "LD_PRELOAD": "unused",
                                     "DYLD_LIBRARY_PATH": "unused"}):
            self.assertFalse(set(_git_env()) & {"GIT_DIR", "GIT_SSH_COMMAND", "LD_PRELOAD", "DYLD_LIBRARY_PATH"})
            self.assertEqual(_git_env()["GIT_CONFIG_GLOBAL"], os.devnull)
        (self.repo / ".gitattributes").write_text("tracked.txt filter=probe\n", encoding="utf-8")
        self.git("add", "--", ".gitattributes")
        self.commit("attributes")
        self.git("config", "filter.probe.required", "true")
        self.git("config", "filter.probe.process", "nonexistent-filter-for-test")
        self.git("config", "filter.probe.smudge", "nonexistent-filter-for-test")
        row = self.ops().create("filters")
        self.assertEqual((Path(row["path"]) / "tracked.txt").read_bytes(), b"base\n")
        self.assertEqual(self.ops().list()[1]["dirty"], False)
        self.assertTrue(self.ops().delete("filters", delete_branch=True)["branch_deleted"])
