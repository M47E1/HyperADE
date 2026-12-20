"""Terminal protocol, bounded pumps and real local console lifecycle."""

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_drop import is_plain_local
from hyperade_git_ops import create_worktree, worktree_runtime_env
from hyperade_node_agent import NodeApp, terminal as term
from hyperade_protocol import encode_json


def workspace(case):
    tmp = TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    path = Path(tmp.name).resolve()
    if os.name == "nt" and not is_plain_local(path):
        # Some restricted tokens cannot pin the parents of the user temp
        # directory. The tests only need a cwd; never write into it.
        path = Path(os.environ["SystemRoot"]) / "System32"
    case.assertTrue(is_plain_local(path))
    return path


def unpack(frame):
    event, data, *_ = frame.split(b"\n")
    return event[7:].decode(), json.loads(data[6:])


def input_body(data):
    return encode_json({"data_b64": base64.b64encode(data).decode()})


class ByteRingTests(unittest.TestCase):
    def test_wrap_and_both_cursor_drifts(self):
        ring = term.ByteRing(8)
        ring.append(b"abcdef")
        ring.append(b"ghijk")
        self.assertEqual((ring.start_offset, ring.end_offset), (3, 11))
        for offset in (0, 2, 3, 12, 10**19):
            self.assertEqual(ring.read(offset), (3, b"defghijk"))
        self.assertEqual(ring.read(8), (8, b"ijk"))
        self.assertEqual(ring.read(11), (11, b""))
        ring.append(bytes(range(20)))
        self.assertEqual(ring.read(0), (23, bytes(range(12, 20))))
        self.assertEqual(len(ring._buf), 8)


