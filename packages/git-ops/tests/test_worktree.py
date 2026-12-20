import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from hyperade_git_ops import GitOpError, create_worktree, delete_worktree, list_worktrees, worktree, worktree_path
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

    def test_gone_checkout_unregisters_only_its_own_git_entry(self):
        path = Path(self.create()["path"])
        sibling = Path(self.create("other")["path"])
        shutil.rmtree(path)
        shutil.rmtree(sibling)
        with (patch.object(worktree, "_dirty", side_effect=AssertionError("no checkout")),
              patch.object(worktree, "_force_remove", side_effect=AssertionError("no force"))):
            result = self.remove(force=True)
        self.assertTrue(result["ok"])
        self.assertFalse(result["branch_deleted"])
        self.assertFalse(worktree._baseline(path).exists())
        self.assertTrue(worktree._baseline(sibling).is_file())
        self.assertEqual([r["branch"] for r in list_worktrees(self.repo, self.data)], ["main", "hyperade/other"])
        self.assertEqual(git(self.repo, "branch", "--list", "hyperade/job-1"), "hyperade/job-1")

    def test_baseline_cleanup_failure_after_removal_can_be_retried(self):
        unlink = Path.unlink
        for external in (False, True):
            task = "gone" if external else "normal"
            path = Path(self.create(task)["path"])
            baseline = worktree._baseline(path)
            if external:
                shutil.rmtree(path)

            def busy(file, *args, **kwargs):
                if file == baseline:
                    raise PermissionError("in use")
                return unlink(file, *args, **kwargs)

            with self.subTest(external=external), patch.object(Path, "unlink", busy):
                result = self.remove(task)
            self.assertTrue(result["ok"] and result["baseline_cleanup_pending"])
            self.assertFalse(path.exists())
            self.assertTrue(baseline.is_file())
            self.assertEqual(len(list_worktrees(self.repo, self.data)), 1)
            retried = self.remove(task, delete_branch=True)
            self.assertNotIn("baseline_cleanup_pending", retried)
            self.assertFalse(retried["branch_deleted"])
            self.assertFalse(baseline.exists())
            self.error(403, "unmanaged_worktree", self.remove, task)

    def test_missing_git_pointer_or_replaced_checkout_is_not_a_gone_worktree(self):
        path = Path(self.create()["path"])
        pointer = path / ".git"
        pointer.unlink()
        (path / "tracked").write_bytes(b"keep")
        self.error(403, "unmanaged_worktree", self.remove, force=True)
        self.assertEqual((path / "tracked").read_bytes(), b"keep")
        outside = self.root / "elsewhere"
        path.rename(outside)
        link_directory(path, outside)
        self.error(403, "unsafe_path", self.remove, force=True)
        self.assertTrue(worktree._baseline(path).is_file())
        self.assertEqual((outside / "tracked").read_bytes(), b"keep")

    def test_orphan_cleanup_rejects_invalid_baseline_or_moved_branch(self):
        path = Path(self.create()["path"])
        baseline = worktree._baseline(path)
        git(self.repo, "worktree", "remove", str(path))
        baseline.write_text('{"tracked":"invalid"}')
        self.error(403, "unmanaged_worktree", self.remove, force=True)
        baseline.write_text("{}")
        moved = self.root / "moved"
        git(self.repo, "worktree", "add", str(moved), "hyperade/job-1")
        self.error(403, "unmanaged_worktree", self.remove, force=True, delete_branch=True)
        self.assertTrue(baseline.is_file())
        self.assertTrue((moved / "tracked").exists())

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

    def test_failed_publication_preserves_local_changes_and_branch(self):
        (self.repo / "local").mkdir()
        (self.repo / "local/copy").write_bytes(b"ignored")
        (self.repo / "copy").write_bytes(b"included")
        (self.repo / ".worktreeinclude").write_text("local/copy\ncopy\n")
        for task, name in (("new", "unexpected"), ("edit", "tracked"), ("draft", "local/draft"),
                           ("ignored", "local/copy"), ("removed", "local/copy"), ("staged", "copy")):
            path = worktree_path(self.repo, self.data, task)
            target = path / name

            def fail(staged, final):
                if task == "removed":
                    target.unlink()
                elif task == "staged":
                    git(path, "add", "--", name)
                else:
                    target.write_bytes(b"local edits")
                raise OSError("publication failed")

            with self.subTest(task=task), patch("hyperade_git_ops.worktree.os.replace", fail), \
                    patch("hyperade_git_ops.worktree._force_remove") as force:
                details = self.error(409, "dirty_worktree", self.create, task)
                force.assert_not_called()
                self.assertEqual(details["dirty_paths"], [name])
                self.assertTrue(path.is_dir())
                self.assertEqual(git(self.repo, "rev-parse", "refs/heads/hyperade/" + task),
                                 git(path, "rev-parse", "HEAD"))
                self.assertEqual((path / "copy").read_bytes(), b"included")
                if task == "removed":
                    self.assertFalse(target.exists())
                elif task != "staged":
                    self.assertEqual(target.read_bytes(), b"local edits")
                if task == "draft":
                    self.assertEqual(git(path, "check-ignore", name), name)
                    self.error(403, "unmanaged_worktree", self.remove, task, force=True)
                    self.assertEqual(target.read_bytes(), b"local edits")

    def test_rollback_rechecks_copies_and_preserves_branch_on_cleanup_errors(self):
        (self.repo / ".worktreeinclude").write_text("copy")
        (self.repo / "copy").write_bytes(b"included")
        check, unlink, run = worktree._rollback_paths, Path.unlink, Git.run
        for task in ("changed", "staged", "locked", "remove"):
            path = worktree_path(self.repo, self.data, task)
            copy = path / "copy"

            def verified(*args):
                paths = check(*args)
                self.assertFalse(paths)
                if task == "changed":
                    copy.write_bytes(b"late edit")
                elif task == "staged":
                    git(path, "add", "-f", "--", "copy")
                return paths

            def blocked(file, *args, **kwargs):
                if task == "locked" and file == copy:
                    raise PermissionError("locked")
                return unlink(file, *args, **kwargs)

            def remove(runner, *args, **kwargs):
                if task == "remove" and args[:2] == ("worktree", "remove"):
                    raise GitOpError(409, "git_failed", "cannot remove")
                return run(runner, *args, **kwargs)

            with self.subTest(task=task), patch.object(worktree, "_save_baseline", side_effect=OSError("full")), \
                    patch.object(worktree, "_rollback_paths", verified), patch.object(Path, "unlink", blocked), \
                    patch.object(Git, "run", remove):
                if task in ("changed", "staged"):
                    self.assertEqual(self.error(409, "dirty_worktree", self.create, task)["dirty_paths"], ["copy"])
                    self.assertEqual(copy.read_bytes(), b"late edit" if task == "changed" else b"included")
                    if task == "staged":
                        self.assertEqual(git(path, "show", ":copy"), "included")
                        self.assertEqual(git(path, "status", "--porcelain"), "A  copy")
                else:
                    self.error(500, "git_failed", self.create, task)
                    if task == "locked":
                        self.assertEqual(copy.read_bytes(), b"included")
                self.assertTrue(path.is_dir())
                self.assertEqual(git(self.repo, "rev-parse", "refs/heads/hyperade/" + task),
                                 git(path, "rev-parse", "HEAD"))

    def test_rollback_preserves_ignored_file_created_during_copy_cleanup(self):
        (self.repo / "local").mkdir()
        (self.repo / "local/copy").write_bytes(b"included")
        (self.repo / ".worktreeinclude").write_text("local/copy\n")
        path = worktree_path(self.repo, self.data, "job-1")
        unlink = Path.unlink

        def inject(file, *args, **kwargs):
            unlink(file, *args, **kwargs)
            if file == path / "local/copy":
                (path / "local/draft").write_bytes(b"late edit")

        with patch.object(worktree, "_save_baseline", side_effect=OSError("full")), \
                patch.object(Path, "unlink", inject):
            details = self.error(409, "dirty_worktree", self.create)
        self.assertEqual(details["dirty_paths"], ["local/draft"])
        self.assertFalse((path / "local/copy").exists())
        self.assertEqual((path / "local/draft").read_bytes(), b"late edit")
        self.assertEqual(git(path, "check-ignore", "local/draft"), "local/draft")
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/hyperade/job-1"), git(path, "rev-parse", "HEAD"))

    def test_failed_publication_removes_only_unchanged_copies_without_force(self):
        for name in ("local/copy", "not-ignored/copy"):
            (self.repo / name).parent.mkdir()
            (self.repo / name).write_bytes(b"included")
        (self.repo / ".worktreeinclude").write_text("local/copy\nnot-ignored/copy\n")
        path = worktree_path(self.repo, self.data, "job-1")

        def fail(staged, final):
            for name in ("local/copy", "not-ignored/copy"):
                self.assertEqual((path / name).read_bytes(), b"included")
            raise OSError("full")

        with patch("hyperade_git_ops.worktree.os.replace", fail), \
                patch("hyperade_git_ops.worktree._force_remove") as force:
            self.error(500, "git_failed", self.create)
        force.assert_not_called()
        self.assertFalse(path.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "hyperade/*"), "")

    def test_failed_checkout_or_status_never_discards_unverified_files(self):
        run = Git.run
        for task in ("untracked", "status-before", "status-after", "clean"):
            path = worktree_path(self.repo, self.data, task)

            def fail(runner, *args, **kwargs):
                if args[0] == "read-tree" and task != "status-after":
                    if task == "untracked":
                        (path / "draft").write_bytes(b"keep")
                    raise OSError("checkout failed")
                if args[0] == "status" and task.startswith("status"):
                    if task == "status-after":
                        raise OSError("status unavailable")
                    raise GitOpError(409, "git_failed", "status failed")
                return run(runner, *args, **kwargs)

            with self.subTest(task=task), patch.object(Git, "run", fail), \
                    patch("hyperade_git_ops.worktree.os.replace", side_effect=OSError("full")):
                if task == "untracked":
                    self.assertEqual(self.error(409, "dirty_worktree", self.create, task)["dirty_paths"], ["draft"])
                    self.assertEqual((path / "draft").read_bytes(), b"keep")
                else:
                    self.error(500, "git_failed", self.create, task)
                branch = "hyperade/" + task
                self.assertEqual(path.is_dir(), task != "clean")
                self.assertEqual(bool(git(self.repo, "branch", "--list", branch)), task != "clean")

    def test_failed_read_tree_preserves_staged_modified_and_ignored_files(self):
        run = Git.run
        for task, name in (("added", "draft"), ("staged", "tracked"), ("modified", "tracked"),
                           ("ignored", "local/draft")):
            path = worktree_path(self.repo, self.data, task)
            file = path / name

            def fail(runner, *args, **kwargs):
                if args[0] != "read-tree":
                    return run(runner, *args, **kwargs)
                if task != "added":
                    run(runner, *args, **kwargs)  # Index populated before checkout reported failure.
                file.parent.mkdir(exist_ok=True)
                file.write_bytes(b"local edits")
                if task in ("added", "staged"):
                    git(path, "add", "--", name)
                raise OSError("checkout failed")

            with self.subTest(task=task), patch.object(Git, "run", fail), \
                    patch.object(worktree, "_force_remove") as force:
                self.assertEqual(self.error(409, "dirty_worktree", self.create, task)["dirty_paths"], [name])
                force.assert_not_called()
                self.assertEqual(file.read_bytes(), b"local edits")
                if task in ("added", "staged"):
                    self.assertEqual(git(path, "show", ":" + name), "local edits")
                self.assertEqual(git(self.repo, "rev-parse", "refs/heads/hyperade/" + task),
                                 git(path, "rev-parse", "HEAD"))

    def test_failed_read_tree_preserves_staged_deletion_in_populated_index(self):
        path = worktree_path(self.repo, self.data, "job-1")
        run = Git.run

        def fail(runner, *args, **kwargs):
            result = run(runner, *args, **kwargs)
            if args[0] == "read-tree":
                git(path, "rm", "--", "tracked")
                self.assertEqual(git(path, "status", "--porcelain"), "D  tracked")
                raise OSError("checkout failed")
            return result

        with patch.object(Git, "run", fail), patch.object(worktree, "_force_remove") as force:
            self.assertEqual(self.error(409, "dirty_worktree", self.create)["dirty_paths"], ["tracked"])
        force.assert_not_called()
        self.assertTrue(path.is_dir())
        self.assertFalse((path / "tracked").exists())
        self.assertEqual(git(path, "ls-files"), ".gitignore")
        self.assertEqual(git(path, "diff", "--cached", "--name-status"), "D\ttracked")
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/hyperade/job-1"), git(path, "rev-parse", "HEAD"))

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
