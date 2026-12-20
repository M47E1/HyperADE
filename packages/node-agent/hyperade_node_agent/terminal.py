"""Local desktop escape hatch. Terminal bytes never enter the node event bus."""

import base64
from collections import deque
from contextlib import ExitStack, suppress
import os
from pathlib import Path
import secrets
import signal
import struct
import subprocess
import sys
from threading import Condition, Event, Lock, Thread
from time import monotonic, sleep

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_adapter_base.discovery import plain_executable
from hyperade_adapter_base.protocol import WORKTREE_ENV_KEYS
from hyperade_adapter_base.workspaces import WorkspaceCatalog, _SENSITIVE, path_workspace
from hyperade_drop.fs import Directory
from hyperade_protocol import encode_json

from .routes import json_body, json_reply, number

CAPACITY = 256 * 1024
CHUNK = 16 * 1024
MAX_PENDING = 16
MAX_TERMINALS = 4
CLAIM_TIMEOUT = 15


def _registered(adapter):
    # Built-ins bind register_workspace to a WorkspaceCatalog (including
    # adapters with hashed IDs). Do not rediscover projects from CLI history.
    if configured := getattr(type(adapter), "configured_workspaces", None):
        yield from configured(adapter)
        return
    catalog = getattr(getattr(adapter, "register_workspace", None), "__self__", None)
    if not isinstance(catalog, WorkspaceCatalog):
        rows = adapter.list_workspaces()
        if isinstance(rows, (list, tuple)):
            yield from rows
        return
    yield from catalog.list()
    store = getattr(adapter, "store", None)
    roots = getattr(store, "workspaces", None)
    if isinstance(roots, WorkspaceCatalog) and roots is not catalog:
        yield from roots.list()
    # Configured roots, not paths inferred from prior threads.
    for source in (adapter, store):
        configured = getattr(source, "roots", ())
        if isinstance(configured, (tuple, list)):
            yield from map(path_workspace, configured)


def _safe_workspace(path):
    return path.is_absolute() and ".." not in path.parts and not any(p.casefold() in _SENSITIVE for p in path.parts)


def registered_workspace(adapters, workspace_id):
    # IDs are scoped to an adapter. A collision must not select an arbitrary cwd.
    paths = {Path(row["path"]) for adapter in adapters for row in _registered(adapter)
             if isinstance(row, dict) and row.get("id") == workspace_id and isinstance(row.get("path"), str)}
    if len(paths) == 1:
        path = paths.pop()
        if _safe_workspace(path):
            return path
    raise AdapterError(404, "not_found", "Unknown workspace")


class ByteRing:
    """Fixed allocation. Synchronization belongs to the terminal condition."""

    def __init__(self, capacity=CAPACITY):
        self._buf = bytearray(capacity)
        self.start_offset = self.end_offset = 0

    def append(self, data):
        size = len(self._buf)
        self.end_offset += len(data)
        self.start_offset = max(0, self.end_offset - size)
        data = data[-size:]
        pos = (self.end_offset - len(data)) % size
        first = min(size - pos, len(data))
        self._buf[pos:pos + first] = data[:first]
        self._buf[:len(data) - first] = data[first:]

    def read(self, since):
        if not self.start_offset <= since <= self.end_offset:
            since = self.start_offset
        pos = since % len(self._buf)
        count = min(CHUNK, self.end_offset - since)
        first = min(len(self._buf) - pos, count)
        return since, bytes(self._buf[pos:pos + first] + self._buf[:count - first])


def _dimensions(cols, rows):
    if type(cols) is not int or type(rows) is not int or not (20 <= cols <= 300 and 5 <= rows <= 100):
        raise AdapterError(400, "invalid_request", "Invalid terminal dimensions")
    return cols, rows


def _input(value):
    try:
        if isinstance(value, str):
            data = base64.b64decode(value, validate=True)
            if len(data) > CHUNK:
                raise AdapterError(413, "payload_too_large", "Terminal input exceeds 16 KiB")
            if base64.b64encode(data).decode("ascii") == value:
                return data
    except ValueError:
        pass
    raise AdapterError(400, "invalid_request", "Expected base64 terminal input")


