"""Exercise the actual Git object store, index, refs and worktree, not a mock Git."""

from contextlib import nullcontext
import errno
from hashlib import sha1, sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
import ntpath
import os
from pathlib import Path, PurePosixPath
import posixpath
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import hyperade_git_ops.checkpoint as checkpoints
import hyperade_git_ops.provenance as provenance
from hyperade_git_ops import (GitOpError, create_checkpoint, create_worktree, delete_worktree,
                              list_checkpoints, restore_checkpoint, snapshot_tree)

THREAD = "agent/线程 [1]"
SECRET_PATHS = ("secrets.json", "sub/Secrets.JSON", "ext-data/demo/secrets.json")


class ScopeTests(unittest.TestCase):
    def test_case_alias_and_removed_worktree_keep_original_ref_hash(self):
        info = SimpleNamespace(st_dev=2, st_ino=18)
        fs = Mock(path=posixpath, fsencode=os.fsencode, O_RDONLY=0, O_DIRECTORY=1, O_NOFOLLOW=2)
        fs.name = "posix"
        fs.fstat.return_value = fs.stat.return_value = info
        entry = SimpleNamespace(name="Repo", stat=Mock(return_value=info))
        fs.scandir.return_value = nullcontext([entry])
        expected = "refs/hyperade/checkpoints/" + sha256(b"/Repo/task").hexdigest()[:24]
        with (patch.object(checkpoints, "os", fs), patch.object(provenance, "os", fs),
              patch.object(checkpoints, "Path", PurePosixPath)):
            for spelling in ("/Repo/task", "/repo/task"):
                fs.open.side_effect = [10, 11, 12]
                self.assertEqual(checkpoints._scope(spelling), expected)
                fs.open.side_effect = [10, 11, FileNotFoundError()]
                with self.assertRaises(FileNotFoundError):
                    checkpoints._scope(spelling)
                fs.open.assert_any_call("task", 3, dir_fd=11)
                fs.close.assert_any_call(11)
            fs.stat.assert_called_with("REPO", dir_fd=10, follow_symlinks=False)
            entry.stat.assert_called_with(follow_symlinks=False)
            fs.open.side_effect = [10, 11, 12]
            self.assertEqual(checkpoints._prefix("/repo/task", THREAD),
                             expected + sha256(THREAD.encode()).hexdigest()[:40] + "/")
            git = Mock()
            git._exec.return_value = b""
            fs.open.side_effect = [10, 11, FileNotFoundError()]
            checkpoints._clear_checkpoints(git, "/repo/task")
            legacy = "refs/hyperade/checkpoints/" + sha256(b"/repo/task").hexdigest()[:24]
            for scope in (expected, legacy):
                self.assertIn(scope + "*/*", git._exec.call_args.args[0])
                self.assertIn(scope.replace("/checkpoints/", "/checkpoint-bases/") + "*/*",
                              git._exec.call_args.args[0])

    def test_unicode_equivalent_spelling_requires_the_same_nonzero_inode(self):
        name, disk = "Café", "Cafe\u0301"
        info = SimpleNamespace(st_dev=2, st_ino=18)
        entry = SimpleNamespace(name=disk, stat=Mock(return_value=info))
        with patch.object(checkpoints, "os", Mock(path=posixpath)) as fs:
            fs.stat.return_value = info
            fs.scandir.return_value = nullcontext([entry])
            self.assertEqual(checkpoints._case_name(10, name, info), disk)
            entry.stat.assert_called_once_with(follow_symlinks=False)
            entry.stat.return_value = SimpleNamespace(st_dev=2, st_ino=19)
            self.assertEqual(checkpoints._case_name(10, name, info), name)
            info.st_ino = 0
            entry.stat.return_value = info
            self.assertEqual(checkpoints._case_name(10, name, info), name)

    def test_normalization_only_aliases_require_physical_identity(self):
        info = SimpleNamespace(st_dev=2, st_ino=18)
        other = SimpleNamespace(st_dev=2, st_ino=19)
        for name, disk in (("ガ", "カ\u3099"), ("カ\u3099", "ガ"), ("Café", "Cafe\u0301")):
            with self.subTest(name=name), patch.object(checkpoints, "os", Mock(path=posixpath)) as fs:
                # A case-sensitive volume may still treat NFC and NFD as equivalent.
                entry = SimpleNamespace(name=disk, stat=Mock(return_value=info))
                fs.scandir.return_value = nullcontext([entry])
                fs.stat.side_effect = [FileNotFoundError(), info] if name == "Café" else [info]
                self.assertEqual(checkpoints._case_name(10, name, info), disk)
                fs.stat.assert_called_with(disk, dir_fd=10, follow_symlinks=False)
                entry.stat.assert_called_once_with(follow_symlinks=False)
                fs.stat.side_effect = None
                fs.stat.return_value = other
                fs.scandir.reset_mock()
                self.assertEqual(checkpoints._case_name(10, name, info), name)
                fs.scandir.assert_not_called()

    def test_longer_alternate_name_only_ignores_name_too_long(self):
        name = "a" * 253 + "İ"
        self.assertEqual((len(name.encode()), len(name.swapcase().encode())), (255, 256))
        fs = Mock(path=posixpath, O_RDONLY=0, O_DIRECTORY=1, O_NOFOLLOW=2)
        fs.name = "posix"
        fs.fstat.return_value = SimpleNamespace(st_dev=1, st_ino=2)
        with patch.object(checkpoints, "os", fs), patch.object(checkpoints, "Path", PurePosixPath):
            fs.stat.side_effect = OSError(errno.ENAMETOOLONG, "alternate")
            self.assertEqual(str(checkpoints._case_root("/" + name)), "/" + name)
            self.assertEqual(fs.stat.call_args_list, [
                call(name.swapcase(), dir_fd=fs.open.return_value, follow_symlinks=False),
                call("a" * 253 + "I\u0307", dir_fd=fs.open.return_value, follow_symlinks=False),
            ])
            kana = "あ" * 84 + "ガ"
            self.assertEqual(len(kana.encode()), 255)
            self.assertEqual(str(checkpoints._case_root("/" + kana)), "/" + kana)
            fs.stat.assert_called_with("あ" * 84 + "カ\u3099", dir_fd=fs.open.return_value, follow_symlinks=False)
            for error in (PermissionError(), OSError(errno.EIO, "probe")):
                fs.stat.side_effect = error
                for component in (name, kana):
                    with self.assertRaises(OSError) as raised:
                        checkpoints._case_root("/" + component)
                    self.assertIs(raised.exception, error)

    def test_fd_ownership_transferred_before_closing_parent_or_statting_child(self):
        for operation in ("close", "fstat"):
            fs = Mock(O_RDONLY=0, O_DIRECTORY=1, O_NOFOLLOW=2)
            fs.name = "posix"
            fs.open.side_effect = [10, 11]
            fs.fstat.return_value = SimpleNamespace(st_ino=0)
            getattr(fs, operation).side_effect = [OSError(errno.EIO, operation), None]
            with self.subTest(operation=operation), patch.object(checkpoints, "os", fs), \
                    patch.object(checkpoints, "Path", PurePosixPath), self.assertRaises(OSError):
                checkpoints._case_root("/Repo")
            self.assertEqual(fs.close.call_args_list, [call(10), call(11)])

    def test_distinct_case_sensitive_and_zero_inode_paths_do_not_merge(self):
        fs = Mock(path=posixpath, fsencode=os.fsencode, O_RDONLY=0, O_DIRECTORY=1, O_NOFOLLOW=2)
        fs.name = "posix"
        with (patch.object(checkpoints, "os", fs), patch.object(provenance, "os", fs),
              patch.object(checkpoints, "Path", PurePosixPath)):
            for inode in (0, 42):
                fs.fstat.return_value = SimpleNamespace(st_dev=2, st_ino=inode)
                fs.stat.return_value = SimpleNamespace(st_dev=2, st_ino=inode + 1)
                self.assertNotEqual(checkpoints._scope("/Repo"), checkpoints._scope("/repo"))
            fs.scandir.assert_not_called()

    def test_windows_scope_keeps_normcase_hash_without_a_directory_walk(self):
        path = r"C:\Repo\Task"
        fs = SimpleNamespace(name="nt", fsencode=os.fsencode, path=ntpath)
        with patch.object(checkpoints, "os", fs), patch.object(provenance, "os", fs):
            self.assertEqual(checkpoints._scope(path), "refs/hyperade/checkpoints/" +
                             sha256(os.fsencode(ntpath.normcase(path))).hexdigest()[:24])


class PathPolicyTests(unittest.TestCase):
    def test_standalone_content_policies_stay_identical(self):
        packages = Path(__file__).resolve().parents[2]
        diff = packages / "git-diff" / "hyperade_git_diff" / "provenance.py"
        ops = packages / "git-ops" / "hyperade_git_ops" / "provenance.py"
        self.assertEqual(diff.read_bytes(), ops.read_bytes())

    def test_shared_sensitive_paths(self):
        policy = Path(__file__).resolve().parents[2] / "git-diff" / "hyperade_git_diff" / "policy.py"
        is_sensitive = runpy.run_path(str(policy))["is_sensitive_path"]
        for name in (".env", "nodes.json", "ssh-nodes.json", "notify.json", "setup.json", *SECRET_PATHS,
                     "Secrets.JSON", "sub\\SECRETS.JSON. ", "secrets.json/child", ".git/config", ".ssh/config",
                     ".gnupg/data", "node_modules/lib", ".scratch/file", ".hyperade-private/file", "receipts/file",
                     ".env.local", ".token-temp", "id_rsa.pub", "nested/id_ed25519_backup", "store.sqlite-wal",
                     "x.key", "x.pem", "x.token", "x.pfx", "x.db", "x.db-wal", "x.db-shm", "x.lock"):
            with self.subTest(name=name):
                self.assertEqual((is_sensitive(name), checkpoints._protected(name)), (True, True))
        for name in ("ordinary.json", "secrets.json.example"):
            self.assertEqual((is_sensitive(name), checkpoints._protected(name)), (False, False))
        for name in ("draft.part", "cert.p12", "state.db.backup", *[d + "-cache/x" for d in checkpoints.AGENT_DIRS]):
            self.assertEqual((is_sensitive(name), checkpoints._protected(name)), (True, True))
        for system, sensitive in (("nt", False), ("posix", True)):
            with self.subTest(system=system), patch.object(os, "name", system):
                self.assertEqual((is_sensitive(r"docs\note"), checkpoints._protected(r"docs\note")),
                                 (sensitive, sensitive))