class PausedBackend:
    def __init__(self, *_):
        self.reading, self.writing, self.release = Event(), Event(), Event()
        self.written = bytearray()

    def read(self):
        self.reading.wait()
        return b""

    def write(self, data):
        self.writing.set()
        self.release.wait()
        self.written.extend(data[:101])
        return min(len(data), 101)

    def exited(self):
        return False

    def terminate(self):
        self.release.set()
        self.reading.set()
        return 7

    def close(self):
        pass

    close_input = close_output = close_console = close


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.catalog = WorkspaceCatalog(lambda p: {"id": "fixture", "path": p})
        self.catalog.register(self.root, is_plain_local)
        self.adapter = SimpleNamespace(register_workspace=self.catalog.register,
                                       list_workspaces=Mock(side_effect=AssertionError("history discovery")))
        # Only the in-memory catalog and shutdown hooks are needed; no keys,
        # adapter discovery, Drop store or node state on disk.
        self.app = NodeApp.__new__(NodeApp)
        self.app._adapters, self.app._retired = {"one": self.adapter}, set()
        self.app._lock, self.app._closed, self.app._closing = Lock(), Event(), Event()
        self.app.events = Mock()
        self.app.extensions = self.app._drops = self.app._probe_thread = None
        self.adapter.close = Mock()
        self.now = 0
        self.manager = self.app.terminals = term.TerminalManager(
            self.app._terminal_workspace, idle_timeout=10, clock=lambda: self.now)
        self.addCleanup(self.manager.close)
        fake = patch.object(term, "_spawn", side_effect=PausedBackend)
        self.spawn = fake.start()
        self.addCleanup(fake.stop)

    def check_error(self, status, operation, *args):
        with self.assertRaises(AdapterError) as exc:
            operation(*args)
        self.assertEqual(exc.exception.status, status)
        return exc.exception.code

    def create(self):
        return self.manager.create("fixture")["terminal_id"]

    def test_workspace_must_be_live_exact_and_unique_across_catalogs(self):
        for bad in ("", None, 12, str(self.root), "other"):
            self.check_error(404, self.manager.create, bad)
        self.app._retired.add("one")
        self.check_error(404, self.create)
        self.app._retired.clear()
        self.app._adapters["two"] = SimpleNamespace(list_workspaces=lambda: [
            {"id": "fixture", "path": str(self.root.parent)}])
        self.check_error(404, self.create)
        self.app._adapters.pop("two")
        self.catalog.unregister(self.root)
        self.check_error(404, self.create)
        self.catalog.register(self.root / "nonexistent-test-worktree", lambda _: True)
        self.check_error(404, self.create)
        self.spawn.assert_not_called()
        self.adapter.list_workspaces.assert_not_called()

    def test_claude_default_uses_its_own_id_without_history_discovery(self):
        from hyperade_adapter_claude_code import ClaudeCodeAdapter

        claude = ClaudeCodeAdapter(default_cwd=self.root, cli_path=self.root / "missing",
                                   projects_dir=self.root / "fixture-projects")
        self.addCleanup(claude.close)
        self.app._adapters = {"claude-code": claude}
        with patch.object(claude._disk, "read", return_value={}) as read:
            default, = claude.list_workspaces()
            read.side_effect = AssertionError("must not scan CLI history")
            tid = self.manager.create(default["id"])["terminal_id"]
            self.assertEqual(self.spawn.call_args.args[0].path, self.root)
            self.manager.get(tid).close()
            self.check_error(404, self.manager.create, default["id"] + "/..")
            self.app._adapters["other"] = SimpleNamespace(list_workspaces=lambda: [
                dict(id=default["id"], path=str(self.root.parent))])
            self.check_error(404, self.manager.create, default["id"])
            read.assert_called_once()
        self.spawn.assert_called_once()

    def test_configured_paths_cannot_bypass_sensitive_and_traversal_checks(self):
        for path in (self.root / ".." / self.root.name, self.root / ".ssh", Path("relative")):
            with self.subTest(path=path):
                class Configured:
                    def configured_workspaces(self):
                        return [dict(id="default", path=str(path))]
                self.check_error(404, term.registered_workspace, [Configured()], "default")
        self.spawn.assert_not_called()

    def test_lost_creation_receipts_release_all_slots_without_a_subscriber(self):
        self.manager.idle_timeout = 1800
        sessions = []
        for _ in range(term.MAX_TERMINALS):
            status, _, raw = self.manager.request("POST", None, None, {}, b'{"workspace_id":"fixture"}')
            self.assertEqual(status, 201)
            sessions.append(self.manager.get(json.loads(raw)["terminal_id"]))
        self.check_error(409, self.create)
        self.assertEqual(list(sessions[0].stream(0, lambda: True)), [])
        sessions[1].ring.append(b"shell banner")
        self.now = term.CLAIM_TIMEOUT
        for session in sessions:
            self.assertTrue(session.done.wait(2) and session.reclaimed)
        self.assertEqual(len({self.create() for _ in sessions}), term.MAX_TERMINALS)

    def test_failed_creation_response_reaps_immediately_without_aging_peers(self):
        peer = self.manager.get(self.create())
        args = ("POST", None, None, {}, b'{"workspace_id":"fixture"}')
        with patch.object(term, "json_reply", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.manager.request(*args)
        self.check_error(410, self.manager.request, *args, lambda: True)
        for session in self.manager._sessions.values():
            if session is not peer:
                self.assertTrue(session.done.wait(2) and session.reclaimed)
        self.assertFalse(peer.stop.is_set())

    def test_stream_input_and_resize_each_claim_only_their_own_terminal(self):
        self.manager.idle_timeout = 1800
        stream, writer, resized, lost = [self.manager.get(self.create()) for _ in range(4)]
        self.now = 1
        stream.ring.append(b"ready")
        self.assertEqual(unpack(next(stream.stream(0, lambda: False)))[0], "data")
        writer.send(b"ok")
        resized.backend.resize = Mock()
        resized.resize(80, 24)
        self.now = term.CLAIM_TIMEOUT + 1
        self.assertTrue(lost.done.wait(2))
        for session in (stream, writer, resized):
            self.assertFalse(session.stop.is_set())
        self.now = 1801
        for session in (stream, writer, resized):
            self.assertTrue(session.done.wait(2))

    def test_schema_and_input_limits(self):
        request = self.manager.request
        for args in ({"cols": 19}, {"cols": 301}, {"rows": 4}, {"rows": 101}, {"rows": 7.0},
                     {"rows": None}, {"cols": True}, {"cwd": "."}, {"command": "other"}):
            self.check_error(400, request, "POST", None, None, {}, encode_json(dict(workspace_id="fixture", **args)))
        self.check_error(413, request, "POST", None, None, {}, b" " * 4097)
        self.spawn.assert_not_called()
        tid = self.create()
        for args in ({"cols": 80}, {"rows": 0, "cols": 80}, {"rows": 10, "cols": "20"},
                     {"rows": 100, "cols": 300, "extra": 1}):
            self.check_error(400, request, "POST", tid, "resize", {}, encode_json(args))
        for value in ("!!", "eA", "eA==\n", "aGk==", "AB==", 42, None):
            self.check_error(400, request, "POST", tid, "input", {}, encode_json({"data_b64": value}))
        self.check_error(413, request, "POST", tid, "input", {}, input_body(b"a" * 16385))
        self.check_error(400, request, "POST", tid, "input", {}, b'{"data_b64":"aGk=","extra":0}')
        self.check_error(400, request, "DELETE", tid, None, {}, b"{}")
        self.assertEqual(request("POST", tid, "input", {}, input_body(b"a" * 16384))[0], 200)

    def test_ordered_partial_writes_backpressure_and_idle_shutdown(self):
        tid = self.create()
        session = self.manager.get(tid)
        backend = session.backend
        session.send(b"A" * 512)
        self.assertTrue(backend.writing.wait(2))
        self.now = 9
        for i in range(term.MAX_PENDING):
            session.send(bytes([i]))
        self.check_error(409, session.send, b"x")
        backend.release.set()
        deadline = monotonic() + 2
        while len(backend.written) < 512 + term.MAX_PENDING and monotonic() < deadline:
            sleep(0.01)
        self.assertEqual(backend.written, b"A" * 512 + bytes(range(term.MAX_PENDING)))
        self.now = 11
        self.assertFalse(session.done.wait(0.2))
        self.now = 19
        self.assertTrue(session.done.wait(2))
        self.check_error(410, session.send, b"x")
        self.check_error(410, session.resize, 30, 10)
        self.assertEqual(unpack(next(session.stream(0, lambda: False))), ("exit", {"code": 7, "offset": 0}))

    def test_limit_includes_concurrent_start_and_close_waits_for_it(self):
        for _ in range(3):
            self.create()
        starting, release = Event(), Event()

        def slow(*args):
            starting.set()
            release.wait(3)
            return PausedBackend()

        self.spawn.side_effect = slow
        with ThreadPoolExecutor(2) as pool:
            creation = pool.submit(self.create)
            self.assertTrue(starting.wait(2))
            self.assertEqual(self.check_error(409, self.create), "terminal_limit_reached")
            closing = pool.submit(self.app.close)
            self.assertTrue(self.app._closed.wait(1))
            self.assertFalse(closing.done())
            release.set()
            self.check_error(503, creation.result, 2)
            closing.result(2)
        self.assertFalse(self.manager._sessions)
        self.check_error(503, self.create)

    def test_four_live_limit_reuses_only_an_exited_slot(self):
        ids = [self.create() for _ in range(4)]
        self.assertEqual(self.check_error(409, self.create), "terminal_limit_reached")
        self.manager.get(ids[1]).close()
        self.assertNotIn(self.create(), ids)
        self.check_error(404, self.manager.get, ids[1])
        for tid in (ids[0], ids[2], ids[3]):
            self.assertFalse(self.manager.get(tid).stop.is_set())

    def mock_posix(self, platform="linux"):
        backend = term._PosixPTY.__new__(term._PosixPTY)
        backend.pid, backend.master, backend.child, backend._draining = 100, 42, Mock(), Event()
        backend.child.wait.return_value = 7
        api = Mock()
        api.tcgetpgrp.return_value = 200
        api.getsid.return_value = backend.pid
        api.getpgid.side_effect = lambda pid: pid // 100 * 100
        api.read.side_effect = BlockingIOError
        backend.exited = Mock(return_value=False)
        backend._pty_sid = Mock(return_value=None)
        backend._flush_io = Mock()  # Never flush a host descriptor.
        # Patch only this module: never signal a host process, even on POSIX.
        fake = patch.multiple(term, os=api, sys=SimpleNamespace(platform=platform),
                              signal=SimpleNamespace(SIGTERM=15, SIGKILL=9), sleep=Mock())
        fake.start()
        self.addCleanup(fake.stop)
        self.addCleanup(self.manager.close)  # Stop any pumps before restoring real OS calls.
        return backend, api

    def test_posix_flushes_after_each_signal_and_retries_timed_out_wait_once(self):
        backend, api = self.mock_posix()
        del backend._flush_io
        backend._groups = Mock(return_value=({backend.pid}, None))
        api.attach_mock(term.sleep, "sleep")
        api.attach_mock(backend.child, "child")
        backend.child.wait.side_effect = [term.subprocess.TimeoutExpired("shell", 2), 7]
        api.tcflush.side_effect = [None, None, OSError("already closed")]
        with patch.dict(sys.modules, termios=Mock(TCIOFLUSH=2, tcflush=api.tcflush)):
            self.assertEqual(backend.terminate(), 7)
        self.assertEqual(api.mock_calls, [
            call.killpg(100, 15), call.tcflush(42, 2), call.sleep(0.15),
            call.killpg(100, 9), call.tcflush(42, 2), call.child.wait(timeout=2),
            call.tcflush(42, 2), call.child.kill(), call.child.wait(timeout=2),
        ])

    def test_linux_leaderless_group_and_sid_rechecked_before_kill(self):
        backend, api = self.mock_posix()
        api.listdir.side_effect = [["self", "301", "302", "401"], ["301", "302", "401", "501"]]
        api.getsid.side_effect = lambda pid: 999 if pid == 401 and api.listdir.call_count == 2 else 100
        self.assertEqual(backend.terminate(), 7)
        self.assertCountEqual([c.args for c in api.killpg.call_args_list],
                              [(100, 15), (200, 15), (300, 15), (400, 15),
                               (100, 9), (200, 9), (300, 9), (500, 9)])
        backend.child.wait.assert_called_once()

    def test_darwin_ps_checks_live_members_not_session_pointers_or_stale_groups(self):
        backend, api = self.mock_posix("darwin")
        api.getsid.side_effect = lambda pid: 999 if pid == 401 else 100
        with patch.object(term.subprocess, "run") as ps:
            ps.return_value.stdout = b" 301 300\n 302 300\n 401 400\n 501 800\n"
            backend.terminate()
        self.assertEqual(ps.call_count, 2)
        for call in ps.call_args_list:
            self.assertEqual(call.args[0], ["/bin/ps", "-A", "-o", "pid=", "-o", "pgid="])
            self.assertFalse(call.kwargs["shell"])
            self.assertEqual(call.kwargs["timeout"], 2)
        self.assertCountEqual([c.args for c in api.killpg.call_args_list],
                              [(g, sig) for sig in (15, 9) for g in (100, 200, 300, 500)])

    def test_darwin_tcgetsid_then_zombie_foreground_with_live_shell(self):
        backend, api = self.mock_posix("darwin")
        del backend._pty_sid  # Use the real SID lookup on both passes.
        backend.child.poll.return_value = None
        api.tcgetsid.side_effect = [backend.pid, OSError()]
        ioctl = Mock(side_effect=OSError)

        def sid(pid):
            if pid != backend.pid:
                raise ProcessLookupError
            return backend.pid

        api.getsid.side_effect = sid
        api.killpg.side_effect = [None, None, PermissionError(), None]
        with patch.dict(sys.modules, fcntl=SimpleNamespace(ioctl=ioctl), termios=SimpleNamespace(TIOCGSID=1)), \
                patch.object(term.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(backend.terminate(), 7)
        api.tcgetsid.assert_called_with(backend.master)
        ioctl.assert_called_once()
        calls = [c.args for c in api.killpg.call_args_list]
        self.assertCountEqual(calls[:2], [(100, 15), (200, 15)])
        self.assertEqual(calls[2:], [(200, 0), (100, 9)])

    def test_darwin_zombie_group_permission_error_after_term(self):
        backend, api = self.mock_posix("darwin")
        api.tcgetpgrp.return_value = backend.pid
        api.killpg.side_effect = [None, PermissionError()]
        backend.child.poll.return_value = 7
        with patch.object(term.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(backend.terminate(), 7)
        self.assertEqual([c.args for c in api.killpg.call_args_list], [(100, 15), (100, 9)])
        backend.child.kill.assert_not_called()
        backend.child.wait.assert_called_once_with(timeout=2)

    def test_bsd_ps_failure_falls_back_and_missing_groups_are_benign(self):
        backend, api = self.mock_posix("freebsd")
        api.killpg.side_effect = ProcessLookupError
        with patch.object(term.subprocess, "run", side_effect=[
                term.subprocess.TimeoutExpired("ps", 2), FileNotFoundError()]) as ps:
            self.assertEqual(backend.terminate(), 7)
        self.assertEqual(ps.call_count, 2)
        self.assertCountEqual([c.args for c in api.killpg.call_args_list],
                              [(100, 15), (200, 15), (100, 9), (200, 9)])

    def test_leaderless_foreground_group_on_enum_failure(self):
        def leaderless_sid(pid):
            if pid == 100:
                return 100
            raise ProcessLookupError()

        backend, api = self.mock_posix()
        api.listdir.side_effect = OSError()
        api.getsid.side_effect = leaderless_sid
        backend._pty_sid = Mock(return_value=100)
        self.assertEqual(backend.terminate(), 7)
        self.assertCountEqual([c.args for c in api.killpg.call_args_list],
                              [(100, 15), (200, 15), (100, 9), (200, 9)])

        # Without tcgetsid and with a live leaderless group, fail closed instead of succeeding.
        backend2, api2 = self.mock_posix()
        api2.listdir.side_effect = OSError()
        api2.getsid.side_effect = leaderless_sid
        with self.assertRaises(OSError):
            backend2.terminate()
        self.assertIn((100, 15), [c.args for c in api2.killpg.call_args_list])
        self.assertIn((100, 9), [c.args for c in api2.killpg.call_args_list])
        self.assertNotIn((200, 15), [c.args for c in api2.killpg.call_args_list])

        # When killpg(200, 0) confirms the leaderless group already exited, succeed.
        backend3, api3 = self.mock_posix()
        api3.listdir.side_effect = OSError()
        api3.getsid.side_effect = leaderless_sid
        api3.killpg.side_effect = lambda g, sig: (_ for _ in ()).throw(ProcessLookupError()) if g == 200 else None
        self.assertEqual(backend3.terminate(), 7)

    def test_permission_failure_still_reaps_and_does_not_free_slot_or_abort_shutdown(self):
        backend, api = self.mock_posix()
        api.listdir.return_value = ["301", "401"]

        def signal_group(group, sig):
            if group == 200:
                raise PermissionError("signal denied")

        api.killpg.side_effect = signal_group
        self.spawn.side_effect = [backend]
        tid = self.create()
        session = self.manager.get(tid)
        for _ in range(2):
            code = self.check_error(500, self.manager.request, "DELETE", tid, None, {}, b"")
            self.assertEqual(code, "terminal_close_failed")
        self.assertCountEqual([c.args for c in api.killpg.call_args_list],
                              [(g, sig) for sig in (15, 9) for g in (100, 200, 300, 400)])
        backend.child.wait.assert_called_once()
        self.assertTrue(backend._draining.is_set())
        api.close.assert_called_once_with(backend.master)
        self.assertTrue(session.done.is_set())
        self.assertEqual(session.close_error, "PermissionError")
        self.assertEqual(session._close_detail, "PermissionError: signal denied")
        self.assertFalse(session._reader.is_alive() or session._writer.is_alive())
        self.spawn.side_effect = PausedBackend
        others = [self.manager.get(self.create()) for _ in range(3)]
        self.assertEqual(self.check_error(409, self.create), "terminal_limit_reached")
        others[0].close()
        self.create()
        self.assertIs(self.manager.get(tid), session)
        self.app.close()
        self.assertTrue(all(s.done.is_set() for s in others))
        self.adapter.close.assert_called_once()

    def test_signal_errors_and_wait_timeout_cannot_strand_pumps_or_master(self):
        backend, api = self.mock_posix()
        api.listdir.side_effect = OSError()
        api.killpg.side_effect = OSError()
        backend.child.wait.side_effect = term.subprocess.TimeoutExpired("shell", 2)
        self.spawn.side_effect = [backend]
        session = self.manager.get(self.create())
        self.assertEqual(self.check_error(500, session.close), "terminal_close_failed")
        self.assertEqual(api.killpg.call_count, 4)
        self.assertEqual(backend.child.wait.call_args_list, [call(timeout=2)] * 2)
        backend.child.kill.assert_called_once_with()
        self.assertEqual(session.close_error, "TimeoutExpired")
        self.assertTrue(backend._draining.is_set())
        self.assertFalse(session._reader.is_alive() or session._writer.is_alive())
        api.close.assert_called_once_with(backend.master)

    def test_overwritten_subscriber_and_future_offset_reset_to_oldest(self):
        tid = self.create()
        session = self.manager.get(tid)
        payload = bytes(range(256)) * 1025
        with session._cv:
            session.ring.append(payload)
        for cursor in ("0", str(len(payload) + 1)):
            stream = self.manager.request("GET", tid, "stream", {"since": cursor}, b"")
            self.assertEqual(unpack(next(stream)), ("dropped", {"offset": 256}))
            name, chunk = unpack(next(stream))
            self.assertEqual(name, "data")
            self.assertEqual(chunk["offset"], 256 + 16384)
            self.assertEqual(base64.b64decode(chunk["data_b64"]), payload[256:256 + 16384])
            stream.close()
        self.app.close()
        self.app.events.publish.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Win32 API")
class ConPTYStartupTests(unittest.TestCase):
    def setUp(self):
        self.manager = term.TerminalManager(lambda _: self.path)
        self.addCleanup(self.manager.close)
        self.path = workspace(self)

    def test_unsupported_does_not_consume_slot(self):
        for fn in (None, Mock(return_value=-2147467263), Mock(return_value=0x80070032)):
            with patch.object(term, "_create_pty", fn), self.assertRaises(AdapterError) as exc:
                self.manager.create("fixture")
            self.assertEqual((exc.exception.status, exc.exception.code), (501, "unsupported"))
        self.assertEqual(self.manager._starting, 0)
        self.assertFalse(self.manager._sessions)

    def test_job_failure_kills_suspended_child_without_resume(self):
        with (patch.object(term._winjob, "_assign", return_value=0),
              patch.object(term._winjob, "_resume") as resume,
              patch.object(term, "_terminate", wraps=term._terminate) as kill,
              patch.object(term, "_close_pty", wraps=term._close_pty) as close,
              self.assertRaises(OSError)):
            self.manager.create("fixture")
        resume.assert_not_called()
        kill.assert_called_once()
        close.assert_called_once()


class RealTerminalTests(unittest.TestCase):
    def setUp(self):
        self.root = workspace(self)
        self.catalog = WorkspaceCatalog(lambda p: {"id": "fixture", "path": p})
        self.catalog.register(self.root, is_plain_local)
        adapter = SimpleNamespace(register_workspace=self.catalog.register)
        self.manager = term.TerminalManager(lambda wid: term.registered_workspace([adapter], wid))
        self.addCleanup(self.shutdown)
        with patch.dict(os.environ, SHELL="/bin/sh", HYPERADE_TEST_SECRET="not-for-child", HYPERADE_PORT_BASE="bad"):
            status, _, raw = self.manager.request("POST", None, None, {}, b'{"workspace_id":"fixture","cols":160}')
        self.assertEqual(status, 201)
        result = json.loads(raw)
        self.assertEqual(result.keys(), {"terminal_id", "cwd_name", "rows", "cols", "created_at"})
        self.assertEqual(result["cwd_name"], self.root.name)
        self.tid = result["terminal_id"]
        self.assertRegex(self.tid, r"^term-[a-f0-9]{32}$")
        self.session = self.manager.get(self.tid)
        self.shell_exited = self.observe(self.session.backend.pid)

    def shutdown(self):
        worker = Thread(target=self.manager.close, daemon=True)
        worker.start()
        worker.join(6)
        self.assertFalse(worker.is_alive(), "terminal shutdown stalled")

    def observe(self, pid):
        if os.name == "nt":
            open_process = term._api("OpenProcess", term._H, term._D, term.w.BOOL, term._D)
            handle = open_process(0x100000, False, pid)  # SYNCHRONIZE
            self.assertTrue(handle)
            self.addCleanup(term._close, handle)
            return lambda: term._wait(handle, 3000) == 0

        def exited():
            deadline = monotonic() + 3
            while monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return True
                sleep(0.02)
            return False
        return exited

    def send(self, data):
        self.assertEqual(self.manager.request("POST", self.tid, "input", {}, input_body(data))[0], 200)

    def run_python(self, code):
        exe = f'"{sys.executable}"' if os.name == "nt" else shlex.quote(sys.executable)
        self.send(f'{exe} -I -B -S -c "{code}"\r'.encode())

    def stream(self, offset=0):
        return self.manager.request("GET", self.tid, "stream", {"since": str(offset)}, b"")

    def until(self, pattern, offset=0, timeout=10):
        stream = self.stream(offset)
        deadline, data = monotonic() + timeout, bytearray()
        try:
            for frame in stream:
                if monotonic() >= deadline:
                    break
                if frame.startswith(b":"):
                    continue
                kind, row = unpack(frame)
                if kind == "exit":
                    break
                if kind == "dropped":
                    offset = row["offset"]
                    data.clear()
                    continue
                block = base64.b64decode(row["data_b64"], validate=True)
                self.assertLessEqual(len(block), 16384)
                offset += len(block)
                self.assertEqual(row["offset"], offset)
                data.extend(block)
                if found := re.search(pattern, data):
                    return found, offset
                del data[:-2048]
        finally:
            stream.close()
        self.fail("expected terminal marker missing")

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_worktree_environment_replaces_inherited_values_in_child(self):
        self.run_python("import os; assert not any(k.upper().startswith('HYPERADE_') for k in os.environ); "
                        "print('PLAIN'+str(42))")
        self.until(b"PLAIN42")
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        if not is_plain_local(root):
            self.skipTest("Cannot pin a disposable worktree directory")
        repo = root / "repo"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        for args in (("init", "--template=", "-b", "main"), ("commit", "--allow-empty", "-m", "base")):
            subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", *args], cwd=repo, env=env,
                           check=True, capture_output=True, timeout=10)
        task = Path(create_worktree(repo, root, "job", slot_id=2)["path"])
        self.catalog.unregister(self.root)
        self.catalog.register(task, is_plain_local)
        self.manager.env_for = lambda path: worktree_runtime_env(path, root) + (
            ("HYPERADE_TEST_SECRET", "denied"), ("OTHER_INJECTION", "denied"))
        with patch.dict(os.environ, SHELL="/bin/sh", HYPERADE_PORT_BASE="bad", HYPERADE_TEST_SECRET="secret"):
            self.tid = self.manager.create("fixture", cols=160)["terminal_id"]
        self.addCleanup(self.manager.request, "DELETE", self.tid, None, {}, b"")
        self.run_python("import os; e=os.environ; assert 'HYPERADE_TEST_SECRET' not in e and 'OTHER_INJECTION' not in e; "
                        "print('RUNTIME',e['HYPERADE_WORKTREE_ID'],e['HYPERADE_WORKTREE_SLOT'],e['HYPERADE_PORT_BASE'])")
        self.until(b"RUNTIME job 2 19020")

    def test_resize_ctrl_c_reconnect_and_exit(self):
        self.assertEqual(self.manager.request("POST", self.tid, "resize", {}, b'{"cols":150,"rows":37}')[0], 200)
        # A test runner may itself ignore Ctrl+C; opt this foreground child
        # into receiving it, without changing the host's control handler.
        signals = ("import ctypes; ctypes.windll.kernel32.SetConsoleCtrlHandler(None,False); "
                   if os.name == "nt" else "")
        self.run_python(signals + "import os,time; assert 'HYPERADE_TEST_SECRET' not in os.environ; "
                        "print('READY',os.getpid(),*os.get_terminal_size(),flush=True); "
                        "[time.sleep(.05) for i in range(600)]")
        pid, offset = self.until(rb"READY (\d+) 150 37")
        child_exited = self.observe(int(pid[1]))
        self.send(b"\x03")
        self.assertTrue(child_exited())
        self.run_python("print('RESUMED'+str(42))")
        _, offset = self.until(b"RESUMED42", offset)
        self.send(b"exit 17\r")
        self.assertTrue(self.session.done.wait(5))
        self.assertTrue(self.shell_exited())
        kind, row = unpack(list(self.stream(offset))[-1])
        self.assertEqual((kind, row), ("exit", {"code": 17, "offset": self.session.ring.end_offset}))

    def test_large_unterminated_output_without_subscriber_then_replay(self):
        self.run_python("import sys,time; [(sys.stdout.write('ABEF'*512),sys.stdout.flush(),time.sleep(.01)) "
                        "for i in range(240)]; print('FINISHED'+str(7))")
        deadline = monotonic() + 12
        while self.session.ring.start_offset == 0 and monotonic() < deadline:
            sleep(0.02)
        self.assertGreater(self.session.ring.start_offset, 0)
        stream = self.stream()
        kind, row = unpack(next(stream))
        self.assertEqual(kind, "dropped")
        self.assertGreater(row["offset"], 0)
        stream.close()
        self.until(b"FINISHED7", row["offset"])
        with self.session._cv:
            self.assertEqual(self.session.ring.end_offset - self.session.ring.start_offset, 256 * 1024)

    def test_delete_with_full_output_pipe_reaps_child_and_shell(self):
        backend = self.session.backend
        read, close = backend.read, backend.close_console
        paused, drain, closing = Event(), Event(), Event()

        def slow_reader():
            data = read()
            if b"ZQ" * 32 in data:
                paused.set()
                drain.wait(5)
            return data

        def closing_console():
            closing.set()
            close()

        self.run_python("import os,sys,time; print('CHILD',os.getpid(),flush=True); input(); "
                        "[sys.stdout.write('ZQ'*8192) for i in range(8192)]")
        pid, _ = self.until(rb"CHILD (\d+)")
        child_exited = self.observe(int(pid[1]))
        with patch.object(backend, "read", slow_reader), patch.object(backend, "close_console", closing_console):
            self.send(b"\r")
            self.assertTrue(paused.wait(3))
            sleep(0.15)  # The real producer outruns the paused OS pipe.
            self.assertFalse(backend.exited())
            if os.name == "nt":
                peek = term._api("PeekNamedPipe", term.w.BOOL, term._H, term._P, term._D, term._P, term._P, term._P)
                info = term._api("GetNamedPipeInfo", term.w.BOOL, term._H, term._P, term._P, term._P, term._P)
                capacity, available = term._D(), term._D()
                self.assertTrue(info(backend._out, None, None, term.c.byref(capacity), None))
                self.assertTrue(peek(backend._out, None, 0, None, term.c.byref(available), None))
                self.assertGreater(capacity.value, 0)
                self.assertGreaterEqual(available.value, capacity.value)
            result, errors = [], []

            def delete():
                try:
                    result.append(self.manager.request("DELETE", self.tid, None, {}, b""))
                except BaseException as exc:
                    errors.append(exc)

            worker = Thread(target=delete, daemon=True)
            worker.start()
            try:
                closing_started = closing.wait(3)
            finally:
                drain.set()
            worker.join(10)
            self.assertFalse(worker.is_alive(), "console close deadlocked on output")
            self.assertEqual(errors, [], f"close_error={self.session.close_error} "
                             f"detail={getattr(self.session, '_close_detail', None)}")
            self.assertTrue(closing_started, "console close did not start while output was paused")
            self.assertEqual(result[0][0], 200)
        self.assertTrue(self.shell_exited())
        self.assertTrue(child_exited())
        self.assertFalse(self.session._reader.is_alive())
        self.assertFalse(self.session._writer.is_alive())

    def test_close_reaps_active_process_tree(self):
        self.run_python("import os,time; print('CHILD',os.getpid(),flush=True); time.sleep(60)")
        pid, _ = self.until(rb"CHILD (\d+)")
        child_exited = self.observe(int(pid[1]))
        self.shutdown()
        self.assertTrue(self.shell_exited())
        self.assertTrue(child_exited())