class TerminalManager:
    """At most four live or starting shells, retaining final output until eviction."""

    def __init__(self, resolve, *, idle_timeout=30 * 60, clock=monotonic, env_for=None):
        self.resolve, self.idle_timeout, self.clock = resolve, idle_timeout, clock
        self.env_for = env_for
        self._cv, self._sessions = Condition(), {}
        self._starting, self._closed = 0, False

    def request(self, method, tid, action, query, body, stopped=lambda: False):
        if method == "GET" and tid and action == "stream" and not body and query.keys() <= {"since"}:
            since = number(query.get("since", "0"), 20)
            return self.get(tid).stream(since, stopped)
        if query or (method != "POST" and body):
            raise AdapterError(400, "invalid_request", "Unexpected terminal parameters")
        if method == "DELETE" and tid and not action:
            session = self.get(tid)
            session.close()
            with self._cv:
                self._sessions.pop(tid, None)
        elif method == "POST":
            if len(body) > (32768 if action == "input" else 4096):
                raise AdapterError(413, "payload_too_large", "Terminal request too large")
            args = json_body(body)
            if not tid and not action and not args.keys() - {"workspace_id", "cols", "rows"}:
                created = self.create(args.get("workspace_id"), args.get("cols", 80), args.get("rows", 24))
                try:
                    if stopped and stopped():
                        raise AdapterError(410, "terminal_exited", "Terminal creation cancelled")
                    return json_reply(201, created)
                except BaseException:
                    with self._cv:
                        if session := self._sessions.get(created["terminal_id"]):
                            session.stop.set()
                    raise
            if tid and action == "input" and args.keys() == {"data_b64"}:
                self.get(tid).send(_input(args["data_b64"]))
            elif tid and action == "resize" and args.keys() == {"cols", "rows"}:
                self.get(tid).resize(*_dimensions(args["cols"], args["rows"]))
            else:
                raise AdapterError(400, "invalid_request", "Invalid terminal request")
        else:
            raise AdapterError(405, "method_not_allowed", "Unsupported terminal operation")
        return json_reply(200, {"ok": True})

    def get(self, tid):
        with self._cv:
            session = self._sessions.get(tid)
            if self._closed or session is None:
                raise AdapterError(404, "not_found", "Unknown terminal")
            return session

    def create(self, workspace_id, cols=80, rows=24):
        _dimensions(cols, rows)
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise AdapterError(404, "not_found", "Unknown workspace")
        with self._cv:
            if self._closed:
                raise AdapterError(503, "closing", "Node is closing")
            active = sum(not s.reclaimed for s in self._sessions.values())
            if active + self._starting >= MAX_TERMINALS:
                raise AdapterError(409, "terminal_limit_reached", "Too many terminals")
            self._starting += 1
        session = None
        try:
            tid = "term-" + secrets.token_hex(16)
            try:
                directory = Directory(self.resolve(workspace_id))
            except (OSError, ValueError):
                raise AdapterError(404, "not_found", "Unknown workspace") from None
            with directory:
                if not _safe_workspace(directory.path):
                    raise AdapterError(404, "not_found", "Unknown workspace")
                result = dict(terminal_id=tid, cwd_name=directory.path.name, cols=cols, rows=rows, created_at=utc_now())
                extra_env = self.env_for(directory.path) if self.env_for else ()
                session = _Terminal(directory, cols, rows, self.idle_timeout, self.clock, extra_env)
            with self._cv:
                if not self._closed:
                    if len(self._sessions) == MAX_TERMINALS:
                        expired = next(k for k, v in self._sessions.items() if v.reclaimed)
                        del self._sessions[expired]
                    self._sessions[tid] = session
                    self._starting -= 1
                    return result
            raise AdapterError(503, "closing", "Node is closing")
        except BaseException:
            try:
                if session is not None:
                    session.close()
            finally:
                with self._cv:
                    self._starting -= 1
                    self._cv.notify_all()
            raise

    def close(self, *, permanent=True):
        with self._cv:
            if permanent:
                self._closed = True
            sessions = tuple(self._sessions.items())
        for _, session in sessions:
            session.stop.set()
        closed, error = [], None
        for tid, session in sessions:
            try:
                session.close()
            except AdapterError as exc:
                if error is None:
                    error = exc
            else:
                closed.append((tid, session))
        with self._cv:
            if permanent:
                self._cv.wait_for(lambda: not self._starting)
                self._sessions.clear()
            else:
                for tid, session in closed:
                    if self._sessions.get(tid) is session:
                        self._sessions.pop(tid, None)
                self._cv.notify_all()
        if not permanent and error is not None:
            raise error


def _frame(kind, **fields):
    return b"event: " + kind + b"\ndata: " + encode_json(fields) + b"\n\n"