@unittest.skipUnless(shutil.which("git"), "Git required")
class CheckpointTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo space"
        self.repo.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0")
        self.git("init", "--template=", "-b", "main")
        self.file = self.repo / "tracked"
        self.index = self.repo / ".git" / "index"

    def git(self, *args):
        return subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
                               "-c", "user.email=test@example.invalid", "-c", "core.quotePath=false", *args],
                              cwd=self.repo, env=self.env, capture_output=True, check=True, timeout=10,
                              encoding="utf-8").stdout.strip()

    def initial(self):
        self.file.write_bytes(b"original\n")
        (self.repo / ".gitignore").write_bytes(b"node_modules/\n*.ignored\n")
        self.git("add", "-A")
        self.git("commit", "-m", "initial")

    def write_secrets(self):
        for name in SECRET_PATHS:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"private fixture\n")

    def test_vanished_workspace_fails_before_starting_git(self):
        fs = Mock(O_RDONLY=0, O_DIRECTORY=1, O_NOFOLLOW=2)
        fs.name = "posix"
        fs.open.side_effect = [10, FileNotFoundError()]
        with patch.object(checkpoints, "os", fs), patch.object(checkpoints, "Git") as git:
            with self.assertRaises(FileNotFoundError):
                checkpoints._git(self.repo)
            git.assert_not_called()
            fs.close.assert_called_once_with(10)

    def test_legacy_scope_history_restore_sequence_and_cleanup(self):
        self.initial()
        first = create_checkpoint(self.repo, THREAD)
        # Simulate a differently spelled POSIX root even where normcase folds case.
        alias = self.root / "legacy spelling"
        (alias / ".git").mkdir(parents=True)
        scope = "refs/hyperade/checkpoints/" + sha256(os.fsencode(os.path.normcase(alias))).hexdigest()[:24]
        old = scope + sha256(THREAD.encode()).hexdigest()[:40] + "/"
        other = scope + sha256(b"other").hexdigest()[:40] + "/"
        current = checkpoints._prefix(self.repo, THREAD)
        for prefix, key in (("checkpoints", "commit"), ("checkpoint-bases", "base_tree")):
            self.git("update-ref", old.replace("checkpoints", prefix) + "1", first[key])
            self.git("update-ref", other.replace("checkpoints", prefix) + "1", first[key])
        with patch.object(checkpoints, "_case_root", return_value=self.repo):
            # Ambiguous sequence numbers must not silently select either tree.
            with self.assertRaises(GitOpError) as error:
                list_checkpoints(alias, THREAD)
            self.assertEqual(error.exception.code, "invalid_checkpoint")
            for prefix in ("checkpoints", "checkpoint-bases"):
                self.git("update-ref", "-d", current.replace("checkpoints", prefix) + "1")
            self.assertEqual(list_checkpoints(alias, THREAD), [first])
            self.file.write_bytes(b"changed")
            second = create_checkpoint(alias, THREAD)
            self.assertEqual(second["seq"], 2)
            self.assertEqual(self.git("rev-parse", current + "2"), second["commit"])
            self.assertEqual(list_checkpoints(alias, THREAD), [second, first])

        # The caller now knows only the canonical spelling, with no in-memory alias state.
        self.assertEqual(list_checkpoints(self.repo, THREAD), [second, first])
        self.assertEqual(list_checkpoints(self.repo, "other"), [first])
        self.assertEqual(self.git("rev-parse", current.replace("checkpoints", "checkpoint-bases") + "1"),
                         first["base_tree"])
        reader = Mock(_JSON_LIMIT=1 << 20, _json_size=lambda value: len(json.dumps(value)),
                      _limit=int, GitReadError=RuntimeError)
        reader._candidates.return_value = ({}, {})
        for row in (first, second):
            diff = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)
            self.assertEqual(diff["seq"], row["seq"])
            self.assertEqual(reader._candidates.call_args.args[1], (row["base_tree"], row["tree"]))
        saved = restore_checkpoint(self.repo, THREAD, 1)["pre_restore"]
        self.assertEqual(saved["seq"], 3)
        self.assertEqual(self.file.read_bytes(), b"original\n")
        self.assertEqual(list_checkpoints(self.repo, THREAD), [saved, second, first])
        with patch.object(checkpoints, "_KEEP", 3):
            fourth = create_checkpoint(self.repo, THREAD)
        self.assertEqual(list_checkpoints(self.repo, THREAD), [fourth, saved, second])
        self.assertEqual(self.git("for-each-ref", old, old.replace("checkpoints", "checkpoint-bases")), "")
        self.assertEqual(list_checkpoints(self.repo, "other"), [first])
        checkpoints._clear_checkpoints(checkpoints._git(self.repo), self.repo)
        self.assertEqual(self.git("for-each-ref", "refs/hyperade/"), "")

    def test_legacy_migration_is_atomic_even_on_a_deduplicated_write(self):
        alias = self.root / "legacy spelling"
        (alias / ".git").mkdir(parents=True)
        legacy = checkpoints._raw_scope(alias)
        with patch.object(checkpoints, "_raw_scope", return_value=legacy):
            first = create_checkpoint(self.repo, THREAD)
        sibling = checkpoints._raw_scope(self.root / "sibling") + checkpoints._thread(THREAD) + "1"
        self.git("update-ref", sibling, first["commit"])
        pin = checkpoints._prefix(self.repo, THREAD).replace("checkpoints", "checkpoint-bases") + "1"
        self.git("update-ref", pin, first["base_tree"])
        with patch.object(checkpoints, "_case_root", return_value=self.repo):
            before = self.git("for-each-ref", "refs/hyperade/")
            self.assertEqual(list_checkpoints(alias, THREAD), [first])
            self.assertEqual(self.git("for-each-ref", "refs/hyperade/"), before)
            with self.assertRaises(GitOpError):  # Never clobber a conflicting destination pin.
                create_checkpoint(alias, THREAD, tree=first["tree"])
            self.assertEqual(self.git("for-each-ref", "refs/hyperade/"), before)
            self.git("update-ref", "-d", pin)
            self.assertIsNone(create_checkpoint(alias, THREAD, tree=first["tree"]))
        self.assertEqual(list_checkpoints(self.repo, THREAD), [first])
        checkpoints._clear_checkpoints(checkpoints._git(self.repo), self.repo)
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/hyperade/"), sibling)
        self.assertEqual(self.git("rev-parse", sibling), first["commit"])

    def test_three_turns_keep_index_log_and_status_and_deduplicate(self):
        self.initial()
        self.file.write_bytes(b"staged\n")
        self.git("add", "tracked")
        index = self.index.read_bytes()
        log = self.git("log", "--format=%H")
        for i in range(3):
            self.file.write_bytes(f"before {i}\n".encode())
            status = self.git("status", "--porcelain")
            before = create_checkpoint(self.repo, THREAD)
            self.assertIsNone(create_checkpoint(self.repo, THREAD))
            self.assertEqual(self.git("status", "--porcelain"), status)
            self.file.write_bytes(f"after {i}\nsecond\n".encode())
            after = create_checkpoint(self.repo, THREAD, "after", base_tree=before["tree"])
            self.assertEqual((after["files_changed"], after["additions"], after["deletions"]), (1, 2, 1))
            self.assertEqual(self.git("status", "--porcelain"), status)
            self.assertEqual(self.index.read_bytes(), index)
            self.assertEqual(self.git("log", "--format=%H"), log)
        rows = list_checkpoints(self.repo, THREAD)
        self.assertEqual([r["seq"] for r in rows], [6, 5, 4, 3, 2, 1])
        self.assertEqual(rows[0], after)
        self.assertEqual(json.loads(self.git("show", "-s", "--format=%s", after["commit"]))["base_tree"],
                         before["tree"])
        self.assertEqual(self.git("log", "--branches", "--format=%H"), log)
        # --all includes custom refs. Only isolated root commits, never branch ancestors.
        self.assertEqual(set(self.git("log", "--all", "--not", "--branches", "--format=%H%P").splitlines()),
                         {r["commit"] for r in rows})
        self.assertEqual(self.git("branch", "--list"), "* main")

    def test_unborn_literal_paths_and_protection_can_be_restored(self):
        names = ["--force", "[ab] #题 目", "a", "nested/评论 💡.txt"]
        if os.name != "nt":
            names += [":(exclude)*", "literal\nnewline", "q?*"]
        for name in names:
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(name.encode())
        tree = snapshot_tree(self.repo)
        (self.repo / names[0]).unlink()
        self.file.write_bytes(b"new")
        first = create_checkpoint(self.repo, THREAD, tree=tree)
        after = create_checkpoint(self.repo, THREAD, "after", base_tree=tree)
        self.assertEqual(after["files_changed"], 2)
        saved = restore_checkpoint(self.repo, THREAD, first["seq"])["pre_restore"]
        self.assertEqual((saved["kind"], saved["tree"], saved["seq"]), ("pre_restore", after["tree"], 3))
        self.assertFalse(self.file.exists())
        for name in names:
            self.assertEqual((self.repo / name).read_bytes(), name.encode())
        restore_checkpoint(self.repo, THREAD, saved["seq"])
        self.assertEqual(self.file.read_bytes(), b"new")
        self.assertFalse((self.repo / names[0]).exists())
        self.assertFalse(self.index.exists())
        self.assertEqual(self.git("branch", "--list"), "")

    def test_ignored_and_staged_files_survive_round_trip(self):
        self.initial()
        first = create_checkpoint(self.repo, THREAD)
        self.file.unlink()
        staged = self.repo / "newly staged"
        staged.write_bytes(b"staged")
        self.git("add", "-A")
        staged.write_bytes(b"unstaged")
        untracked = self.repo / "added"
        untracked.write_bytes(b"added")
        modules = self.repo / "node_modules"
        modules.mkdir()
        ignored = modules / "keep"
        ignored.write_bytes(b"never delete")
        index = self.index.read_bytes()
        saved = restore_checkpoint(self.repo, THREAD, first["seq"])["pre_restore"]
        self.assertEqual(self.file.read_bytes(), b"original\n")
        self.assertFalse(staged.exists() or untracked.exists())
        self.assertEqual(ignored.read_bytes(), b"never delete")
        restore_checkpoint(self.repo, THREAD, saved["seq"])
        self.assertFalse(self.file.exists())
        self.assertEqual(staged.read_bytes(), b"unstaged")
        self.assertEqual(untracked.read_bytes(), b"added")
        self.assertEqual(ignored.read_bytes(), b"never delete")
        self.assertEqual(self.index.read_bytes(), index)

    def test_protected_even_when_tracked_and_via_hard_link(self):
        self.initial()
        names = [f".{agent}.json" for agent in ("claude", "codex")]
        names += [f".{agent}/{key}" for agent, key in (("claude", ".credentials.json"), ("codex", "auth.json"))]
        names += ["nested/AUTH.JSON", "sample.sqlite-wal", "temp.SQLITE3", "oauth_creds.json"]
        names += ["nested/server.KEY", "client.token", "cert.Pem", "backup.pfx", "vault.part",
                  ".env.local", ".env", "nodes.json", "notify.json", "setup.json", ".gnupg/private",
                  "id_ed25519", "sample.db-wal", "sub/secret.token/data", *SECRET_PATHS]
        blob = self.git("rev-parse", "HEAD:tracked")
        self.git("update-index", "--add", "--cacheinfo", "100644", blob, names[0])
        self.git("update-index", "--add", "--cacheinfo", "100644", blob, "client.token")
        self.git("commit", "-m", "tracked placeholder")
        sentinel = b"synthetic identity fixture"
        for name in names:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(sentinel)
        (self.repo / "alias").hardlink_to(self.repo / names[0])
        row = create_checkpoint(self.repo, THREAD)
        self.assertEqual(snapshot_tree(self.repo), row["tree"])
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", row["tree"]).splitlines(),
                         [".gitignore", "tracked"])
        raw = b"blob %d\0" % len(sentinel) + sentinel
        digest = sha1(raw).hexdigest()
        self.assertFalse((self.repo / ".git" / "objects" / digest[:2] / digest[2:]).exists())
        for name in SECRET_PATHS:
            (self.repo / name).write_bytes(b"local edit")
        self.assertIsNone(create_checkpoint(self.repo, THREAD))
        self.assertEqual(list_checkpoints(self.repo, THREAD), [row])
        self.file.write_bytes(b"change to restore")
        restore_checkpoint(self.repo, THREAD, 1)
        self.assertEqual(self.file.read_bytes(), b"original\n")
        self.assertTrue(all((self.repo / name).exists() for name in names))
        for name in SECRET_PATHS:
            self.assertEqual((self.repo / name).read_bytes(), b"local edit")

    def test_worktree_include_never_copies_secrets_json(self):
        self.initial()
        self.write_secrets()
        (self.repo / ".worktreeinclude").write_text("\n".join(SECRET_PATHS), encoding="utf-8")
        task = create_worktree(self.repo, self.root, "test", allow_env_include=True)
        self.assertEqual(task["skipped_files"], list(SECRET_PATHS))
        self.assertFalse(any((Path(task["path"]) / name).exists() for name in SECRET_PATHS))

    def test_legacy_secrets_json_not_counted_exposed_or_restored(self):
        self.write_secrets()
        self.initial()
        legacy = self.git("rev-parse", "HEAD^{tree}")
        clean = snapshot_tree(self.repo)
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", clean).splitlines(), [".gitignore", "tracked"])
        added = create_checkpoint(self.repo, THREAD, base_tree=clean, tree=legacy)
        removed = create_checkpoint(self.repo, THREAD, base_tree=legacy, tree=clean)
        self.assertEqual(list_checkpoints(self.repo, THREAD), [removed, added])
        for row in (added, removed):
            self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (0, 0, 0))

        reader = Mock(_JSON_LIMIT=1 << 20, _json_size=lambda value: len(json.dumps(value)),
                      _limit=int, relative_path=str, GitReadError=RuntimeError)
        reader.is_sensitive_path.return_value = False
        reader._candidates.return_value = ({(name, None): False for name in SECRET_PATHS}, {})
        diff = checkpoints.checkpoint_diff(self.repo, THREAD, added["seq"], reader=reader)
        self.assertEqual(diff["path_separator"], os.sep)
        self.assertEqual([f["path"] for f in diff["files"] if f["redacted"]], list(SECRET_PATHS))
        self.assertEqual((diff["diff"], diff["additions"], diff["deletions"]), ("", 0, 0))
        self.assertEqual(reader._tracked_stats.call_args.args[2], {})
        reader._tracked_patch.assert_not_called()

        (self.repo / "secrets.json").write_bytes(b"local edit")
        with self.assertRaises(GitOpError) as error:
            restore_checkpoint(self.repo, THREAD, added["seq"])
        self.assertEqual((error.exception.status, error.exception.code), (403, "unsafe_path"))
        self.assertEqual((self.repo / "secrets.json").read_bytes(), b"local edit")
        self.assertEqual(list_checkpoints(self.repo, THREAD), [removed, added])

    def test_stats_skip_renames_from_and_to_secrets_json(self):
        secret = self.repo / "secrets.json"
        secret.write_bytes(b"rename fixture\n")
        self.initial()
        legacy = self.git("rev-parse", "HEAD^{tree}")
        secret.rename(self.repo / "ordinary.json")
        self.file.write_bytes(b"one\ntwo\n")
        forward = create_checkpoint(self.repo, THREAD, base_tree=legacy)
        reverse = create_checkpoint(self.repo, THREAD, base_tree=forward["tree"], tree=legacy)
        self.assertEqual((forward["files_changed"], forward["additions"], forward["deletions"]), (1, 2, 1))
        self.assertEqual((reverse["files_changed"], reverse["additions"], reverse["deletions"]), (1, 1, 2))

    def _diff_reader(self):
        # Load the real sibling reader for this integration test only. The
        # standalone git-ops suite deliberately has no git-diff import root.
        package = Path(__file__).resolve().parents[2] / "git-diff" / "hyperade_git_diff"
        spec = spec_from_file_location("fixture_git_diff", package / "__init__.py")
        diff = module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: diff}):
            spec.loader.exec_module(diff)
        return diff.reader

    def test_structured_and_partial_moves_stay_out_of_turn_three_and_historical_stats(self):
        defaults = b"DEBUG=1\n" + b"# common options\n" * 50
        cases = {
            "secrets.json": ("pretty.json", b'{"api_key":"fixture"}', b'{\n  "api_key": "fixture"\n}\n'),
            ".env": ("app.ini", b"API_KEY=fixture-env\n", b"API_KEY = fixture-env\n"),
            ".env.local": ("value", defaults + b"TOKEN=fixture-only\n", b"fixture-only\n"),
            "demo.key": ("line", defaults + b"ACCESS_KEY=fixture-last\n", b"ACCESS_KEY=fixture-last\n"),
        }
        for name, (_, source, _) in cases.items():
            (self.repo / name).write_bytes(source)
        self.initial()
        original = self.git("rev-parse", "HEAD^{tree}")
        base = snapshot_tree(self.repo)
        self.file.write_bytes(b"turn one\n")
        after1 = create_checkpoint(self.repo, THREAD, "after", base_tree=base)
        base = snapshot_tree(self.repo)
        self.assertEqual(base, after1["tree"])
        self.assertIsNone(create_checkpoint(self.repo, THREAD, tree=base))
        for name, (dest, _, edited) in cases.items():
            target = (self.repo / name).rename(self.repo / dest)
            target.write_bytes(edited)
        (self.repo / "public.ini").write_bytes(defaults)
        names = [".gitignore", "public.ini", "tracked"]
        unstaged = snapshot_tree(self.repo)
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", unstaged).splitlines(), names)
        for _, _, edited in cases.values():
            oid = sha1(b"blob %d\0" % len(edited) + edited).hexdigest()
            self.assertFalse((self.repo / ".git" / "objects" / oid[:2] / oid[2:]).exists())
        self.git("add", "-A")
        self.assertEqual(snapshot_tree(self.repo), unstaged)
        self.git("commit", "-m", "move restricted files")
        raw = self.git("rev-parse", "HEAD^{tree}")
        after2 = create_checkpoint(self.repo, THREAD, "after", base_tree=base)
        self.assertEqual(after2["tree"], unstaged)
        before3 = snapshot_tree(self.repo)
        self.assertEqual(before3, after2["tree"])
        self.assertIsNone(create_checkpoint(self.repo, THREAD, tree=before3))
        self.file.write_bytes(b"turn three\n")
        after3 = create_checkpoint(self.repo, THREAD, "after", base_tree=before3)
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", after3["tree"]).splitlines(), names)
        self.assertEqual((after3["files_changed"], after3["additions"], after3["deletions"]), (1, 1, 1))
        reader = self._diff_reader()
        for thread, source, stats in ((THREAD, base, (1, 51, 0)), ("legacy", original, (2, 52, 1))):
            row = create_checkpoint(self.repo, thread, "after", tree=raw, base_tree=source)
            self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), stats)
            result = checkpoints.checkpoint_diff(self.repo, thread, row["seq"], reader=reader)
            self.assertNotIn("fixture", str(result))
            files = {f["path"]: f for f in result["files"]}
            for dest, _, _ in cases.values():
                self.assertEqual((files[dest]["redacted"], files[dest]["diff"]), (True, ""))
            self.assertIn("+DEBUG=1", result["diff"])

    def test_index_only_origin_survives_staging_the_destination(self):
        self.initial()
        private = self.repo / ".env"
        private.write_bytes(b"API_KEY=index-fixture\n")
        self.git("add", ".env")
        base = snapshot_tree(self.repo)
        create_checkpoint(self.repo, THREAD, tree=base)
        private.rename(self.repo / "new.ini").write_bytes(b"API_KEY = index-fixture\n")
        self.assertEqual(snapshot_tree(self.repo), base)
        self.file.write_bytes(b"public update\n")
        self.git("add", "-A")
        tree = self.git("write-tree")
        index = self.index.read_bytes()
        row = create_checkpoint(self.repo, THREAD, "after", base_tree=base)
        self.assertNotIn("new.ini", self.git("ls-tree", "-r", "--name-only", row["tree"]).splitlines())
        self.assertEqual(snapshot_tree(self.repo), row["tree"])
        legacy = create_checkpoint(self.repo, THREAD, "after", base_tree=base, tree=tree)
        self.assertEqual((legacy["files_changed"], legacy["additions"], legacy["deletions"]), (1, 1, 1))
        result = checkpoints.checkpoint_diff(self.repo, THREAD, legacy["seq"], reader=self._diff_reader())
        self.assertNotIn("index-fixture", str(result))
        self.assertIn("+public update", result["diff"])
        self.assertEqual(self.index.read_bytes(), index)

    def test_public_git_pair_cannot_mask_an_edited_copy_in_history(self):
        template = b"public option\n" * 80
        key = b"API_KEY=fixture-pair\n"
        (self.repo / ".env").write_bytes(key)
        (self.repo / "public-old").write_bytes(template)
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        self.git("mv", ".env", "exact")
        self.git("mv", "public-old", "edited")
        (self.repo / "edited").write_bytes(template + key)
        self.git("add", "-A")
        self.assertIn("public-old\tedited", self.git("diff", "--cached", "-M", "--name-status"))
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", snapshot_tree(self.repo)).splitlines(),
                         [".gitignore", "tracked"])
        raw = self.git("write-tree")
        row = create_checkpoint(self.repo, THREAD, "after", tree=raw, base_tree=base)
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 0, 80))
        result = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        files = {f["path"]: f for f in result["files"]}
        self.assertEqual((result["additions"], result["deletions"]), (0, 80))
        for name in ("exact", "edited"):
            self.assertEqual((files[name]["redacted"], files[name]["diff"]), (True, ""))
        self.assertNotIn("fixture-pair", str(result))

    def test_removing_a_retained_value_also_protects_the_minus_hunk(self):
        key = b"API_KEY=fixture-minus\n"
        (self.repo / ".env").write_bytes(key)
        (self.repo / "existing").write_bytes(key + b"before\n")
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        (self.repo / ".env").unlink()
        (self.repo / "existing").write_bytes(b"replacement\n")
        reader = self._diff_reader()
        for scope in ("all", "unstaged"):
            diff = reader.workspace_diff(self.repo, "existing", scope=scope)
            self.assertEqual((diff["redacted"], diff["diff"]), (True, ""))
        self.git("add", "-A")
        staged = reader.workspace_diff(self.repo, "existing", scope="staged")
        self.assertEqual((staged["redacted"], staged["diff"]), (True, ""))
        row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=self.git("write-tree"))
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (0, 0, 0))
        diff = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)
        self.assertEqual((diff["redacted"], diff["diff"]), (True, ""))

    def test_exact_move_into_a_private_path_is_not_a_public_deletion(self):
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        self.git("mv", "tracked", ".env")
        row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=self.git("write-tree"))
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (0, 0, 0))
        diff = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        self.assertEqual((diff["redacted"], diff["diff"]), (True, ""))

    def test_untouched_config_and_symlink_do_not_claim_public_files(self):
        self.git("config", "core.symlinks", "false")
        shared = b"# shared defaults\n" * 40 + b"DEBUG=1\n"
        (self.repo / ".env").write_bytes(shared + b"API_KEY=untouched\n")
        (self.repo / "link").write_bytes(b"public/target")
        self.initial()
        blob = self.git("rev-parse", "HEAD:link")
        self.git("update-index", "--add", "--cacheinfo", "120000", blob, "link")
        self.git("commit", "-m", "store symlink without following it")
        self.assertEqual(self.git("status", "--porcelain"), "")
        reader = self._diff_reader()
        base = snapshot_tree(self.repo)
        create_checkpoint(self.repo, THREAD, tree=base)
        self.file.write_bytes(shared + b"normal edit\n")
        (self.repo / "example.ini").write_bytes(shared + b"normal addition\n")
        (self.repo / "guide.txt").write_bytes(b"public/target\nnormal documentation\n")
        self.git("add", "--", "tracked", "example.ini", "guide.txt")
        row = create_checkpoint(self.repo, THREAD, "after", base_tree=base)
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", row["tree"]).splitlines(),
                         [".gitignore", "example.ini", "guide.txt", "tracked"])
        self.assertEqual(row["files_changed"], 3)
        for result in (reader.workspace_diff(self.repo, scope="staged"),
                       checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)):
            self.assertFalse(result["redacted"])
            for line in ("normal edit", "normal addition", "normal documentation"):
                self.assertIn("+" + line, result["diff"])

    def test_edited_restricted_rename_is_excluded_from_snapshots_and_redacted_in_old_trees(self):
        private = b"private fixture\n" * 12
        public = b"public fixture\n" * 12
        (self.repo / "secrets.json").write_bytes(private + b"old\n")
        (self.repo / "draft.part").write_bytes(b"private draft\n")
        (self.repo / "old.txt").write_bytes(public + b"before\n")
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        self.git("mv", "secrets.json", "ordinary.json")
        self.git("mv", "draft.part", "expanded.txt")
        self.git("mv", "old.txt", "new.txt")
        destination = self.repo / "ordinary.json"
        destination.write_bytes(private + b"new\n")
        (self.repo / "expanded.txt").write_bytes(b"private draft\nlonger than the original\n")
        (self.repo / "new.txt").write_bytes(public + b"after\n")
        self.git("add", "-A")
        tree = self.git("write-tree")
        destination.write_bytes(b"private working edit\n")
        snapshot = snapshot_tree(self.repo)
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", snapshot).splitlines(),
                         [".gitignore", "new.txt", "tracked"])
        self.assertEqual(self.git("write-tree"), tree)

        # No live rename remains when reading the historical tree pair.
        self.git("commit", "-m", "renames")
        row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=tree)
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 1, 1))
        result = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        files = {f["path"]: f for f in result["files"]}
        hidden = files["ordinary.json"]
        self.assertEqual((hidden["orig_path"], hidden["redacted"], hidden["diff"]), ("secrets.json", True, ""))
        self.assertEqual((files["expanded.txt"]["redacted"], files["expanded.txt"]["diff"]), (True, ""))
        self.assertEqual((result["redacted"], result["additions"], result["deletions"]), (True, 1, 1))
        self.assertEqual(result["diff"], files["new.txt"]["diff"])
        self.assertIn("rename from old.txt\nrename to new.txt\n", result["diff"])
        self.assertIn("-before\n+after\n", result["diff"])
        self.assertNotIn("private", str(result))

    def test_appended_private_file_is_omitted_from_snapshot_and_masked_in_historical_trees(self):
        source = b"API_KEY=fixture\n"
        public = b"service_name=example\nrequest_timeout=30\nfeature_enabled=true\nlog_level=information\n"
        self.assertEqual((len(source), len(source + public)), (16, 99))
        (self.repo / ".env").write_bytes(source)
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        self.git("mv", ".env", "settings.ini")
        (self.repo / "settings.ini").write_bytes(source + public)
        (self.repo / "example.ini").write_bytes(public)
        self.git("add", "-A")
        tree = self.git("write-tree")
        index = self.index.read_bytes()
        (self.repo / "settings.ini").write_bytes(b"subsequent working edit\n")
        snapshot = snapshot_tree(self.repo)
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", snapshot).splitlines(),
                         [".gitignore", "example.ini", "tracked"])
        self.assertEqual(self.index.read_bytes(), index)

        self.git("commit", "-m", "clear staged provenance")
        row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=tree)
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 4, 0))
        result = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        files = {f["path"]: f for f in result["files"]}
        hidden = files["settings.ini"]
        self.assertEqual((hidden["redacted"], hidden["diff"], hidden["additions"], hidden["deletions"]),
                         (True, "", 0, 0))
        self.assertNotIn("API_KEY", str(result))
        self.assertEqual(result["diff"], files["example.ini"]["diff"])
        self.assertIn("+service_name=example", result["diff"])
        self.assertEqual((result["additions"], result["deletions"]), (4, 0))

    def test_partial_private_move_excludes_only_the_retained_field_in_snapshot_and_history(self):
        key, debug = b"API_KEY=fixture\n", b"DEBUG=1\n"
        public = b"service_name=example\nrequest_timeout=30\nfeature_enabled=true\nlog_level=information\n"
        self.assertEqual((len(key + debug), len(key + public)), (24, 99))
        (self.repo / ".env").write_bytes(key + debug)
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        self.git("mv", ".env", "settings.ini")
        (self.repo / "settings.ini").write_bytes(key + public)
        trees = []
        for template in (debug + public, debug):
            (self.repo / "example.ini").write_bytes(template)
            self.git("add", "-A")
            trees.append((self.git("write-tree"), len(template.splitlines())))
            index = self.index.read_bytes()
            snapshot = snapshot_tree(self.repo)
            self.assertEqual(self.git("ls-tree", "-r", "--name-only", snapshot).splitlines(),
                             [".gitignore", "example.ini", "tracked"])
            self.assertEqual(self.git("show", snapshot + ":example.ini"), template.decode().strip())
            self.assertEqual(self.index.read_bytes(), index)

        self.git("commit", "-m", "clear staged provenance")
        reader = self._diff_reader()
        for tree, lines in trees:
            row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=tree)
            self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, lines, 0))
            result = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)
            files = {f["path"]: f for f in result["files"]}
            hidden = files["settings.ini"]
            self.assertEqual((hidden["redacted"], hidden["diff"], hidden["additions"], hidden["deletions"]),
                             (True, "", 0, 0))
            self.assertNotIn("API_KEY", str(result))
            self.assertFalse(files["example.ini"]["redacted"])
            self.assertEqual(result["diff"], files["example.ini"]["diff"])
            self.assertIn("+DEBUG=1", result["diff"])
            self.assertEqual((result["additions"], result["deletions"]), (lines, 0))

    def test_checkpoint_counts_displaced_template_as_public_addition(self):
        header = b"# Shared project defaults for development environments\n"
        key = b"API_KEY=fixture\n"
        (self.repo / ".env").write_bytes(header + key)
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        self.git("mv", ".env", "settings.ini")
        (self.repo / "settings.ini").write_bytes(key + b"public option\n" * 100)
        (self.repo / "defaults.ini").write_bytes(header)
        self.git("add", "-A")
        self.assertIn(".env\tdefaults.ini", self.git("diff", "--cached", "-M", "--name-status"))
        row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=self.git("write-tree"))
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 1, 0))
        result = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        self.assertEqual((result["additions"], result["deletions"]), (1, 0))
        self.assertNotIn("API_KEY", str(result))
        self.assertIn("+# Shared project defaults", result["diff"])
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", snapshot_tree(self.repo)).splitlines(),
                         [".gitignore", "defaults.ini", "tracked"])

    def test_checkpoint_diff_filters_restricted_renames_during_directory_swap(self):
        # Load the real sibling reader for this integration test only. The
        # standalone git-ops suite deliberately has no git-diff import root.
        package = Path(__file__).resolve().parents[2] / "git-diff" / "hyperade_git_diff"
        spec = spec_from_file_location("fixture_git_diff", package / "__init__.py")
        diff = module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: diff}):
            spec.loader.exec_module(diff)
        reader = diff.reader

        cfg = self.repo / "cfg"
        cfg.mkdir()
        shared = b"public unchanged\n" * 8
        (cfg / "main.txt").write_bytes(shared + b"before\n")
        (cfg / "secrets.json").write_bytes(b"private sibling\n")
        (self.repo / "draft.part").write_bytes(b"private draft\n")
        self.git("add", "-A")
        base = self.git("write-tree")
        private = self.git("rev-parse", base + ":cfg/secrets.json")
        (cfg / "secrets.json").rename(self.repo / "ordinary.json")
        (cfg / "main.txt").unlink()
        cfg.rmdir()
        cfg.write_bytes(shared + b"after\nextra\n")
        (self.repo / "draft.part").unlink()
        (self.repo / "other.part").write_bytes(b"private updated draft\n")
        self.git("add", "-A")
        row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=self.git("write-tree"))
        cfg.write_bytes(b"not the historical file\n")
        run = reader._Git.run

        def checked(git, *args, **options):
            if args[0] == "cat-file":
                self.assertNotEqual(args[-1], private)
            if args[0] == "diff":
                self.assertIn("--no-renames", args)
                self.assertFalse(args[args.index("--") + 1:])
            return run(git, *args, **options)

        with patch.object(reader._Git, "run", checked):
            result = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)
        files = {entry["path"]: entry for entry in result["files"]}
        self.assertEqual(files["ordinary.json"]["orig_path"], "cfg/secrets.json")
        for name in ("ordinary.json", "draft.part", "other.part"):
            self.assertEqual((files[name]["redacted"], files[name]["diff"]), (True, ""))
        self.assertEqual((files["cfg"]["orig_path"], files["cfg"]["redacted"]), ("cfg/main.txt", False))
        self.assertEqual((result["redacted"], result["additions"], result["deletions"]), (True, 2, 1))
        self.assertEqual(result["diff"], files["cfg"]["diff"])
        self.assertIn("rename from cfg/main.txt\nrename to cfg\n", result["diff"])
        self.assertIn("-before\n+after\n+extra\n", result["diff"])
        self.assertNotIn("private", result["diff"])
        self.assertNotIn("historical", result["diff"])

    def test_checkpoint_diff_redacts_modified_restricted_renames(self):
        package = Path(__file__).resolve().parents[2] / "git-diff" / "hyperade_git_diff"
        spec = spec_from_file_location("fixture_git_diff_mod", package / "__init__.py")
        diff = module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: diff}):
            spec.loader.exec_module(diff)
        reader = diff.reader

        secret_lines = "".join(f"private-entry-{i}\n" for i in range(10))
        public_lines = "".join(f"public-entry-{i}\n" for i in range(10))
        (self.repo / "secrets.json").write_bytes(secret_lines.encode())
        (self.repo / "draft.part").write_bytes(b'{"secret_part": "token-value-123456"}\n')
        (self.repo / "normal-old.txt").write_bytes((public_lines + "before\n").encode())
        self.git("add", "-A")
        base = self.git("write-tree")
        (self.repo / "secrets.json").rename(self.repo / "ordinary.json")
        (self.repo / "ordinary.json").write_bytes(
            ("".join(f"private-entry-{i}\n" for i in range(9)) + "private-modified\n").encode()
        )
        (self.repo / "draft.part").rename(self.repo / "ordinary.txt")
        (self.repo / "ordinary.txt").write_bytes(b'{"secret_part": "token-value-123456", "moved": 1}\n')
        (self.repo / "normal-old.txt").rename(self.repo / "normal-new.txt")
        (self.repo / "normal-new.txt").write_bytes((public_lines + "after\n").encode())
        self.git("add", "-A")
        row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=self.git("write-tree"))
        run = reader._Git.run

        def checked(git, *args, **options):
            if args[0] == "diff" and "--find-renames" in args:
                paths = args[args.index("--") + 1:]
                self.assertCountEqual(paths, ["normal-old.txt", "normal-new.txt"])
            return run(git, *args, **options)

        with patch.object(reader._Git, "run", checked):
            result = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)
        files = {entry["path"]: entry for entry in result["files"]}
        self.assertEqual((files["ordinary.json"]["orig_path"], files["ordinary.json"]["redacted"],
                          files["ordinary.json"]["diff"], files["ordinary.json"]["additions"],
                          files["ordinary.json"]["deletions"]), ("secrets.json", True, "", 0, 0))
        self.assertEqual((files["ordinary.txt"]["orig_path"], files["ordinary.txt"]["redacted"],
                          files["ordinary.txt"]["diff"], files["ordinary.txt"]["additions"],
                          files["ordinary.txt"]["deletions"]), ("draft.part", True, "", 0, 0))
        self.assertEqual((files["normal-new.txt"]["orig_path"], files["normal-new.txt"]["redacted"],
                          files["normal-new.txt"]["additions"], files["normal-new.txt"]["deletions"]),
                         ("normal-old.txt", False, 1, 1))
        self.assertIn("rename from normal-old.txt\nrename to normal-new.txt\n", result["diff"])
        self.assertIn("-before\n+after\n", result["diff"])
        self.assertNotIn("private-entry", result["diff"])
        self.assertNotIn("token-value-123456", result["diff"])

    def test_checkpoint_diff_exact_copy_does_not_shield_edited_copy(self):
        package = Path(__file__).resolve().parents[2] / "git-diff" / "hyperade_git_diff"
        spec = spec_from_file_location("fixture_git_diff_exact", package / "__init__.py")
        diff = module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: diff}):
            spec.loader.exec_module(diff)
        reader = diff.reader

        secret = b'{"api_key": "sk-1234567890abcdef"}\n'
        edited = b'{"api_key": "sk-1234567890abcdef", "region": "test-us-east-1"}\n'
        public = "".join(f"public-line-{i}\n" for i in range(10)).encode()
        (self.repo / "secrets.json").write_bytes(secret)
        (self.repo / "normal-old.txt").write_bytes(public + b"before\n")
        self.git("add", "-A")
        base = self.git("write-tree")
        (self.repo / "secrets.json").unlink()
        (self.repo / "verbatim.json").write_bytes(secret)
        (self.repo / "edited.json").write_bytes(edited)
        (self.repo / "normal-old.txt").rename(self.repo / "normal-new.txt")
        (self.repo / "normal-new.txt").write_bytes(public + b"after\n")
        self.git("add", "-A")
        row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=self.git("write-tree"))
        result = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)
        files = {entry["path"]: entry for entry in result["files"]}
        for name in ("verbatim.json", "edited.json"):
            self.assertEqual((files[name]["redacted"], files[name]["diff"],
                              files[name]["additions"], files[name]["deletions"]), (True, "", 0, 0))
        self.assertEqual((files["normal-new.txt"]["orig_path"], files["normal-new.txt"]["redacted"],
                          files["normal-new.txt"]["additions"], files["normal-new.txt"]["deletions"]),
                         ("normal-old.txt", False, 1, 1))
        self.assertNotIn("sk-123456", result["diff"])
        self.assertIn("-before\n+after\n", result["diff"])

    def test_real_snapshot_tree_checkpoint_diff_redacts_restricted_renames(self):
        package = Path(__file__).resolve().parents[2] / "git-diff" / "hyperade_git_diff"
        spec = spec_from_file_location("fixture_git_diff_snap", package / "__init__.py")
        diff = module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: diff}):
            spec.loader.exec_module(diff)
        reader = diff.reader

        secret = b'{"api_key": "sk-1234567890abcdef"}\n'
        edited = b'{"api_key": "sk-1234567890abcdef", "region": "test-us-east-1"}\n'
        public = "".join(f"public-line-{i}\n" for i in range(10)).encode()
        (self.repo / "secrets.json").write_bytes(secret)
        (self.repo / "normal-old.txt").write_bytes(public + b"before\n")
        self.git("add", "-A")
        self.git("commit", "-m", "initial")

        for committed in (False, True):
            with self.subTest(committed=committed):
                thread = f"{THREAD}-{int(committed)}"
                base = snapshot_tree(self.repo)
                self.assertNotIn("secrets.json", self.git("ls-tree", "-r", "--name-only", base).splitlines())
                before = create_checkpoint(self.repo, thread, "before", tree=base)
                self.assertEqual(set(before), {"seq", "tree", "commit", "base_tree", "kind", "ts",
                                               "files_changed", "additions", "deletions"})
                (self.repo / "secrets.json").unlink()
                (self.repo / "verbatim.json").write_bytes(secret)
                (self.repo / "edited.json").write_bytes(edited)
                (self.repo / "normal-old.txt").rename(self.repo / "normal-new.txt")
                (self.repo / "normal-new.txt").write_bytes(public + b"after\n")
                self.git("add", "-A")
                if committed:
                    self.git("commit", "-m", "rename secret")
                after = create_checkpoint(self.repo, thread, "after", base_tree=base)
                after_names = self.git("ls-tree", "-r", "--name-only", after["tree"]).splitlines()
                for forbidden in ("secrets.json", "verbatim.json", "edited.json"):
                    self.assertNotIn(forbidden, after_names)
                for line in self.git("ls-tree", "-rz", after["tree"]).split("\0"):
                    if line:
                        blob = line.split("\t", 1)[0].split(" ", 2)[2]
                        self.assertNotIn(b"sk-123456", subprocess.check_output(
                            ["git", "cat-file", "blob", blob], cwd=self.repo, env=self.env, timeout=10))
                self.assertEqual(list_checkpoints(self.repo, thread)[0], after)
                result = checkpoints.checkpoint_diff(self.repo, thread, after["seq"], reader=reader)
                files = {entry["path"]: entry for entry in result["files"]}
                for name in ("verbatim.json", "edited.json"):
                    self.assertNotIn(name, files)
                self.assertEqual((files["normal-new.txt"]["orig_path"], files["normal-new.txt"]["redacted"],
                                  files["normal-new.txt"]["additions"], files["normal-new.txt"]["deletions"]),
                                 ("normal-old.txt", False, 1, 1))
                self.assertNotIn("sk-123456", result["diff"])
                self.assertIn("-before\n+after\n", result["diff"])
                if committed:
                    self.git("reset", "--hard", "HEAD~1")
                else:
                    self.git("reset", "--hard", "HEAD")

        # Unstaged filesystem rename+edit (never git-added) must not leak into after.tree or .git/objects.
        edited_unstaged = b'{"api_key": "sk-1234567890abcdef", "region": "test-unstaged-west-1"}\n'
        thread = f"{THREAD}-unstaged"
        base = snapshot_tree(self.repo)
        create_checkpoint(self.repo, thread, "before", tree=base)
        (self.repo / "secrets.json").rename(self.repo / "edited.json")
        (self.repo / "edited.json").write_bytes(edited_unstaged)
        (self.repo / "normal-old.txt").rename(self.repo / "normal-new.txt")
        (self.repo / "normal-new.txt").write_bytes(public + b"after\n")
        after = create_checkpoint(self.repo, thread, "after", base_tree=base)
        after_names = self.git("ls-tree", "-r", "--name-only", after["tree"]).splitlines()
        self.assertNotIn("edited.json", after_names)
        self.assertNotIn("secrets.json", after_names)
        raw = b"blob %d\0" % len(edited_unstaged) + edited_unstaged
        digest = sha1(raw).hexdigest()
        self.assertFalse((self.repo / ".git" / "objects" / digest[:2] / digest[2:]).exists())
        result = checkpoints.checkpoint_diff(self.repo, thread, after["seq"], reader=reader)
        self.assertNotIn("sk-123456", result["diff"])
        self.assertIn("-before\n+after\n", result["diff"])

    def test_deduped_consecutive_turns_keep_restricted_redaction_and_clean_trees(self):
        package = Path(__file__).resolve().parents[2] / "git-diff" / "hyperade_git_diff"
        spec = spec_from_file_location("fixture_git_diff_dedup", package / "__init__.py")
        diff = module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: diff}):
            spec.loader.exec_module(diff)
        reader = diff.reader

        secret = b'{"api_key": "sk-1234567890abcdef"}\n'
        edited = b'{"api_key": "sk-1234567890abcdef", "region": "test-us-east-1"}\n'
        public = "".join(f"public-line-{i}\n" for i in range(10)).encode()
        (self.repo / "secrets.json").write_bytes(secret)
        (self.repo / "normal-old.txt").write_bytes(public + b"before\n")
        (self.repo / "notes.txt").write_bytes(b"turn-0\n")
        self.git("add", "-A")
        self.git("commit", "-m", "initial")

        # Turn 1 edits only an ordinary file and stores `after`.
        base1 = snapshot_tree(self.repo)
        (self.repo / "notes.txt").write_bytes(b"turn-1\n")
        after1 = create_checkpoint(self.repo, THREAD, "after", base_tree=base1)
        # Turn 2 `before` matches Turn 1 `after.tree` and HEAD, so `_store` deduplicates it to None.
        base2 = snapshot_tree(self.repo)
        self.assertEqual(base2, after1["tree"])
        self.assertIsNone(create_checkpoint(self.repo, THREAD, "before", tree=base2))
        (self.repo / "secrets.json").unlink()
        (self.repo / "verbatim.json").write_bytes(secret)
        (self.repo / "edited.json").write_bytes(edited)
        (self.repo / "normal-old.txt").rename(self.repo / "normal-new.txt")
        (self.repo / "normal-new.txt").write_bytes(public + b"after\n")
        self.git("add", "-A")
        self.git("commit", "-m", "turn 2 rename and commit")
        after2 = create_checkpoint(self.repo, THREAD, "after", base_tree=base2)
        after2_names = self.git("ls-tree", "-r", "--name-only", after2["tree"]).splitlines()
        for forbidden in ("secrets.json", "verbatim.json", "edited.json"):
            self.assertNotIn(forbidden, after2_names)
        result = checkpoints.checkpoint_diff(self.repo, THREAD, after2["seq"], reader=reader)
        files = {entry["path"]: entry for entry in result["files"]}
        self.assertEqual((files["normal-new.txt"]["orig_path"], files["normal-new.txt"]["redacted"],
                          files["normal-new.txt"]["additions"], files["normal-new.txt"]["deletions"]),
                         ("normal-old.txt", False, 1, 1))
        self.assertNotIn("sk-123456", result["diff"])

        # Even if a legacy tree already contained verbatim/edited copies after a deduped before,
        # checkpoint_diff still traces HEAD from Turn 1's `after` checkpoint and redacts both.
        legacy = create_checkpoint(self.repo, THREAD, "after", base_tree=base2, tree=self.git("write-tree"))
        legacy_result = checkpoints.checkpoint_diff(self.repo, THREAD, legacy["seq"], reader=reader)
        legacy_files = {entry["path"]: entry for entry in legacy_result["files"]}
        for name in ("verbatim.json", "edited.json"):
            self.assertEqual((legacy_files[name]["redacted"], legacy_files[name]["diff"],
                              legacy_files[name]["additions"], legacy_files[name]["deletions"]), (True, "", 0, 0))
        self.assertNotIn("sk-123456", legacy_result["diff"])

        # Committing a new restricted file between Turn 1 and Turn 2 without changing public tree
        # must preserve Turn 2's HEAD so renaming it away still stays clean and redacted.
        secret2 = b'{"token": "tok-abcdef0123456789"}\n'
        edited2 = b'{"token": "tok-abcdef0123456789", "region": "test-us-west-2"}\n'
        thread2 = THREAD + "-new-secret"
        b1 = snapshot_tree(self.repo)
        (self.repo / "notes.txt").write_bytes(b"turn-1b\n")
        a1 = create_checkpoint(self.repo, thread2, "after", base_tree=b1)
        (self.repo / "secrets.json").write_bytes(secret2)
        self.git("add", "--", "secrets.json")
        self.git("commit", "-m", "add new secret")
        b2 = snapshot_tree(self.repo)
        self.assertEqual(b2, a1["tree"])
        self.assertIsNotNone(create_checkpoint(self.repo, thread2, "before", tree=b2))
        (self.repo / "secrets.json").unlink()
        (self.repo / "moved2.json").write_bytes(edited2)
        self.git("add", "-A")
        self.git("commit", "-m", "rename new secret")
        a2 = create_checkpoint(self.repo, thread2, "after", base_tree=b2)
        self.assertNotIn("moved2.json", self.git("ls-tree", "-r", "--name-only", a2["tree"]).splitlines())
        res2 = checkpoints.checkpoint_diff(self.repo, thread2, a2["seq"], reader=reader)
        self.assertNotIn("tok-abcdef", res2["diff"])

    def test_displaced_credentials_not_generic_flags_protect_public_candidates(self):
        url = b"postgres://user:pass@host/db"
        (self.repo / ".env").write_bytes(b"DEBUG=1\nPORT=80\nDATABASE_URL=" + url + b"\n")
        (self.repo / ".env.flags").write_bytes(b"REQUIRE_PASSWORD=true\nENABLE_COOKIE=1\nTOKEN=none\nKEY=x\n")
        (self.repo / "secrets.json").write_bytes(b'{"use_api_key":true,"token":false,"password":8080}')
        (self.repo / ".env.rotation").write_bytes(b"API_KEY=old\nDATABASE_URL=" + url + b"\nJWT_SIGNING=fixture-sig\n")
        (self.repo / ".env.body").write_bytes(b"API_KEY=old-value\nTENANT=alpha-west\nBUCKET=project-export\n")
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        for path in (*self.repo.glob(".env*"), self.repo / "secrets.json"):
            path.unlink()
        public = {"defaults.ini": b"DEBUG=1\nPORT=80\n", "flags.json": b'{"enabled":true,"other":false,"port":8080}',
                  "normal.ini": b"VISIBLE=true\nPORT=1\nMODE=none\nUNIT=x\n"}
        hidden = {"app.ini": b"DATABASE_URL=" + url + b"\n",
                  "rotated.ini": b"API_KEY=new\nDATABASE_URL=" + url + b"\nJWT_SIGNING=fixture-sig\n",
                  "body.ini": b"API_KEY=rotated-value\nTENANT=alpha-west\nBUCKET=project-export\n",
                  "signing.txt": b"fixture-sig\n", "connection.txt": url + b"\n"}
        for name, data in {**public, **hidden}.items():
            (self.repo / name).write_bytes(data)
        self.git("add", "-A")
        reader = self._diff_reader()
        row = create_checkpoint(self.repo, THREAD, "after", tree=self.git("write-tree"), base_tree=base)
        for view in (reader.workspace_summary(self.repo, timeout=15),
                     reader.workspace_diff(self.repo, scope="staged", timeout=15),
                     checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)):
            files = {entry["path"]: entry["redacted"] for entry in view["files"]}
            for name in (*public, *hidden):
                with self.subTest(name=name):
                    self.assertEqual(files[name], name in hidden)
            self.assertNotIn("user:pass", str(view))
            self.assertNotIn("fixture-sig", str(view))
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (3, 7, 0))
        names = self.git("ls-tree", "-r", "--name-only", snapshot_tree(self.repo)).splitlines()
        self.assertEqual(set(names), {".gitignore", "tracked", *public})

    def test_oversized_blob_on_either_side_fails_closed_without_aborting(self):
        huge = b"x" * ((16 << 20) + 1)
        reader = self._diff_reader()
        for source, target in ((huge, b"edited\n"), (b"API_KEY=fixture\n", huge)):
            with self.subTest(oversized_source=source is huge):
                (self.repo / ".env").write_bytes(source)
                (self.repo / "out").unlink(missing_ok=True)
                self.initial()
                base = self.git("rev-parse", "HEAD^{tree}")
                (self.repo / ".env").unlink()
                (self.repo / "out").write_bytes(target)
                self.git("add", "-A")
                result = reader.workspace_diff(self.repo, "out", scope="staged", timeout=15)
                self.assertEqual((result["redacted"], result["diff"]), (True, ""))
                self.assertNotIn("out", self.git("ls-tree", "-r", "--name-only", snapshot_tree(self.repo)).splitlines())
                row = create_checkpoint(self.repo, THREAD, "after", tree=self.git("write-tree"), base_tree=base)
                self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (0, 0, 0))

    def test_raw_head_to_filtered_snapshot_does_not_invent_private_deletions(self):
        self.git("config", "core.symlinks", "false")
        (self.repo / ".env").write_bytes(b"API_KEY=untouched\n")
        (self.repo / "link").write_bytes(b"public/target")
        self.initial()
        self.git("update-index", "--cacheinfo", "120000", self.git("rev-parse", "HEAD:link"), "link")
        self.git("commit", "-m", "store symlink")
        base = self.git("rev-parse", "HEAD^{tree}")
        self.assertEqual(self.git("status", "--porcelain"), "")
        (self.repo / "guide.txt").write_bytes(b"public/target\nsee also docs\n")
        (self.repo / "path.txt").write_bytes(b"public/target")
        (self.repo / "example.ini").write_bytes(b"API_KEY=untouched\nMODE=example\n")
        row = create_checkpoint(self.repo, THREAD, "after", base_tree=base)
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (3, 5, 0))
        diff = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        visible = {f["path"]: f["orig_path"] for f in diff["files"] if not f["redacted"]}
        self.assertEqual(visible, {"guide.txt": None, "path.txt": None, "example.ini": None})
        self.assertEqual((diff["additions"], diff["deletions"]), (5, 0))

    def test_public_stats_rematch_a_template_displaced_by_a_private_deletion(self):
        template = b"# common public defaults\n" * 40
        (self.repo / ".env").write_bytes(template + b"API_KEY=fixture\n")
        (self.repo / "old.ini").write_bytes(template + b"old-public-option=enabled\n" * 10)
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        (self.repo / ".env").unlink()
        (self.repo / "old.ini").unlink()
        (self.repo / "defaults.ini").write_bytes(template + b"new-public-option=enabled\n")
        (self.repo / "settings.ini").write_bytes(b"API_KEY=fixture\n" + b"other=option\n" * 40)
        self.git("add", "-A")
        self.assertIn(".env\tdefaults.ini", self.git("diff", "--cached", "--name-status", "-M"))
        tree = self.git("write-tree")
        index = self.index.read_bytes()
        row = create_checkpoint(self.repo, THREAD, "after", tree=tree, base_tree=base)
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 1, 10))
        diff = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        public, = [f for f in diff["files"] if not f["redacted"]]
        self.assertEqual((public["orig_path"], public["path"]), ("old.ini", "defaults.ini"))
        self.assertEqual((diff["additions"], diff["deletions"]), (1, 10))
        self.assertEqual(self.index.read_bytes(), index)

    def test_workspace_diff_inherits_committed_move_across_a_deduplicated_third_turn(self):
        (self.repo / ".env").write_bytes(b"API_KEY=fixture\n")
        self.initial()
        base = snapshot_tree(self.repo)
        self.file.write_bytes(b"first turn\n")
        first = create_checkpoint(self.repo, THREAD, "after", base_tree=base)
        base = snapshot_tree(self.repo)
        self.assertEqual(base, first["tree"])
        self.assertIsNone(create_checkpoint(self.repo, THREAD, "before", tree=base))
        self.git("mv", ".env", "settings.ini")
        self.git("commit", "-m", "second turn")
        second = create_checkpoint(self.repo, THREAD, "after", base_tree=base)
        self.assertNotIn("settings.ini", self.git("ls-tree", "-r", "--name-only", second["tree"]))
        base = snapshot_tree(self.repo)
        self.assertEqual(base, second["tree"])
        self.assertIsNone(create_checkpoint(self.repo, THREAD, "before", tree=base))
        (self.repo / "settings.ini").write_bytes(b"API_KEY = fixture\n")
        reader = self._diff_reader()
        for scope in ("unstaged", "all", "staged"):
            if scope == "staged":
                self.git("add", "settings.ini")
            with self.subTest(scope=scope):
                view = reader.workspace_diff(self.repo, "settings.ini", scope=scope, timeout=15)
                self.assertEqual((view["redacted"], view["diff"]), (True, ""))
                self.assertNotIn("fixture", str(view))
                self.assertTrue(reader.workspace_summary(self.repo, timeout=15)["files"][0]["redacted"])
        self.assertEqual(snapshot_tree(self.repo), base)
        self.git("checkout", "HEAD~1", "--", ".env")
        (self.repo / "guide.txt").write_bytes(b"API_KEY = fixture\n")
        self.assertFalse(reader.workspace_diff(self.repo, "guide.txt", timeout=15)["redacted"])

    def test_workspace_diff_uses_checkpoint_index_source_after_add_all(self):
        self.initial()
        private = self.repo / ".env"
        private.write_bytes(b"API_KEY=index-fixture\n")
        self.git("add", ".env")
        create_checkpoint(self.repo, THREAD)
        private.rename(self.repo / "settings.ini").write_bytes(b"API_KEY = index-fixture\n")
        self.git("add", "-A")
        self.assertEqual(self.git("diff", "--cached", "--name-status"), "A\tsettings.ini")
        reader = self._diff_reader()
        for view in (reader.workspace_summary(self.repo), reader.workspace_diff(self.repo, scope="staged")):
            row, = view["files"]
            self.assertTrue(row["redacted"])
            self.assertNotIn("index-fixture", str(view))

    def test_unchanged_public_tree_keeps_new_removal_before_commit(self):
        (self.repo / ".env").write_bytes(b"API_KEY=fixture\n")
        self.initial()
        before = create_checkpoint(self.repo, THREAD)
        self.git("mv", ".env", "settings.ini")
        after = create_checkpoint(self.repo, THREAD, "after", base_tree=before["tree"])
        self.assertIsNotNone(after)
        self.assertEqual((after["tree"], after["files_changed"]), (before["tree"], 0))
        self.assertIsNone(create_checkpoint(self.repo, THREAD))
        self.git("commit", "-m", "commit after capture")
        (self.repo / "settings.ini").write_bytes(b"API_KEY = fixture\n")
        view = self._diff_reader().workspace_diff(self.repo, "settings.ini")
        self.assertEqual((view["redacted"], view["diff"]), (True, ""))
        self.assertEqual(snapshot_tree(self.repo), before["tree"])

    def test_connection_and_quoted_values_survive_config_wrappers(self):
        url = "postgres://user:pass@host/db"
        quoted = "marker # inside ; still inside"
        (self.repo / ".env").write_bytes(f'DATABASE_URL={url}\nAPI_KEY="{quoted}"\n'.encode())
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        (self.repo / ".env").unlink()
        hidden = {"compose.yml": f"environment:\n  - DATABASE_URL={url}\n",
                  "array.json": json.dumps([f"DATABASE_URL={url}"]),
                  "nested.json": json.dumps({"environment": [f"DATABASE_URL={url}?sslmode=require"]}),
                  "app.ini": f"DATABASE_URL={url}?sslmode=require\n",
                  "quoted.json": json.dumps({"other": quoted})}
        for path, text in hidden.items():
            (self.repo / path).write_bytes(text.encode())
        (self.repo / "guide.txt").write_bytes(b"marker\npostgres://host/db?sslmode=require\n")
        reader = self._diff_reader()
        live = reader.workspace_diff(self.repo, include_untracked=True, timeout=15)
        self.git("add", "-A")
        row = create_checkpoint(self.repo, THREAD, "after", base_tree=base, tree=self.git("write-tree"))
        for view in (live, reader.workspace_diff(self.repo, scope="staged", timeout=15),
                     checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)):
            files = {f["path"]: f["redacted"] for f in view["files"]}
            for path in hidden:
                with self.subTest(path=path):
                    self.assertTrue(files[path])
            self.assertFalse(files["guide.txt"])
            self.assertNotIn("user:pass", view["diff"])
            self.assertNotIn(quoted, view["diff"])
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 2, 0))
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", snapshot_tree(self.repo)).splitlines(),
                         [".gitignore", "guide.txt", "tracked"])

    def test_restored_symlink_with_new_oid_cannot_claim_a_public_copy(self):
        self.git("config", "core.symlinks", "false")
        self.initial()

        def link_to(target):
            (self.repo / "link").write_bytes(target)
            blob = self.git("hash-object", "-w", "link")
            self.git("update-index", "--add", "--cacheinfo", "120000", blob, "link")
            self.git("commit", "-m", "install link")
            return self.git("rev-parse", "HEAD^{tree}")

        old = link_to(b"docs/v1")
        self.git("rm", "link")
        self.git("commit", "-m", "remove link")
        create_checkpoint(self.repo, THREAD, "after", base_tree=old)
        current = link_to(b"docs/v2")
        self.assertEqual(self.git("status", "--porcelain"), "")
        (self.repo / "guide.txt").write_bytes(b"docs/v2")
        (self.repo / "old-copy.txt").write_bytes(b"docs/v1")
        row = create_checkpoint(self.repo, THREAD, "after", base_tree=current)
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 1, 0))
        view = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        guide, = view["files"]
        self.assertEqual((guide["path"], guide["orig_path"], guide["redacted"]), ("guide.txt", None, False))
        self.assertEqual((view["additions"], view["deletions"]), (1, 0))
        self.assertIn("+docs/v2", view["diff"])

    def test_committed_move_is_hidden_before_the_next_checkpoint(self):
        (self.repo / ".env").write_bytes(b"API_KEY=fixture\n")
        (self.repo / ".env.local").write_bytes(b"API_KEY=unchanged\n")
        self.initial()
        before = create_checkpoint(self.repo, THREAD)
        self.git("mv", ".env", "settings.ini")
        self.git("commit", "-m", "rename between captures")
        (self.repo / "settings.ini").write_bytes(b"API_KEY=fixture\nDEBUG=1\n")
        (self.repo / "public.ini").write_bytes(b"API_KEY=unchanged\n")
        reader = self._diff_reader()
        for scope in ("all", "unstaged", "staged"):
            if scope == "staged":
                self.git("add", "-A")
            with self.subTest(scope=scope):
                result = reader.workspace_diff(self.repo, scope=scope, include_untracked=True, timeout=15)
                flags = {f["path"]: f["redacted"] for f in result["files"]}
                self.assertEqual(flags, {"settings.ini": True, "public.ini": False})
                self.assertNotIn("fixture", result["diff"])
                self.assertIn("+API_KEY=unchanged", result["diff"])
        self.assertEqual(list_checkpoints(self.repo, THREAD), [before])
        self.assertNotIn("settings.ini", self.git("ls-tree", "-r", "--name-only", snapshot_tree(self.repo)))

    def test_deleted_gitlinks_never_supply_blob_evidence(self):
        self.initial()
        commit = self.git("rev-parse", "HEAD")
        for name in ("module", ".env"):
            (self.repo / name).mkdir()
            self.git("update-index", "--add", "--cacheinfo", "160000", commit, name)
        self.git("commit", "-m", "track two gitlinks")
        create_checkpoint(self.repo, THREAD)
        for name in ("module", ".env"):
            (self.repo / name).rmdir()
        self.file.write_bytes(b"public update\n")
        # The protected gitlink is still in the real index, but missing on disk.
        tree = snapshot_tree(self.repo)
        self.assertEqual(self.git("ls-tree", "--name-only", tree).splitlines(), [".gitignore", "tracked"])
        self.git("update-index", "--force-remove", "--", "module", ".env")
        self.git("commit", "-m", "remove gitlinks")
        reader = self._diff_reader()
        # Some Git versions omit gitlink deletions with the default ignore policy.
        # Also exercise the actual 160000 D records from Git, without mocking OIDs.
        for flags in (reader._DIFF, (*reader._DIFF, "--ignore-submodules=none")):
            with self.subTest(flags=flags), patch.object(reader, "_DIFF", flags):
                self.assertIn("+public update", reader.workspace_diff(self.repo)["diff"])
                row, = reader.workspace_summary(self.repo)["files"]
                self.assertEqual((row["path"], row["redacted"]), ("tracked", False))
        after = create_checkpoint(self.repo, THREAD, "after")
        self.assertEqual((after["tree"], after["files_changed"]), (tree, 1))

    def test_regular_file_replacing_index_gitlink_uses_live_content(self):
        (self.repo / ".env").write_bytes(b"TOKEN=removed-fixture\n")
        self.initial()
        self.git("update-index", "--add", "--cacheinfo", "160000", self.git("rev-parse", "HEAD"), "module")
        self.git("commit", "-m", "track gitlink")
        before = create_checkpoint(self.repo, THREAD)
        (self.repo / ".env").unlink()
        module = self.repo / "module"
        module.write_bytes(b"TOKEN = removed-fixture\n")
        self.assertEqual(snapshot_tree(self.repo), before["tree"])
        module.write_bytes(b"regular replacement\n")
        self.file.write_bytes(b"public edit\n")
        index = self.index.read_bytes()
        reader = self._diff_reader()
        self.assertIn("+public edit", reader.workspace_diff(self.repo)["diff"])
        self.assertTrue(reader.workspace_summary(self.repo)["dirty"])
        tree = snapshot_tree(self.repo)
        self.assertEqual(self.git("show", tree + ":module"), "regular replacement")
        self.assertEqual(create_checkpoint(self.repo, THREAD, "after")["tree"], tree)
        self.assertEqual(self.index.read_bytes(), index)

    def test_replacement_at_same_path_does_not_cancel_committed_source(self):
        env = self.repo / ".env"
        env.write_bytes(b"API_KEY=previous-fixture\n")
        self.initial()
        before = create_checkpoint(self.repo, THREAD)
        self.git("mv", ".env", "settings.ini")
        self.git("commit", "-m", "move prior config")
        env.write_bytes(b"API_KEY=current-fixture\n")
        self.git("add", ".env")
        self.assertNotEqual(self.git("rev-parse", ":.env"), self.git("rev-parse", "HEAD~1:.env"))
        (self.repo / "settings.ini").write_bytes(b"API_KEY=previous-fixture\nDEBUG=1\n")
        reader = self._diff_reader()
        for view in (reader.workspace_diff(self.repo), reader.workspace_summary(self.repo)):
            files = {f["path"]: f["redacted"] for f in view["files"]}
            self.assertTrue(files["settings.ini"])
            self.assertNotIn("previous-fixture", str(view))
        self.assertEqual(snapshot_tree(self.repo), before["tree"])
        after = create_checkpoint(self.repo, THREAD, "after")
        self.assertEqual((after["tree"], after["files_changed"]), (before["tree"], 0))
        self.git("add", "settings.ini")
        staged = reader.workspace_diff(self.repo, "settings.ini", scope="staged")
        self.assertEqual((staged["redacted"], staged["diff"]), (True, ""))
        raw = create_checkpoint(self.repo, THREAD, "after", tree=self.git("write-tree"))
        diff = checkpoints.checkpoint_diff(self.repo, THREAD, raw["seq"], reader=reader)
        self.assertTrue(next(f for f in diff["files"] if f["path"] == "settings.ini")["redacted"])
        self.assertNotIn("previous-fixture", str(diff))

    def test_index_only_source_survives_replacement_at_same_path(self):
        self.initial()
        env = self.repo / ".env"
        env.write_bytes(b"API_KEY=index-fixture\n")
        self.git("add", ".env")
        before = create_checkpoint(self.repo, THREAD)
        env.rename(self.repo / "settings.ini").write_bytes(b"API_KEY = index-fixture\n")
        env.write_bytes(b"API_KEY=new-fixture\n")
        self.git("add", "-A")
        view = self._diff_reader().workspace_diff(self.repo, "settings.ini", scope="staged")
        self.assertEqual((view["redacted"], view["diff"]), (True, ""))
        self.assertEqual(create_checkpoint(self.repo, THREAD, "after")["tree"], before["tree"])

    def test_numeric_password_survives_config_spacing(self):
        env = self.repo / ".env"
        env.write_bytes(b'DB_PASSWORD="827459162835"\n')
        self.initial()
        before = create_checkpoint(self.repo, THREAD)
        env.rename(self.repo / "settings.ini").write_bytes(b'DB_PASSWORD = "827459162835"\n')
        reader = self._diff_reader()
        live = reader.workspace_diff(self.repo, "settings.ini")
        self.assertEqual((live["redacted"], live["diff"]), (True, ""))
        self.git("add", "-A")
        self.assertEqual(snapshot_tree(self.repo), before["tree"])
        raw = create_checkpoint(self.repo, THREAD, "after", tree=self.git("write-tree"))
        self.assertEqual((raw["files_changed"], raw["additions"], raw["deletions"]), (0, 0, 0))
        for view in (reader.workspace_diff(self.repo, scope="staged"),
                     checkpoints.checkpoint_diff(self.repo, THREAD, raw["seq"], reader=reader)):
            row = next(f for f in view["files"] if f["path"] == "settings.ini")
            self.assertEqual((row["redacted"], row["diff"]), (True, ""))
            self.assertNotIn("827459162835", str(view))

    def test_sort_key_alone_cannot_hide_existing_public_schema(self):
        env = self.repo / ".env"
        env.write_bytes(b"SORT_KEY=created_at\nDEBUG=true\nPORT=8080\n")
        fields = self.repo / "fields.json"
        fields.write_bytes(b'{"sort_key": "created_at", "columns": ["id"]}\n')
        self.initial()
        create_checkpoint(self.repo, THREAD)
        env.unlink()
        fields.write_bytes(b'{"sort_key": "created_at", "columns": ["id", "title"]}\n')
        self.git("add", "-A")
        reader = self._diff_reader()
        after = create_checkpoint(self.repo, THREAD, "after")
        self.assertEqual((after["files_changed"], after["additions"], after["deletions"]), (1, 1, 1))
        self.assertEqual(self.git("show", after["tree"] + ":fields.json"), fields.read_text().strip())
        for view in (reader.workspace_diff(self.repo, scope="staged"),
                     checkpoints.checkpoint_diff(self.repo, THREAD, after["seq"], reader=reader)):
            row = next(f for f in view["files"] if f["path"] == "fields.json")
            self.assertFalse(row["redacted"])
            self.assertIn('"title"', row["diff"])

    def test_one_common_format_option_cannot_hide_public_columns(self):
        env = self.repo / ".env"
        env.write_bytes(b"SORT_KEY=created_at\nFORMAT=json\nDEBUG=true\nPORT=8080\n")
        fields = self.repo / "fields.json"
        fields.write_bytes(b'{"format": "json", "columns": ["id"]}\n')
        self.initial()
        create_checkpoint(self.repo, THREAD)
        env.unlink()
        fields.write_bytes(b'{"format": "json", "columns": ["id", "title"]}\n')
        self.git("add", "-A")
        reader = self._diff_reader()
        live = reader.workspace_diff(self.repo, "fields.json")
        self.assertFalse(live["redacted"])
        self.assertIn('"title"', live["diff"])
        tree = snapshot_tree(self.repo)
        self.assertEqual(self.git("show", tree + ":fields.json"), fields.read_text().strip())
        row = create_checkpoint(self.repo, THREAD)
        self.assertEqual((row["tree"], row["files_changed"], row["additions"], row["deletions"]), (tree, 1, 1, 1))
        diff = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)
        self.assertEqual(diff["diff"], live["diff"])

    def test_short_password_requires_the_same_real_credential_field(self):
        env = self.repo / ".env"
        env.write_bytes(b'DB_PASSWORD="82745"\n')
        flags = self.repo / ".env.flags"
        flags.write_bytes(b'API_KEY=" 7 "\nENABLE_TOKEN=1\nREQUIRE_PASSWORD=1\nUSE_KEY=1\nTOKEN=false\n')
        self.initial()
        before = create_checkpoint(self.repo, THREAD)
        env.rename(self.repo / "settings.ini").write_bytes(b'DB_PASSWORD = "82745"\n')
        flags.unlink()
        (self.repo / "tiny.ini").write_bytes(b"API_KEY = 7\n")
        (self.repo / "public.ini").write_bytes(b"COUNT=7\nENABLE_TOKEN=1\nREQUIRE_PASSWORD=1\nUSE_KEY=1\nTOKEN=false\n")
        reader = self._diff_reader()
        live = reader.workspace_diff(self.repo, include_untracked=True)
        self.git("add", "-A")
        row = create_checkpoint(self.repo, THREAD, tree=self.git("write-tree"), base_tree=before["tree"])
        for view in (live, reader.workspace_diff(self.repo, scope="staged"),
                     checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)):
            files = {f["path"]: f for f in view["files"]}
            for name in ("settings.ini", "tiny.ini"):
                self.assertEqual((files[name]["redacted"], files[name]["diff"]), (True, ""))
            self.assertNotIn("82745", str(view))
            self.assertIn("+COUNT=7", files["public.ini"]["diff"])
        self.assertEqual(self.git("ls-tree", "--name-only", snapshot_tree(self.repo)).splitlines(),
                         [".gitignore", "public.ini", "tracked"])

    def test_unborn_checkpoint_retains_displaced_index_blob_after_first_commit(self):
        env = self.repo / ".env"
        env.write_bytes(b"API_KEY=unborn-fixture\n")
        self.git("add", ".env")
        before = create_checkpoint(self.repo, THREAD)
        self.git("mv", ".env", "settings.ini")
        env.write_bytes(b"API_KEY=current-fixture\n")
        self.git("add", ".env")
        self.git("commit", "-m", "first commit with replacement")
        (self.repo / "settings.ini").write_bytes(b"API_KEY=unborn-fixture\nDEBUG=1\n")
        reader = self._diff_reader()
        view = reader.workspace_diff(self.repo, "settings.ini")
        self.assertEqual((view["redacted"], view["diff"]), (True, ""))
        self.assertTrue(reader.workspace_summary(self.repo)["files"][0]["redacted"])
        self.assertEqual(snapshot_tree(self.repo), before["tree"])
        self.assertEqual(create_checkpoint(self.repo, THREAD)["tree"], before["tree"])
        (self.repo / "guide.ini").write_bytes(b"API_KEY=current-fixture\n")
        self.assertFalse(reader.workspace_diff(self.repo, "guide.ini")["redacted"])

    def test_default_checkpoint_hides_exact_move_into_filtered_path(self):
        (self.repo / "settings.ini").write_bytes(b"API_KEY=reverse-fixture\n")
        # A pre-existing restricted copy is not an incoming move of 'tracked'.
        (self.repo / ".env.static").write_bytes(b"original\n")
        self.initial()
        create_checkpoint(self.repo, THREAD)
        self.git("mv", "settings.ini", ".env")
        self.file.unlink()
        index = self.index.read_bytes()
        row = create_checkpoint(self.repo, THREAD)
        self.assertEqual(self.index.read_bytes(), index)
        self.assertEqual(self.git("ls-tree", "--name-only", row["tree"]), ".gitignore")
        diff = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        files = {f["path"]: f for f in diff["files"]}
        self.assertEqual((files["settings.ini"]["redacted"], files["settings.ini"]["diff"]), (True, ""))
        self.assertNotIn("reverse-fixture", str(diff))
        self.assertIn("-original", files["tracked"]["diff"])
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 0, 1))

    def test_single_record_moves_normalize_endings_and_complete_configs(self):
        self.git("config", "core.autocrlf", "false")
        cases = {
            "service.key": ("plain.txt", b"my-opaque-token\r\n", b"my-opaque-token"),
            "client.token": ("unix.txt", b"fixture-unix\r\n", b"fixture-unix\n"),
            "secrets.json": ("pretty.json", b'{"db_pass":"fixture-only"}', b'{\n  "db_pass": "fixture-only"\n}\n'),
            ".env": ("settings.ini", b"DB_PASS=fixture-ini\n", b"DB_PASS = fixture-ini\n"),
            ".env.local": ("single.ini", b"RESOURCE=fixture-resource\n", b'RESOURCE = "fixture-resource"\n'),
        }
        for path, (_, original, _) in cases.items():
            (self.repo / path).write_bytes(original)
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        for path, (dest, _, edited) in cases.items():
            (self.repo / path).rename(self.repo / dest).write_bytes(edited)
        reader = self._diff_reader()
        live = reader.workspace_diff(self.repo, include_untracked=True, timeout=15)
        self.git("add", "-A")
        row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=self.git("write-tree"))
        for view in (live, reader.workspace_diff(self.repo, scope="staged", timeout=15),
                     checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)):
            files = {f["path"]: f for f in view["files"]}
            for dest, _, _ in cases.values():
                with self.subTest(dest=dest):
                    self.assertEqual((files[dest]["redacted"], files[dest]["diff"]), (True, ""))
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (0, 0, 0))
        self.assertEqual(self.git("ls-tree", "--name-only", snapshot_tree(self.repo)).splitlines(),
                         [".gitignore", "tracked"])

    def test_format_and_encoding_need_a_majority_of_all_source_records(self):
        env = self.repo / ".env"
        env.write_bytes(b"SORT_KEY=created_at\nFORMAT=json\nENCODING=utf-8\nDEBUG=true\nPORT=8080\n")
        fields = self.repo / "fields.json"
        config = {"sort_key": "created_at", "format": "json", "encoding": "utf-8", "columns": ["id"]}
        fields.write_bytes(json.dumps(config).encode())
        self.initial()
        create_checkpoint(self.repo, THREAD)
        env.unlink()
        config["columns"].append("title")
        fields.write_bytes(json.dumps(config).encode())
        self.git("add", "-A")
        reader = self._diff_reader()
        row = create_checkpoint(self.repo, THREAD)
        for view in (reader.workspace_diff(self.repo, "fields.json"),
                     checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=reader)):
            self.assertFalse(view["redacted"])
            self.assertIn('"title"', view["diff"])
        self.assertEqual(json.loads(self.git("show", row["tree"] + ":fields.json")), config)
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 1, 1))

    def test_unstaged_replacement_displaces_only_the_indexed_identity(self):
        env = self.repo / ".env"
        env.write_bytes(b"DB_PASSWORD=old-fixture\n")
        self.initial()
        local = self.repo / ".env.local"
        local.write_bytes(b"API_KEY=index-fixture\n")
        self.git("add", ".env.local")
        create_checkpoint(self.repo, THREAD)
        env.rename(self.repo / "settings.ini")
        local.rename(self.repo / "other.ini")
        env.write_bytes(b"DB_PASSWORD=replacement\n")
        local.write_bytes(b"API_KEY=new-value\n")
        (self.repo / "guide.ini").write_bytes(b"DB_PASSWORD=replacement\n")
        self.assertEqual(self.git("diff", "--name-status").splitlines(), ["M\t.env", "M\t.env.local"])
        index = self.index.read_bytes()
        reader = self._diff_reader()
        for view in (reader.workspace_summary(self.repo), reader.workspace_diff(self.repo, include_untracked=True)):
            flags = {f["path"]: f["redacted"] for f in view["files"]}
            self.assertTrue(flags["settings.ini"] and flags["other.ini"])
            self.assertFalse(flags["guide.ini"])
            self.assertNotIn("fixture", str(view))
        tree = snapshot_tree(self.repo)
        self.assertEqual(self.git("ls-tree", "--name-only", tree).splitlines(), [".gitignore", "guide.ini", "tracked"])
        self.assertEqual(create_checkpoint(self.repo, THREAD)["tree"], tree)
        self.assertEqual(self.index.read_bytes(), index)

    def test_reverse_moves_match_crlf_snapshot_and_restaged_spacing(self):
        self.git("config", "core.autocrlf", "true")
        (self.repo / "settings.ini").write_bytes(b"DB_PASSWORD=fixture-crlf\r\n")
        (self.repo / "service.ini").write_bytes(b"API_KEY=fixture-spacing\r\n")
        self.initial()
        before = create_checkpoint(self.repo, THREAD)
        self.git("mv", "settings.ini", ".env")
        self.git("mv", "service.ini", ".env.local")
        (self.repo / ".env.local").write_bytes(b'API_KEY = "fixture-spacing"\r\n')
        self.git("add", ".env.local")
        for name, path in (("settings.ini", ".env"), ("service.ini", ".env.local")):
            self.assertNotEqual(self.git("rev-parse", before["tree"] + ":" + name), self.git("rev-parse", ":" + path))
        row = create_checkpoint(self.repo, THREAD)
        view = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        self.assertEqual({f["path"]: f["redacted"] for f in view["files"]},
                         {"settings.ini": True, "service.ini": True})
        self.assertEqual((view["diff"], view["additions"], view["deletions"]), ("", 0, 0))
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (0, 0, 0))

    def test_first_filtered_base_cannot_invent_an_incoming_private_copy(self):
        (self.repo / ".env.static").write_bytes(b"original\n")
        self.initial()
        base = snapshot_tree(self.repo)
        self.assertNotIn(".env.static", self.git("ls-tree", "--name-only", base))
        self.file.unlink()

        def check(tree=None):
            row = create_checkpoint(self.repo, THREAD, base_tree=base, tree=tree)
            view = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
            self.assertFalse(view["redacted"])
            self.assertIn("-original", view["diff"])
            self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 0, 1))

        check()
        self.git("add", "-u")
        check(self.git("write-tree"))  # The raw index exposes a synthetic addition.

    def test_replaced_private_copy_cannot_displace_saved_public_working_edit(self):
        env = self.repo / ".env"
        env.write_bytes(b"original\n")  # Same initial blob as the public tracked file.
        self.initial()
        before = create_checkpoint(self.repo, THREAD)
        env.write_bytes(b"replacement\n")
        self.file.write_bytes(b"public working edit\n")
        row = create_checkpoint(self.repo, THREAD)
        self.assertEqual(self.git("show", row["tree"] + ":tracked"), "public working edit")
        self.assertEqual(snapshot_tree(self.repo), row["tree"])
        undo = restore_checkpoint(self.repo, THREAD, before["seq"])["pre_restore"]
        self.assertEqual(self.file.read_bytes(), b"original\n")
        restore_checkpoint(self.repo, THREAD, undo["seq"])
        self.assertEqual(self.file.read_bytes(), b"public working edit\n")
        self.assertEqual(env.read_bytes(), b"replacement\n")

    def test_committed_ancestor_precedes_newer_unborn_checkpoint(self):
        env = self.repo / ".env"
        env.write_bytes(b"API_KEY=ancestor-fixture\n")
        self.initial()
        before = create_checkpoint(self.repo, THREAD)
        self.git("mv", ".env", "settings.ini")
        self.git("commit", "-m", "move on original lineage")
        tip = self.git("rev-parse", "HEAD")
        self.git("switch", "--orphan", "other-lineage")
        env.write_bytes(b"API_KEY=unrelated-fixture\n")
        self.git("add", ".env")
        create_checkpoint(self.repo, "other-thread")
        self.git("switch", "--detach", "--discard-changes", tip)
        (self.repo / "settings.ini").write_bytes(b"API_KEY=ancestor-fixture\nDEBUG=1\n")
        view = self._diff_reader().workspace_diff(self.repo, "settings.ini")
        self.assertEqual((view["redacted"], view["diff"]), (True, ""))
        self.assertEqual(snapshot_tree(self.repo), before["tree"])

    def test_pruned_index_only_history_does_not_block_public_changes(self):
        self.initial()
        (self.repo / ".env").write_bytes(b"API_KEY=discarded-fixture\n")
        self.git("add", ".env")
        oid = self.git("rev-parse", ":.env")
        create_checkpoint(self.repo, THREAD)
        self.git("rm", "-f", ".env")
        self.git("gc", "--quiet", "--prune=now")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("cat-file", "-t", oid)
        self.file.write_bytes(b"public update\n")
        view = self._diff_reader().workspace_diff(self.repo, "tracked", timeout=15)
        self.assertFalse(view["redacted"])
        self.assertIn("+public update", view["diff"])
        self.assertEqual(self.git("show", snapshot_tree(self.repo) + ":tracked"), "public update")

    def test_checkpoint_rename_limit_counts_only_the_public_matrix(self):
        common = b"unchanged\n" * 900
        (self.repo / "old").write_bytes(common + b"before\n" * 3)
        (self.repo / ".env").write_bytes(b"API_KEY=fixture\n")
        self.initial()
        base = self.git("rev-parse", "HEAD^{tree}")
        self.git("config", "diff.renameLimit", "1")
        self.git("mv", "old", "new")
        self.git("mv", ".env", "settings.ini")
        (self.repo / "new").write_bytes(common + b"replacement\n" * 36)
        (self.repo / "settings.ini").write_bytes(b"API_KEY = fixture\n")
        self.git("add", "-A")
        self.assertEqual(self.git("diff", "--cached", "-M", "--name-status", "--", "old", "new"), "R095\told\tnew")
        row = create_checkpoint(self.repo, THREAD, "after", base_tree=base, tree=self.git("write-tree"))
        self.assertEqual((row["files_changed"], row["additions"], row["deletions"]), (1, 36, 3))
        view = checkpoints.checkpoint_diff(self.repo, THREAD, row["seq"], reader=self._diff_reader())
        public, = [f for f in view["files"] if not f["redacted"]]
        self.assertEqual((public["orig_path"], public["path"]), ("old", "new"))
        self.assertEqual((view["additions"], view["deletions"]), (36, 3))
        self.assertNotIn("fixture", view["diff"])

    def test_restore_fails_closed_on_conflict_or_failed_protection(self):
        self.initial()
        name = self.repo / "plain"
        name.write_bytes(b"plain")
        create_checkpoint(self.repo, THREAD)
        (self.repo / ".gitignore").write_bytes(b"plain\n")
        name.write_bytes(b"now ignored")
        self.file.write_bytes(b"do not lose")
        with self.assertRaises(GitOpError):
            restore_checkpoint(self.repo, THREAD, 1)
        self.assertEqual(name.read_bytes(), b"now ignored")
        self.assertEqual(len(list_checkpoints(self.repo, THREAD)), 1)
        (self.repo / ".gitignore").write_bytes(b"*.ignored\n")
        with patch("hyperade_git_ops.checkpoint._store", side_effect=OSError("no space")), self.assertRaises(OSError):
            restore_checkpoint(self.repo, THREAD, 1)
        self.assertEqual(self.file.read_bytes(), b"do not lose")

    def test_file_directory_swaps_do_not_remove_ignored_children(self):
        self.initial()
        create_checkpoint(self.repo, THREAD)
        self.file.unlink()
        self.file.mkdir()
        child = self.file / "inside"
        child.write_bytes(b"nested")
        for name in ("keep.ignored", "secrets.json"):
            protected = self.file / name
            protected.write_bytes(b"keep")
            with self.assertRaises(GitOpError) as error:
                restore_checkpoint(self.repo, THREAD, 1)
            self.assertEqual(error.exception.code, "checkpoint_conflict")
            self.assertEqual(protected.read_bytes(), b"keep")
            self.assertEqual(child.read_bytes(), b"nested")
            protected.unlink()
        undo = restore_checkpoint(self.repo, THREAD, 1)["pre_restore"]
        self.assertEqual(self.file.read_bytes(), b"original\n")
        restore_checkpoint(self.repo, THREAD, undo["seq"])
        self.assertEqual(child.read_bytes(), b"nested")

    def test_private_home_is_not_a_checkpoint_workspace(self):
        home = self.root / "profile"
        home.mkdir()
        self.initial()
        private = home / ("." + "codex")
        self.repo.rename(private)
        with patch.object(Path, "home", return_value=home), self.assertRaises(GitOpError) as error:
            create_checkpoint(private, THREAD)
        self.assertEqual(error.exception.status, 403)

    def test_force_checkout_cannot_unlink_ignored_parent_file(self):
        parent = self.repo / "folder"
        parent.mkdir()
        (parent / "child").touch()
        create_checkpoint(self.repo, THREAD)
        (parent / "child").unlink()
        parent.rmdir()
        parent.write_bytes(b"must survive")
        (self.repo / ".gitignore").write_bytes(b"folder\n")
        with self.assertRaises(GitOpError):
            restore_checkpoint(self.repo, THREAD, 1)
        self.assertEqual(parent.read_bytes(), b"must survive")
        self.assertTrue((self.repo / ".gitignore").exists())

    def test_target_attributes_hooks_and_required_filters(self):
        self.initial()
        attrs = self.repo / ".gitattributes"
        attrs.write_bytes(b"tracked text eol=crlf filter=fixture\n")
        self.file.write_bytes(b"original\r\n")
        hooks = self.root / "custom"
        hooks.mkdir()
        hook = hooks / "reference-transaction"
        hook.write_bytes(b"#!/bin/sh\necho ran > hook-ran\n")
        hook.chmod(0o755)
        self.git("config", "core.hooksPath", str(hooks))
        for op in ("process", "smudge", "clean"):
            self.git("config", "filter.fixture." + op, "echo ran > filter-ran")
        self.git("config", "filter.fixture.required", "true")
        create_checkpoint(self.repo, THREAD)
        attrs.write_bytes(b"tracked text eol=lf\n")
        self.file.write_bytes(b"edited\n")
        restore_checkpoint(self.repo, THREAD, 1)
        self.assertEqual(self.file.read_bytes(), b"original\r\n")
        self.assertEqual(attrs.read_bytes(), b"tracked text eol=crlf filter=fixture\n")
        self.assertFalse((self.repo / "filter-ran").exists() or (self.repo / "hook-ran").exists())

    def test_raw_mixed_endings_and_ident_survive_protection_and_undo(self):
        self.initial()
        attrs = self.repo / ".gitattributes"
        attrs.write_bytes(b"tracked text eol=lf ident\n")
        raw = b"one\r\ntwo\n$Id: original $\r\n"
        self.file.write_bytes(raw)
        create_checkpoint(self.repo, THREAD)
        attrs.write_bytes(b"tracked text eol=crlf ident\n")
        edit = b"before\nrestore\r\n$Id$\n"
        self.file.write_bytes(edit)
        undo = restore_checkpoint(self.repo, THREAD, 1)["pre_restore"]
        self.assertEqual(self.file.read_bytes(), raw)
        restore_checkpoint(self.repo, THREAD, undo["seq"])
        self.assertEqual(self.file.read_bytes(), edit)
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_bytes(b"tracked text eol=lf\n")
        with self.assertRaises(GitOpError):
            restore_checkpoint(self.repo, THREAD, 1)
        self.assertEqual(self.file.read_bytes(), edit)

    def test_tracked_case_rename_restores_both_spellings(self):
        self.initial()
        create_checkpoint(self.repo, THREAD)
        renamed = self.repo / "Tracked"
        self.file.rename(renamed)
        undo = restore_checkpoint(self.repo, THREAD, 1)["pre_restore"]
        self.assertEqual([p.name for p in self.repo.iterdir() if p.name.lower() == "tracked"], ["tracked"])
        restore_checkpoint(self.repo, THREAD, undo["seq"])
        self.assertEqual([p.name for p in self.repo.iterdir() if p.name.lower() == "tracked"], ["Tracked"])

    def test_concurrent_edit_after_protection_never_deleted_or_overwritten(self):
        self.initial()
        create_checkpoint(self.repo, THREAD)
        extra = self.repo / "extra"
        store = checkpoints._store
        for changed in (extra, self.file):
            self.file.write_bytes(b"pending")
            extra.write_bytes(b"pending")

            def race(*args):
                row = store(*args)
                changed.write_bytes(b"outside")
                return row

            with patch.object(checkpoints, "_store", race), self.assertRaises(GitOpError) as error:
                restore_checkpoint(self.repo, THREAD, 1)
            self.assertEqual(error.exception.code, "checkpoint_conflict")
            self.assertEqual(changed.read_bytes(), b"outside")
            self.assertTrue(extra.exists() and self.file.exists())
            self.assertEqual(error.exception.details["pre_restore_seq"], list_checkpoints(self.repo, THREAD)[0]["seq"])

    def test_checkout_failure_returns_undo_number_before_mutating_live_files(self):
        self.initial()
        create_checkpoint(self.repo, THREAD)
        self.file.write_bytes(b"changed")
        extra = self.repo / "extra"
        extra.touch()
        write = checkpoints.Git._write

        def fail(git, args, **kwargs):
            if args[0] == "checkout-index":
                raise GitOpError(409, "git_failed", "checkout failed")
            return write(git, args, **kwargs)

        with patch.object(checkpoints.Git, "_write", fail), self.assertRaises(GitOpError) as error:
            restore_checkpoint(self.repo, THREAD, 1)
        self.assertEqual(error.exception.details, {"pre_restore_seq": 2})
        self.assertEqual(list_checkpoints(self.repo, THREAD)[0]["kind"], "pre_restore")
        self.assertEqual(self.file.read_bytes(), b"changed")
        self.assertTrue(extra.exists())

    def test_gc_thirty_per_thread(self):
        for n in range(32):
            self.file.write_bytes(str(n).encode())
            self.assertEqual(create_checkpoint(self.repo, THREAD)["seq"], n + 1)
        create_checkpoint(self.repo, "other")
        self.assertEqual([r["seq"] for r in list_checkpoints(self.repo, THREAD)], list(range(32, 2, -1)))
        self.assertEqual(len(list_checkpoints(self.repo, "other")), 1)
        with self.assertRaises(GitOpError) as error:
            restore_checkpoint(self.repo, THREAD, 2)
        self.assertEqual(error.exception.status, 404)
        self.git("gc", "--prune=now")
        oldest = list_checkpoints(self.repo, THREAD)[-1]
        self.assertEqual(self.git("show", oldest["base_tree"] + ":tracked"), "1")
        (self.repo / ".gitignore").write_bytes(b"tracked\n")
        with self.assertRaises(GitOpError) as conflict:
            restore_checkpoint(self.repo, THREAD, 3)
        self.assertEqual(conflict.exception.code, "checkpoint_conflict")
        self.assertEqual(list_checkpoints(self.repo, THREAD)[-1], oldest)
        (self.repo / ".gitignore").unlink()
        # Unlike the preflight conflict, this failure occurs after publishing the undo ref.
        with patch.object(checkpoints, "_restore", side_effect=OSError("checkout failed")), \
                self.assertRaises(GitOpError) as failed:
            restore_checkpoint(self.repo, THREAD, 3)
        rows = list_checkpoints(self.repo, THREAD)
        self.assertEqual(len(rows), 30)
        self.assertEqual(rows[-1], oldest)
        self.assertEqual((failed.exception.details["pre_restore_seq"], rows[0]["kind"]), (33, "pre_restore"))
        self.assertEqual(self.git("show", rows[0]["tree"] + ":tracked"), "31")
        self.git("gc", "--prune=now")
        pin = checkpoints._prefix(self.repo, THREAD).replace("checkpoints", "checkpoint-bases") + "3"
        self.assertEqual(self.git("rev-parse", pin), oldest["base_tree"])
        restore_checkpoint(self.repo, THREAD, 3)
        self.assertEqual(self.file.read_bytes(), b"2")
        self.assertEqual(len(list_checkpoints(self.repo, THREAD)), 30)

    def test_conflicting_base_pin_aborts_eviction_and_undo_publication(self):
        for data in (b"oldest", b"other", b"latest"):
            self.file.write_bytes(data)
            create_checkpoint(self.repo, THREAD)
        history = list_checkpoints(self.repo, THREAD)
        pin = checkpoints._prefix(self.repo, THREAD).replace("checkpoints", "checkpoint-bases") + "2"
        self.git("update-ref", pin, history[0]["tree"])
        before = self.git("for-each-ref", "refs/hyperade/")
        with patch.object(checkpoints, "_KEEP", 3), self.assertRaises(GitOpError):
            restore_checkpoint(self.repo, THREAD, 1)
        self.assertEqual(self.git("for-each-ref", "refs/hyperade/"), before)
        self.assertEqual(self.file.read_bytes(), b"latest")

    def test_worktree_scope_and_cleanup_only_after_removal(self):
        self.initial()
        data = self.root / "node"
        path = Path(create_worktree(self.repo, data, "task")["path"])
        parent = create_checkpoint(self.repo, THREAD)
        self.assertEqual(list_checkpoints(path, THREAD), [])
        extra = path / "extra"
        extra.touch()
        create_checkpoint(path, THREAD)
        create_checkpoint(path, "other")
        with self.assertRaises(GitOpError):
            delete_worktree(self.repo, data, "task")
        self.assertEqual(len(list_checkpoints(path, THREAD)), 1)
        extra.unlink()
        delete_worktree(self.repo, data, "task")
        self.assertEqual(list_checkpoints(self.repo, THREAD), [parent])
        refs = self.git("for-each-ref", "--format=%(refname)", "refs/hyperade/checkpoints")
        self.assertRegex(refs, r"^refs/hyperade/checkpoints/[0-9a-f]{64}/1$")
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/hyperade/checkpoint-bases"),
                         refs.replace("/checkpoints/", "/checkpoint-bases/"))

    def test_locked_refs_do_not_cancel_removal_and_retry_before_reuse(self):
        self.initial()
        data = self.root / "node"
        path = Path(create_worktree(self.repo, data, "retry")["path"])
        create_checkpoint(path, THREAD)
        ref = self.git("for-each-ref", "--format=%(refname)", "refs/hyperade/checkpoints")
        lock = self.repo / ".git" / (ref + ".lock")
        lock.touch()
        result = delete_worktree(self.repo, data, "retry", delete_branch=True)
        self.assertTrue(result["checkpoint_cleanup_pending"])
        self.assertFalse(path.exists())
        lock.unlink()
        create_worktree(self.repo, data, "retry")
        self.assertEqual(list_checkpoints(path, THREAD), [])
        self.assertEqual(self.git("for-each-ref", "refs/hyperade/"), "")
