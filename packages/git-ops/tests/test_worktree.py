import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from hyperade_git_ops import GitOpError, create_worktree, delete_worktree, list_worktrees, worktree_path
from hyperade_git_ops.runner import Git


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
                           "-c", "user.email=test@example.invalid", *args], cwd=root, env=env,
                          check=True, capture_output=True, text=True, timeout=10).stdout.strip()


def link_directory(link, target):
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


@unittest.skipUnless(shutil.which("git"), "Git required")
class WorktreeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.data = self.root / "repo space", self.root / "data"
        self.repo.mkdir()
        git(self.repo, "init", "--template=", "-b", "main")
        (self.repo / "tracked").write_text("original\n")
        (self.repo / ".gitignore").write_text(".env*\nlocal/\n.worktreeinclude\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "initial")

    def create(self, task="job-1", **options):
        return create_worktree(self.repo, self.data, task, **options)

    def remove(self, task="job-1", **options):
        return delete_worktree(self.repo, self.data, task, **options)

    def error(self, status, code, fn, *args, **kwargs):
        with self.assertRaises(GitOpError) as caught:
            fn(*args, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))
        return caught.exception.details

    def test_create_list_from_linked_workspace_and_delete(self):
        git(self.repo, "tag", "base")
        git(self.repo, "commit", "--allow-empty", "-m", "advance")
        result = self.create(base_ref="base")
        path = Path(result["path"])
        self.assertEqual((path.parents[1], path.name), (self.data / "worktrees", "job-1"))
        self.assertEqual(result["branch"], "hyperade/job-1")
        self.assertEqual(result["head"], git(self.repo, "rev-parse", "base"))
        self.error(409, "worktree_exists", self.create)
        main, task = list_worktrees(path, self.data)
        self.assertFalse(main["is_hyperade"])
        self.assertTrue(task["is_hyperade"])
        self.assertEqual((task["dirty"], task["dirty_count"], task["ahead"], task["behind"]), (False, 0, 0, 1))
        self.assertEqual((task["head"], task["branch"]), (result["head"], result["branch"]))
        deleted = delete_worktree(path, self.data, "job-1", delete_branch=True)
        self.assertTrue(deleted["branch_deleted"])
        self.assertFalse(path.exists())
        self.assertEqual(git(self.repo, "branch", "--list", result["branch"]), "")

    def test_dirty_paths_bounded_and_only_explicit_force_deletes(self):
        path = Path(self.create()["path"])
        (path / "tracked").write_text("new\n")
        git(path, "add", "tracked")
        (path / "two words").write_text("untracked")
        details = self.error(409, "dirty_worktree", self.remove)
        self.assertEqual(details["dirty_paths"], ["tracked", "two words"])
        for index in range(51):
            (path / str(index)).touch()
        self.assertEqual(list_worktrees(self.repo, self.data)[1]["dirty_count"], 53)
        self.assertEqual(len(self.error(409, "dirty_worktree", self.remove)["dirty_paths"]), 50)
        self.error(400, "invalid_request", self.remove, force=1)
        self.assertTrue(path.exists())
        self.assertFalse(self.remove(force=True)["branch_deleted"])
        self.assertFalse(path.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "hyperade/job-1"), "hyperade/job-1")

    def test_staged_gitlink_is_dirty(self):
        path = Path(self.create()["path"])
        git(path, "config", "submodule.vendor.ignore", "all")
        git(path, "update-index", "--add", "--cacheinfo", "160000", git(path, "rev-parse", "HEAD"), "vendor")
        self.assertEqual(self.error(409, "dirty_worktree", self.remove)["dirty_paths"], ["vendor"])
        self.assertTrue(path.exists())

    def test_unmerged_commits_keep_the_branch_even_with_force(self):
        path = Path(self.create()["path"])
        git(path, "commit", "--allow-empty", "-m", "work in progress")
        self.assertEqual(list_worktrees(self.repo, self.data)[1]["ahead"], 1)
        self.assertFalse(self.remove(force=True, delete_branch=True)["branch_deleted"])
        self.assertEqual(git(self.repo, "branch", "--list", "hyperade/job-1"), "hyperade/job-1")

    def test_main_outside_and_wrong_branch_never_removable(self):
        git(self.repo, "branch", "-m", "hyperade/main")
        self.error(403, "unmanaged_worktree", self.remove, "main", force=True)
        outside = self.root / "outside"
        git(self.repo, "worktree", "add", "-b", "hyperade/outside", str(outside))
        self.error(403, "unmanaged_worktree", self.remove, "outside", force=True)
        path = Path(self.create()["path"])
        git(path, "switch", "-c", "someone-else")
        self.error(403, "unmanaged_worktree", self.remove, force=True)
        for tree in (self.repo, outside, path):
            self.assertTrue((tree / "tracked").exists())

    def test_task_and_ref_validation(self):
        for task in ("", "-bad", "a.b", "Mixed", "a/../b", "a" * 49, "a\n"):
            self.error(400, "invalid_task_id", self.create, task)
        for ref in ("--force", "a..b", "HEAD:tracked", "", "-f"):
            self.error(400, "invalid_request", self.create, base_ref=ref)
        self.error(400, "invalid_base_ref", self.create, base_ref="missing")
        self.assertFalse(self.data.exists())

    def test_force_still_checks_the_git_pointer_and_external_baseline(self):
        path = Path(self.create()["path"])
        pointer = path / ".git"
        # Git marks this file hidden on Windows; open the existing file in place.
        def set_pointer(data):
            with pointer.open("r+b") as stream:
                stream.write(data)
                stream.truncate()

        original = pointer.read_bytes()
        set_pointer(f"gitdir: {(self.repo / '.git').as_posix()}\n".encode())
        self.error(403, "unmanaged_worktree", self.remove, force=True)
        set_pointer(original)
        path.with_name(".job-1.json").unlink()
        self.error(403, "unmanaged_worktree", self.remove, force=True)
        self.assertTrue((path / "tracked").is_file())

    def test_includes_never_copy_private_directory_or_secret_files(self):
        denied = [".hyperade-private/automations-secrets.json", "local/.HyperADE-Private/config",
                  "local/Automations-Secrets.JSON", "STT.json", "bridge.json", "local/TRACKER.JSON",
                  "local/nested/Channels.json"]
        for name in [*denied, "local/ok"]:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
        (self.repo / ".worktreeinclude").write_text("\n".join([*denied, "local/ok"]))
        result = self.create(allow_env_include=True)
        self.assertEqual(result["skipped_files"], denied)
        self.assertEqual(result["copied_files"], ["local/ok"])
        for name in denied:
            self.assertFalse((Path(result["path"]) / name).exists(), name)

    def test_includes_and_ignored_edit_or_deletion(self):
        local = self.repo / "local"
        local.mkdir()
        (local / "app.ini").write_bytes(b"local settings")
        (self.repo / ".env.dev").write_bytes(b"private")
        (self.repo / ".ssh").mkdir()
        (self.repo / ".ssh" / "sample").touch()
        (self.repo / "cache.sqlite-wal").touch()
        (self.root / "outside").touch()
        (self.repo / "alias").hardlink_to(local / "app.ini")
        (local / "ok").write_bytes(b"ok")
        link_directory(self.repo / "linked", local)
        denied = [".git/config", ".ssh/sample", "cache.sqlite-wal", "../outside", str(self.root / "outside"),
                  r"C:\outside", "local/../tracked", "tracked", "alias", "local/app.ini", "linked/ok", "local"]
        names = ["# plain files only", "", "local/ok", ".env.dev", *denied]
        (self.repo / ".worktreeinclude").write_text("\n".join(names), encoding="utf-8")
        first = self.create()
        self.assertEqual(first["copied_files"], ["local/ok"])
        self.assertEqual(first["skipped_files"], [".env.dev", *denied])
        path = Path(first["path"])
        self.assertFalse((path / ".env.dev").exists())
        self.assertEqual((path / "local" / "ok").read_bytes(), b"ok")
        self.assertEqual(git(path, "status", "--porcelain"), "")
        self.remove(delete_branch=True)
        result = self.create(allow_env_include=True)
        self.assertEqual(result["copied_files"], ["local/ok", ".env.dev"])
        self.assertEqual(result["skipped_files"], denied)
        (path / ".env.dev").write_bytes(b"changed")
        (path / "local" / "ok").unlink()
        self.assertEqual(git(path, "status", "--porcelain"), "")
        self.assertEqual(list_worktrees(self.repo, self.data)[1]["dirty_count"], 2)
        self.assertEqual(self.error(409, "dirty_worktree", self.remove)["dirty_paths"], [".env.dev", "local/ok"])
        self.remove(force=True)

    def test_junction_or_symlink_under_data_dir_is_not_followed(self):
        self.data.mkdir()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        link_directory(self.data / "worktrees", elsewhere)
        self.error(403, "unsafe_path", self.create)
        self.assertFalse(list(elsewhere.iterdir()))

    def test_private_home_and_redirected_common_dir_block_writes(self):
        home = self.root / "profile"
        home.mkdir()
        source = self.root / "linked"
        git(self.repo, "worktree", "add", "--detach", str(source))
        # The source is outside the simulated home, but Git writes to the shared repo.
        agent = "codex"
        link_directory(home / f".{agent}", self.repo)
        with patch.object(Path, "home", return_value=home):
            self.error(403, "unsafe_path", create_worktree, source, self.data, "test")
        self.assertFalse(self.data.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "hyperade/*"), "")

    def test_private_destination_and_its_alias_block_add_and_force_remove(self):
        home = self.root / "profile"
        home.mkdir()
        agent = "claude"
        private = home / f".{agent}"
        with patch.object(Path, "home", return_value=home):
            self.error(403, "unsafe_path", create_worktree, self.repo, private / "node", "test")
        self.assertFalse(private.exists())
        path = Path(self.create()["path"])
        link_directory(private, self.data)
        with patch.object(Path, "home", return_value=home):
            self.error(403, "unsafe_path", self.create, "another")
            self.error(403, "unsafe_path", self.remove, force=True, delete_branch=True)
        self.assertTrue(path.is_dir())
        branches = git(self.repo, "branch", "--format=%(refname:short)", "--list", "hyperade/*")
        self.assertEqual(branches, "hyperade/job-1")

    def test_cli_identity_names_never_enter_or_pass_the_baseline(self):
        names = [f".{agent}.json" for agent in ("claude", "codex")]
        names += [f"nested/.{agent}/{key}" for agent, key in (("claude", ".credentials.json"), ("codex", "auth.json"))]
        names += [".CREDENTIALS.JSON", "local/oauth_creds.json"]
        (self.repo / ".worktreeinclude").write_text("\n".join(names))
        result = self.create(allow_env_include=True)
        self.assertEqual((result["copied_files"], result["skipped_files"]), ([], names))
        baseline = Path(result["path"]).with_name(".job-1.json")
        self.assertEqual(json.loads(baseline.read_bytes()), {})
        for name in names:
            with self.subTest(name=name):
                baseline.write_text(json.dumps({name: "0" * 64}))
                self.error(403, "unmanaged_worktree", self.remove, force=True)

    def test_new_ignored_include_is_dirty_only_after_it_appears(self):
        name = "local/later.ini"
        (self.repo / ".worktreeinclude").write_text(name)
        created = self.create()
        path = Path(created["path"])
        self.assertEqual((created["copied_files"], created["skipped_files"]), ([], [name]))
        self.assertEqual(json.loads(path.with_name(".job-1.json").read_bytes()), {name: None})
        self.assertFalse(list_worktrees(self.repo, self.data)[1]["dirty"])
        (path / "local").mkdir()
        (path / name).touch()
        self.assertEqual(git(path, "status", "--porcelain"), "")
        self.assertEqual(list_worktrees(self.repo, self.data)[1]["dirty_count"], 1)
        self.assertEqual(self.error(409, "dirty_worktree", self.remove)["dirty_paths"], [name])
        self.remove(force=True)

    def test_failed_atomic_publication_rolls_back_even_from_unmerged_base(self):
        git(self.repo, "switch", "-c", "future")
        git(self.repo, "commit", "--allow-empty", "-m", "not merged")
        git(self.repo, "switch", "main")
        path = worktree_path(self.repo, self.data, "job-1")

        def fail(staged, final):
            self.assertEqual(Path(staged).parent, path.parent)
            self.assertEqual(json.loads(Path(staged).read_bytes()), {})
            self.assertFalse(final.exists())
            self.assertTrue((path / "tracked").exists())
            raise OSError("publication failed")

        with patch("hyperade_git_ops.worktree.os.replace", side_effect=fail):
            self.error(500, "git_failed", self.create, base_ref="future")
        self.assertFalse(list(path.parent.iterdir()))
        self.assertEqual(git(self.repo, "branch", "--list", "hyperade/*"), "")
        self.assertEqual(len(list_worktrees(self.repo, self.data)), 1)
        self.assertEqual(self.create()["path"], str(path))

    def test_broken_baseline_or_index_is_local_to_one_listing_entry(self):
        broken = Path(self.create("bad")["path"])
        self.create("good")
        baseline = broken.with_name(".bad.json")

        def check_listing():
            rows = {r["branch"]: r for r in list_worktrees(self.repo, self.data)}
            bad, good = rows["hyperade/bad"], rows["hyperade/good"]
            self.assertEqual((bad["is_hyperade"], bad["dirty"], bad["dirty_count"]), (False, None, None))
            self.assertEqual((good["is_hyperade"], good["dirty"], good["dirty_count"]), (True, False, 0))

        for invalid in ("{", '["invalid"]', '{"tracked":"invalid"}', "[" * 2000):
            baseline.write_text(invalid)
            check_listing()
            self.error(403, "unmanaged_worktree", self.remove, "bad", force=True)
        baseline.write_text("{}")
        index = Path(git(broken, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        self.assertTrue(index.is_relative_to(self.repo / ".git"))
        index.write_bytes(b"invalid index")
        check_listing()
        self.error(409, "git_failed", self.remove, "bad", force=True)
        self.assertTrue(broken.is_dir())

    def test_conditional_filters_are_disabled_before_checkout_and_during_remove(self):
        (self.repo / ".gitattributes").write_text("tracked filter=task\n")
        git(self.repo, "add", ".gitattributes")
        git(self.repo, "commit", "-m", "conditional attributes")
        config = self.root / "task.conf"
        config.write_text('[filter "task"]\nsmudge = echo replaced\nclean = exit 1\nrequired = true\n')
        git(self.repo, "config", "includeIf.onbranch:hyperade/**.path", config.as_posix())
        path = Path(self.create()["path"])
        self.assertEqual(git(path, "config", "--get", "filter.task.smudge"), "echo replaced")
        self.assertEqual((path / "tracked").read_text(), "original\n")
        os.utime(path / "tracked", (1, 1))  # Force Git to examine the file again.
        self.remove()

    def test_hook_and_required_filter_do_not_execute(self):
        (self.repo / ".gitattributes").write_text("tracked filter=fixture\n")
        git(self.repo, "add", ".gitattributes")
        git(self.repo, "commit", "-m", "attributes")
        hooks = self.root / "custom"
        hooks.mkdir()
        hook = hooks / "post-checkout"
        hook.write_bytes(b"#!/bin/sh\necho ran > hook-ran\n")
        hook.chmod(0o755)
        git(self.repo, "config", "core.hooksPath", str(hooks))
        for key in ("process", "clean", "smudge"):
            git(self.repo, "config", "filter.fixture." + key, "echo ran > filter-ran")
        git(self.repo, "config", "filter.fixture.required", "true")
        path = Path(self.create()["path"])
        self.assertEqual((path / "tracked").read_text(), "original\n")
        self.assertFalse((path / "hook-ran").exists())
        self.assertFalse((path / "filter-ran").exists())
        self.remove()

    def test_runner_rejects_unsafe_commands_and_bounds_output(self):
        with patch.dict(os.environ, GIT_DIR=str(self.root), GIT_SSH_COMMAND="ignored", DYLD_TEST="ignored"):
            runner = Git(self.repo)
        self.assertFalse({"GIT_DIR", "GIT_SSH_COMMAND", "DYLD_TEST"} & runner.env.keys())
        for args in (("worktree", "remove", "--force", "."), ("worktree", "remove", "--for", "."),
                     ("worktree", "add", "-f", "dest"),
                     ("branch", "-D", "topic"), ("config", "--global", "key", "value"),
                     ("status", "--force-with-lease"), ("status", ".git/hooks/test"), ("status", "~/.gitconfig")):
            self.error(403, "unsafe_git_command", runner.run, *args)
        with patch("hyperade_git_ops.runner._LIMIT", 8):
            self.error(413, "git_output_limit", runner.run, "rev-parse", "HEAD")
        self.error(504, "git_timeout", Git, self.repo, timeout=0)


if __name__ == "__main__":
    unittest.main()