class _Terminal:
    def __init__(self, directory, cols, rows, idle_timeout, clock, extra_env=()):
        self.clock, self.idle_timeout = clock, idle_timeout
        self.ring, self._pending = ByteRing(), deque()
        self._cv, self._control = Condition(), Lock()
        self.stop, self.done, self.code = Event(), Event(), None
        self.close_error = self._close_detail = None
        self._reader = Thread(target=self._read, daemon=True)
        self._writer = Thread(target=self._write, daemon=True)
        self.backend = _spawn(directory, cols, rows, extra_env)
        try:
            # A 201 can disappear after serialization. Only client activity
            # proves delivery, never shell output or a manager lookup.
            self.deadline = clock() + min(idle_timeout, CLAIM_TIMEOUT)
            self._reader.start()
            self._writer.start()
            Thread(target=self._watch, daemon=True).start()
        except BaseException:
            self._finish()
            raise

    def _read(self):
        # Never wait for subscribers, even during shutdown. ConPTY may emit
        # its final screen while ClosePseudoConsole is waiting for this pipe.
        try:
            while data := self.backend.read():
                with self._cv:
                    self.ring.append(data)
                    self._cv.notify_all()
        except OSError:
            pass
        finally:
            self.backend.close_output()
            self.stop.set()

    def _write(self):
        try:
            while True:
                with self._cv:
                    self._cv.wait_for(lambda: self.stop.is_set() or self._pending)
                    if self.stop.is_set():
                        break
                    data = self._pending.popleft()
                while data and not self.stop.is_set():
                    data = data[self.backend.write(data):]
        except OSError:
            self.stop.set()
        finally:
            self.backend.close_input()

    def _watch(self):
        try:
            while not self.stop.wait(0.1):
                if self.backend.exited():
                    break
                with self._cv:
                    if self.clock() >= self.deadline:
                        self.stop.set()
        finally:
            self._finish()

    def _finish(self):
        self.stop.set()
        with self._cv:
            self._pending.clear()
            self._cv.notify_all()
        try:
            # Unwind in reverse order even on failure: close the console while
            # the reader still drains, then join both pumps before closing the fd.
            with ExitStack() as cleanup:
                cleanup.callback(self.backend.close)
                for worker in (self._reader, self._writer):
                    if worker.ident is not None:
                        cleanup.callback(worker.join)
                cleanup.enter_context(self._control)
                cleanup.callback(self.backend.close_console)
                if self._reader.ident is None:
                    cleanup.callback(self.backend.close_output)
                try:
                    self.code = self.backend.terminate()
                finally:
                    if self._writer.ident is None:
                        self.backend.close_input()
                    else:
                        self._writer.join(0.25)
        except Exception as exc:
            self.close_error = type(exc).__name__
            self._close_detail = f"{self.close_error}: {exc}"
        finally:
            with self._cv:
                self.done.set()
                self._cv.notify_all()

    @property
    def reclaimed(self):
        return self.done.is_set() and self.close_error is None

    def close(self):
        self.stop.set()
        self.done.wait()
        if self.close_error is not None:
            raise AdapterError(500, "terminal_close_failed", "Terminal cleanup failed")

    def _check(self):
        if self.stop.is_set() or self.backend.exited():
            raise AdapterError(410, "terminal_exited", "Terminal has exited")

    def _touch(self):
        self.deadline = self.clock() + self.idle_timeout

    def send(self, data):
        with self._cv:
            self._check()
            if len(self._pending) >= MAX_PENDING:
                raise AdapterError(409, "terminal_busy", "Input queue is full")
            self._pending.append(data)
            self._touch()
            self._cv.notify_all()

    def resize(self, cols, rows):
        with self._control:
            self._check()
            self.backend.resize(cols, rows)
            with self._cv:
                self._touch()

    def stream(self, since, stopped):
        # A subscriber has only a cursor and one snapshot. No per-client queue.
        if stopped():
            return
        with self._cv:
            self._touch()
        while not stopped():
            with self._cv:
                if since == self.ring.end_offset and not self.done.is_set():
                    self._cv.wait(0.5)
                start, data = self.ring.read(since)
                done = self.done.is_set()
            if stopped():
                break
            if since != start:
                yield _frame(b"dropped", offset=start)
                if stopped():
                    break
            since = start + len(data)
            if data:
                yield _frame(b"data", offset=since, data_b64=base64.b64encode(data).decode("ascii"))
            elif done:
                yield _frame(b"exit", offset=since, code=self.code)
                break
            else:
                yield b": keepalive\n\n"


