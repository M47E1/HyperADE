from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
import unittest
from unittest.mock import patch

from hyperade_git_ops import (GitOpError, checkpoint_diff, cleanup_thread_checkpoints, create_checkpoint,
                              list_checkpoints, restore_checkpoint, snapshot_tree)
from hyperade_git_ops.checkpoint import _LOCK
from hyperade_git_ops.runner import _DENIED_NAMES, _git_env

GIT = shutil.which("git.exe" if os.name == "nt" else "git")


@unittest.skipUnless(GIT, "Git is required for checkpoint tests")
class CheckpointTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo with spaces"
        self.repo.mkdir()
        self.git("init", "--template=", "-b", "main")
        self.put("tracked.txt", "base")
        self.put(".gitignore", "node_modules/\n.env\n*.local")
        self.git("add", "--", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base")

    def git(self, *args, cwd=None):
        return subprocess.run([GIT, "-c", "core.hooksPath=" + os.devnull, *args], cwd=cwd or self.repo,
                              env=_git_env(), shell=False, timeout=10, check=True, capture_output=True).stdout

    def put(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8", newline="\n")
        return path

    def checkpoint(self, kind="after", tid="thread/one"):
        return create_checkpoint(self.repo, tid, "turn", kind)

    def test_three_rounds_do_not_change_head_index_status_or_branches(self):
        tracked = self.put("tracked.txt", "staged")
        self.git("add", "--", "tracked.txt")
        self.put("staged-only.txt", "first stage")
        self.git("add", "--", "staged-only.txt")
        index = self.repo / ".git/index"
        index_bytes, index_time = index.read_bytes(), index.stat().st_mtime_ns
        head, refs = self.git("rev-parse", "HEAD"), self.git("show-ref", "--heads")
        logs = self.git("log", "--format=%H")
        for i in range(1, 4):
            tracked.write_bytes(f"round {i}\n".encode())
            self.put("untracked.txt", str(i))
            status = self.git("status", "--porcelain=v1", "-z")
            self.assertEqual(self.checkpoint()["seq"], i)
            self.assertEqual(self.git("status", "--porcelain=v1", "-z"), status)
            self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), (index_bytes, index_time))
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("show-ref", "--heads"), refs)
        self.assertEqual(self.git("log", "--format=%H"), logs)
        refs = self.git("for-each-ref", "--format=%(refname)", "refs/hyperade").decode().splitlines()
        prefix = refs[0].rsplit("/", 1)[0]
        self.assertRegex(prefix, r"^refs/hyperade/checkpoints/[0-9a-f]{64}/" + sha256(b"thread/one").hexdigest() + "$")
        self.assertEqual(refs, [f"{prefix}/{i:06d}" for i in range(1, 4)])
        subjects = self.git("log", "--all", "--format=%s").decode().splitlines()
        self.assertEqual(len(subjects), 7)
        self.assertEqual(subjects.count("base"), 1)
        self.assertEqual(subjects.count("HyperADE checkpoint baseline"), 3)
        self.assertEqual(sum(subject.startswith('{"seq":') for subject in subjects), 3)

    def test_checkpoint_round_trip_with_unicode_and_bracket_paths(self):
        names = ("测试", "a[1]")
        write_bytes = Path.write_bytes

        def check_pathspecs(path, data):
            if path.name == "add-paths":
                # Even Git versions that accept split byte sequences must receive valid UTF-8.
                specs = data.decode("utf-8").split("\0")
                self.assertIn(r":(top,glob)测\试", specs)
                self.assertIn(r":(top,glob)a\[1\]", specs)
            return write_bytes(path, data)

        with patch.object(Path, "write_bytes", check_pathspecs):
            for i, name in enumerate(names):
                self.put(name, f"before {i}")
            before = self.checkpoint("before")
            for i, name in enumerate(names):
                self.put(name, f"after {i}")
            after = self.checkpoint()

        def render(root, run, base, target, **_):
            return {"names": run(("diff", "--name-only", "-z", base, target, "--"))[1].split(b"\0")[:-1],
                    "patch": run(("diff", "--no-ext-diff", "--no-textconv", base, target, "--"))[1]}

        diff = checkpoint_diff(self.repo, "thread/one", after["seq"], render=render)
        self.assertCountEqual(diff["names"], map(os.fsencode, names))
        tree_paths = self.git("ls-tree", "-r", "--name-only", "-z", before["tree"]).split(b"\0")
        receipt = restore_checkpoint(self.repo, "thread/one", before["seq"])
        self.assertEqual(receipt["files_restored"], 2)
        for i, name in enumerate(names):
            self.assertIn(os.fsencode(name), tree_paths)
            self.assertIn(f"-before {i}\n+after {i}\n".encode(), diff["patch"])
            self.assertEqual((self.repo / name).read_bytes(), f"before {i}\n".encode())

    def test_protected_untracked_state_is_not_hashed_or_restored(self):
        # Reuse the runner's denied spellings to create synthetic files in the
        # temporary repo, never under a host application's state directory.
        agent_dir, state_json = sorted(name for name in _DENIED_NAMES if name.startswith(".cl"))
        cli_dir = next(name for name in _DENIED_NAMES if name.startswith(".cod"))
        db_name = "state_fixture"
        names = (state_json, state_json + ".bak", f"{agent_dir}/session.json", f"{cli_dir}/fixture.json",
                 f"{db_name}.sqlite-wal", ".ssh/key")
        self.assertTrue(state_json.endswith(".json"))
        protected = [self.put(name, "synthetic protected bytes " + str(i)) for i, name in enumerate(names)]
        row = self.checkpoint("before")
        tree = self.git("ls-tree", "-r", "--name-only", row["tree"]).splitlines()
        objects = self.git("cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
        self.put("tracked.txt", "changed")
        restore_checkpoint(self.repo, "thread/one", row["seq"])
        for path in protected:
            self.assertNotIn(os.fsencode(path.relative_to(self.repo).as_posix()), tree)
            self.assertNotIn(self.git("hash-object", "--no-filters", "--", str(path)).strip(), objects)
            self.assertTrue(path.read_bytes().startswith(b"synthetic protected bytes"))

    def test_checkpoints_are_isolated_between_linked_worktrees(self):
        a, b = self.root / "linked-a", self.root / "linked-b"
        self.git("worktree", "add", "--detach", str(a), "HEAD")
        self.git("worktree", "add", "--detach", str(b), "HEAD")
        (a / "tracked.txt").write_bytes(b"only A\n")
        first = create_checkpoint(a, "same/thread", "turn", "before")
        self.assertEqual(list_checkpoints(b, "same/thread"), [])
        with self.assertRaises(GitOpError) as exc:
            restore_checkpoint(b, "same/thread", first["seq"])
        self.assertEqual(exc.exception.status, 404)
        self.assertEqual((b / "tracked.txt").read_bytes(), b"base\n")
        (b / "tracked.txt").write_bytes(b"only B\n")
        other = create_checkpoint(b, "same/thread", "turn", "before")
        self.assertEqual((other["seq"], first["seq"]), (1, 1))
        self.assertEqual(list_checkpoints(b, "same/thread"), [other])
        self.assertEqual(cleanup_thread_checkpoints(b, "same/thread"), 1)
        self.assertEqual(list_checkpoints(a, "same/thread"), [first])

    def test_restore_eol_uses_target_attributes_even_for_unchanged_blob(self):
        attrs = self.put(".gitattributes", "*.txt text eol=crlf")
        path = self.repo / "tracked.txt"
        path.write_bytes(b"base\r\n")
        first = self.checkpoint("before")
        self.put(".gitattributes", "*.txt text eol=lf")
        path.write_bytes(b"base\n")
        second = self.checkpoint()
        self.assertEqual(self.git("rev-parse", first["tree"] + ":tracked.txt"),
                         self.git("rev-parse", second["tree"] + ":tracked.txt"))
        receipt = restore_checkpoint(self.repo, "thread/one", first["seq"])
        self.assertEqual(path.read_bytes(), b"base\r\n")
        self.assertIn(b"eol=crlf", attrs.read_bytes())
        restore_checkpoint(self.repo, "thread/one", receipt["pre_restore_seq"])
        self.assertEqual(path.read_bytes(), b"base\n")
        self.assertIn(b"eol=lf", attrs.read_bytes())

    def test_snapshot_timeout_includes_lock_wait(self):
        entered, release = Event(), Event()

        def holder():
            with _LOCK:
                entered.set()
                release.wait(5)

        thread = Thread(target=holder)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            started = monotonic()
            with self.assertRaises(GitOpError) as exc:
                snapshot_tree(self.repo, timeout=0.05)
            self.assertEqual(exc.exception.code, "git_timeout")
            self.assertLess(monotonic() - started, 1.0)
        finally:
            release.set()
            thread.join()

    def test_duplicate_and_non_git_or_unborn_skip(self):
        self.assertIsNotNone(self.checkpoint("before"))
        self.assertIsNone(self.checkpoint())
        empty = self.root / "empty"
        empty.mkdir()
        for init in (False, True):
            if init:
                self.git("init", "--template=", cwd=empty)
            self.assertIsNone(snapshot_tree(empty))
            self.assertIsNone(create_checkpoint(empty, "other", "turn", "before"))
            self.assertEqual(list_checkpoints(empty, "other"), [])

    def test_restore_and_undo_preserve_staging_and_ignored_files(self):
        self.put("sub/original.txt", "original")
        first = self.checkpoint("before")
        tracked = self.put("tracked.txt", "changed")
        self.git("add", "--", "tracked.txt")
        original = self.repo / "sub/original.txt"
        original.unlink()
        added = self.put("outside.txt", "added")
        ignored = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (
            self.put(".env", "local only"), self.put("node_modules/pkg/index.js", "untouched"),
            self.put("sub/cache.local", "untouched"))}
        index = (self.repo / ".git/index").read_bytes()
        result = restore_checkpoint(self.repo, "thread/one", first["seq"])
        self.assertEqual((result["files_restored"], result["files_removed"]), (2, 1))
        self.assertEqual(tracked.read_bytes(), b"base\n")
        self.assertEqual(original.read_bytes(), b"original\n")
        self.assertFalse(added.exists())
        safety = list_checkpoints(self.repo, "thread/one")[-1]
        self.assertEqual((safety["seq"], safety["kind"]), (result["pre_restore_seq"], "pre_restore"))
        restore_checkpoint(self.repo, "thread/one", safety["seq"])
        self.assertEqual(tracked.read_bytes(), b"changed\n")
        self.assertEqual(added.read_bytes(), b"added\n")
        self.assertFalse(original.exists())
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)
        for path, expected in ignored.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), expected)

    def test_safety_failure_aborts_even_if_restore_would_delete(self):
        target = self.checkpoint("before")
        tracked = self.put("tracked.txt", "changed")
        extra = self.put("extra.txt", "keep me")
        with patch("hyperade_git_ops.checkpoint._save", side_effect=GitOpError(409, "test", "safety write failed")):
            with self.assertRaisesRegex(GitOpError, "safety write failed"):
                restore_checkpoint(self.repo, "thread/one", target["seq"])
        self.assertEqual((tracked.read_bytes(), extra.read_bytes()), (b"changed\n", b"keep me\n"))
        self.assertEqual(list_checkpoints(self.repo, "thread/one"), [target])

    def test_safe_file_directory_transition_and_ignored_collision(self):
        path = self.put("slot", "original")
        target = self.checkpoint("before")
        path.unlink()
        nested = self.put("slot/nested.txt", "extra")
        ignored = self.put("slot/cache.local", "protected")
        with self.assertRaises(GitOpError) as err:
            restore_checkpoint(self.repo, "thread/one", target["seq"])
        self.assertEqual(err.exception.status, 403)
        self.assertEqual((ignored.read_bytes(), nested.read_bytes()), (b"protected\n", b"extra\n"))
        ignored.unlink()
        result = restore_checkpoint(self.repo, "thread/one", target["seq"])
        self.assertEqual(path.read_bytes(), b"original\n")
        restore_checkpoint(self.repo, "thread/one", result["pre_restore_seq"])
        self.assertEqual(nested.read_bytes(), b"extra\n")

    def test_restore_refuses_symlink_escape(self):
        self.put("sub/file.txt", "original")
        target = self.checkpoint("before")
        (self.repo / "sub/file.txt").unlink()
        (self.repo / "sub").rmdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file.txt").write_bytes(b"outside")
        link = self.repo / "sub"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("Creating symbolic links is not permitted")
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                                    shell=False, timeout=5, capture_output=True)
            if result.returncode:
                self.skipTest("Creating a directory junction is not permitted")
            self.addCleanup(link.rmdir)
        with self.assertRaises(GitOpError) as err:
            restore_checkpoint(self.repo, "thread/one", target["seq"])
        self.assertEqual(err.exception.status, 403)
        self.assertEqual((outside / "file.txt").read_bytes(), b"outside")

    def test_gc_and_thread_specific_cleanup(self):
        self.checkpoint("before", tid="unrelated")
        for i in range(33):
            self.put("tracked.txt", str(i))
            self.checkpoint()
        self.assertEqual([row["seq"] for row in list_checkpoints(self.repo, "thread/one")], list(range(4, 34)))
        self.assertEqual(cleanup_thread_checkpoints(self.repo, "thread/one"), 30)
        self.assertEqual(list_checkpoints(self.repo, "thread/one"), [])
        self.assertEqual(len(list_checkpoints(self.repo, "unrelated")), 1)

    def test_diff_resolves_previous_tree_or_head(self):
        self.put("tracked.txt", "first")
        first = self.checkpoint("before")
        self.put("tracked.txt", "second")
        second = self.checkpoint()
        seen = []

        def render(root, run, base, target, *, path_allowed):
            self.assertTrue(path_allowed("tracked.txt"))
            self.assertFalse(path_allowed("../outside.txt"))
            seen.append((base, target))
            return {"files": []}

        self.assertIsNone(checkpoint_diff(self.repo, "thread/one", 1, render=render)["previous_seq"])
        self.assertEqual(checkpoint_diff(self.repo, "thread/one", 2, render=render)["previous_seq"], 1)
        self.assertEqual(seen, [(self.git("rev-parse", "HEAD^{tree}").strip().decode(), first["tree"]),
                                (first["tree"], second["tree"])])

    def test_diff_baseline_survives_head_advance_ref_prune_and_gc(self):
        def render(root, run, base, target, **_):
            return {"diff": run(("diff", base, target, "--", "tracked.txt"))[1]}

        def diff(seq):
            return checkpoint_diff(self.repo, "thread/one", seq, render=render)

        self.put("tracked.txt", "first")
        first = self.checkpoint("before")
        self.put("tracked.txt", "second")
        second = self.checkpoint()
        before, after = diff(1), diff(2)
        self.assertEqual(second["base_tree"], first["tree"])
        self.put("tracked.txt", "head advanced")
        self.git("add", "--", "tracked.txt")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "advance")
        self.assertEqual(diff(1), before)
        # Use the same retention mechanism with a short window for this fixture.
        with patch("hyperade_git_ops.checkpoint._KEEP", 2):
            self.checkpoint()
        self.assertEqual([row["seq"] for row in list_checkpoints(self.repo, "thread/one")], [2, 3])
        self.git("gc", "--prune=now")
        self.assertEqual(diff(2), after)
