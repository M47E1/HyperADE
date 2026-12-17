"""Standalone filesystem tests for persistent Drop uploads and outbox reads."""

import hashlib
import io
import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hyperade_drop import DropError, DropSessionStore
from hyperade_drop.outbox import Outbox
from hyperade_drop.protocol import BUFFER_SIZE, TEMP_PREFIX


class ResumeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def store(self, **kwargs):
        store = DropSessionStore(self.root, **kwargs)
        self.addCleanup(store.close)
        return store

    def test_restart_truncates_uncommitted_tail_and_finishes_exact_bytes(self):
        data = bytes(range(251)) * 1201
        store = self.store()
        _, receipt = store.init({"name": "resume.bin", "size": len(data)})
        sid = receipt["session_id"]
        part = self.root / (TEMP_PREFIX + sid + ".part")
        meta = part.with_suffix(".part.meta")
        self.assertEqual(json.loads(meta.read_bytes())["received"], 0)
        self.assertEqual(self.store()._sessions, {})  # exclusive while the first store is alive
        cut = 100001
        store.chunk(sid, 0, cut, io.BytesIO(data[:cut]))
        self.assertEqual(json.loads(meta.read_bytes())["received"], cut)
        store.close()
        with part.open("ab") as stream:
            stream.write(b"unfinished chunk")
        restarted = self.store()
        self.assertEqual(restarted.status(sid)[1]["received"], cut)
        self.assertEqual(os.fstat(restarted._sessions[sid].part.fd).st_size, cut)
        restarted.chunk(sid, cut, len(data) - cut, io.BytesIO(data[cut:]))
        self.assertEqual(restarted.finish(sid)[0], 201)
        self.assertEqual(hashlib.sha256((self.root / "resume.bin").read_bytes()).digest(), hashlib.sha256(data).digest())
        self.assertEqual(set(p.name for p in self.root.iterdir()), {"resume.bin"})

    def test_short_corrupt_expired_or_linked_parts_are_not_recovered(self):
        for damage in ("short", "metadata", "expired", "hardlink"):
            with self.subTest(damage=damage):
                store = self.store()
                sid = store.init({"name": damage + ".bin", "size": 4})[1]["session_id"]
                store.chunk(sid, 0, 3, io.BytesIO(b"abc"))
                store.close()
                part = self.root / (TEMP_PREFIX + sid + ".part")
                meta = part.with_suffix(".part.meta")
                if damage == "short":
                    part.write_bytes(b"a")
                elif damage == "metadata":
                    meta.write_bytes(b"{ interrupted")
                elif damage == "expired":
                    meta.write_text(json.dumps(dict(json.loads(meta.read_bytes()), expires_at=1)), encoding="utf-8")
                else:
                    os.link(part, self.root / "other.bin")
                with self.assertRaises(DropError) as failure:
                    self.store().status(sid)
                self.assertEqual(failure.exception.status, 404)

    def test_chunk_receipt_failure_does_not_advance_offset(self):
        store = self.store()
        sid = store.init({"name": "receipt.bin", "size": 4})[1]["session_id"]
        with patch.object(store, "_record", side_effect=OSError):
            with self.assertRaises(DropError) as failure:
                store.chunk(sid, 0, 4, io.BytesIO(b"test"))
        self.assertEqual(failure.exception.status, 500)
        store.close()
        self.assertEqual(self.store().status(sid)[1]["received"], 0)

    def test_restart_rejects_replaced_part_or_modified_committed_prefix(self):
        for damage in ("replaced", "in_place"):
            with self.subTest(damage=damage):
                store = self.store()
                name = damage + ".bin"
                sid = store.init({"name": name, "size": 8})[1]["session_id"]
                store.chunk(sid, 0, 3, io.BytesIO(b"abc"))
                store.close()
                part = self.root / (TEMP_PREFIX + sid + ".part")
                content = b"abc-other" if damage == "replaced" else b"xyz-other"
                if damage == "replaced":
                    # Keep the old inode allocated; the new file has the same prefix.
                    part.rename(part.with_suffix(".previous"))
                part.write_bytes(content)
                with self.assertRaises(DropError) as failure:
                    self.store().status(sid)
                self.assertEqual(failure.exception.status, 404)
                self.assertEqual(part.read_bytes(), content)  # No truncation on mismatch.
                self.assertFalse((self.root / name).exists())

    def test_failed_chunk_refreshes_rolled_back_offset_in_memory_and_on_disk(self):
        now = [0]

        class TimedOutChunk:
            def read(self, count):
                if count == 2:
                    return b"x"  # One byte written but not committed.
                now[0] = 8  # Past the original idle deadline while the chunk was busy.
                raise TimeoutError

        with patch("hyperade_drop.store.time", wraps=time) as wall:
            wall.time.side_effect = lambda: 1000 + now[0]
            store = self.store(idle_seconds=5, clock=lambda: now[0])
            sid = store.init({"name": "retry.bin", "size": 5})[1]["session_id"]
            store.chunk(sid, 0, 3, io.BytesIO(b"abc"))
            part = self.root / (TEMP_PREFIX + sid + ".part")
            meta = part.with_suffix(".part.meta")
            self.assertEqual(json.loads(meta.read_bytes())["expires_at"], 1005)
            now[0] = 4
            with self.assertRaises(DropError) as failure:
                store.chunk(sid, 3, 2, TimedOutChunk())
            self.assertEqual(failure.exception.status, 408)
            receipt = json.loads(meta.read_bytes())
            self.assertEqual((receipt["received"], receipt["expires_at"]), (3, 1013))
            self.assertEqual(receipt["prefix_sha256"], hashlib.sha256(b"abc").hexdigest())
            self.assertEqual(store.status(sid)[1]["received"], 3)
            store.close()
            now[0] = 12
            restarted = self.store(idle_seconds=5, clock=lambda: now[0])
            self.assertEqual(restarted.status(sid)[1]["received"], 3)
            restarted.chunk(sid, 3, 2, io.BytesIO(b"de"))
            self.assertEqual(restarted.finish(sid)[0], 201)
            self.assertEqual((self.root / "retry.bin").read_bytes(), b"abcde")