def _spawn(directory, cols, rows, extra_env=()):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("HYPERADE_")}
    env.update((k, v) for k, v in extra_env if k in WORKTREE_ENV_KEYS and v.isprintable())
    if os.name == "nt":
        return _ConPTY(directory.path, cols, rows, env)
    return _PosixPTY(directory, cols, rows, env)


# Run the tty setup after exec, never in a Python preexec_fn in a threaded Hub.
# start_new_session performs setsid; fchdir uses the pinned, verified directory.
_POSIX_EXEC = """
import fcntl, os, signal, sys, termios
fd = int(sys.argv[1])
os.fchdir(fd)
os.close(fd)
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
os.tcsetpgrp(0, os.getpgrp())
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
os.execv(sys.argv[2], [sys.argv[2]])
"""


class _PosixPTY:
    def __init__(self, directory, cols, rows, env):
        import pty

        shell = (plain_executable(env.get("SHELL"), allow_links=True)
                 or plain_executable("/bin/sh", allow_links=True))
        if not shell:
            raise AdapterError(501, "unsupported", "No local shell available")
        env.update(SHELL=shell, TERM="xterm-256color", HISTFILE=os.devnull, PWD=str(directory.path))
        self._draining = Event()
        self.master, slave = pty.openpty()
        try:
            os.set_blocking(self.master, False)
            self.resize(cols, rows)
            self.child = subprocess.Popen(
                [sys.executable, "-I", "-B", "-S", "-c", _POSIX_EXEC, str(directory.fd), shell],
                stdin=slave, stdout=slave, stderr=slave, env=env,
                start_new_session=True, pass_fds=(directory.fd,))
            self.pid = self.child.pid
        except BaseException:
            os.close(self.master)
            raise
        finally:
            os.close(slave)

    def resize(self, cols, rows):
        import fcntl
        import termios

        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def read(self):
        # A job we could not signal may keep the master continuously readable.
        while not self._draining.is_set():
            try:
                return os.read(self.master, CHUNK)
            except BlockingIOError:
                self._draining.wait(0.01)
        return b""

    def write(self, data):
        try:
            return os.write(self.master, data)
        except BlockingIOError:
            sleep(0.01)
            return 0

    def exited(self):
        if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
            return os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        return self.child.poll() is not None

    def _pty_sid(self):
        if hasattr(os, "tcgetsid"):
            with suppress(OSError):
                return os.tcgetsid(self.master)
        with suppress(ImportError, AttributeError, OSError, struct.error):
            import fcntl
            import termios
            buf = bytearray(struct.calcsize("i"))
            fcntl.ioctl(self.master, termios.TIOCGSID, buf, True)
            return struct.unpack("i", buf)[0]
        return None

    def _groups(self):
        # start_new_session makes self.pid the SID. Refresh candidates for
        # each signal; ps supplies hints only, never authority to kill a group.
        pids = {self.pid}
        with suppress(OSError, subprocess.SubprocessError, ValueError):
            if sys.platform.startswith("linux"):
                names = os.listdir("/proc")
            else:
                snapshot = subprocess.run(
                    ["/bin/ps", "-A", "-o", "pid=", "-o", "pgid="], shell=False, check=True, timeout=2,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                names = (row.split()[0] for row in snapshot.stdout.splitlines() if row.strip())
            pids.update(int(name) for name in names if name.isdigit())
        fg = None
        with suppress(OSError):
            fg = os.tcgetpgrp(self.master)
        seen, failure = set(), None
        for pid in pids:
            with suppress(OSError, OverflowError):
                if pid <= 0 or os.getsid(pid) != self.pid:
                    continue
                # The leader may be gone. Recheck the live member, not the PGID.
                group = os.getpgid(pid)
                if group > 0 and group not in seen and os.getsid(pid) == self.pid:
                    seen.add(group)
        if fg is not None and fg > 0 and fg not in seen:
            # tcgetpgrp returns a PGID, not a PID; a leaderless foreground group still
            # belongs to this PTY's session when the PTY SID matches self.pid.
            verified = False
            different = False
            pty_sid = self._pty_sid()
            if isinstance(pty_sid, int):
                verified = pty_sid == self.pid
                different = pty_sid != self.pid
            if not verified and not different:
                try:
                    sid = os.getsid(fg)
                    verified = sid == self.pid
                    different = sid != self.pid
                except (OSError, OverflowError):
                    pass
            if verified:
                seen.add(fg)
            elif not different:
                try:
                    os.killpg(fg, 0)
                except ProcessLookupError:
                    pass
                except PermissionError as exc:
                    # Darwin can report EPERM for a zombie foreground group even while the shell lives.
                    if sys.platform != "darwin":
                        failure = exc
                except OSError as exc:
                    failure = exc
                else:
                    failure = OSError("unverified foreground process group")
        return seen, failure

    def _signal_group(self, group, sig):
        try:
            os.killpg(group, sig)
        except PermissionError:
            # Darwin can report EPERM instead of ESRCH for a zombie group.
            if sys.platform != "darwin":
                raise
            if group == self.pid and self.child.poll() is None:
                if sig == signal.SIGTERM:
                    self.child.terminate()
                else:
                    self.child.kill()

    def _flush_io(self):
        # A full PTY can stall the slave's final close while the reader is paused.
        with suppress(ImportError, AttributeError, OSError):
            import termios
            # CPython also exposes a distinct termios.error on POSIX.
            with suppress(vars(termios).get("error", OSError)):
                termios.tcflush(self.master, termios.TCIOFLUSH)

    def terminate(self):
        failure = None
        for sig in (signal.SIGTERM, signal.SIGKILL):
            groups, enum_failure = self._groups()
            if enum_failure is not None:
                failure = enum_failure
            for group in groups:
                try:
                    self._signal_group(group, sig)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    failure = exc
            self._flush_io()
            if sig == signal.SIGTERM:
                sleep(0.15)
        try:
            code = self.child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._flush_io()
            try:
                self.child.kill()
            except ProcessLookupError:
                pass
            except OSError as exc:
                failure = exc
            code = self.child.wait(timeout=2)
        if failure is not None:
            raise failure
        return code

    def close_console(self):
        self._draining.set()

    def close_input(self):
        pass  # Both directions share the master, closed after both pumps stop.

    def close_output(self):
        pass

    def close(self):
        os.close(self.master)


if os.name == "nt":
    import ctypes as c
    from ctypes import wintypes as w

    from hyperade_adapter_base import _winjob

    class _COORD(c.Structure):
        _fields_ = [("X", c.c_short), ("Y", c.c_short)]

    class _STARTUPINFOEXW(c.Structure):
        _fields_ = ([("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR)]
                    + [(key, w.DWORD) for key in ("x", "y", "cx", "cy", "cols", "rows", "fill", "flags")]
                    + [("show", w.WORD), ("cbReserved", w.WORD), ("reserved2", w.LPVOID),
                       ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE), ("attrs", w.LPVOID)])

    class _ProcessInfo(c.Structure):
        _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]

    _api = _winjob._api
    _H, _P, _D, _S = w.HANDLE, w.LPVOID, w.DWORD, c.c_size_t
    try:
        _create_pty = _api("CreatePseudoConsole", c.c_long, _COORD, _H, _H, _D, c.POINTER(_H))
        _resize_pty = _api("ResizePseudoConsole", c.c_long, _H, _COORD)
        _close_pty = _api("ClosePseudoConsole", None, _H)
    except AttributeError:
        _create_pty = None
    _pipe = _api("CreatePipe", w.BOOL, c.POINTER(_H), c.POINTER(_H), _P, _D)
    _read_file = _api("ReadFile", w.BOOL, _H, _P, _D, c.POINTER(_D), _P)
    _write_file = _api("WriteFile", w.BOOL, _H, _P, _D, c.POINTER(_D), _P)
    _init_attrs = _api("InitializeProcThreadAttributeList", w.BOOL, _P, _D, _D, c.POINTER(_S))
    _update_attr = _api("UpdateProcThreadAttribute", w.BOOL, _P, _D, _S, _P, _S, _P, _P)
    _delete_attrs = _api("DeleteProcThreadAttributeList", None, _P)
    _create_process = _api("CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, _P, _P, w.BOOL, _D, _P, w.LPCWSTR,
                           c.POINTER(_STARTUPINFOEXW), c.POINTER(_ProcessInfo))
    _terminate = _api("TerminateProcess", w.BOOL, _H, w.UINT)
    _wait = _api("WaitForSingleObject", _D, _H, _D)
    _exit_code = _api("GetExitCodeProcess", w.BOOL, _H, c.POINTER(_D))
    _close = _winjob._close

    _PSEUDOCONSOLE = 0x00020016  # PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE
    _CREATE_UNICODE_ENVIRONMENT = 0x400
    _EXTENDED_STARTUPINFO_PRESENT = 0x80000
    _CREATE_SUSPENDED = 0x4

    def _check(result):
        if not result:
            raise c.WinError(c.get_last_error())

    def _attach_job(process, thread):
        # ConPTY owns raw handles, not a Popen. Use the primary thread handle
        # directly and never resume a child that could escape supervision.
        job = None
        try:
            job = _winjob._create(None, None)
            _check(job)
            limits = _winjob._Extended()
            limits.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            _check(_winjob._configure(job, 9, c.byref(limits), c.sizeof(limits)))
            _check(_winjob._assign(job, process))
            _check(_winjob._resume(thread) == 1)
            return job
        except BaseException:
            _terminate(process, 1)
            if job:
                _close(job)
            raise

    class _ConPTY:
        def __init__(self, cwd, cols, rows, env):
            if _create_pty is None:
                raise AdapterError(501, "unsupported", "ConPTY is unavailable")
            exe = plain_executable(Path(os.environ.get("SystemRoot", "")) / "System32" / "cmd.exe")
            if not exe:
                raise AdapterError(501, "unsupported", "System shell is unavailable")
            env["COMSPEC"] = exe
            block = c.create_unicode_buffer("\0".join(f"{k}={env[k]}" for k in sorted(env, key=str.upper)) + "\0")
            command = c.create_unicode_buffer(subprocess.list2cmdline([exe, "/d"]))
            self._in, self._out, self._console = _H(), _H(), _H()
            self._job = None
            self._buffer = c.create_string_buffer(CHUNK)
            info = _ProcessInfo()
            try:
                with ExitStack() as temp:
                    inp, out = _H(), _H()
                    _check(_pipe(c.byref(inp), c.byref(self._in), None, 0))
                    temp.callback(_close, inp)
                    _check(_pipe(c.byref(self._out), c.byref(out), None, 0))
                    temp.callback(_close, out)
                    hr = _create_pty(_COORD(cols, rows), inp, out, 0, c.byref(self._console))
                    if hr:
                        if hr & 0xffffffff in (0x80004001, 0x80070032, 0x80070078):
                            raise AdapterError(501, "unsupported", "ConPTY is not supported")
                        raise OSError("ConPTY creation failed")
                    size = _S()
                    _init_attrs(None, 1, 0, c.byref(size))
                    attrs = c.create_string_buffer(size.value)
                    _check(_init_attrs(attrs, 1, 0, c.byref(size)))
                    temp.callback(_delete_attrs, attrs)
                    _check(_update_attr(attrs, 0, _PSEUDOCONSOLE, self._console, c.sizeof(_H), None, None))
                    startup = _STARTUPINFOEXW(cb=c.sizeof(_STARTUPINFOEXW), attrs=c.cast(attrs, _P))
                    # NULL std handles force ConPTY even when Hub stdio is redirected.
                    startup.flags = subprocess.STARTF_USESTDHANDLES
                    flags = _CREATE_UNICODE_ENVIRONMENT | _EXTENDED_STARTUPINFO_PRESENT | _CREATE_SUSPENDED
                    _check(_create_process(exe, command, None, None, False, flags, block, str(cwd),
                                           c.byref(startup), c.byref(info)))
                    try:
                        self._job = _attach_job(info.process, info.thread)
                    finally:
                        _close(info.thread)
                    self.pid, self._process = info.pid, info.process
            except BaseException:
                if self._job:
                    _winjob.terminate(self._job)
                if info.process:
                    _wait(info.process, 2000)
                    _close(info.process)
                # No drain thread exists on partial startup. Break the output
                # channel before closing a potentially synchronous console.
                if self._in.value:
                    self.close_input()
                if self._out.value:
                    self.close_output()
                if self._console.value:
                    self.close_console()
                raise

        def read(self):
            count = _D()
            _check(_read_file(self._out, self._buffer, CHUNK, c.byref(count), None))
            return self._buffer[:count.value]

        def write(self, data):
            count = _D()
            _check(_write_file(self._in, data, len(data), c.byref(count), None))
            return count.value

        def resize(self, cols, rows):
            if _resize_pty(self._console, _COORD(cols, rows)):
                raise OSError("ConPTY resize failed")

        def exited(self):
            return _wait(self._process, 0) == 0

        def terminate(self):
            _winjob.terminate(self._job)
            code = _D()
            if _wait(self._process, 2000) == 0 and _exit_code(self._process, c.byref(code)):
                return code.value
            return None

        def close_input(self):
            _close(self._in)

        def close_output(self):
            _close(self._out)

        def close_console(self):
            _close_pty(self._console)

        def close(self):
            _close(self._process)
