import ctypes
import hashlib
import io
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_drop import (
    CHUNK_SIZE, HEADER_OFFSET, HEADER_SESSION, MAX_CHUNK, MAX_FILE,
    ChunkInput, DropError, DropSessionStore, is_plain_local, recent_files,
)
from hyperade_drop import fs
from hyperade_drop.protocol import (
    BUFFER_SIZE, TEMP_PREFIX,
    clean_drop_name, validate_chunk_headers, validate_init, validate_session_id,
)


class Clock:
    now = 0

    def __call__(self):
        return self.now


class DropTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.clock = Clock()
        self.store = DropSessionStore(self.root, node_id="node-a", idle_seconds=5, clock=self.clock)
        self.addCleanup(self.store.reap, closing=True)

    def error_status(self, status, func, *args):
        with self.assertRaises(DropError) as raised:
            func(*args)
        self.assertEqual(raised.exception.status, status)

    def test_open_read_fdopen_failure_closes_only_the_transferred_fd(self):
        name = "read.txt"
        (self.root / name).write_bytes(b"content")
        with fs.Directory(self.root) as directory:
            with ExitStack() as mocks:
                if os.name == "nt":
                    crt = fs.msvcrt
                    convert = mocks.enter_context(patch.object(crt, "open_osfhandle", wraps=crt.open_osfhandle))
                    close_handle = mocks.enter_context(patch.object(fs, "_close", wraps=fs._close))
                wrap = mocks.enter_context(patch.object(os, "fdopen", side_effect=OSError("fdopen failed")))
                close = mocks.enter_context(patch.object(os, "close", wraps=os.close))
                with self.assertRaisesRegex(OSError, "fdopen failed"), directory.open_read(name):
                    self.fail("a failed fdopen must not yield a stream")
                close.assert_called_once_with(wrap.call_args.args[0])
                if os.name == "nt":
                    self.assertTrue(convert.call_args.args[1] & os.O_NOINHERIT)
                    close_handle.assert_not_called()
            with directory.open_read(name) as stream:
                self.assertEqual(stream.read(), b"content")
            self.assertTrue(stream.closed)

    def start(self, name="file.txt", size=4):
        status, receipt = self.store.init({"name": name, "size": size})
        self.assertEqual((status, receipt["node_id"], receipt["chunk_size"]), (201, "node-a", CHUNK_SIZE))
        return receipt["session_id"]

    def finish_bytes(self, name, data):
        session_id = self.start(name, len(data))
        self.store.chunk(session_id, 0, len(data), io.BytesIO(data))
        status, receipt = self.store.finish(session_id)
        self.assertEqual((status, receipt["ok"], receipt["size"]), (201, True, len(data)))
        return receipt["name"]

    def test_status_reports_committed_offset_and_refreshes_idle_clock(self):
        sid = self.start()
        expected = dict(ok=True, session_id=sid, node_id="node-a", name="file.txt", size=4,
                        received=0, chunk_size=CHUNK_SIZE, busy=False, prefix_sha256=hashlib.sha256(b"").hexdigest())
        self.assertEqual(self.store.status(sid), (200, expected))
        self.store.chunk(sid, 0, 2, io.BytesIO(b"ab"))
        expected.update(received=2, prefix_sha256=hashlib.sha256(b"ab").hexdigest())
        self.clock.now = 4
        self.assertEqual(self.store.status(sid), (200, expected))
        self.clock.now = 8
        self.assertEqual(self.store.status(sid), (200, expected))
        self.clock.now = 13
        self.error_status(404, self.store.status, sid)
        canceled = self.start()
        self.store.cancel(canceled)
        self.error_status(404, self.store.status, canceled)
        self.error_status(404, self.store.status, "a0" * 16)

    def test_busy_status_exposes_only_committed_bytes(self):
        sid = self.start()
        entered, release = threading.Event(), threading.Event()

        class Source(io.BytesIO):
            def read(self, length):
                entered.set()
                if not release.wait(4):
                    raise TimeoutError()
                return super().read(length)

        worker = threading.Thread(target=self.store.chunk, args=(sid, 0, 2, Source(b"ab")))
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            self.clock.now = 6
            status, result = self.store.status(sid)
            self.assertEqual((status, result["busy"], result["received"]), (200, True, 0))
        finally:
            release.set()
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.store.status(sid)[1]["received"], 2)

    def test_status_hash_excludes_inflight_and_rolled_back_tail(self):
        sid = self.start()
        self.store.chunk(sid, 0, 2, io.BytesIO(b"ab"))
        prefix = hashlib.sha256(b"ab").hexdigest()
        store = self.store

        class Short(io.BytesIO):
            def read(self, size):
                if self.tell():
                    self.status = store.status(sid)[1]
                return super().read(size)

        source = Short(b"x")
        self.error_status(400, store.chunk, sid, 2, 2, source)
        self.assertTrue(source.status["busy"])
        for status in (source.status, store.status(sid)[1]):
            self.assertEqual((status["received"], status["prefix_sha256"]), (2, prefix))
        store.chunk(sid, 2, 2, io.BytesIO(b"cd"))
        self.assertEqual(store.status(sid)[1]["prefix_sha256"], hashlib.sha256(b"abcd").hexdigest())

    def test_streams_multiple_chunks_and_checks_bytes(self):
        first = bytes(range(256)) * (CHUNK_SIZE // 256)
        second = b"last\r\n\x1a\x00"
        session_id = self.start(size=len(first) + len(second))

        class Guarded:
            def __init__(self, data):
                self.data = io.BytesIO(data)

            def read(self, size):
                if not 0 < size <= BUFFER_SIZE:
                    raise AssertionError("Unbounded read")
                return self.data.read(size)

        for offset, block in ((0, first), (len(first), second)):
            status, receipt = self.store.chunk(session_id, offset, len(block), Guarded(block))
            self.assertEqual((status, receipt["received"]), (200, offset + len(block)))
        with patch("hyperade_drop.store.time.time", return_value=1797292800.25):
            status, receipt = self.store.finish(session_id)
        self.assertEqual(status, 201)
        self.assertEqual(receipt["saved_at"], 1797292800.25)
        self.assertEqual((self.root / receipt["name"]).read_bytes(), first + second)
        self.assertEqual(list(self.root.glob(TEMP_PREFIX + "*")), [])

    def test_duplicate_and_occupied_directory(self):
        (self.root / "file (1).txt").mkdir()
        self.assertEqual(self.finish_bytes("file.txt", b"first"), "file.txt")
        self.assertEqual(self.finish_bytes("file.txt", b"second"), "file (2).txt")
        self.assertEqual((self.root / "file.txt").read_bytes(), b"first")
        self.assertEqual((self.root / "file (2).txt").read_bytes(), b"second")
        self.assertTrue((self.root / "file (1).txt").is_dir())

    def test_offset_incomplete_and_rollback_retry(self):
        session_id = self.start(size=5)
        self.error_status(409, self.store.chunk, session_id, 1, 1, io.BytesIO(b"A"))
        self.error_status(409, self.store.finish, session_id)
        self.store.chunk(session_id, 0, 2, io.BytesIO(b"AB"))
        self.error_status(400, self.store.chunk, session_id, 2, 3, ChunkInput(io.BytesIO(b"X"), None, 3))
        self.error_status(409, self.store.chunk, session_id, 3, 2, io.BytesIO(b"YZ"))
        self.store.chunk(session_id, 2, 3, io.BytesIO(b"CDE"))
        self.store.finish(session_id)
        self.assertEqual((self.root / "file.txt").read_bytes(), b"ABCDE")

    def test_cancel_idle_and_inflight(self):
        idle = self.start()
        self.assertEqual(self.store.cancel(idle), (200, {"ok": True}))
        self.assertEqual(list(self.root.iterdir()), [])
        active = self.start()
        session = self.store._sessions[active]
        entered, release = threading.Event(), threading.Event()
        outcome, reads = [], []

        class Gated:
            def read(self, size):
                reads.append(size)
                entered.set()
                if not release.wait(5):
                    raise TimeoutError()
                return b"t"  # Leave bytes outstanding so cancellation must stop the next read.

        def upload():
            try:
                outcome.append(self.store.chunk(active, 0, 4, Gated()))
            except DropError as exc:
                outcome.append(exc.status)

        worker = threading.Thread(target=upload, daemon=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertFalse(session.cancel_event.is_set())
            self.error_status(409, self.store.chunk, active, 0, 4, io.BytesIO(b"test"))
            self.assertEqual(self.store.cancel(active)[0], 200)
            self.assertTrue(session.cancel_event.is_set())
        finally:
            release.set()
            worker.join(5)
        self.assertEqual(outcome, [409])
        self.assertEqual(reads, [4])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_chunk_does_not_reacquire_store_lock_for_each_read(self):
        sid = self.start(size=BUFFER_SIZE * 4)
        original_lock = self.store._lock
        acquisitions = []

        class TracedLock:
            def __enter__(self):
                acquisitions.append(1)
                return original_lock.__enter__()

            def __exit__(self, *exc):
                return original_lock.__exit__(*exc)

        with patch.object(self.store, "_lock", TracedLock()):
            self.store.chunk(sid, 0, BUFFER_SIZE * 4, io.BytesIO(b"t" * (BUFFER_SIZE * 4)))
        self.assertEqual(len(acquisitions), 2)

    def test_expiry_and_orphan_sweep(self):
        session_id = self.start()
        expired = self.root / (TEMP_PREFIX + "orphan.part")
        fresh = self.root / (TEMP_PREFIX + "fresh.part")
        for path in (expired, fresh):
            path.write_bytes(b"x")
        stale = time.time() - 3600
        os.utime(expired, (stale, stale))
        self.clock.now = 6
        self.store.reap()
        self.error_status(404, self.store.finish, session_id)
        self.assertEqual(set(self.root.iterdir()), {fresh})

    def test_other_store_does_not_sweep_live_part(self):
        active = self.start()
        other = DropSessionStore(self.root, node_id="node-b", idle_seconds=0.001)
        self.addCleanup(other.reap, closing=True)
        time.sleep(0.02)
        other.reap()
        self.store.chunk(active, 0, 4, io.BytesIO(b"test"))
        self.store.finish(active)
        self.assertEqual((self.root / "file.txt").read_bytes(), b"test")

    def test_orphan_scanning_does_not_hold_store_lock(self):
        entered, release, initialized = (threading.Event() for _ in range(3))
        original = os.scandir
        ids = []

        def slow_scan(path):
            entered.set()
            if not release.wait(5):
                raise OSError("Timed out waiting for scan gate")
            return original(path)

        def init():
            ids.append(self.start())
            initialized.set()

        sweep = threading.Thread(target=self.store.reap, daemon=True)
        upload = threading.Thread(target=init, daemon=True)
        with patch("hyperade_drop.store.os.scandir", side_effect=slow_scan):
            sweep.start()
            try:
                self.assertTrue(entered.wait(2))
                upload.start()
                self.assertTrue(initialized.wait(2))
            finally:
                release.set()
                sweep.join(5)
                if upload.ident is not None:
                    upload.join(5)
        self.store.chunk(ids[0], 0, 4, io.BytesIO(b"file"))

    def test_names_and_limits(self):
        for ext in (".lnk", ".url", ".scf", ".pif"):
            for name in ("x" + ext, "dir\\x" + ext.upper() + ". . ", "x" * 1700 + ext, ext):
                with self.subTest(name=name):
                    self.error_status(400, clean_drop_name, name)
        for name in (TEMP_PREFIX + "x", "x" * 2049, "x\ud800.txt", "dir/.. "):
            self.error_status(400, clean_drop_name, name)
        self.assertEqual(clean_drop_name(r"C:\folder\CON.txt"), "_CON.txt")
        for name in ("PRN", "AUX.txt", "NUL.txt", "COM9", "LPT1", "CONIN$", "CONOUT$"):
            self.assertEqual(clean_drop_name(name), "_" + name)
        name = clean_drop_name("😀" * 200 + ".txt")
        self.assertTrue(name.endswith(".txt"))
        self.assertLessEqual(len(name.encode("utf-16-le")), 320)
        self.assertLessEqual(len(name.encode("utf-8")), 255)
        self.assertEqual(validate_init({"name": "big.bin", "size": MAX_FILE})[1], MAX_FILE)
        self.error_status(413, validate_init, {"name": "big.bin", "size": MAX_FILE + 1})
        self.error_status(400, validate_init, {"name": "x", "size": True})
        self.error_status(400, validate_init, {"name": "x", "size": 1, "extra": 1})

    def test_wire_validation_body_boundary_and_timeout(self):
        sid = "a" * 32
        octets = "application/octet-stream"
        self.assertEqual((HEADER_SESSION, HEADER_OFFSET), ("X-HyperADE-Drop-Session", "X-HyperADE-Drop-Offset"))
        self.assertEqual(validate_session_id({"session_id": sid.upper()}), sid)
        self.assertEqual(validate_chunk_headers(sid, "0", "2", octets, None), (sid, 0, 2))
        self.error_status(413, validate_chunk_headers, sid, "0", str(MAX_CHUNK + 1), octets, None)
        self.error_status(413, validate_chunk_headers, sid, "0", "9" * 100, octets, None)
        self.error_status(415, validate_chunk_headers, sid, "0", "2", "text/plain", None)
        self.error_status(400, validate_chunk_headers, sid, "0", "2", octets, "chunked")
        stream = io.BytesIO(b"OKnext request")
        body = ChunkInput(stream, None, 2)
        self.assertEqual((body.read(), body.read(), stream.read()), (b"OK", b"", b"next request"))

        class TimedOut:
            def read(self, size):
                raise TimeoutError()

        self.error_status(408, ChunkInput(TimedOut(), None, 2).read)

    def test_chunk_total_deadline_includes_successful_short_reads(self):
        clock = Clock()
        timeouts, reads = [], []

        class Socket:
            def gettimeout(self):
                return 60

            def settimeout(self, seconds):
                timeouts.append(seconds)

        class Trickle:
            def read(self, size):
                reads.append(size)
                clock.now += 9
                return b"x"

        with patch("hyperade_drop.protocol.time.monotonic", clock):
            source = ChunkInput(Trickle(), Socket(), 3, timeout=20)
            self.assertEqual((source.read(), source.read()), (b"x", b"x"))
            self.error_status(408, source.read)  # Last successful socket read still arrives too late.
            self.error_status(408, source.read)  # Already expired: no more socket reads.
        self.assertEqual(reads, [3, 2, 1])
        self.assertEqual(timeouts, [15, 60, 11, 60, 2, 60])

    def test_session_limit_and_close(self):
        small = DropSessionStore(self.root, max_sessions=1)
        self.addCleanup(small.reap, closing=True)
        small.init({"name": "one", "size": 1})
        self.error_status(429, small.init, {"name": "two", "size": 1})
        small.reap(closing=True)
        self.assertEqual(list(self.root.iterdir()), [])
        self.error_status(503, small.init, {"name": "three", "size": 1})

    def test_rejects_link_targets_and_ancestors(self):
        target = self.root / "target"
        target.mkdir()
        data = target / "plain.txt"
        data.write_bytes(b"data")
        link = self.root / "alias"
        file_link = self.root / "alias.txt"
        if os.name == "nt":
            cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
            # Both fixture names are fixed and relative to the temporary directory.
            result = subprocess.run([str(cmd), "/d", "/c", "mklink", "/J", link.name, target.name],
                                    cwd=self.root, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            self.addCleanup(link.rmdir)
            self.assertEqual(link.lstat().st_reparse_tag, stat.IO_REPARSE_TAG_MOUNT_POINT)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(link.unlink)
        self.assertEqual((link / data.name).read_bytes(), b"data")
        self.assertTrue(is_plain_local(target))
        self.assertTrue(is_plain_local(data, file=True))
        self.assertFalse(is_plain_local(link))
        self.assertFalse(is_plain_local(link / data.name, file=True))
        self.error_status(400, DropSessionStore, link)

        # File symlinks are supplemental on Windows; the junction above is mandatory.
        try:
            file_link.symlink_to(data)
        except OSError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) != 1314:
                raise
        else:
            self.addCleanup(file_link.unlink)
            self.assertFalse(is_plain_local(file_link, file=True))
            self.assertEqual(self.finish_bytes("alias.txt", b"new"), "alias (1).txt")
        self.assertEqual(data.read_bytes(), b"data")

    @unittest.skipUnless(os.name == "nt", "DOS aliases require Windows")
    def test_writes_to_directory_with_short_path(self):
        long_dir = self.root / "Wave receive directory"
        long_dir.mkdir()
        get_short = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        get_short.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
        get_short.restype = ctypes.c_uint32
        buf = ctypes.create_unicode_buffer(32768)
        count = get_short(str(long_dir), buf, len(buf))
        if not 0 < count < len(buf):
            raise ctypes.WinError(ctypes.get_last_error())
        short_dir = Path(buf.value)
        if short_dir == long_dir:
            self.skipTest("This volume did not supply an 8.3 alias")
        self.assertTrue(short_dir.samefile(long_dir))
        self.assertTrue(is_plain_local(short_dir))
        store = DropSessionStore(short_dir)
        self.addCleanup(store.reap, closing=True)
        _, session = store.init({"name": "sample.txt", "size": 2})
        store.chunk(session["session_id"], 0, 2, io.BytesIO(b"ok"))
        status, receipt = store.finish(session["session_id"])
        self.assertEqual(status, 201)
        self.assertEqual((long_dir / receipt["name"]).read_bytes(), b"ok")
        self.assertTrue(is_plain_local(short_dir / receipt["name"], file=True))
        self.assertEqual([entry["name"] for entry in recent_files(short_dir)[0]], ["sample.txt"])

    def test_recent_files_ignores_parts_and_is_bounded(self):
        self.finish_bytes("one.txt", b"1")
        self.finish_bytes("two.txt", b"22")
        old = time.time() - 3600
        os.utime(self.root / "one.txt", (old, old))
        self.start("incomplete.txt")
        (self.root / "directory").mkdir()
        entries, truncated = recent_files(self.root, limit=1, budget_seconds=5)
        self.assertFalse(truncated)
        self.assertEqual([(x["name"], x["size"]) for x in entries], [("two.txt", 2)])
        self.assertEqual(recent_files(self.root, scan_limit=0), ([], True))
        self.assertEqual(recent_files(self.root, budget_seconds=0), ([], True))


if __name__ == "__main__":
    unittest.main()
