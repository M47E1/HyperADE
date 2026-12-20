from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from hyperade_git_ops import (GitOpError, create_worktree, delete_worktree, list_worktrees, prune_merged_worktrees,
                              worktree, worktree_path, worktree_runtime_env)
from hyperade_git_ops.actions import _check_source_worktree
from hyperade_git_ops.runner import Git

RUNTIME = json.loads((Path(__file__).resolve().parents[2] / "protocol/fixtures/worktree_runtime.json").read_bytes())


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

    def dependency(self):
        sentinel = self.repo / "node_modules/pkg/index.js"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"keep dependency")
        (self.repo / ".worktreeinclude").write_text("@link node_modules\n")
        return sentinel

    def test_golden_links_are_anchored_and_never_overwrite_checkout(self):
        allowed = RUNTIME["link_vectors"]["allowed"]
        denied = RUNTIME["link_vectors"]["rejected"] + [
            "missing", "escape", "escape/child", "tracked", "file", "pkg/key.pem", "id_rsa",
            "C:/absolute", "pkg//dep", "pkg/./dep", "pkg/dep.", "pkg/dep ", "pkg/\tdep", ".env.local",
        ]
        self.assertTrue({".git", ".ssh", ".claude", ".codex", "state_5.sqlite", "../outside"} <= set(denied))
        self.assertTrue(all(map(worktree._link_allowed, allowed)))
        self.assertFalse(any(map(worktree._link_allowed, RUNTIME["link_vectors"]["rejected"])))
        for name in [*allowed, ".ssh", "pkg/key.pem", "id_rsa", ".env.local"]:
            (self.repo / name).mkdir(parents=True)
        outside = self.root / "outside"
        (outside / "child").mkdir(parents=True)
        link_directory(self.repo / "escape", outside)
        (self.repo / "tracked").unlink()
        (self.repo / "tracked").mkdir()
        (self.repo / "file").touch()
        (self.repo / ".worktreeinclude").write_text("\n".join("@link " + n for n in allowed + denied))
        result = self.create(allow_env_include=True)
        self.assertEqual(result["linked_dirs"], allowed)
        self.assertEqual(result["skipped_links"], denied)
        self.assertEqual((result["copied_files"], result["skipped_files"]), ([], []))
        path = Path(result["path"])
        for name in allowed:
            self.assertTrue((path / name).samefile(self.repo / name))
        self.assertEqual((path / "tracked").read_text(), "original\n")
        self.assertFalse((path / "escape").exists())
        self.assertFalse((path / ".ssh").exists())
        self.remove()

    def test_links_unbound_before_normal_force_and_rollback_removal(self):
        sentinel = self.dependency()
        run = Git._write
        removals = []

        def checked(git, args, *rest, **kwargs):
            if args[:2] == ("worktree", "remove"):
                removals.append(args)
                with self.assertRaises(FileNotFoundError):
                    (Path(args[-1]) / "node_modules").lstat()
            return run(git, args, *rest, **kwargs)

        with patch.object(Git, "_write", checked):
            for task in ("normal", "force", "rollback"):
                path = worktree_path(self.repo, self.data, task)
                linked = path / "node_modules/pkg/index.js"
                if task == "rollback":
                    def fail(*_):
                        self.assertTrue(linked.samefile(sentinel))
                        raise OSError("publication failed")

                    with patch.object(worktree, "_save_baseline", fail):
                        self.error(500, "git_failed", self.create, task)
                else:
                    self.create(task)
                    self.assertEqual(linked.read_bytes(), b"keep dependency")
                    self.assertTrue(linked.samefile(sentinel))
                    row = list_worktrees(self.repo, self.data)[1]
                    self.assertEqual((row["dirty"], row["linked_dirs"]), (False, ["node_modules"]))
                    if task == "force":
                        (path / "tracked").write_bytes(b"dirty")
                        self.error(409, "dirty_worktree", self.remove, task)
                        self.assertTrue(linked.samefile(sentinel))
                    self.remove(task, force=task == "force")
                self.assertFalse(path.exists())
                self.assertEqual(sentinel.read_bytes(), b"keep dependency")
        self.assertEqual(len(removals), 3)

    def test_refused_removal_restores_links_for_delete_force_and_prune(self):
        sentinel = self.dependency()
        names = ["node_modules", "nested/cache"]
        (self.repo / names[1]).mkdir(parents=True)
        (self.repo / ".worktreeinclude").write_text("@link node_modules\n@link nested/cache\n")
        path = Path(self.create()["path"])
        baseline = worktree._baseline(path).read_bytes()
        write = Git._write
        attempts = []
        refusal = GitOpError(409, "git_failed", "Git refused removal")

        def refuse(runner, args, *rest, **kwargs):
            if args[:2] != ("worktree", "remove"):
                return write(runner, args, *rest, **kwargs)
            attempts.append("--force" in args)
            for name in names:
                with self.assertRaises(FileNotFoundError):
                    (path / name).lstat()
            raise refusal

        with patch.object(Git, "_write", refuse):
            for action in ("delete", "force", "prune"):
                if action == "prune":
                    result = prune_merged_worktrees(self.repo, self.data)
                    self.assertEqual(result["pruned"], [])
                    self.assertEqual([r["reason"] for r in result["skipped"]], ["git_failed"])
                else:
                    with self.assertRaises(GitOpError) as caught:
                        self.remove(force=action == "force")
                    self.assertIs(caught.exception, refusal)
                self.assertEqual(worktree._baseline(path).read_bytes(), baseline)
                for name in names:
                    self.assertTrue((path / name).samefile(self.repo / name))
                self.assertIs(list_worktrees(self.repo, self.data)[1]["dirty"], False)
                self.assertEqual(sentinel.read_bytes(), b"keep dependency")
        self.assertEqual(attempts, [False, True, False])
        self.remove()

    def test_ignored_link_uses_primary_even_from_a_linked_checkout(self):
        source = Path(self.create("source")["path"])
        for root in (self.repo, source):
            (root / "local").mkdir()
        (source / ".worktreeinclude").write_text("@link local\n")
        task = Path(create_worktree(source, self.data, "linked")["path"])
        self.assertTrue((task / "local").samefile(self.repo / "local"))
        row = next(r for r in list_worktrees(source, self.data) if r["task_id"] == "linked")
        self.assertIs(row["dirty"], False)
        worktree._unlink_registered_links(task, ["local"])
        link_directory(task / "local", source / "local")
        self.assertEqual(self.error(409, "dirty_worktree", self.remove, "linked")["dirty_paths"], ["local"])
        self.remove("linked", force=True)
        self.assertTrue((source / "local").exists())

    def test_force_preflights_all_links_before_detaching_any(self):
        sentinel = self.dependency()
        (self.repo / ".venv").mkdir()
        (self.repo / ".worktreeinclude").write_text("@link node_modules\n@link .venv\n")
        path = Path(self.create()["path"])
        worktree._unlink_registered_links(path, [".venv"])
        (path / ".venv").mkdir()
        (path / ".venv/keep").touch()
        self.error(409, "dirty_worktree", self.remove, force=True)
        self.assertTrue((path / "node_modules/pkg/index.js").samefile(sentinel))
        self.assertTrue((path / ".venv/keep").is_file())

    def test_locked_worktree_keeps_links_on_delete_and_prune(self):
        sentinel = self.dependency()
        path = Path(self.create()["path"])
        git(self.repo, "worktree", "lock", "--reason", "in use", str(path))
        self.assertTrue(list_worktrees(self.repo, self.data)[1]["locked"])
        for force in (False, True):
            self.error(409, "worktree_locked", self.remove, force=force)
            self.assertTrue((path / "node_modules/pkg/index.js").samefile(sentinel))
        result = prune_merged_worktrees(self.repo, self.data)
        self.assertEqual(result["pruned"], [])
        self.assertEqual(result["skipped"], [dict(task_id="job-1", branch="hyperade/job-1", reason="locked_worktree")])
        self.assertTrue((path / "node_modules/pkg/index.js").samefile(sentinel))
        git(self.repo, "worktree", "unlock", str(path))
        self.remove()

    def test_link_supersedes_overlapping_copies_before_merge_and_prune(self):
        (self.repo / "local").mkdir()
        (self.repo / "local/exists.ini").write_bytes(b"shared")
        names = ["local", "local/later.ini", "local/exists.ini"]
        (self.repo / ".worktreeinclude").write_text("\n".join([*names, "@link local"]))
        task = self.create()
        path = Path(task["path"])
        self.assertEqual((task["linked_dirs"], task["skipped_files"]), (["local"], names))
        self.assertEqual(json.loads(worktree._baseline(path).read_bytes())["files"], {})
        self.assertIs(list_worktrees(self.repo, self.data)[1]["dirty"], False)
        _check_source_worktree(Git(self.repo), task["branch"], self.data)
        result = prune_merged_worktrees(self.repo, self.data)
        self.assertEqual([r["task_id"] for r in result["pruned"]], ["job-1"])
        self.assertEqual((self.repo / "local/exists.ini").read_bytes(), b"shared")

    def test_link_drift_is_dirty_and_force_cannot_erase_a_replacement(self):
        sentinel = self.dependency()
        path = Path(self.create()["path"])
        entry = path / "node_modules"
        other = self.root / "other"
        other.mkdir()
        (other / "keep").touch()
        for kind in ("missing", "redirect", "file", "directory"):
            if kind in ("missing", "file"):
                worktree._unlink_registered_links(path, ["node_modules"])
            if kind == "redirect":
                link_directory(entry, other)
            elif kind == "file":
                entry.write_bytes(b"keep")
            elif kind == "directory":
                entry.unlink()
                entry.mkdir()
                (entry / "keep").touch()
            with self.subTest(kind=kind):
                self.assertIs(list_worktrees(self.repo, self.data)[1]["dirty"], True)
                self.assertIn("node_modules", self.error(409, "dirty_worktree", self.remove)["dirty_paths"])
                if kind in ("file", "directory"):
                    with self.assertRaises(GitOpError):
                        self.remove(force=True)
                    self.assertTrue(entry.exists())
        self.assertTrue((entry / "keep").exists())
        self.assertTrue((other / "keep").exists())
        self.assertEqual(sentinel.read_bytes(), b"keep dependency")

    def test_unlink_rejects_indirect_parent_and_verifies_disappearance(self):
        self.dependency()
        dest = Path(self.create()["path"])
        link_directory(dest / "alias", self.repo)
        for name in ("alias/node_modules", "../other", ".git"):
            with self.assertRaises(GitOpError):
                worktree._unlink_registered_links(dest, [name])
        with patch.object(os, "rmdir" if os.name == "nt" else "unlink"), self.assertRaises(GitOpError):
            worktree._unlink_registered_links(dest, ["node_modules"])
        self.assertTrue((dest / "node_modules").samefile(self.repo / "node_modules"))

    def test_golden_slots_env_and_flat_baseline(self):
        self.assertEqual(worktree_runtime_env(self.repo, self.data), ())
        for vector in RUNTIME["slot_vectors"]:
            slot, port = vector["slot_id"], vector["port_base"]
            task = f"job-{slot}"
            result = self.create(task, slot_id=slot)
            path = Path(result["path"])
            row = list_worktrees(self.repo, self.data)[1]
            for item in (result, row):
                self.assertEqual((item["slot_id"], item["port_base"]), (slot, port))
            expected = tuple(zip(RUNTIME["env_vars"], (task, str(slot), str(port))))
            self.assertEqual(worktree_runtime_env(path, self.data), expected)
            self.assertEqual(worktree_runtime_env(path / "pkg", self.data), ())
            self.assertEqual(worktree_runtime_env(path, self.root), ())
            worktree._baseline(path).write_text('{"files":null}')
            self.assertEqual(worktree_runtime_env(path, self.data), ())
            row = list_worktrees(self.repo, self.data)[1]
            self.assertEqual((row["slot_id"], row["port_base"], row["linked_dirs"]), (None, None, []))
            self.remove(task)
        for slot in (0, 65, True, "1"):
            self.error(400, "invalid_request", self.create, slot_id=slot)

    def test_v1_slot_id_filename_does_not_reserve_a_slot(self):
        for digest in (None, sha256(b"legacy").hexdigest()):
            if digest:
                (self.repo / "slot_id").write_bytes(b"legacy")
                git(self.repo, "add", "slot_id")
                git(self.repo, "commit", "-m", "track legacy file")
            path = Path(self.create("legacy")["path"])
            files = {"slot_id": digest}
            worktree._baseline(path).write_text(json.dumps(files))
            self.assertEqual(worktree._load_baseline(path), dict(version=1, files=files, linked_dirs=[], slot_id=None))
            row = list_worktrees(self.repo, self.data)[1]
            self.assertEqual((row["is_hyperade"], row["dirty"], row["slot_id"]), (True, False, None))
            self.assertEqual(self.create("fresh")["slot_id"], 1)
            self.remove("fresh", delete_branch=True)
            self.remove("legacy", delete_branch=True)
            self.assertFalse(path.exists())

    def test_slots_are_global_parallel_reusable_and_bounded(self):
        other = self.root / "other"
        git(self.repo, "clone", "--local", ".", str(other))
        with ThreadPoolExecutor(2) as pool:
            tasks = list(pool.map(lambda repo: create_worktree(repo, self.data, "parallel"), (self.repo, other)))
        self.assertEqual({t["slot_id"] for t in tasks}, {1, 2})
        self.assertEqual({t["port_base"] for t in tasks}, {19010, 19020})
        first = next(t for t in tasks if t["slot_id"] == 1)
        delete_worktree(first["path"], self.data, "parallel")
        path = Path(self.create("reuse")["path"])
        self.assertEqual(worktree_runtime_env(path, self.data)[1][1], "1")
        for slot in range(3, 65):
            worktree._baseline(path.parent / f"busy-{slot}").write_text(json.dumps(
                dict(version=2, files={}, linked_dirs=[], slot_id=slot)))
        self.error(409, "worktree_slots_exhausted", self.create, "full")
        self.assertFalse(worktree_path(self.repo, self.data, "full").exists())

    def test_slot_scan_refuses_unverifiable_assignments(self):
        path = Path(self.create("busy")["path"])
        baseline = worktree._baseline(path)
        root = path.parent.parent
        baseline.write_text("{")
        self.error(409, "worktree_slot_unavailable", self.create, "new")
        self.assertFalse((path.parent / "new").exists())
        v2 = dict(version=2, files={}, linked_dirs=[], slot_id=1)
        for invalid in ([], {"file": "bad"}, {"files": {}}, {"slot_id": 99},
                        dict(v2, slot_id=99), dict(v2, slot_id=True), dict(v2, version=3),
                        dict(v2, version=2.0), dict(v2, extra=None), dict(v2, linked_dirs=["../outside"]),
                        dict(version=2, files={}, slot_id=1), dict(files={}, linked_dirs=[], slot_id=1)):
            baseline.write_text(json.dumps(invalid))
            self.error(409, "worktree_slot_unavailable", worktree._allocate_slot, root, 1)
        baseline.write_text('{"version":null,"files":null,"linked_dirs":null,"slot_id":null}')
        self.assertEqual(worktree._allocate_slot(root, None), 1)
        with patch.object(worktree, "_read_file", side_effect=PermissionError):
            self.error(409, "worktree_slot_unavailable", worktree._allocate_slot, root, None)
        with patch.object(worktree, "_read_file", side_effect=FileNotFoundError):
            self.error(409, "worktree_slot_unavailable", worktree._allocate_slot, root, None)
            git(self.repo, "worktree", "remove", str(path))
            self.assertEqual(worktree._allocate_slot(root, None), 1)

    def test_live_checkout_without_baseline_blocks_slot_reuse(self):
        path = Path(self.create("busy")["path"])
        worktree._baseline(path).unlink()
        self.error(409, "worktree_slot_unavailable", self.create, "new")
        self.assertFalse((path.parent / "new").exists())
        git(self.repo, "worktree", "remove", str(path))
        self.assertEqual(self.create("new")["slot_id"], 1)

    def test_prune_only_clean_merged_and_release_slot(self):
        sentinel = self.dependency()
        a, b, c = [Path(self.create(task)["path"]) for task in "abc"]
        git(b, "commit", "--allow-empty", "-m", "not merged")
        (c / "draft").touch()
        for ref in ("--help", "unknown", "HEAD:tracked"):
            with self.assertRaises(GitOpError):
                prune_merged_worktrees(self.repo, self.data, target_ref=ref)
        result = prune_merged_worktrees(self.repo, self.data)
        self.assertEqual(result["target_ref"], "HEAD")
        self.assertEqual([r["task_id"] for r in result["pruned"]], ["a"])
        self.assertEqual({r["task_id"]: r["reason"] for r in result["skipped"]},
                         {"b": "unmerged_branch", "c": "dirty_worktree"})
        self.assertFalse(a.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "hyperade/a"), "")
        self.assertTrue((c / "draft").is_file())
        for path in (b, c):
            self.assertTrue((path / "node_modules/pkg/index.js").samefile(sentinel))
        self.assertEqual(sentinel.read_bytes(), b"keep dependency")
        self.assertEqual(self.create("reuse")["slot_id"], 1)

    def test_prune_reports_unreadable_and_keeps_ref_when_branch_d_refuses(self):
        unreadable = Path(self.create("bad")["path"])
        task = Path(self.create("topic")["path"])
        worktree._baseline(unreadable).write_text("{")
        git(task, "commit", "--allow-empty", "-m", "ahead of main")
        result = prune_merged_worktrees(self.repo, self.data, target_ref="hyperade/topic")
        self.assertEqual(result["pruned"], [])
        self.assertEqual({r["task_id"]: r["reason"] for r in result["skipped"]},
                         {"bad": "unreadable", "topic": "branch_not_deleted"})
        self.assertTrue(unreadable.exists())
        self.assertFalse(task.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "hyperade/topic"), "hyperade/topic")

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
        self.assertEqual(json.loads(baseline.read_bytes()), dict(version=2, files={}, linked_dirs=[], slot_id=1))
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
        self.assertEqual(json.loads(path.with_name(".job-1.json").read_bytes())["files"], {name: None})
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
            self.assertEqual(json.loads(Path(staged).read_bytes()), dict(version=2, files={}, linked_dirs=[], slot_id=1))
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
            self.data = self.root / task  # Each refused rollback leaves a live checkout without a baseline.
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
            self.data = self.root / task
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
            self.data = self.root / task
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
