import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hyperade_git_ops import (
    DISCARD_THREAD, GitOpError, Worktrees, abort_merge, commit_changes, create_pr, discard_paths,
    list_checkpoints, merge_worktree, pr_status, push_branch, restore_checkpoint, stage_paths, unstage_paths,
)
from hyperade_git_ops.runner import _DENIED_NAMES, _git_env, run_cli

GIT = shutil.which("git.exe" if os.name == "nt" else "git")


@unittest.skipUnless(GIT, "Git is required for writable actions")
class GitActions(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.remote, self.repo = self.root / "remote.git", self.root / "repo"
        self.git("init", "--bare", "--template=", "-b", "main", str(self.remote), cwd=self.root)
        self.git("clone", "--template=", "--", str(self.remote), str(self.repo), cwd=self.root)
        self.identity(self.repo)
        (self.repo / "file").write_bytes(b"base\n")
        (self.repo / ".gitignore").write_bytes(b"*.ignored\n")
        self.git("add", "--", ".")
        self.git("commit", "-m", "base")

    def git(self, *args, cwd=None):
        return subprocess.run([GIT, "-c", "core.hooksPath=" + os.devnull, *args], cwd=cwd or self.repo,
                              env=_git_env(), timeout=10, shell=False, capture_output=True, check=True).stdout

    def identity(self, cwd):
        self.git("config", "user.name", "Test", cwd=cwd)
        self.git("config", "user.email", "test@example.invalid", cwd=cwd)

    def error(self, code, function, *args, **kwargs):
        with self.assertRaises(GitOpError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_stage_explicit_all_and_unstage_normal(self):
        (self.repo / "-f").write_bytes(b"not a flag")
        (self.repo / "br[ack]").write_bytes(b"not a glob")
        (self.repo / "file").write_bytes(b"changed")
        private = next(name for name in _DENIED_NAMES if name.startswith(".") and name.endswith(".json"))
        (self.repo / private).write_bytes(b"synthetic")
        self.assertEqual(stage_paths(self.repo, ["-f", "br[ack]"])["paths"], ["-f", "br[ack]"])
        self.assertEqual(stage_paths(self.repo, "*"), {"staged": 1, "paths": ["file"]})
        self.assertNotIn(private.encode(), self.git("ls-files"))
        self.assertEqual(unstage_paths(self.repo, ["-f"])["unstaged"], 1)
        self.assertEqual(unstage_paths(self.repo, "*")["unstaged"], 2)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), b"")
        self.assertEqual((self.repo / "-f").read_bytes(), b"not a flag")

    def test_paths_refuse_traversal_and_links_without_partial_staging(self):
        for path in ("../.env", ".env-backup", "C:\\file", ".git/config", "/file", "a\0b", ".ssh/id", "bad\n"):
            for write in (stage_paths, unstage_paths, discard_paths):
                with self.subTest(path=path, operation=write.__name__):
                    self.error("forbidden", write, self.repo, ["file", path])
        link = self.repo / "hardlink"
        os.link(self.repo / "file", link)
        self.error("forbidden", stage_paths, self.repo, ["hardlink"])
        self.error("forbidden", discard_paths, self.repo, ["hardlink"])
        ignored = self.repo / "a.ignored"
        ignored.touch()
        self.error("forbidden", discard_paths, self.repo, ["a.ignored"])
        self.assertTrue(ignored.exists())
        self.assertEqual(self.git("diff", "--cached", "--name-only"), b"")

    def test_stage_lfs_path_rejects_entire_selection_before_index_write(self):
        (self.repo / ".gitattributes").write_bytes(b"*.bin filter=lfs\n")
        self.git("config", "filter.lfs.clean", "this-command-must-not-run")
        self.git("config", "filter.lfs.required", "true")
        (self.repo / "payload.bin").write_bytes(b"raw payload, not a pointer")
        (self.repo / "file").write_bytes(b"safe change")
        index = self.repo / ".git/index"
        before = index.read_bytes()
        for paths in (["file", "payload.bin"], "*"):
            with self.subTest(paths=paths):
                self.assertEqual(self.error("git_filter_unsupported", stage_paths, self.repo, paths).status, 409)
                self.assertEqual(index.read_bytes(), before)
        self.assertEqual(stage_paths(self.repo, ["file"])["staged"], 1)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), b"file\n")

    def test_unborn_unstage_and_discard(self):
        repo = self.root / "unborn"
        self.git("init", "--template=", "-b", "main", str(repo), cwd=self.root)
        (repo / "x").write_bytes(b"new")
        stage_paths(repo, ["x"])
        self.assertEqual(unstage_paths(repo, "*")["paths"], ["x"])
        self.assertEqual(self.git("ls-files", cwd=repo), b"")
        self.assertEqual(discard_paths(repo, ["x"]), {"discarded": ["x"], "pre_discard_seq": None})
        self.assertFalse((repo / "x").exists())

    def test_unborn_unstage_does_not_revert_edits_after_stage(self):
        repo = self.root / "unborn"
        self.git("init", "--template=", "-b", "main", str(repo), cwd=self.root)
        path = repo / "edited"
        path.write_bytes(b"staged copy\n")
        stage_paths(repo, ["edited"])
        path.write_bytes(b"new working copy\n")
        self.assertEqual(unstage_paths(repo, ["edited"])["paths"], ["edited"])
        self.assertEqual(self.git("ls-files", cwd=repo), b"")
        self.assertEqual(path.read_bytes(), b"new working copy\n")

    def test_directories_only_stage_safe_descendants_and_bulk_is_not_input_limited(self):
        folder = self.repo / "folder"
        folder.mkdir()
        for i in range(201):
            (folder / f"file-{i}").touch()
        (folder / ".env-other").write_bytes(b"synthetic")
        self.assertEqual(stage_paths(self.repo, ["folder"])["staged"], 201)
        self.assertNotIn(b".env-other", self.git("ls-files"))
        self.assertEqual(unstage_paths(self.repo, "*")["unstaged"], 201)

    def test_discard_preserves_index_and_checkpoint_is_restorable(self):
        path, untracked = self.repo / "file", self.repo / "new"
        path.write_bytes(b"staged\n")
        stage_paths(self.repo, ["file"])
        path.write_bytes(b"unstaged\n")
        untracked.write_bytes(b"new\n")
        self.error("invalid_request", discard_paths, self.repo, "*")
        with patch("hyperade_git_ops.actions.checkpoint.create_checkpoint",
                   side_effect=GitOpError(504, "git_timeout", "fixture")):
            self.error("git_timeout", discard_paths, self.repo, ["file", "new"])
        self.assertEqual(path.read_bytes(), b"unstaged\n")
        self.assertTrue(untracked.exists())
        index = self.git("write-tree")
        result = discard_paths(self.repo, ["file", "new"])
        seq = result["pre_discard_seq"]
        self.assertEqual(list_checkpoints(self.repo, DISCARD_THREAD)[0]["kind"], "pre_discard")
        self.assertEqual(path.read_bytes(), b"staged\n")
        self.assertFalse(untracked.exists())
        self.assertEqual(self.git("write-tree"), index)
        restore_checkpoint(self.repo, DISCARD_THREAD, seq)
        self.assertEqual(path.read_bytes(), b"unstaged\n")
        self.assertEqual(untracked.read_bytes(), b"new\n")

    def test_discard_lfs_refuses_entire_selection_without_checkpoint(self):
        (self.repo / ".gitattributes").write_bytes(b"*.bin filter=lfs\n")
        payload = self.repo / "payload.bin"
        pointer = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 12\n"
        payload.write_bytes(pointer)
        self.git("add", "--", ".gitattributes", "payload.bin")
        self.git("commit", "-m", "track LFS pointer")
        self.assertEqual(self.git("show", ":payload.bin"), pointer)
        content = b"working LFS content\n"
        payload.write_bytes(content)
        ordinary = self.repo / "file"
        ordinary.write_bytes(b"ordinary edit\n")

        error = self.error("git_filter_unsupported", discard_paths, self.repo, ["file", "payload.bin"])
        self.assertEqual(error.status, 409)
        self.assertEqual(payload.read_bytes(), content)
        self.assertEqual(ordinary.read_bytes(), b"ordinary edit\n")
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/hyperade/checkpoints"), b"")

    def test_commit_message_stdin_and_empty(self):
        self.assertEqual(self.error("nothing_to_commit", commit_changes, self.repo, "test").status, 409)
        self.error("invalid_request", commit_changes, self.repo, "é" * 4097)
        (self.repo / "file").unlink()
        stage_paths(self.repo, ["file"])
        row = commit_changes(self.repo, "-F is text\n\nline two\n# retained\n")
        self.assertEqual(row["branch"], "main")
        self.assertEqual(row["summary"], "-F is text")
        self.assertEqual(row["commit"], self.git("rev-parse", "HEAD").strip().decode())
        self.assertEqual(self.git("log", "-1", "--format=%B"), b"-F is text\n\nline two\n# retained\n\n")

    def test_merge_dirty_clean_conflict_and_abort(self):
        work = self.root / "managed"
        work.mkdir()
        trees = Worktrees(self.repo, work)
        task = Path(trees.create("merge-clean")["path"])
        self.error("forbidden", merge_worktree, self.repo)
        (task / "new").write_bytes(b"task\n")
        stage_paths(task, "*")
        commit_changes(task, "task")
        (self.repo / "dirty").touch()
        self.error("dirty_worktree", merge_worktree, task)
        (self.repo / "dirty").unlink()
        self.error("target_branch_mismatch", merge_worktree, task, "other")
        self.assertTrue(merge_worktree(task)["merged"])
        self.assertEqual(len(self.git("rev-list", "--parents", "-1", "HEAD").split()), 3)
        task = Path(trees.create("merge-conflict")["path"])
        for repo, data in ((self.repo, b"main\n"), (task, b"task\n")):
            (repo / "file").write_bytes(data)
            stage_paths(repo, ["file"])
            commit_changes(repo, "edit")
        before = self.git("rev-parse", "HEAD")
        conflict = self.error("merge_conflict", merge_worktree, task, "main")
        self.assertEqual((conflict.status, conflict.details), (409, {"conflicts": ["file"]}))
        self.assertTrue((self.repo / ".git/MERGE_HEAD").is_file())
        self.assertEqual(abort_merge(task), {"aborted": True})
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual((self.repo / "file").read_bytes(), b"main\n")
        self.error("no_merge_in_progress", abort_merge, task)

    def conflict_setup(self):
        work = self.root / "managed"
        work.mkdir()
        trees = Worktrees(self.repo, work)
        task = Path(trees.create("conflicting")["path"])
        for repo, payload in ((self.repo, b"main\n"), (task, b"task\n")):
            (repo / "file").write_bytes(payload)
            stage_paths(repo, ["file"])
            commit_changes(repo, "edit")
        return trees, task

    def test_abort_from_another_task_or_manual_merge_does_not_clear_main_merge(self):
        trees, task = self.conflict_setup()
        # Use the same tip to verify that OID equality alone conveys no ownership.
        other = Path(trees.create("other-task", "hyperade/conflicting")["path"])
        marker = self.repo / ".git/MERGE_HEAD"
        self.error("merge_conflict", merge_worktree, task)
        original = marker.read_bytes()
        self.assertEqual(self.error("merge_owner_mismatch", abort_merge, other).status, 409)
        self.assertEqual(marker.read_bytes(), original)
        self.git("merge", "--abort")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "--no-ff", "--", "hyperade/conflicting")
        self.assertEqual(marker.read_bytes(), original)
        self.error("merge_owner_mismatch", abort_merge, task)
        self.assertEqual(marker.read_bytes(), original)
        self.assertEqual(abort_merge(self.repo), {"aborted": True})

    def test_commit_finishes_merge_even_when_resolved_index_equals_head(self):
        _, task = self.conflict_setup()
        self.error("merge_conflict", merge_worktree, task)
        self.assertEqual(self.error("merge_conflict", commit_changes, self.repo, "still unresolved").status, 409)
        first, tip = self.git("rev-parse", "HEAD").strip(), self.git("rev-parse", "HEAD", cwd=task).strip()
        self.git("checkout", "--ours", "--", "file")
        stage_paths(self.repo, ["file"])
        self.assertEqual(self.git("diff", "--cached", "--name-only"), b"")
        result = commit_changes(self.repo, "Resolve in favor of main")
        self.assertEqual(self.git("rev-list", "--parents", "-1", "HEAD").split(), [result["commit"].encode(), first, tip])
        self.assertFalse((self.repo / ".git/MERGE_HEAD").exists())

    def test_global_identity_used_read_only_for_commit_and_merge(self):
        home = self.root / "home"
        config = home / "git/config"
        config.parent.mkdir(parents=True)
        settings = b"[user]\n\tname = Global Author\n\temail = global@example.invalid\n"
        config.write_bytes(settings)
        self.git("config", "--unset", "user.name")
        self.git("config", "--unset", "user.email")
        work = self.root / "managed"
        work.mkdir()
        task = Path(Worktrees(self.repo, work).create("global-identity")["path"])
        (task / "new").write_bytes(b"task\n")
        stage_paths(task, ["new"])
        with patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(home)}):
            commit_changes(task, "global author")
            merge_worktree(task)
            identity = b"Global Author|global@example.invalid|Global Author|global@example.invalid\n"
            for cwd in (task, self.repo):
                self.assertEqual(self.git("log", "-1", "--format=%an|%ae|%cn|%ce", cwd=cwd), identity)
            self.assertEqual(config.read_bytes(), settings)
            self.assertEqual(self.git("config", "--local", "--name-only", "--list").count(b"user."), 0)

    def test_push_one_branch_and_never_force(self):
        self.git("branch", "another")
        self.git("config", "remote.origin.mirror", "true")
        self.git("config", "remote.origin.push", "refs/heads/main:refs/heads/redirected")
        for remote in ("--force", "-f", "--force-with-lease", "--delete", "+main:main", ":main", "missing"):
            self.error("invalid_request", push_branch, self.repo, remote=remote)
        self.error("invalid_request", push_branch, self.repo, set_upstream="--force")
        self.assertEqual(push_branch(self.repo), {"remote": "origin", "branch": "main", "pushed": True})
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", cwd=self.remote), b"refs/heads/main\n")
        self.assertEqual(self.git("rev-parse", "@{upstream}"), self.git("rev-parse", "HEAD"))
        self.git("commit", "--allow-empty", "-m", "remote ahead")
        push_branch(self.repo, set_upstream=False)
        self.git("reset", "--hard", "HEAD~")
        self.error("git_failed", push_branch, self.repo, set_upstream=False)
        self.git("checkout", "--detach")
        self.error("detached_head", push_branch, self.repo)

    def test_https_auth_failure_is_actionable_without_returning_stderr(self):
        self.git("remote", "set-url", "origin", "https://github.example.test/owner/repo.git")
        stderr = (b"fatal: could not read Username for 'https://github.example.test': terminal prompts disabled\n"
                  b"diagnostic-private-fixture\n")

        def cli(command, root, env, remaining, **opts):
            if "push" in command:
                self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
                self.assertIn("credential.helper=", command)
                self.assertEqual(command[-1], "refs/heads/main:refs/heads/main")
                command = [sys.executable, "-B", "-c", f"import sys; sys.stderr.buffer.write({stderr!r}); sys.exit(128)"]
            return run_cli(command, root, env, remaining, **opts)

        with patch("hyperade_git_ops.runner.run_cli", side_effect=cli):
            error = self.error("git_auth_required", push_branch, self.repo)
        self.assertEqual(error.status, 401)
        self.assertIn("cannot prompt", str(error))
        self.assertNotIn("diagnostic-private-fixture", str(error) + str(error.details))

    def test_gh_status_and_create_stdin(self):
        real_which = shutil.which
        with patch("hyperade_git_ops.actions.shutil.which",
                   side_effect=lambda name: GIT if name == "gh" else real_which(name)), patch(
                       "hyperade_git_ops.actions.run_cli", return_value=(0, b"token-must-not-leak")) as cli:
            self.assertEqual(pr_status(self.repo), {"available": True, "authenticated": True})
            command, root, env, remaining = cli.call_args.args
            self.assertEqual((command[1:], root),
                             (["auth", "status", "--hostname", "github.com", "--active", "--no-refresh"], self.repo))
            self.assertLessEqual(remaining(), 5)
            self.assertEqual(env["GH_PROMPT_DISABLED"], "1")

            def receipt(args, root, env, remaining, *, stdin):
                self.assertEqual(args[1:], ["pr", "create", "--title", "--flag-like-title", "--body-file", "-",
                                            "--head", "main", "--draft", "--base", "release/next"])
                self.assertEqual(stdin.read(), b"body\nsecond")
                return 0, b"https://github.example.test/owner/project/pull/42\n"

            cli.side_effect = receipt
            self.assertEqual(create_pr(self.repo, title="--flag-like-title", body="body\nsecond", base="release/next"),
                             {"url": "https://github.example.test/owner/project/pull/42", "number": 42})
        with patch("hyperade_git_ops.actions.shutil.which", return_value=None):
            self.assertEqual(pr_status(self.repo)["reason"], "gh_unavailable")
            self.error("gh_unavailable", create_pr, self.repo, title="test", body="")

    def test_gh_auth_status_targets_only_configured_host_and_never_falls_back(self):
        self.git("remote", "set-url", "origin", "git@ghe.example.test:owner/repo.git")
        self.git("remote", "add", "unrelated", "https://unrelated.example.test/owner/repo.git")
        real_which = shutil.which
        with patch("hyperade_git_ops.actions.shutil.which",
                   side_effect=lambda name: GIT if name == "gh" else real_which(name)), patch(
                       "hyperade_git_ops.actions.run_cli", return_value=(1, b"unsupported flag or expired credential")) as cli:
            self.assertFalse(pr_status(self.repo)["authenticated"])
            cli.assert_called_once()
            self.assertEqual(cli.call_args.args[0][1:],
                             ["auth", "status", "--hostname", "ghe.example.test", "--active", "--no-refresh"])