class OutboxStreamTests(unittest.TestCase):
    def test_mid_read_mutation_aborts_full_and_range_before_emitting_changed_block(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            drop = root / "drop"
            drop.mkdir()
            box = Outbox(root / "outbox", drop, sensitive_segment=lambda _: False)
            contents = b"a" * BUFFER_SIZE + b"b" * BUFFER_SIZE
            for status, start, requested in ((200, 0, None), (206, 13, "bytes=13-")):
                with self.subTest(status=status):
                    source = drop / f"source-{status}.bin"
                    source.write_bytes(contents)
                    info = source.stat()
                    key = box.share({"source": "drop", "name": source.name})["share_id"]
                    open_shared = box._open
                    mutate_at = start + BUFFER_SIZE

                    class MutatingRead:
                        def __init__(self, *args):
                            self.file = open_shared(*args)

                        def __getattr__(self, name):
                            return getattr(self.file, name)

                        def read(self, count):
                            if self.file.tell() == mutate_at:
                                # Change the last block after its pre-read check, without changing size.
                                with source.open("r+b") as writer:
                                    writer.seek(mutate_at)
                                    writer.write(b"x")
                                os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
                            return self.file.read(count)

                    with patch.object(box, "_open", side_effect=MutatingRead):
                        actual_status, _, body = box.download(key, requested)
                        output = io.BytesIO()
                        try:
                            self.assertEqual(actual_status, status)
                            with self.assertRaisesRegex(OSError, "changed during download"):
                                body.write_to(output)
                            self.assertEqual(output.getvalue(), contents[start:mutate_at])
                            self.assertLess(output.tell(), body.length)
                        finally:
                            body.close()


if __name__ == "__main__":
    unittest.main()
