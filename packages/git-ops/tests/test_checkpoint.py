"""Exercise the actual Git object store, index, refs and worktree, not a mock Git."""

from hashlib import sha1
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import hyperade_git_ops.checkpoint as checkpoints
from hyperade_git_ops import (GitOpError, create_checkpoint, create_worktree, delete_worktree,
                              list_checkpoints, restore_checkpoint, snapshot_tree)

THREAD = "agent/线程 [1]"
SECRET_PATHS = ("secrets.json", "sub/Secrets.JSON", "ext-data/demo/secrets.json")


class PathPolicyTests(unittest.TestCase):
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
        restore_checkpoint(self.repo, THREAD, 3)
        self.assertEqual(self.file.read_bytes(), b"2")
        self.assertEqual(len(list_checkpoints(self.repo, THREAD)), 30)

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
