import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_drop import CHUNK_SIZE, DropError, DropSessionStore
from hyperade_drop.fs import Directory
from hyperade_drop.outbox import Outbox
from hyperade_drop.protocol import BUFFER_SIZE, TEMP_PREFIX


class DropCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.drop = self.root / "drop"
        self.drop.mkdir()
        self.now = 1000

    def clock(self):
        return self.now

    def rejected(self, status, func, *args, **kwargs):
        with self.assertRaises(DropError) as error:
            func(*args, **kwargs)
        self.assertEqual(error.exception.status, status)


class OutboxTests(DropCase):
    def setUp(self):
        super().setUp()
        self.folder = self.root / "outbox"
        self.box = self.open_box()

    def open_box(self):
        return Outbox(self.folder, self.drop, sensitive_segment=lambda n: n.endswith(".key"), clock=self.clock)

    def test_explicit_grant_reload_expiry_and_no_delete_of_inbox(self):
        path = self.drop / "memo.txt"
        path.write_bytes(b"private")
        spec = {"source": "drop", "name": path.name}
        self.assertEqual(self.box.items(), [])
        self.rejected(404, self.box.download, path.name)
        self.rejected(403, self.box.share, spec)
        for ttl in (0, -1, True, 1.5, 604801):
            self.rejected(400, self.box.share, dict(spec, ttl_seconds=ttl), allow_drop=True)
        item = self.box.share(spec, allow_drop=True)
        self.assertRegex(item["share_id"], r"^[a-f0-9]{32}$")
        self.assertEqual(item["expires_at"] - item["created_at"], 86400)
        self.assertEqual(self.open_box().items(), [item])
        self.box.revoke(item["share_id"])
        self.assertTrue(path.exists())
        self.rejected(404, self.open_box().download, item["share_id"])
        item = self.box.share(dict(spec, ttl_seconds=604800), allow_drop=True)
        self.now += 604800
        self.assertEqual(self.open_box().items(), [])
        self.rejected(404, self.box.download, item["share_id"])

    def test_atomic_index_revoke_only_last_reference_and_not_a_replacement(self):
        path = self.folder / "memo.txt"
        path.write_bytes(b"first")
        spec = {"source": "outbox", "name": path.name}
        a, b = (self.box.share(spec)["share_id"] for _ in range(2))
        with patch("hyperade_drop.fs.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                self.box.revoke(a)
        self.assertEqual(len(self.open_box().items()), 2)
        self.assertFalse(self.box.revoke(a)["file_removed"])
        self.assertTrue(path.exists())
        self.assertTrue(self.box.revoke(b)["file_removed"])
        self.assertFalse(path.exists())
        path.write_bytes(b"original")
        sid = self.box.share(spec)["share_id"]
        new = self.folder / "new"
        new.write_bytes(b"replaced")
        new.replace(path)
        self.rejected(404, self.box.download, sid)
        self.box.revoke(sid)
        self.assertEqual(path.read_bytes(), b"replaced")
        self.assertEqual(set(self.folder.iterdir()), {path, self.folder / "index.json"})

    def test_same_file_same_timestamps_new_bytes_are_not_granted_or_deleted(self):
        path, other = self.folder / "report", self.root / "replacement"
        path.write_bytes(b"public")
        other.write_bytes(b"secret")
        stamp = path.stat()
        os.utime(other, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        shutil.copy2(other, path)
        self.assertTrue(os.path.samestat(stamp, path.stat()))
        self.assertEqual(stamp.st_mtime_ns, path.stat().st_mtime_ns)
        box = self.open_box()
        for value in (None, "bytes=0-1"):
            self.rejected(404, box.download, sid, value)
        self.assertFalse(box.revoke(sid)["file_removed"])
        self.assertEqual(path.read_bytes(), b"secret")

    def test_swap_between_validation_and_removal_cannot_delete_replacement(self):
        path, other = self.folder / "file", self.folder / "other"
        path.write_bytes(b"shared")
        other.write_bytes(b"replacement")
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        delete_open = Directory.delete_open

        def race(folder, name, stream):
            try:
                other.replace(path)
            except PermissionError:
                self.assertEqual(os.name, "nt")  # the removal handle pins the name
            delete_open(folder, name, stream)

        with patch.object(Directory, "delete_open", autospec=True, side_effect=race) as remove:
            result = self.box.revoke(sid)
            remove.assert_called_once()
        kept = other if other.exists() else path
        self.assertEqual(kept.read_bytes(), b"replacement")
        self.assertEqual(result["file_removed"], not path.exists())
        self.rejected(404, self.open_box().download, sid)

    def test_damaged_index_refuses_every_grant_and_is_not_overwritten(self):
        path = self.folder / "file"
        path.write_bytes(b"public")
        spec = dict(source="outbox", name=path.name)
        sid = self.box.share(spec)["share_id"]
        index = self.folder / "index.json"
        row = json.loads(index.read_bytes())[sid]
        for damage in (b"{", b"[]", b"null", b'{"x":{}}',
                       json.dumps({sid: row, "0" * 32: dict(row, identity=[])}).encode(),
                       json.dumps({sid: dict(row, sha256="")}).encode(),
                       json.dumps({sid: dict(row, expires_at="forever")}).encode()):
            with self.subTest(damage=damage):
                index.write_bytes(damage)
                box = self.open_box()
                self.rejected(503, box.items)
                self.rejected(503, box.download, sid)
                self.rejected(503, box.revoke, sid)
                self.rejected(503, box.share, spec)
                self.assertEqual(index.read_bytes(), damage)

    def test_unsafe_and_private_names(self):
        for name in ("../x", "x/y", r"x\y", "x:stream", "NUL", "x."):
            self.rejected(400, self.box.share, {"source": "outbox", "name": name})
        for name in ("index.json", "INDEX.JSON", "private.key", "upload.part", TEMP_PREFIX + "abc.part.meta"):
            self.rejected(403, self.box.share, {"source": "outbox", "name": name})
        path = self.folder / "file"
        path.write_bytes(b"two links")
        os.link(path, self.drop / "other")
        self.rejected(403, self.box.share, {"source": "outbox", "name": path.name})
        with self.assertRaises(DropError):
            Outbox(self.drop, self.drop, sensitive_segment=lambda n: False)

    def test_symlink_is_not_a_source(self):
        path = self.drop / "file"
        path.write_bytes(b"private")
        try:
            (self.folder / "alias").symlink_to(path)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Creating symlinks requires Windows developer mode")
            raise
        self.rejected(403, self.box.share, {"source": "outbox", "name": "alias"})

    def test_single_range_bounds_and_change_during_read(self):
        path = self.folder / "data.bin"
        raw = bytes(range(256)) * 600
        path.write_bytes(raw)
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        for value, expected, body in (
            ("bytes=1-5", 206, raw[1:6]), ("bytes=9-", 206, raw[9:]), ("bytes=-3", 206, raw[-3:]),
            ("bytes=9-9999999", 206, raw[9:]), ("bytes=-0", 416, b""), ("bytes=5-4", 416, b""),
            ("bytes=1-2,4-6", 416, b""), ("bytes=9999999-", 416, b""), ("items=1-2", 416, b""),
        ):
            status, headers, data = self.box.download(sid, value)
            with data.stack:
                output = io.BytesIO()
                data.write_to(output.write)
                self.assertEqual((status, output.getvalue()), (expected, body))
                if status == 416:
                    self.assertEqual(headers["Content-Range"], f"bytes */{len(raw)}")
        _, _, data = self.box.download(sid)
        sizes = []

        def mutate(block):
            sizes.append(len(block))
            path.rename(self.folder / "old")
            path.write_bytes(b"changed")

        with data.stack, self.assertRaises(OSError):
            data.write_to(mutate)
        self.assertEqual(path.read_bytes(), b"changed")
        self.assertEqual(sizes, [BUFFER_SIZE])


class ResumeTests(DropCase):
    def store(self, **kwargs):
        store = DropSessionStore(self.drop, clock=self.clock, idle_seconds=30, **kwargs)
        self.addCleanup(store.close)
        return store

    def start(self, store, size=6):
        sid = store.init({"name": "file.txt", "size": size})[1]["session_id"]
        part = self.drop / f"{TEMP_PREFIX}{sid}.part"
        return sid, part, part.with_suffix(".part.meta")

    def test_repeated_restarts_truncate_uncommitted_tail_and_continue_digest(self):
        store = self.store()
        prefix = b"a" * (BUFFER_SIZE + 1)
        sid, part, meta = self.start(store, len(prefix) + 2)
        initial = json.loads(meta.read_bytes())
        self.assertEqual(initial, dict(session_id=sid, name="file.txt", size=len(prefix) + 2, received=0,
                                       chunk_size=CHUNK_SIZE, expires_at=1030, identity=initial["identity"],
                                       prefix_sha256=hashlib.sha256(b"").hexdigest()))
        store.close()
        store = self.store()
        self.now += 5
        store.chunk(sid, 0, len(prefix), io.BytesIO(prefix))
        store.close()
        saved = json.loads(meta.read_bytes())
        self.assertEqual(saved["prefix_sha256"], hashlib.sha256(prefix).hexdigest())
        self.assertEqual(saved["expires_at"], 1035)
        with part.open("ab") as stream:
            stream.write(b"not committed")
        store = self.store()
        self.assertEqual(store.status(sid)[1]["received"], len(prefix))
        store.chunk(sid, len(prefix), 1, io.BytesIO(b"b"))
        store.close()
        self.assertEqual(part.read_bytes(), prefix + b"b")
        store = self.store()
        store.chunk(sid, len(prefix) + 1, 1, io.BytesIO(b"c"))
        self.assertEqual(store.finish(sid)[0], 201)
        self.assertEqual((self.drop / "file.txt").read_bytes(), prefix + b"bc")
        self.assertFalse(part.exists() or meta.exists())

    def test_reject_damaged_replaced_expired_and_orphaned_parts(self):
        store = self.store()
        cases = ("hash", "id", "short", "missing_part", "missing_meta", "invalid", "expiry")
        rows = {kind: self.start(store) for kind in cases}
        for sid, _, _ in rows.values():
            store.chunk(sid, 0, 3, io.BytesIO(b"abc"))
        store.close()
        rows["hash"][1].write_bytes(b"ABC")
        replacement = self.root / "replacement"
        replacement.write_bytes(b"abc")
        replacement.replace(rows["id"][1])
        rows["short"][1].write_bytes(b"ab")
        rows["missing_part"][1].unlink()
        rows["missing_meta"][2].unlink()
        rows["invalid"][2].write_bytes(b"{")
        meta = rows["expiry"][2]
        meta.write_text(json.dumps(dict(json.loads(meta.read_bytes()), expires_at=self.now)))
        store = self.store()
        for sid, _, _ in rows.values():
            self.rejected(404, store.status, sid)
        self.assertEqual(list(self.drop.iterdir()), [])

    def test_first_access_verifies_without_blocking_startup_or_other_sessions(self):
        store = self.store()
        sid, part, _ = self.start(store)
        store.chunk(sid, 0, 3, io.BytesIO(b"abc"))
        store.close()
        with patch("hyperade_drop.store.os.read", side_effect=AssertionError("read prefix at startup")):
            store = self.store()
            store.reap()
        read = os.read
        entered, release = threading.Event(), threading.Event()

        def gated(fd, size):
            entered.set()
            self.assertTrue(release.wait(5))
            return read(fd, size)

        with ThreadPoolExecutor(1) as worker, patch("hyperade_drop.store.os.read", gated):
            verify = worker.submit(store.status, sid)
            try:
                self.assertTrue(entered.wait(5))
                self.rejected(409, store.chunk, sid, 3, 3, io.BytesIO(b"def"))
                self.rejected(409, store.finish, sid)
                other, _, _ = self.start(store)
                store.cancel(other)
            finally:
                release.set()
            self.assertEqual(verify.result()[1]["received"], 3)
        store.close()
        part.write_bytes(b"xyz")
        source = io.BytesIO(b"def")
        self.rejected(404, self.store().chunk, sid, 3, 3, source)
        self.assertEqual(source.tell(), 0)
        self.assertFalse(part.exists())

    def test_cancel_invalidates_disk_before_inflight_body_returns(self):
        store = self.store()
        sid, part, meta = self.start(store)
        entered, release = threading.Event(), threading.Event()

        class Body:
            def read(self, size):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError
                return b"x" * size

        with ThreadPoolExecutor(1) as worker:
            upload = worker.submit(store.chunk, sid, 0, 6, Body())
            try:
                self.assertTrue(entered.wait(5))
                with patch.object(Directory, "unlink", side_effect=PermissionError):
                    self.rejected(500, store.cancel, sid)
                self.assertTrue(meta.exists())
                self.assertEqual(store.cancel(sid)[0], 200)
                self.assertFalse(meta.exists())
            finally:
                release.set()
            self.rejected(409, upload.result)
        self.assertFalse(meta.exists() or part.exists())
        self.rejected(404, self.store().status, sid)

    def test_cancel_serializes_with_a_checkpoint_already_being_replaced(self):
        store = self.store()
        sid, part, meta = self.start(store)
        writing, release, canceling = (threading.Event() for _ in range(3))
        replace = os.replace

        def blocked_replace(*args, **kwargs):
            writing.set()
            self.assertTrue(release.wait(5))
            replace(*args, **kwargs)

        def cancel():
            canceling.set()
            return store.cancel(sid)

        with ThreadPoolExecutor(2) as pool, patch("hyperade_drop.fs.os.replace", blocked_replace):
            upload = pool.submit(store.chunk, sid, 0, 3, io.BytesIO(b"abc"))
            try:
                self.assertTrue(writing.wait(5))
                canceled = pool.submit(cancel)
                self.assertTrue(canceling.wait(5))
                self.assertFalse(canceled.done())
            finally:
                release.set()
            self.assertEqual(canceled.result()[0], 200)
            self.assertFalse(meta.exists())
            self.assertEqual(upload.result()[0], 200)
        self.assertFalse(meta.exists() or part.exists())
        self.rejected(404, self.store().status, sid)

    def test_restored_finish_never_publishes_an_unverified_file(self):
        store = self.store()
        sid, part, meta = self.start(store, 3)
        store.chunk(sid, 0, 3, io.BytesIO(b"abc"))
        store.close()
        part.write_bytes(b"xyz")
        store = self.store()
        with patch("hyperade_drop.store.os.read", side_effect=OSError):
            self.rejected(500, store.finish, sid)
        self.assertTrue(meta.exists())
        self.rejected(404, store.finish, sid)
        self.assertEqual(list(self.drop.iterdir()), [])

    def test_slow_failed_read_refreshes_checkpoint_without_advancing(self):
        store = self.store()
        sid, part, meta = self.start(store)
        store.chunk(sid, 0, 3, io.BytesIO(b"abc"))

        def read(size):
            if size == 3:
                return b"d"
            self.now += 31
            store.reap()
            raise TimeoutError

        self.rejected(408, store.chunk, sid, 3, 3, Mock(read=read))
        store.close()
        saved = json.loads(meta.read_bytes())
        self.assertEqual((saved["received"], saved["expires_at"]), (3, self.now + 30))
        self.assertEqual(part.read_bytes(), b"abc")
        store = self.store()
        store.chunk(sid, 3, 3, io.BytesIO(b"def"))
        store.finish(sid)
        self.assertEqual((self.drop / "file.txt").read_bytes(), b"abcdef")

    def test_reap_rechecks_unloaded_pairs_exclusively_and_sweeps_old_temps(self):
        store = self.store()
        for _ in range(2):
            self.start(store)
        store.close()
        small = self.store(max_sessions=1)
        old, fresh = (self.drop / (TEMP_PREFIX + tag + ".tmp") for tag in ("old", "new"))
        old.touch()
        fresh.touch()
        stale = time.time() - 60
        os.utime(old, (stale, stale))
        small.reap()
        self.assertEqual(len(list(self.drop.glob("*.meta"))), 2)
        self.assertFalse(old.exists())
        self.now += 31
        small.reap()
        self.assertEqual(list(self.drop.iterdir()), [fresh])

        _, part, meta = self.start(small)
        scanner = self.store()  # Cannot take the other store's exclusive handle.
        self.now += 31
        scanner.reap()
        self.assertTrue(part.exists() and meta.exists())
        small.close()
        scanner.reap()
        self.assertEqual(list(self.drop.iterdir()), [fresh])

    def test_failed_checkpoint_rolls_back_and_cancel_removes_both_files(self):
        store = self.store()
        sid, part, meta = self.start(store)
        store.chunk(sid, 0, 3, io.BytesIO(b"abc"))
        before = meta.read_bytes()
        with patch("hyperade_drop.fs.os.replace", side_effect=OSError):
            self.rejected(500, store.chunk, sid, 3, 3, io.BytesIO(b"def"))
        store.close()
        self.assertEqual((part.read_bytes(), meta.read_bytes()), (b"abc", before))
        store = self.store()
        self.assertEqual(store.status(sid)[1]["received"], 3)
        store.cancel(sid)
        self.assertEqual(list(self.drop.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
