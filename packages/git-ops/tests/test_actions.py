"""Real disposable clone and bare origin. No credentials, network, or live gh."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import hyperade_git_ops as ops
from hyperade_git_ops import actions


def git(root, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    command = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
               "-c", "user.email=test@example.invalid", *args]
    return subprocess.run(command, cwd=root, env=env, check=True, capture_output=True, input=data,
                          timeout=10, encoding="utf-8").stdout.strip()


def link_directory(link, target):
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


@unittest.skipUnless(shutil.which("git"), "Git required")
class GitActions(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.bare = self.root / "clone space", self.root / "remote.git"
        self.config = self.root / "test-config"
        self.config.write_bytes(b"[user]\n\tname = Test\n\temail = test@example.invalid\n")
        env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(self.config), GIT_CONFIG_NOSYSTEM="1")
        env.start()
        self.addCleanup(env.stop)
        git(self.root, "init", "--bare", "--template=", "-b", "main", str(self.bare))
        git(self.root, "clone", "--template=", str(self.bare), str(self.repo))
        self.file = self.repo / "tracked"

    def save(self, content=b"first\n"):
        self.file.write_bytes(content)
        git(self.repo, "add", "tracked")
        git(self.repo, "commit", "-m", "fixture")

    def error(self, code, fn, *args, **kwargs):
        with self.assertRaises(ops.GitOpError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_stage_all_unborn_reset_literal_filenames_and_secrets(self):
        public = ["-n", "[abc]", "a", "file #1"]
        secrets = [".env", ".env.prod", "server.KEY", "sub/credentials.json", "auth.json", "store.sqlite",
                   "nodes.json", "secrets.json", "sub/Secrets.JSON",
                   *(f".{agent}.json" for agent in ("claude", "codex"))]
        for name in public + secrets:
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"fixture")
        ops.stage(self.repo, ["-n", "[abc]"])
        self.assertEqual(git(self.repo, "ls-files").splitlines(), ["-n", "[abc]"])
        ops.unstage(self.repo, ["-n"])
        self.assertEqual(git(self.repo, "ls-files"), "[abc]")
        ops.stage(self.repo, "*")
        self.assertCountEqual(git(self.repo, "ls-files").splitlines(), public)
        ops.unstage(self.repo, "*")
        self.assertEqual(git(self.repo, "ls-files"), "")
        for name in secrets:
            self.error("unsafe_path", ops.stage, self.repo, ["a", name])
        self.assertEqual(git(self.repo, "ls-files"), "")
        self.assertTrue(all((self.repo / name).exists() for name in public + secrets))

    def test_already_tracked_secret_is_not_staged_committed_or_discarded(self):
        secrets = (".env", "secrets.json", "sub/Secrets.JSON")
        for name in secrets:
            secret = self.repo / name
            secret.parent.mkdir(exist_ok=True)
            secret.write_bytes(b"placeholder")
            git(self.repo, "add", name)
            self.error("unsafe_path", ops.commit, self.repo, "blocked")
            self.save()
            secret.write_bytes(b"private")
        self.file.write_bytes(b"public")
        ops.stage(self.repo, "*")
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "tracked")
        for name in secrets:
            self.error("unsafe_path", ops.discard, self.repo, ["tracked", name])
            self.assertEqual((self.repo / name).read_bytes(), b"private")

    def test_no_directory_expansion_aliases_links_or_options(self):
        self.save()
        other = self.root / "outside"
        other.mkdir()
        (other / "key").touch()
        link_directory(self.repo / "link", other)
        (self.repo / "alias").hardlink_to(other / "key")
        for bad in ("", ".", "..", "../outside/key", "/abs", str(self.file), "a\0b", ".git/config",
                    "link/key", "alias", "dir/../tracked", ":(glob)**", "*"):
            for fn in (ops.stage, ops.unstage, ops.discard):
                self.error("unsafe_path", fn, self.repo, [bad])
        for paths in ("*", [], ["tracked", 3]):
            self.error("invalid_request", ops.discard, self.repo, paths)
        ops.stage(self.repo, "*")
        self.assertEqual(git(self.repo, "ls-files"), "tracked")
        self.assertTrue((other / "key").exists())

    def test_custom_excludes_apply_to_explicit_and_all_paths(self):
        excludes = self.root / "ignore rules"
        excludes.write_bytes(b"local-only\n")
        git(self.repo, "config", "core.excludesFile", str(excludes))
        private = self.repo / "local-only"
        private.write_bytes(b"keep")
        self.file.write_bytes(b"public")
        ops.stage(self.repo, "*")
        self.assertEqual(git(self.repo, "ls-files"), "tracked")
        for fn in (ops.stage, ops.discard):
            self.error("invalid_request", fn, self.repo, [private.name])
        self.assertEqual(private.read_bytes(), b"keep")
        git(self.repo, "config", "core.excludesFile", str(self.root / ".env"))
        self.error("unsafe_path", ops.stage, self.repo, "*")

    def test_autocrlf_and_skip_worktree(self):
        self.save()
        git(self.repo, "config", "core.autocrlf", "true")
        git(self.repo, "update-index", "--skip-worktree", "tracked")
        self.file.unlink()
        new = self.repo / "new"
        new.write_bytes(b"one\r\ntwo\r\n")
        ops.stage(self.repo, "*")
        self.assertEqual(git(self.repo, "ls-files", "-t", "--", "tracked"), "S tracked")
        self.assertEqual(git(self.repo, "cat-file", "-s", ":new"), "8")
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "new")
        ops.unstage(self.repo, "*")
        self.assertFalse(self.file.exists())
        self.assertEqual(git(self.repo, "ls-files", "-t"), "S tracked")

    def test_explicit_selection_does_not_enumerate_large_index(self):
        self.save()
        oid = git(self.repo, "rev-parse", "HEAD:tracked")
        prefix = "bulk/" + "long-directory-name/" * 3
        entries = "".join(f"100644 {oid}\t{prefix}file-{i:05}.txt\0" for i in range(50000))
        git(self.repo, "update-index", "-z", "--index-info", data=entries)
        self.assertGreater(len(git(self.repo, "ls-files", "-t", "--stage", "--abbrev=8", "-z")), 4 << 20)
        self.file.write_bytes(b"test")
        ops.stage(self.repo, ["tracked"])
        self.assertEqual(git(self.repo, "show", ":tracked"), "test")
        ops.unstage(self.repo, ["tracked"])
        self.assertEqual(git(self.repo, "show", ":tracked"), "first")
        ops.discard(self.repo, ["tracked"])
        self.assertEqual(self.file.read_bytes(), b"first\n")

    def test_all_conflict_modes_and_commit_index_are_checked(self):
        self.save()
        oid = git(self.repo, "rev-parse", "HEAD:tracked")
        modes = ("0", "120000", "100644", "100644")
        entries = "".join(f"{mode} {oid} {stage}\ttracked\0" for stage, mode in enumerate(modes))
        git(self.repo, "update-index", "-z", "--index-info", data=entries)
        for fn in (ops.stage, ops.unstage, ops.discard):
            self.error("unsafe_path", fn, self.repo, ["tracked"])
        self.assertEqual(len(git(self.repo, "ls-files", "-u").splitlines()), 3)
        git(self.repo, "update-index", "--add", "--cacheinfo", "120000", oid, "tracked")
        self.assertTrue(self.file.is_file())
        self.error("unsafe_path", ops.commit, self.repo, "do not include a link")
        git(self.repo, "config", "diff.ignoreSubmodules", "all")
        git(self.repo, "update-index", "--add", "--cacheinfo", "160000", git(self.repo, "rev-parse", "HEAD"), "tracked")
        self.error("unsafe_path", ops.commit, self.repo, "do not include an ignored gitlink")

    def test_stage_tracked_deletion_and_discard_preserves_index_and_other_files(self):
        self.save()
        self.file.unlink()
        ops.stage(self.repo, "*")
        self.assertEqual(git(self.repo, "ls-files"), "")
        ops.unstage(self.repo, ["tracked"])
        self.assertFalse(self.file.exists())
        deleted = ops.discard(self.repo, ["tracked"])
        self.assertEqual(self.file.read_bytes(), b"first\n")
        ops.undo_discard(self.repo)
        self.assertFalse(self.file.exists())
        self.file.write_bytes(b"staged\n")
        ops.stage(self.repo, ["tracked"])
        self.file.write_bytes(b"unsaved\r\nraw\0")
        new = self.repo / "-draft"
        new.write_bytes(b"new")
        result = ops.discard(self.repo, ["tracked", "-draft"])
        oid = result["checkpoint_id"]
        self.assertEqual(result["pre_discard"]["commit"], oid)
        self.assertEqual(json.loads(git(self.repo, "show", "-s", "--format=%s", oid))["kind"], "pre_discard")
        self.assertEqual(self.file.read_bytes(), b"staged\n")
        self.assertFalse(new.exists())
        self.error("checkpoint_not_found", ops.undo_discard, self.repo, deleted["checkpoint_id"])
        untouched = self.repo / "another"
        untouched.write_bytes(b"keep")
        ops.undo_discard(self.repo, oid)
        self.assertEqual(self.file.read_bytes(), b"unsaved\r\nraw\0")
        self.assertEqual(git(self.repo, "show", ":tracked"), "staged")
        self.assertEqual(new.read_bytes(), b"new")
        self.assertEqual(untouched.read_bytes(), b"keep")
        self.error("checkpoint_not_found", ops.undo_discard, self.repo)

    def test_protection_is_mandatory_and_undo_refuses_new_changes(self):
        self.save()
        self.file.write_bytes(b"local")
        with patch.object(actions, "_protect", side_effect=OSError("full")), self.assertRaises(OSError):
            ops.discard(self.repo, ["tracked"])
        self.assertEqual(self.file.read_bytes(), b"local")
        ops.discard(self.repo, ["tracked"])
        self.file.write_bytes(b"later")
        self.error("checkpoint_conflict", ops.undo_discard, self.repo)
        self.assertEqual(self.file.read_bytes(), b"later")

    def test_undo_uses_checkout_bytes_not_index_modes_or_normalized_text(self):
        self.save()
        git(self.repo, "config", "core.filemode", "false")
        git(self.repo, "update-index", "--chmod=+x", "tracked")
        (self.repo / ".gitattributes").write_bytes(b"tracked text eol=lf\n")
        self.file.write_bytes(b"my edits\r\n")
        ops.discard(self.repo, ["tracked"])
        self.assertEqual(self.file.read_bytes(), b"first\n")
        ops.undo_discard(self.repo)
        self.assertEqual(self.file.read_bytes(), b"my edits\r\n")
        self.assertTrue(git(self.repo, "ls-files", "-s").startswith("100755 "))
        git(self.repo, "update-index", "--chmod=-x", "tracked")
        ops.discard(self.repo, ["tracked"])
        self.file.write_bytes(b"first\r\n")
        self.error("checkpoint_conflict", ops.undo_discard, self.repo)
        self.assertEqual(self.file.read_bytes(), b"first\r\n")

    def test_partial_unlink_returns_working_undo_for_completed_files_only(self):
        self._partial_unlink(legacy=False)

    def test_legacy_partial_unlink_allows_omitted_untracked_file(self):
        self._partial_unlink(legacy=True)

    def _partial_unlink(self, *, legacy):
        self.save()
        self.file.write_bytes(b"edited")
        first, locked = self.repo / "draft", self.repo / "locked"
        first.write_bytes(b"draft")
        locked.write_bytes(b"locked")
        unlink = Path.unlink

        def blocked(path, *args, **kwargs):
            if path == locked:
                raise PermissionError("locked")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", blocked):
            error = self.error("checkpoint_conflict", ops.discard, self.repo, ["tracked", "draft", "locked"])
        self.assertFalse(first.exists())
        self.assertEqual(self.file.read_bytes(), b"first\n")
        locked.write_bytes(b"newer")
        if legacy:
            self._rewrite_receipt(legacy=True)
        self.assertTrue(ops.undo_discard(self.repo, error.details["checkpoint_id"])["ok"])
        self.assertEqual((self.file.read_bytes(), first.read_bytes(), locked.read_bytes()),
                         (b"edited", b"draft", b"newer"))
        self.assertEqual(git(self.repo, "for-each-ref", "refs/hyperade"), "")

    def _rewrite_receipt(self, *, legacy=False, omit=None, extra=None):
        ref, receipt = actions._discard_refs(actions.Git(self.repo))
        metadata = json.loads(git(self.repo, "cat-file", "blob", receipt))
        self.assertEqual((metadata["version"], metadata["unverified"]), (2, []))
        after = metadata["after"]
        if omit:
            del after[omit]
        if extra:
            after[extra.name] = actions._fingerprint(extra, extra.stat())
        blob = git(self.repo, "hash-object", "-w", "--stdin", data=json.dumps(after if legacy else metadata))
        git(self.repo, "update-ref", receipt, blob)
        return ref, receipt, blob

    def test_legacy_receipt_missing_tracked_file_refuses_before_restore(self):
        self._missing_tracked_file(legacy=True)

    def test_v2_receipt_missing_tracked_file_refuses_before_restore(self):
        self._missing_tracked_file(legacy=False)

    def _missing_tracked_file(self, *, legacy):
        other = self.repo / "other"
        self.file.write_bytes(b"first")
        other.write_bytes(b"second")
        git(self.repo, "add", "--", "tracked", "other")
        self.file.write_bytes(b"saved first")
        other.write_bytes(b"saved second")
        oid = ops.discard(self.repo, ["tracked", "other"])["checkpoint_id"]
        ref, receipt, blob = self._rewrite_receipt(legacy=legacy, omit="other")
        with patch.object(actions.cp, "_index", side_effect=AssertionError("restore started")), \
                patch.object(Path, "unlink", side_effect=AssertionError("unlink started")):
            error = self.error("checkpoint_conflict", ops.undo_discard, self.repo, oid)
        self.assertEqual(error.status, 409)
        self.assertEqual(error.details, dict(checkpoint_id=oid, unverified_paths=["other"]))
        self.assertEqual((self.file.read_bytes(), other.read_bytes()), (b"first", b"second"))
        self.assertEqual(git(self.repo, "rev-parse", ref, receipt).splitlines(), [oid, blob])
        self.assertEqual(git(self.repo, "show", f"{oid}:other"), "saved second")

    def test_v2_receipt_omitting_removed_untracked_file_refuses_before_restore(self):
        self._missing_removed_file(legacy=False)

    def test_legacy_receipt_omitting_removed_untracked_file_refuses_before_restore(self):
        self._missing_removed_file(legacy=True)

    def _missing_removed_file(self, *, legacy):
        self.file.write_bytes(b"base")
        git(self.repo, "add", "--", "tracked")
        self.file.write_bytes(b"saved")
        draft = self.repo / "draft"
        draft.write_bytes(b"saved draft")
        oid = ops.discard(self.repo, ["tracked", "draft"])["checkpoint_id"]
        self.assertFalse(draft.exists())
        ref, receipt, blob = self._rewrite_receipt(legacy=legacy, omit="draft")
        with patch.object(actions.cp, "_index", side_effect=AssertionError("restore started")), \
                patch.object(Path, "unlink", side_effect=AssertionError("unlink started")):
            error = self.error("checkpoint_conflict", ops.undo_discard, self.repo, oid)
        self.assertEqual(error.status, 409)
        self.assertEqual(error.details, dict(checkpoint_id=oid, unverified_paths=["draft"]))
        self.assertEqual(self.file.read_bytes(), b"base")
        self.assertFalse(draft.exists())
        self.assertEqual(git(self.repo, "rev-parse", ref, receipt).splitlines(), [oid, blob])
        self.assertEqual(git(self.repo, "show", f"{oid}:draft"), "saved draft")

    def test_receipt_cannot_authorize_unlink_of_an_unprotected_untracked_file(self):
        self.file.write_bytes(b"base")
        git(self.repo, "add", "--", "tracked")
        self.file.write_bytes(b"saved")
        oid = ops.discard(self.repo, ["tracked"])["checkpoint_id"]
        extra = self.repo / "draft"
        extra.write_bytes(b"keep me")
        ref, receipt, blob = self._rewrite_receipt(extra=extra)
        with patch.object(actions.cp, "_index", side_effect=AssertionError("restore started")), \
                patch.object(Path, "unlink", side_effect=AssertionError("unlink started")):
            error = self.error("invalid_checkpoint", ops.undo_discard, self.repo, oid)
        self.assertEqual(error.status, 409)
        self.assertEqual((self.file.read_bytes(), extra.read_bytes()), (b"base", b"keep me"))
        self.assertEqual(git(self.repo, "rev-parse", ref, receipt).splitlines(), [oid, blob])

    def test_undo_requires_one_regular_stage_zero_entry_before_unlink(self):
        extra = self.repo / "extra"
        self.file.write_bytes(b"base")
        extra.write_bytes(b"keep me")
        git(self.repo, "add", "--", "tracked", "extra")
        content = git(self.repo, "rev-parse", ":extra")
        self.file.write_bytes(b"saved")
        extra.unlink()
        oid = ops.discard(self.repo, ["tracked", "extra"])["checkpoint_id"]
        ref, receipt = actions._discard_refs(actions.Git(self.repo))
        blob = git(self.repo, "rev-parse", receipt)
        # Only change the index: the restored regular file still matches the receipt.
        cases = {
            "gitlink": [("160000", oid, 0)],
            "symlink": [("120000", content, 0)],
            "unmerged": [("100644", content, 2)],
            "multiple": [("100644", content, 2), ("100755", content, 3)],
            "sparse": [("100644", content, 0)],
        }
        for kind, entries in cases.items():
            with self.subTest(kind=kind):
                data = f"0 {content}\textra\0" + "".join(
                    f"{mode} {obj} {stage}\textra\0" for mode, obj, stage in entries)
                git(self.repo, "update-index", "-z", "--index-info", data=data)
                if kind == "sparse":
                    git(self.repo, "update-index", "--skip-worktree", "--", "extra")
                    self.assertEqual(git(self.repo, "ls-files", "-t", "--", "extra"), "S extra")
                with patch.object(actions.cp, "_index", side_effect=AssertionError("restore started")), \
                        patch.object(Path, "unlink", side_effect=AssertionError("unlink started")):
                    error = self.error("invalid_checkpoint", ops.undo_discard, self.repo, oid)
                self.assertEqual(error.status, 409)
                self.assertEqual((self.file.read_bytes(), extra.read_bytes()), (b"base", b"keep me"))
                self.assertEqual(git(self.repo, "rev-parse", ref, receipt).splitlines(), [oid, blob])
        # A regular executable entry permits retrying the same protected undo.
        git(self.repo, "update-index", "--no-skip-worktree", "--", "extra")
        git(self.repo, "update-index", "--chmod=+x", "--", "extra")
        self.assertTrue(ops.undo_discard(self.repo, oid)["ok"])
        self.assertEqual(self.file.read_bytes(), b"saved")
        self.assertFalse(extra.exists())

    def test_undo_checks_index_before_overwriting_any_checkout(self):
        self.save(b"A\n")
        self.file.write_bytes(b"B\n")
        ops.stage(self.repo, ["tracked"])
        self.file.write_bytes(b"C\n")
        draft = self.repo / "draft"
        draft.write_bytes(b"saved draft")
        oid = ops.discard(self.repo, ["draft", "tracked"])["checkpoint_id"]
        ops.unstage(self.repo, ["tracked"])
        self.error("checkpoint_conflict", ops.undo_discard, self.repo)
        self.assertEqual(self.file.read_bytes(), b"B\n")
        self.assertFalse(draft.exists())
        self.assertEqual(git(self.repo, "show", oid + ":tracked"), "C")

    def test_overwrite_conflict_preserves_receipt_and_allows_verified_retry(self):
        self.save(b"A\n")
        self.file.write_bytes(b"B\n")
        ops.stage(self.repo, ["tracked"])
        self.file.write_bytes(b"C\n")
        oid = ops.discard(self.repo, ["tracked"])["checkpoint_id"]
        refs = actions._discard_refs(actions.Git(self.repo))
        protected = git(self.repo, "rev-parse", *refs)
        ops.unstage(self.repo, ["tracked"])
        error = self.error("checkpoint_conflict", ops.undo_discard, self.repo, oid)
        self.assertEqual((error.status, error.details["checkpoint_id"]), (409, oid))
        self.assertEqual(git(self.repo, "rev-parse", *refs), protected)
        self.assertEqual((self.file.read_bytes(), git(self.repo, "show", ":tracked")), (b"B\n", "A"))
        ops.stage(self.repo, ["tracked"])
        self.assertTrue(ops.undo_discard(self.repo, oid)["ok"])
        self.assertEqual((self.file.read_bytes(), git(self.repo, "show", ":tracked")), (b"C\n", "B"))
        self.assertEqual(git(self.repo, "for-each-ref", *refs), "")

    def test_undo_refuses_overwrite_after_unstaging_a_new_file(self):
        self.file.write_bytes(b"B\n")
        ops.stage(self.repo, ["tracked"])
        self.file.write_bytes(b"C\n")
        oid = ops.discard(self.repo, ["tracked"])["checkpoint_id"]
        ops.unstage(self.repo, ["tracked"])
        error = self.error("checkpoint_conflict", ops.undo_discard, self.repo, oid)
        self.assertEqual((error.status, error.details["checkpoint_id"]), (409, oid))
        self.assertEqual(self.file.read_bytes(), b"B\n")
        self.assertEqual(git(self.repo, "show", oid + ":tracked"), "C")

    def test_undo_conflict_after_unstaging_a_checkout_missing_from_protection_tree(self):
        self.file.write_bytes(b"B\n")
        ops.stage(self.repo, ["tracked"])
        self.file.unlink()
        oid = ops.discard(self.repo, ["tracked"])["checkpoint_id"]
        self.assertEqual(self.file.read_bytes(), b"B\n")
        ops.unstage(self.repo, ["tracked"])
        self.assertEqual(git(self.repo, "ls-files"), "")
        refs = actions._discard_refs(actions.Git(self.repo))
        protected = git(self.repo, "rev-parse", *refs)
        error = self.error("checkpoint_conflict", ops.undo_discard, self.repo, oid)
        self.assertEqual((error.status, error.details), (409, dict(checkpoint_id=oid)))
        self.assertEqual(self.file.read_bytes(), b"B\n")
        self.assertEqual(git(self.repo, "rev-parse", *refs), protected)
        ops.stage(self.repo, ["tracked"])
        self.assertTrue(ops.undo_discard(self.repo, oid)["ok"])
        self.assertFalse(self.file.exists())

    def test_undo_discard_preserves_unstaged_file_after_unstage(self):
        self.save(b"version-a\n")
        other = self.repo / "other"
        other.write_bytes(b"other-base\n")
        git(self.repo, "add", "--", "other")
        git(self.repo, "commit", "-m", "add other")
        self.file.write_bytes(b"version-b\n")
        ops.stage(self.repo, ["tracked"])
        self.file.unlink()
        other.write_bytes(b"other-edit\n")
        oid = ops.discard(self.repo, ["tracked", "other"])["checkpoint_id"]
        self.assertEqual((self.file.read_bytes(), other.read_bytes()), (b"version-b\n", b"other-base\n"))
        ops.unstage(self.repo, ["tracked"])
        self.assertEqual(git(self.repo, "show", ":tracked"), "version-a")
        self.assertEqual(self.file.read_bytes(), b"version-b\n")
        ref, receipt = actions._discard_refs(actions.Git(self.repo))
        before_refs = git(self.repo, "rev-parse", ref, receipt).splitlines()
        index_bytes = (self.repo / ".git" / "index").read_bytes()
        error = self.error("checkpoint_conflict", ops.undo_discard, self.repo, oid)
        self.assertEqual(error.status, 409)
        self.assertEqual(error.details, dict(checkpoint_id=oid, unverified_paths=["tracked"]))
        self.assertEqual((self.file.read_bytes(), other.read_bytes()), (b"version-b\n", b"other-base\n"))
        self.assertEqual(git(self.repo, "rev-parse", ref, receipt).splitlines(), before_refs)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index_bytes)
        # Re-staging version-b restores the matching index contract without losing edits.
        ops.stage(self.repo, ["tracked"])
        self.assertTrue(ops.undo_discard(self.repo, oid)["ok"])
        self.assertFalse(self.file.exists())
        self.assertEqual(other.read_bytes(), b"other-edit\n")
        self.assertEqual(git(self.repo, "show", ":tracked"), "version-b")

    def test_undo_discard_deleted_file_with_autocrlf_true(self):
        git(self.repo, "config", "core.autocrlf", "true")
        self.save(b"line1\nline2\n")
        self.file.write_bytes(b"staged1\r\nstaged2\r\n")
        ops.stage(self.repo, ["tracked"])
        self.file.unlink()
        oid = ops.discard(self.repo, ["tracked"])["checkpoint_id"]
        self.assertEqual(self.file.read_bytes(), b"staged1\r\nstaged2\r\n")
        self.assertTrue(ops.undo_discard(self.repo, oid)["ok"])
        self.assertFalse(self.file.exists())
        self.assertEqual(git(self.repo, "for-each-ref", "refs/hyperade"), "")

    def test_checkout_fingerprint_failure_keeps_every_protected_file(self):
        second = self.repo / "second"
        second.write_bytes(b"base\n")
        git(self.repo, "add", "second")
        self.save()
        ref, receipt = actions._discard_refs(actions.Git(self.repo))
        fingerprint = actions._fingerprint
        for names, failure in ((["tracked"], PermissionError("locked")), (["tracked", "second"], OSError("read"))):
            with self.subTest(names=names):
                for name in names:
                    (self.repo / name).write_bytes(b"edited-" + name.encode())

                def fail(path, info):
                    if path.name == names[-1]:
                        raise failure
                    return fingerprint(path, info)

                with patch.object(actions, "_fingerprint", fail):
                    error = self.error("checkpoint_conflict", ops.discard, self.repo, names)
                oid = error.details["checkpoint_id"]
                self.assertEqual((error.status, error.details["unverified_paths"]), (409, [names[-1]]))
                metadata = json.loads(git(self.repo, "cat-file", "blob", receipt))
                self.assertEqual((metadata["version"], list(metadata["after"]), metadata["unverified"]),
                                 (2, names[:-1], [names[-1]]))
                for args in ((oid,), ()):
                    error = self.error("checkpoint_conflict", ops.undo_discard, self.repo, *args)
                    self.assertEqual(error.status, 409)
                    self.assertEqual(error.details, dict(checkpoint_id=oid, unverified_paths=[names[-1]]))
                    self.assertEqual(git(self.repo, "rev-parse", ref), oid)
                    self.assertEqual(json.loads(git(self.repo, "cat-file", "blob", receipt)), metadata)
                    for name in names:
                        self.assertEqual(git(self.repo, "show", f"{oid}:{name}"), "edited-" + name)
                    self.assertEqual((self.file.read_bytes(), second.read_bytes()), (b"first\n", b"base\n"))

    def test_partial_checkout_marks_all_tracked_paths_unverified(self):
        names = ["tracked", "second"]
        for name in names:
            (self.repo / name).write_bytes(b"base")
        git(self.repo, "add", "--", *names)
        for name in names:
            (self.repo / name).write_bytes(b"edited-" + name.encode())
        pathspec = actions._pathspec

        def partial(runner, args, paths):
            if args == ("checkout",):
                pathspec(runner, args, paths[:1])
                raise ops.GitOpError(409, "git_failed", "checkout interrupted")
            return pathspec(runner, args, paths)

        with patch.object(actions, "_pathspec", partial):
            error = self.error("checkpoint_conflict", ops.discard, self.repo, names)
        oid = error.details["checkpoint_id"]
        self.assertEqual((error.status, error.details["unverified_paths"]), (409, names))
        ref, receipt = actions._discard_refs(actions.Git(self.repo))
        blob = git(self.repo, "rev-parse", receipt)
        self.assertEqual(json.loads(git(self.repo, "cat-file", "blob", blob)),
                         dict(version=2, after={}, unverified=names))
        error = self.error("checkpoint_conflict", ops.undo_discard, self.repo, oid)
        self.assertEqual((error.status, error.details["unverified_paths"]), (409, names))
        self.assertEqual(git(self.repo, "rev-parse", ref, receipt).splitlines(), [oid, blob])
        for name in names:
            self.assertEqual(git(self.repo, "show", f"{oid}:{name}"), "edited-" + name)
        self.assertEqual([(self.repo / name).read_bytes() for name in names], [b"base", b"edited-second"])

    def test_missing_receipt_preserves_checkpoint_even_after_combined_failures(self):
        self.save()
        ref, receipt = actions._discard_refs(actions.Git(self.repo))
        for failed_read in (False, True):
            self.file.write_bytes(b"edited")
            with self.subTest(failed_read=failed_read), \
                    patch.object(actions, "_save_receipt", side_effect=OSError("full")), \
                    patch.object(actions, "_fingerprint", wraps=actions._fingerprint,
                                 side_effect=PermissionError("locked") if failed_read else None):
                error = self.error("checkpoint_conflict", ops.discard, self.repo, ["tracked"])
                oid = error.details["checkpoint_id"]
                self.assertEqual(error.status, 409)
                if failed_read:
                    self.assertEqual(error.details["unverified_paths"], ["tracked"])
                self.assertEqual(git(self.repo, "for-each-ref", receipt), "")
                self.assertEqual(self.error("checkpoint_not_found", ops.undo_discard, self.repo, "0" * 40).status, 404)
                error = self.error("checkpoint_conflict", ops.undo_discard, self.repo, oid)
                self.assertEqual((error.status, error.details["checkpoint_id"]), (409, oid))
                self.assertEqual(git(self.repo, "rev-parse", ref), oid)
                self.assertEqual(git(self.repo, "show", f"{oid}:tracked"), "edited")

    def test_pre_checkout_conflict_does_not_publish_empty_receipt(self):
        self.save()
        self.file.write_bytes(b"edited")
        saved = actions.cp._eligible(self.repo, "tracked")
        with patch.object(actions.cp, "_eligible", side_effect=[saved, None]), \
                patch.object(actions, "_save_receipt") as save:
            error = self.error("checkpoint_conflict", ops.discard, self.repo, ["tracked"])
            save.assert_not_called()
        self.assertEqual(self.file.read_bytes(), b"edited")
        self.assertEqual(self.error("checkpoint_conflict", ops.undo_discard, self.repo).details["checkpoint_id"],
                         error.details["checkpoint_id"])

    def test_empty_and_malformed_receipts_preserve_ref_and_valid_legacy_undo(self):
        self.save()
        self.file.write_bytes(b"edited")
        oid = ops.discard(self.repo, ["tracked"])["checkpoint_id"]
        ref, receipt = actions._discard_refs(actions.Git(self.repo))
        after = json.loads(git(self.repo, "cat-file", "blob", receipt))["after"]

        def replace(raw):
            blob = git(self.repo, "hash-object", "-w", "--stdin", data=raw)
            git(self.repo, "update-ref", receipt, blob)
            return blob

        empty = ("{}", '{"version":2,"after":{},"unverified":[]}')
        invalid = ("{", "[]", '{"tracked":false}', '{"version":2,"after":[],"unverified":[]}',
                   '{"version":2,"after":{},"unverified":[1]}', '{"version":2,"after":{},"unverified":{}}',
                   '{"version":3,"after":{},"unverified":[]}')
        for raw in (*empty, *invalid):
            with self.subTest(raw=raw):
                blob = replace(raw)
                code = "checkpoint_conflict" if raw in empty else "invalid_checkpoint"
                error = self.error(code, ops.undo_discard, self.repo, oid)
                self.assertEqual(error.status, 409)
                if raw in empty:
                    self.assertEqual(error.details, dict(checkpoint_id=oid, unverified_paths=[]))
                self.assertEqual(git(self.repo, "rev-parse", ref, receipt).splitlines(), [oid, blob])
                self.assertEqual(self.file.read_bytes(), b"first\n")
        replace(json.dumps(after))
        self.assertTrue(ops.undo_discard(self.repo, oid)["ok"])
        self.assertEqual(self.file.read_bytes(), b"edited")

    def test_duplicate_keys_and_phantom_deletion_are_rejected_before_restore(self):
        self.save()
        self.file.write_bytes(b"edited")
        oid = ops.discard(self.repo, ["tracked"])["checkpoint_id"]
        ref, receipt = actions._discard_refs(actions.Git(self.repo))
        after = json.loads(git(self.repo, "cat-file", "blob", receipt))["after"]
        valid = json.dumps(after)
        invalid = {
            "unverified": '{"version":2,"unverified":["tracked"],"unverified":[],"after":' + valid + '}',
            "after": '{"version":2,"unverified":[],"after":{},"after":' + valid + '}',
            "nested": '{"version":2,"unverified":[],"after":{"tracked":null,' + valid[1:] + '}',
            "legacy": '{"tracked":null,' + valid[1:],
            "phantom": json.dumps(dict(version=2, after={**after, "ghost": None}, unverified=[])),
        }
        for case, raw in invalid.items():
            with self.subTest(case=case):
                blob = git(self.repo, "hash-object", "-w", "--stdin", data=raw)
                git(self.repo, "update-ref", receipt, blob)
                with patch.object(actions.cp, "_index", side_effect=AssertionError("restore started")):
                    error = self.error("invalid_checkpoint", ops.undo_discard, self.repo, oid)
                self.assertEqual(error.status, 409)
                self.assertEqual(self.file.read_bytes(), b"first\n")
                self.assertFalse((self.repo / "ghost").exists())
                self.assertEqual(git(self.repo, "rev-parse", ref, receipt).splitlines(), [oid, blob])
                self.assertEqual(git(self.repo, "show", f"{oid}:tracked"), "edited")

    def test_discard_refuses_lfs_and_required_filters_before_checkpoint(self):
        self.save(b"pointer\n")
        self.file.write_bytes(b"local edits")
        git(self.repo, "config", "filter.fixture.required", "true")
        for driver in ("lfs", "fixture"):
            with self.subTest(driver=driver):
                (self.repo / ".gitattributes").write_bytes(f"tracked filter={driver}\n".encode())
                self.error("git_filter_required", ops.discard, self.repo, ["tracked"])
                self.assertEqual(self.file.read_bytes(), b"local edits")
                self.assertEqual(git(self.repo, "for-each-ref", "refs/hyperade"), "")

    def test_no_external_filters_or_hooks(self):
        self.save()
        marker = self.repo / "ran"
        hooks = self.root / "custom"
        hooks.mkdir()
        for name in ("pre-commit", "pre-push", "post-checkout", "reference-transaction", "pre-receive"):
            path = hooks / name
            path.write_bytes(b"#!/bin/sh\necho hook >> ran\nexit 1\n")
            path.chmod(0o755)
        attrs = self.repo / ".gitattributes"
        attrs.write_bytes(b"tracked filter=lfs text eol=crlf\n")
        git(self.repo, "config", "core.hooksPath", str(hooks))
        git(self.bare, "config", "core.hooksPath", str(hooks))
        for option in ("smudge", "clean", "process"):
            git(self.repo, "config", "filter.fixture." + option, "echo ran >> ran; exit 1")
        self.file.write_bytes(b"work\r\n")
        self.error("git_filter_required", ops.stage, self.repo, ["tracked"])
        attrs.write_bytes(b"tracked filter=fixture text eol=crlf\n")
        git(self.repo, "config", "filter.fixture.required", "true")
        self.error("git_filter_required", ops.stage, self.repo, "*")
        self.assertEqual(git(self.repo, "show", ":tracked"), "first")
        git(self.repo, "config", "filter.fixture.required", "false")
        ops.stage(self.repo, ["tracked"])
        ops.commit(self.repo, "Next")
        self.file.write_bytes(b"edited\n")
        ops.discard(self.repo, ["tracked"])
        self.assertEqual(self.file.read_bytes(), b"work\r\n")
        ops.undo_discard(self.repo)
        self.assertEqual(self.file.read_bytes(), b"edited\n")
        ops.push(self.repo)
        self.assertFalse(marker.exists())
        self.assertFalse((self.bare / "ran").exists())

    def test_private_common_dir_blocks_actions_even_from_linked_workspace(self):
        self.save()
        task = self.root / "task"
        git(self.repo, "worktree", "add", "-b", "hyperade/task", str(task))
        home = self.root / "home"
        home.mkdir()
        agent = "codex"
        link_directory(home / f".{agent}", self.repo)
        with patch.object(Path, "home", return_value=home):
            for fn, args in ((ops.stage, ("*",)), (ops.discard, (["tracked"],)), (ops.undo_discard, ()),
                             (ops.commit, ("message",)),
                             (ops.push, ()), (ops.create_pr, ("title", "body"))):
                self.error("unsafe_path", fn, task, *args)

    def test_commit_stdin_byte_budget_and_read_only_identity_probe(self):
        self.file.write_bytes(b"one")
        ops.stage(self.repo, ["tracked"])
        for message in (None, "", "\t\n", "坏" * 2731, "abc\0def"):
            self.error("invalid_request", ops.commit, self.repo, message)
        original = self.config.read_bytes()
        self.config.write_bytes(b"[user]\n\tname = Test\n")
        self.error("git_identity_required", ops.commit, self.repo, "msg")
        self.config.write_bytes(original)
        message = "--amend\n\n# a line\n"
        result = ops.commit(self.repo, message)
        self.assertEqual(result["head"], git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(git(self.repo, "log", "-1", "--format=%B"), message.strip())
        self.assertEqual(git(self.repo, "log", "-1", "--format=%ae"), "test@example.invalid")
        self.assertEqual(self.config.read_bytes(), original)
        self.assertNotIn("user.email", (self.repo / ".git" / "config").read_text())

    def diverge(self):
        self.save()
        git(self.repo, "switch", "-c", "hyperade/test")
        self.save(b"task\n")
        git(self.repo, "switch", "main")
        self.save(b"main\n")

    def source_worktree(self):
        self.save()
        task = self.root / "plain task"
        git(self.repo, "worktree", "add", "-b", "hyperade/test", str(task))
        return task

    def rejected_merge(self, code):
        head = git(self.repo, "rev-parse", "HEAD")
        error = self.error(code, ops.merge, self.repo, "hyperade/test")
        self.assertEqual(error.status, 409)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())
        return error

    def test_dirty_source_takes_precedence_over_no_new_commits(self):
        task = self.source_worktree()
        (task / "tracked").write_bytes(b"edited")
        (task / "draft").write_bytes(b"untracked")
        error = self.rejected_merge("source_worktree_dirty")
        self.assertEqual(error.details["dirty_paths"], ["draft", "tracked"])

    def test_dirty_source_omits_secrets_from_error(self):
        task = self.source_worktree()
        (task / "secrets.json").write_bytes(b"private")
        (task / "ordinary.json").write_bytes(b"draft")
        error = self.rejected_merge("source_worktree_dirty")
        self.assertEqual(error.details["dirty_paths"], ["ordinary.json"])

    def test_dirty_source_with_new_commit_cannot_merge(self):
        task = self.source_worktree()
        (task / "tracked").write_bytes(b"task\n")
        ops.stage(task, "*")
        ops.commit(task, "task")
        (task / "tracked").write_bytes(b"unfinished")
        self.rejected_merge("source_worktree_dirty")

    def test_clean_source_without_new_commits_cannot_merge(self):
        self.source_worktree()
        self.rejected_merge("nothing_to_merge")

    def test_managed_source_worktreeinclude_drift_blocks_merge(self):
        (self.repo / ".gitignore").write_bytes(b"local.cfg\n.env.dev\n")
        (self.repo / ".worktreeinclude").write_bytes(b"local.cfg\n.env.dev\n")
        (self.repo / "local.cfg").write_bytes(b"base\n")
        (self.repo / ".env.dev").write_bytes(b"secret-base\n")
        git(self.repo, "add", ".gitignore", ".worktreeinclude")
        self.save()
        task = Path(ops.create_worktree(self.repo, self.root, "test", allow_env_include=True)["path"])
        (task / "tracked").write_bytes(b"task\n")
        ops.stage(task, ["tracked"])
        ops.commit(task, "task")
        (task / "local.cfg").write_bytes(b"drifted\n")
        (task / ".env.dev").write_bytes(b"secret-drifted\n")
        error = self.rejected_merge("source_worktree_dirty")
        self.assertEqual(error.details["dirty_paths"], ["local.cfg"])
        (task / "local.cfg").unlink()
        error = self.rejected_merge("source_worktree_dirty")
        self.assertEqual(error.details["dirty_paths"], ["local.cfg"])
        (task / "local.cfg").write_bytes(b"base\n")
        (task / ".env.dev").write_bytes(b"secret-base\n")
        self.assertTrue(ops.merge(self.repo, "hyperade/test")["ok"])

    def test_unverifiable_non_prunable_source_worktree_blocks_merge(self):
        task = self.source_worktree()
        (task / "tracked").write_bytes(b"task\n")
        ops.stage(task, ["tracked"])
        ops.commit(task, "task")
        expected = "Cannot verify source worktree cleanliness before merge"
        missing = self.root / "gone-task"
        rows = [
            {"worktree": str(self.repo), "branch": "refs/heads/main"},
            {"worktree": str(missing), "branch": "refs/heads/hyperade/test"},
        ]
        with patch.object(actions, "_worktree_fields", return_value=rows):
            self.assertEqual(self.rejected_merge("source_worktree_dirty").message, expected)
        no_git = self.root / "no-git-task"
        no_git.mkdir()
        rows[1]["worktree"] = str(no_git)
        with patch.object(actions, "_worktree_fields", return_value=rows):
            self.assertEqual(self.rejected_merge("source_worktree_dirty").message, expected)
        rows[1]["worktree"] = str(task)
        with patch.object(actions, "_worktree_fields", return_value=rows), \
                patch.object(actions, "_dirty", side_effect=PermissionError("denied")):
            self.assertEqual(self.rejected_merge("source_worktree_dirty").message, expected)

    def test_source_worktree_identity_mismatch_blocks_merge(self):
        task = self.source_worktree()
        (task / "tracked").write_bytes(b"task\n")
        ops.stage(task, ["tracked"])
        ops.commit(task, "task")
        expected = "Cannot verify source worktree cleanliness before merge"
        stale_rows = [
            {"worktree": str(self.repo), "branch": "refs/heads/main"},
            {"worktree": str(task), "branch": "refs/heads/hyperade/test"},
        ]
        # Different branch or detached HEAD behind a stale worktree listing must fail closed.
        git(task, "switch", "-c", "hyperade/other")
        with patch.object(actions, "_worktree_fields", return_value=stale_rows):
            self.assertEqual(self.rejected_merge("source_worktree_dirty").message, expected)
        git(task, "switch", "--detach", "HEAD")
        with patch.object(actions, "_worktree_fields", return_value=stale_rows):
            self.assertEqual(self.rejected_merge("source_worktree_dirty").message, expected)
        git(task, "switch", "hyperade/test")
        # Replacing the registered directory with an unrelated clean Git repo fails without mocks.
        shutil.rmtree(task)
        task.mkdir()
        git(task, "init", "--template=", "-b", "hyperade/test")
        (task / "other").write_bytes(b"clean\n")
        git(task, "add", "other")
        git(task, "commit", "-m", "unrelated")
        self.assertEqual(self.rejected_merge("source_worktree_dirty").message, expected)

    def test_merge_conflict_abort_and_resolve_with_merge_commit(self):
        self.diverge()
        branch = "hyperade/test"
        self.error("invalid_request", ops.merge, self.repo, "main")
        self.error("no_merge_in_progress", ops.abort_merge, self.repo)
        error = self.error("merge_conflict", ops.merge, self.repo, branch)
        self.assertEqual((error.status, error.details["conflicts"]), (409, ["tracked"]))
        ops.abort_merge(self.repo)
        self.assertEqual(self.file.read_bytes(), b"main\n")
        self.error("merge_conflict", ops.merge, self.repo, branch)
        self.file.write_bytes(b"resolved\n")
        ops.stage(self.repo, ["tracked"])
        ops.commit(self.repo, "resolve")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^2"), git(self.repo, "rev-parse", branch))
        self.error("no_merge_in_progress", ops.abort_merge, self.repo)

    def test_manual_merge_cannot_be_aborted(self):
        self.diverge()
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.repo, "merge", "--no-ff", "--no-edit", "hyperade/test")
        self.assertEqual(ops.merge_status(self.repo), dict(merging=True, merge_source=None))
        self.error("merge_not_owned", ops.abort_merge, self.repo)
        self.assertTrue((self.repo / ".git" / "MERGE_HEAD").is_file())

    def test_confirmed_branch_must_still_be_checked_out(self):
        self.diverge()
        git(self.repo, "switch", "-c", "other")
        head = git(self.repo, "rev-parse", "HEAD")
        with patch.object(actions, "_push_destination") as remote, patch.object(actions, "_gh_executable") as gh:
            self.assertEqual(self.error("branch_changed", ops.push, self.repo, expected_branch="main").status, 409)
            self.assertEqual(self.error("branch_changed", ops.create_pr, self.repo, "PR", "",
                                        expected_branch="main").status, 409)
            remote.assert_not_called()
            gh.assert_not_called()
        self.assertEqual(self.error("branch_changed", ops.merge, self.repo, "hyperade/test",
                                    target_branch="main").status, 409)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertFalse(ops.merge_status(self.repo)["merging"])

    def test_unstage_preserves_conflict_stages_then_commit_ours_without_changes(self):
        self.diverge()
        self.error("merge_conflict", ops.merge, self.repo, "hyperade/test", target_branch="main")
        self.assertEqual(ops.merge_status(self.repo), dict(merging=True, merge_source="hyperade/test"))
        stages = git(self.repo, "ls-files", "-u")
        self.assertTrue(stages)
        (self.repo / "extra").write_bytes(b"separate")
        ops.stage(self.repo, ["extra"])
        self.error("merge_conflict", ops.unstage, self.repo, ["tracked"])
        self.assertEqual(ops.unstage(self.repo, "*")["count"], 1)
        self.assertEqual(git(self.repo, "ls-files", "-u"), stages)
        self.assertEqual(git(self.repo, "ls-files", "extra"), "")
        git(self.repo, "checkout", "--ours", "--", "tracked")
        ops.stage(self.repo, ["tracked"])
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "")
        self.assertTrue(ops.merge_status(self.repo)["merging"])
        ops.commit(self.repo, "keep main")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^2"), git(self.repo, "rev-parse", "hyperade/test"))
        self.assertEqual(ops.merge_status(self.repo), dict(merging=False, merge_source=None))

    def test_merge_does_not_overwrite_ignored_or_untracked_file(self):
        self.save()
        git(self.repo, "switch", "-c", "hyperade/test")
        extra = self.repo / "local.txt"
        extra.write_bytes(b"task")
        git(self.repo, "add", extra.name)
        git(self.repo, "commit", "-m", "add file")
        git(self.repo, "switch", "main")
        extra.write_bytes(b"local")
        for ignore in (b"", b"local.txt\n"):
            (self.repo / ".gitignore").write_bytes(ignore)
            self.error("dirty_worktree", ops.merge, self.repo, "hyperade/test")
            self.assertEqual(extra.read_bytes(), b"local")
            self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())

    def test_merge_checks_renamed_destination_on_primary(self):
        self.save()
        git(self.repo, "switch", "-c", "hyperade/test")
        self.save(b"task\n")
        git(self.repo, "switch", "main")
        git(self.repo, "mv", "tracked", ".env")
        git(self.repo, "commit", "-m", "rename on main")
        self.error("unsafe_path", ops.merge, self.repo, "hyperade/test")
        self.assertEqual((self.repo / ".env").read_bytes(), b"first\n")
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())

    def test_abort_protects_unrelated_newly_staged_file(self):
        self.diverge()
        extra = self.repo / "local"
        extra.write_bytes(b"keep me")
        self.error("merge_conflict", ops.merge, self.repo, "hyperade/test")
        ops.stage(self.repo, "*")
        self.error("dirty_worktree", ops.abort_merge, self.repo)
        self.assertEqual(git(self.repo, "show", ":local"), "keep me")
        self.assertTrue((self.repo / ".git" / "MERGE_HEAD").exists())
        ops.unstage(self.repo, ["local"])
        ops.abort_merge(self.repo)
        self.assertEqual(extra.read_bytes(), b"keep me")

    def test_merge_refuses_incoming_symlink_before_checkout(self):
        self.save()
        git(self.repo, "switch", "-c", "hyperade/test")
        blob = git(self.repo, "rev-parse", "HEAD:tracked")
        git(self.repo, "update-index", "--add", "--cacheinfo", "120000", blob, "indirect")
        git(self.repo, "commit", "-m", "synthetic link")
        git(self.repo, "switch", "main")
        head = git(self.repo, "rev-parse", "HEAD")
        self.error("unsafe_path", ops.merge, self.repo, "hyperade/test")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertFalse(os.path.lexists(self.repo / "indirect"))

    def test_clean_merge_is_no_ff_and_does_not_switch_branches(self):
        self.save()
        task = Path(ops.create_worktree(self.repo, self.root, "test")["path"])
        (task / "tracked").write_bytes(b"task\n")
        ops.stage(task, "*")
        result = ops.commit(task, "task")
        main, linked, branch = ops.merge_target(task, self.root)
        self.assertEqual((main, linked, branch), (self.repo, task, "hyperade/test"))
        self.assertTrue(ops.merge(main, branch)["ok"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^2"), result["head"])
        self.assertEqual(git(self.repo, "branch", "--show-current"), "main")
        self.assertEqual(self.file.read_bytes(), b"task\n")
        self.rejected_merge("nothing_to_merge")

    def test_push_explicit_branch_and_upstream_never_force(self):
        self.save()
        git(self.repo, "branch", "private")
        git(self.repo, "config", "remote.origin.mirror", "true")
        git(self.repo, "config", "remote.origin.push", "+refs/heads/*:refs/heads/*")
        ops.push(self.repo, set_upstream=True)
        self.assertEqual(git(self.bare, "for-each-ref", "--format=%(refname)"), "refs/heads/main")
        self.assertEqual(git(self.repo, "rev-parse", "@{upstream}"), git(self.repo, "rev-parse", "HEAD"))
        before = git(self.bare, "rev-parse", "main")
        git(self.repo, "commit", "--amend", "-m", "different")
        self.error("git_failed", ops.push, self.repo)
        self.assertEqual(git(self.bare, "rev-parse", "main"), before)
        for remote in ("--force", "--force-with-lease", "+main", "https://example.invalid", "x:main", "a b", "none"):
            self.error("invalid_request", ops.push, self.repo, remote)
        self.error("invalid_request", ops.push, self.repo, set_upstream=1)

    def test_push_auth_failure_is_redacted_and_noninteractive(self):
        self.save()
        git(self.repo, "config", "credential.helper", "!echo ran > helper-ran")

        def denied(args, **kwargs):
            self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertIn(("-c", "credential.helper="), list(zip(args, args[1:])))
            self.assertIn("core.askPass=", args)
            self.assertEqual(args[-3:], ["--", "origin", "refs/heads/main:refs/heads/main"])
            kwargs["stderr"].write(b"fatal: Authentication failed for secret")
            return subprocess.CompletedProcess(args, 128)

        with patch("subprocess.run", denied):
            error = self.error("git_auth_required", ops.push, self.repo)
        self.assertNotIn("secret", str(error))

    def test_push_refuses_url_scoped_helpers_direct_and_included(self):
        self.save()
        git(self.repo, "remote", "set-url", "origin", "https://example.invalid/repo.git")
        included = self.root / "extra-config"
        git(self.repo, "config", "include.path", str(included))
        key = "credential.https://example.invalid.helper"
        for source in ((), ("--file", str(included))):
            with self.subTest(included=bool(source)):
                git(self.repo, "config", *source, key, "!echo ran > helper-ran")
                with patch("subprocess.run") as run:
                    self.assertEqual(self.error("unsafe_git_config", ops.push, self.repo).status, 403)
                    run.assert_not_called()
                git(self.repo, "config", *source, "--unset", key)

    def test_push_refuses_global_push_instead_of_mismatch(self):
        self.save()
        origin = git(self.repo, "remote", "get-url", "origin")
        self.config.write_text('[url "https://example.invalid/elsewhere"]\n\tpushInsteadOf = '
                               + json.dumps(origin) + "\n", encoding="utf-8")
        with patch("subprocess.run") as run:
            self.error("unsafe_git_config", ops.push, self.repo)
            run.assert_not_called()
        self.assertEqual(git(self.bare, "for-each-ref"), "")

    def test_untrusted_gh_is_never_started(self):
        which = shutil.which
        tools = self.root / "tools"
        tools.mkdir()
        link_directory(self.repo / "bin", tools)
        for fake in ("gh.exe", str(Path.cwd() / "gh.exe"), str(self.repo / "gh.exe"), str(self.repo / "bin" / "gh.exe")):
            with patch("shutil.which", side_effect=lambda name: fake if name == "gh" else which(name)), \
                    patch("subprocess.run") as run:
                self.assertFalse(ops.pr_status(self.repo)["available"])
                self.error("gh_unavailable", ops.create_pr, self.repo, "Title", "text")
                run.assert_not_called()

    def test_gh_probe_and_pr_stdin_only(self):
        self.save()
        gh = str(self.root / "gh.exe")
        which = shutil.which
        url = "https://github.com/example/project/pull/72"
        ok = subprocess.CompletedProcess([], 0, stdout=(url + "\n").encode())
        failed = subprocess.CompletedProcess([], 1)
        with patch("shutil.which", side_effect=lambda name: gh if name == "gh" else which(name)), \
                patch("subprocess.run", return_value=failed) as run:
            self.assertEqual(ops.pr_status(), {"available": True, "authenticated": False})
            self.error("gh_auth_required", ops.create_pr, self.repo, "test", "body")
            run.return_value = ok
            result = ops.create_pr(self.repo, "Title", "内容", base="main", draft=True)
            self.assertEqual(result, dict(url=url, number=72))
            self.assertEqual(run.call_args_list[-2].args[0][1:], ["auth", "status", "--active"])
            self.assertEqual(run.call_args.args[0][1:], ["pr", "create", "--head", "main", "--title", "Title",
                                                       "--body-file", "-", "--base", "main", "--draft"])
            self.assertEqual(run.call_args.kwargs["input"], "内容".encode())
            self.assertEqual(run.call_args.kwargs["env"]["GH_PROMPT_DISABLED"], "1")
            self.error("invalid_request", ops.create_pr, self.repo, "test", "body", base="--head")
        with patch("shutil.which", side_effect=lambda name: None if name == "gh" else which(name)):
            self.assertFalse(ops.pr_status()["available"])
            self.error("gh_unavailable", ops.create_pr, self.repo, "test", "body")
