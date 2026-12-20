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
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_drop import CHUNK_SIZE, DropError, DropSessionStore, outbox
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

    @contextmanager
    def _controlled_download(self, path, sid, byte_range):
        # Allow concurrent writes to the fixture even on Windows, and inject faults below the wrapper.
        with path.open("rb", buffering=0) as stream:
            source = Mock(wraps=stream)
            with patch.object(Directory, "open_read", return_value=nullcontext(source)):
                status, _, data = self.box.download(sid, byte_range)
            with data.stack:
                self.assertEqual(status, 200 if byte_range is None else 206)
                yield data, source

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
        self.box.download(sid, "bytes=0-1")[2].stack.close()
        self.assertIn(sid, self.box._verified)
        shutil.copy2(other, path)
        self.assertTrue(os.path.samestat(stamp, path.stat()))
        self.assertEqual(stamp.st_mtime_ns, path.stat().st_mtime_ns)
        for value in ("bytes=0-1", None):
            self.rejected(404, self.box.download, sid, value)
            self.assertNotIn(sid, self.box._verified)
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

    def test_ranges_verify_once_per_outbox_and_revoke_rechecks(self):
        path = self.folder / "data.bin"
        raw = b"abcdefgh"
        path.write_bytes(raw)
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        with patch.object(outbox, "_fingerprint", wraps=outbox._fingerprint) as fingerprint:
            for value, expected in (("bytes=1-3", raw[1:4]), ("bytes=-2", raw[-2:]), ("bytes=0-0", raw[:1])):
                status, _, data = self.box.download(sid, value)
                with data.stack:
                    body = io.BytesIO()
                    data.write_to(body.write)
                    self.assertEqual((status, body.getvalue()), (206, expected))
            fingerprint.assert_called_once()
            self.open_box().download(sid)[2].stack.close()
            self.assertEqual(fingerprint.call_count, 2)
            self.assertTrue(self.box.revoke(sid)["file_removed"])
            self.assertEqual(fingerprint.call_count, 3)
            self.assertNotIn(sid, self.box._verified)

    def test_verified_lru_promotes_hits_and_rehashes_evicted_grants(self):
        path = self.folder / "data.bin"
        path.write_bytes(b"abcdef")
        a, b, c = [self.box.share(dict(source="outbox", name=path.name))["share_id"] for _ in range(3)]
        with (patch.object(outbox, "_VERIFIED_LIMIT", 2),
              patch.object(outbox, "_fingerprint", wraps=outbox._fingerprint) as fingerprint):
            for sid, order, hashes in ((a, [a], 1), (b, [a, b], 2), (a, [b, a], 2),
                                       (c, [a, c], 3), (a, [c, a], 3), (b, [a, b], 4)):
                status, _, data = self.box.download(sid, "bytes=1-3")
                with data.stack:
                    self.assertEqual((status, data.stream.read(3)), (206, b"bcd"))
                self.assertEqual(list(self.box._verified), order)
                self.assertEqual(fingerprint.call_count, hashes)
        self.assertEqual({item["share_id"] for item in self.box.items()}, {a, b, c})

    def test_remote_read_failure_evicts_first_range_and_full_download(self):
        path = self.folder / "data.bin"
        path.write_bytes(b"abcdef")
        for value in ("bytes=1-3", None):
            for fault in ("error", "eof"):
                with self.subTest(value=value, fault=fault):
                    sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
                    with self._controlled_download(path, sid, value) as (data, source):
                        self.assertEqual(data.stream.read(0), b"")
                        self.assertIn(sid, self.box._verified)
                        # Remote framing reads before calling data.verify().
                        if fault == "error":
                            source.read.side_effect = OSError("read failed")
                            with self.assertRaisesRegex(OSError, "read failed"):
                                data.stream.read(data.length)
                        else:
                            source.seek(0, os.SEEK_END)
                            self.assertEqual(data.stream.read(data.length), b"")
                        self.assertNotIn(sid, self.box._verified)

    def test_full_download_refreshes_cache_and_stale_stream_failure_spares_new_entry(self):
        path = self.folder / "data.bin"
        path.write_bytes(b"abc")
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        with (self._controlled_download(path, sid, "bytes=0-1") as (old, source),
              patch.object(outbox, "_fingerprint", wraps=outbox._fingerprint) as fingerprint):
            previous = self.box._verified[sid]
            self.box.download(sid)[2].stack.close()
            fingerprint.assert_called_once()
            current = self.box._verified[sid]
            self.assertIsNot(previous, current)
            source.seek(0, os.SEEK_END)
            self.assertEqual(old.stream.read(1), b"")
            self.assertIs(self.box._verified[sid], current)
            with self.assertRaisesRegex(OSError, "Incomplete download"):
                old.write_to(self.fail)
            self.assertIs(self.box._verified[sid], current)

    def test_expiry_evicts_cached_grant_on_access_and_remote_verify(self):
        path = self.folder / "data.bin"
        path.write_bytes(b"abc")
        for action in ("download", "verify", "items", "revoke"):
            with self.subTest(action=action):
                sid = self.box.share(dict(source="outbox", name=path.name, ttl_seconds=1))["share_id"]
                self.box.download(sid, "bytes=0-1")[2].stack.close()
                self.assertIn(sid, self.box._verified)
                if action == "verify":
                    _, _, data = self.box.download(sid, "bytes=0-1")
                    with data.stack:
                        self.assertEqual(data.stream.read(1), b"a")
                        self.now += 1
                        with self.assertRaises(OSError):
                            data.verify()
                else:
                    self.now += 1
                    if action == "items":
                        self.assertEqual(self.box.items(), [])
                    else:
                        self.rejected(404, getattr(self.box, action), sid)
                self.assertNotIn(sid, self.box._verified)

    def test_verified_block_size_and_digest_table_are_bounded(self):
        self.assertEqual(outbox._block_size(1024 * BUFFER_SIZE), BUFFER_SIZE)
        self.assertEqual(outbox._block_size(1024 * BUFFER_SIZE + 1), 2 * BUFFER_SIZE)
        self.assertEqual(outbox._block_size(100 << 30), 4 << 20)
        path = self.folder / "data.bin"
        path.write_bytes(b"abcdef")
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        with patch.object(outbox, "MAX_FILE", 5):
            _, _, data = self.box.download(sid, "bytes=1-2")
            with data.stack:
                self.assertEqual(data.stream.read(data.length), b"bc")
            self.assertNotIn(sid, self.box._verified)

    def test_cached_range_delivers_only_the_bytes_verified_before_rewrite(self):
        path = self.folder / "data.bin"
        raw = b"a" * (5 * BUFFER_SIZE)
        path.write_bytes(raw)
        info = path.stat()
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        self.box.download(sid, "bytes=0-1")[2].stack.close()
        with self._controlled_download(path, sid, "bytes=0-") as (data, source):
            with path.open("r+b") as writer:
                writer.write(b"b" * len(raw))
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            self.assertTrue(os.path.samestat(info, path.stat()))
            self.assertEqual(path.stat().st_mtime_ns, info.st_mtime_ns)
            self.assertEqual(data.stream.read(7), raw[:7])
            rest = bytearray(BUFFER_SIZE - 7)
            self.assertEqual(data.stream.readinto(rest), len(rest))
            self.assertEqual(rest, raw[7:BUFFER_SIZE])
            source.read.assert_called_once_with(BUFFER_SIZE)
            source.readinto.assert_not_called()
            self.assertIn(sid, self.box._verified)
            with self.assertRaisesRegex(OSError, "Shared file changed"):
                data.stream.read(1)
            self.assertEqual(source.read.call_count, 2)
            self.assertNotIn(sid, self.box._verified)

    def test_cached_stream_bounds_and_short_reads(self):
        path = self.folder / "data.bin"
        raw = bytes(range(6)) * BUFFER_SIZE
        path.write_bytes(raw)
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        self.box.download(sid, "bytes=0-1")[2].stack.close()
        _, _, data = self.box.download(sid, f"bytes=7-{5 * BUFFER_SIZE - 1}")
        buf = bytearray(3)
        with data.stack:
            self.assertEqual(data.stream.read(BUFFER_SIZE), raw[7:BUFFER_SIZE + 7])
            self.assertEqual(data.stream.readinto(buf), 3)
            self.assertEqual(buf, raw[BUFFER_SIZE + 7:BUFFER_SIZE + 10])
            self.assertEqual(data.stream.read(), raw[BUFFER_SIZE + 10:5 * BUFFER_SIZE])
            self.assertEqual(data.stream.read(), b"")
            self.assertEqual(data.stream.readinto(buf), 0)
        for method, arg, remaining in (("read", 3, 1), ("readinto", buf, 0)):
            with self.subTest(method=method):
                self.box.download(sid, "bytes=0-1")[2].stack.close()
                with self._controlled_download(path, sid, "bytes=0-") as (data, source):
                    self.assertEqual(data.stream.read(BUFFER_SIZE), raw[:BUFFER_SIZE])
                    source.seek(-remaining, os.SEEK_END)
                    with self.assertRaisesRegex(OSError, "Incomplete download"):
                        getattr(data.stream, method)(arg)
                self.assertNotIn(sid, self.box._verified)

    def test_unavailable_change_stamp_disables_cache(self):
        path = self.folder / "data.bin"
        path.write_bytes(b"abc")
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        self.box.download(sid, "bytes=0-1")[2].stack.close()
        if os.name == "nt":
            with path.open("rb") as stream:
                # A successful call with a zero ChangeTime is not a usable stamp either.
                for result in (False, True):
                    with patch.object(outbox, "_basic_info", return_value=result):
                        self.assertIsNone(outbox._handle_stamp(stream))
        with (patch.object(outbox, "_handle_stamp", return_value=None),
              patch.object(outbox, "_fingerprint", wraps=outbox._fingerprint) as fingerprint):
            for _ in range(2):
                self.box.download(sid, "bytes=1-2")[2].stack.close()
                self.assertNotIn(sid, self.box._verified)
            self.assertEqual(fingerprint.call_count, 2)

    def test_cached_ranges_check_covered_blocks_even_when_stamps_collide(self):
        path = self.folder / "data.bin"
        raw = bytes(range(6)) * BUFFER_SIZE
        for blocks, remote in ((4, False), (5, False), (5, True)):
            with self.subTest(blocks=blocks, remote=remote):
                path.write_bytes(raw)
                info = path.stat()
                sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
                # Model a coarse filesystem clock on every platform, keeping the real file reads.
                with (patch.object(outbox, "_handle_stamp", return_value=(1,)),
                      patch.object(outbox, "_identity", return_value=self.box._grants[sid]["identity"]),
                      patch.object(outbox, "_fingerprint", wraps=outbox._fingerprint) as fingerprint):
                    self.box.download(sid, "bytes=1-2")[2].stack.close()
                    pos = (blocks - 1) * BUFFER_SIZE
                    with path.open("r+b") as stream:
                        stream.seek(pos)
                        stream.write(b"x")
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
                    start = 0 if remote else 7
                    value = f"bytes={start}-{pos + 2}"
                    if blocks == 4:
                        self.rejected(404, self.box.download, sid, value)
                    else:
                        status, _, data = self.box.download(sid, value)
                        self.assertEqual(status, 206)
                        output = io.BytesIO()
                        with data.stack, self.assertRaisesRegex(OSError, "Shared file changed"):
                            if remote:
                                # FrameCipher.encode reads and verifies directly, without write_to.
                                for offset in range(0, data.length, BUFFER_SIZE):
                                    block = data.stream.read(min(BUFFER_SIZE, data.length - offset))
                                    data.verify()
                                    output.write(block)
                            else:
                                data.write_to(output.write)
                        self.assertEqual(output.getvalue(), raw[start:pos])
                    self.assertNotIn(sid, self.box._verified)
                    fingerprint.assert_called_once()

    def test_unsatisfiable_range_checks_identity_without_hashing_or_reading(self):
        path = self.folder / "data.bin"
        path.write_bytes(b"abcd")
        sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
        open_read = Directory.open_read

        @contextmanager
        def tracked(folder, name):
            with open_read(folder, name) as stream:
                spy = Mock(wraps=stream)
                yield spy
                spy.read.assert_not_called()
                spy.readinto.assert_not_called()

        with (patch.object(Directory, "open_read", tracked),
              patch.object(outbox, "_fingerprint", wraps=outbox._fingerprint) as fingerprint):
            status, headers, data = self.box.download(sid, "bytes=4-")
            with data.stack:
                self.assertEqual((status, headers["Content-Range"], data.length), (416, "bytes */4", 0))
                data.write_to(self.fail)
            self.assertNotIn(sid, self.box._verified)
            path.rename(self.folder / "old")
            self.rejected(404, self.box.download, sid, "bytes=4-")
            path.write_bytes(b"wxyz")
            self.rejected(404, self.box.download, sid, "bytes=4-")
            fingerprint.assert_not_called()

    def test_cached_range_rechecks_metadata_content_and_replacement(self):
        for change in ("mtime", "content", "replacement"):
            with self.subTest(change=change):
                path = self.folder / change
                path.write_bytes(b"public")
                sid = self.box.share(dict(source="outbox", name=path.name))["share_id"]
                self.box.download(sid, "bytes=1-2")[2].stack.close()
                info = path.stat()
                if change == "mtime":
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
                elif change == "content":
                    path.write_bytes(b"changed")
                else:
                    new = self.folder / "new"
                    new.write_bytes(b"secret")
                    os.utime(new, ns=(info.st_atime_ns, info.st_mtime_ns))
                    new.replace(path)
                with patch.object(outbox, "_fingerprint", wraps=outbox._fingerprint) as fingerprint:
                    self.rejected(404, self.box.download, sid, "bytes=1-2")
                    fingerprint.assert_called_once()
                self.assertNotIn(sid, self.box._verified)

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
        self.assertNotIn(sid, self.box._verified)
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
        status = store.status(sid)[1]
        self.assertEqual(status["received"], len(prefix))
        self.assertEqual(status["prefix_sha256"], saved["prefix_sha256"])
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
