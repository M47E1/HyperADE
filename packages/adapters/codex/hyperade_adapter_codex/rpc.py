"""One resident, non-replaying Codex app-server connection."""

import json
import os
import re
import subprocess
from concurrent.futures import Future, TimeoutError
from itertools import count
from queue import Empty, Queue
from threading import Event, Lock, Thread, current_thread
from time import monotonic

from hyperade_adapter_base import AdapterError, strict_json_loads
from hyperade_adapter_base.probe import wait_probe
from hyperade_adapter_base.process import start_process_group, terminate_process, windows_command
try:
    from hyperade_ops_dx.usage_ledger import classify_quota_failure as _classify_quota, extract_retry_after as _retry_after
except ImportError:
    _classify_quota = _retry_after = None

from ._projection import room_history_channels

MAX_LINE = 4 << 20
FLAGS = ("--enable", "default_mode_request_user_input",
         "--disable", "defer_async_user_messaging")
_POLICIES = {"read_only": ("read-only", "never"), "workspace_auto": ("workspace-write", "on-request"),
             "full_access": ("danger-full-access", "never")}


def _is_rpc_quota_error(code, message, data):
    if _classify_quota is not None:
        if _classify_quota(code, message).is_quota_error:
            return True
        if isinstance(data, str):
            return _classify_quota(None, data).is_quota_error
        if isinstance(data, dict):
            for fields in (data, data.get("error")):
                if not isinstance(fields, dict):
                    continue
                for key in ("code", "error_code", "status", "statusCode", "status_code"):
                    if key in fields and _classify_quota(fields[key], None).is_quota_error:
                        return True
                for key in ("message", "detail", "reason", "error"):
                    if isinstance(fields.get(key), str) and _classify_quota(None, fields[key]).is_quota_error:
                        return True
        return False
    return code in (429, "429", "rate_limited", "rate_limit_exceeded", "resource_exhausted")


def _missing_thread(message, thread_id):
    # Match the entire diagnostic and the requested identity, never a nested
    # workspace/route error. Remote Room seats also use resident connections.
    if message in ("thread not found", "unknown thread", "session not found"):
        return True
    if not isinstance(thread_id, str) or not thread_id:
        return False
    tid = thread_id.casefold()
    return message in (f"thread {tid} not found", f"thread id {tid} not found",
                       f"no rollout found for thread id {tid}", f"no rollout found for thread id: {tid}")


class RpcConnection:
    def __init__(self, argv, spawn, on_message, on_lost, timeout, room=None, *, extra_env=None):
        self.room = room
        self.timeout, self.on_message, self.on_lost = timeout, on_message, on_lost
        self.identity = object()
        self.lock, self.dead, self.outbox = Lock(), Event(), Queue()
        self.ids, self.pending, self.writes = count(1), {}, set()
        self.stderr_tail = b""
        self.ready = False
        self.workers = []
        try:
            options = {"env": room.process.env, "cwd": str(room.process.home)} if room else {}
            if extra_env:
                options["env"] = dict(options.get("env", os.environ)) | dict(extra_env)
            self.proc = start_process_group(spawn, windows_command(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, **options)
        except (OSError, ValueError):
            raise AdapterError(503, "offline", "Cannot start Codex") from None
        if room:
            room.process.child = self.proc
        try:
            for fn, pipe in ((self._drain, self.proc.stderr), (self._write, self.proc.stdin), (self._read, self.proc.stdout)):
                worker = Thread(target=self._worker, args=(fn, pipe), daemon=True)
                worker.start()
                self.workers.append(worker)
        except BaseException:
            self.close()
            for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                pipe.close()
            raise

    @staticmethod
    def _worker(fn, pipe):
        try:
            fn()
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    @property
    def alive(self):
        return not self.dead.is_set() and self.proc.poll() is None

    @classmethod
    def connect(cls, exe, spawn, on_message, on_lost, timeout, *, deadline=None, room=None,
                policy="default", extra_env=None):
        extra = room.process.configure("codex") if room else []
        mode = "full_access" if policy == "default" and os.getenv("HYPERADE_CODEX_FULL_ACCESS") == "1" else policy
        if mode != "default":
            sandbox, approval = _POLICIES[mode]
            extra.extend(["-c", f"sandbox_mode={sandbox}", "-c", f"approval_policy={approval}"])
        for flags in (FLAGS, ()):
            conn = cls([exe, "app-server", *flags, *extra, "--listen", "stdio://"],
                       spawn, on_message, on_lost, timeout, room, extra_env=extra_env)
            try:
                conn.call("initialize", {
                    "clientInfo": {"name": "hyperade", "version": "1.3.0"},
                    "capabilities": {"experimentalApi": True},
                }, deadline=deadline)
                conn._submit({"method": "initialized", "params": {}}, deadline=deadline)
                conn.ready = True
                return conn
            except BaseException as exc:
                conn.close()
                # Only retry startup, and only with evidence that flags were rejected.
                if room or not isinstance(exc, AdapterError) or not flags or not re.search(
                    rb"(unexpected|unknown|unrecognized|unsupported|invalid)[^\n]*"
                    rb"(--enable|--disable|default_mode_request_user_input|defer_async_user_messaging)",
                    conn.stderr_tail.lower(),
                ):
                    raise

    def _submit(self, message, request_id=None, *, best_effort=False, deadline=None,
                timeout=None, keep_alive_on_timeout=False):
        wait = timeout if timeout is not None else (min(2, self.timeout) if best_effort else self.timeout)
        if deadline is not None:
            wait = min(wait, deadline - monotonic())
            if wait <= 0:
                raise AdapterError(504, "timed_out", "Codex RPC timed out")
        try:
            wire = json.dumps(message, allow_nan=False).encode() + b"\n"
        except (ValueError, TypeError, RecursionError) as exc:
            raise AdapterError(400, "invalid_request", "Invalid RPC payload") from exc
        if len(wire) > MAX_LINE:
            raise AdapterError(400, "invalid_request", "RPC payload is too large")
        future = Future()
        with self.lock:
            if not self.alive:
                raise AdapterError(503, "disconnected", "Codex connection is closed")
            if request_id is None:
                self.writes.add(future)
            else:
                self.pending[request_id] = future
            self.outbox.put((wire, future if request_id is None else None))
        try:
            return wait_probe(future.result, wait)
        except TimeoutError as exc:
            if best_effort or keep_alive_on_timeout:
                with self.lock:
                    self.pending.pop(request_id, None)
            else:
                self._fail()
            raise AdapterError(504, "timed_out", "Codex RPC timed out") from exc

    def send(self, message):
        self._submit(message)

    def call(self, method, params, *, best_effort=False, deadline=None, timeout=None, keep_alive_on_timeout=False):
        with self.lock:
            request_id = next(self.ids)
        reply = self._submit({"method": method, "id": request_id, "params": params}, request_id,
                             best_effort=best_effort, deadline=deadline, timeout=timeout,
                             keep_alive_on_timeout=keep_alive_on_timeout)
        if self.room:
            if method == "turn/start" and "result" in reply:
                return self.room.turn_fields(reply["result"])
            channels = room_history_channels(method, reply.get("result"))
            reply, _ = self.room.guard.message(reply, channels=channels)
        if "error" not in reply:
            return reply["result"]
        error = reply["error"]
        lower = str(error.get("message", "")).strip().casefold()
        message = "Room RPC failed" if self.room else str(error.get("message", "Codex RPC failed"))
        if error.get("code") == -32601:
            raise AdapterError(400, "unsupported", message)
        raw_msg, raw_data = error.get("message"), error.get("data")
        if _is_rpc_quota_error(error.get("code"), raw_msg, raw_data):
            retry_after = _retry_after(raw_data, raw_msg) if _retry_after is not None else None
            raise AdapterError(429, "rate_limited", message, retry_after_s=retry_after)
        if error.get("code") in (404, -32004) or any(term in lower for term in (
            "not found", "no rollout", "unknown thread", "no such thread", "no thread with",
        )):
            # Only an explicit missing session on resume may clear a Room seat binding.
            # Never relay arbitrary RPC diagnostics or turn a route/workspace 404 into a reset.
            if method == "thread/resume" and _missing_thread(lower, (params or {}).get("threadId")):
                message = "thread not found"
            raise AdapterError(404, "not_found", message)
        raise AdapterError(400, "rpc_error", message)

    def _read(self):
        try:
            while not self.dead.is_set():
                line = self.proc.stdout.readline(MAX_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_LINE or not line.endswith(b"\n"):
                    raise ValueError("Invalid RPC frame")
                msg = strict_json_loads(line, max_bytes=MAX_LINE)
                if not isinstance(msg, dict) or msg.get("jsonrpc", "2.0") != "2.0":
                    raise ValueError("Invalid RPC message")
                if "method" in msg:
                    if not isinstance(msg["method"], str) or (
                        "id" in msg and type(msg["id"]) not in (str, int)
                    ):
                        raise ValueError("Invalid RPC method")
                    self.on_message(self, msg)
                else:
                    if type(msg.get("id")) is not int or ("result" in msg) == ("error" in msg) or (
                        "error" in msg and not isinstance(msg["error"], dict)
                    ):
                        raise ValueError("Invalid RPC response")
                    with self.lock:
                        future = self.pending.pop(msg.get("id"), None)
                        if future is not None:
                            future.set_result(msg)
        except (AdapterError, ValueError, OSError, TypeError, KeyError, AttributeError, RecursionError):
            self._fail("protocol_error")
        finally:
            self._fail()

    def _write(self):
        try:
            while (item := self.outbox.get()) is not None and not self.dead.is_set():
                wire, future = item
                if self.proc.stdin.write(wire) != len(wire):
                    raise OSError("Short Codex write")
                self.proc.stdin.flush()
                with self.lock:
                    if future in self.writes:
                        self.writes.remove(future)
                        future.set_result(None)
        except (OSError, ValueError):
            self._fail()

    def _drain(self):
        try:
            while chunk := self.proc.stderr.read1(4096):
                if not self.room:
                    self.stderr_tail = (self.stderr_tail + chunk)[-8192:]
        except (OSError, ValueError):
            pass

    def _fail(self, code="disconnected"):
        with self.lock:
            if self.dead.is_set():
                return
            self.dead.set()
            for future in (*self.pending.values(), *self.writes):
                future.set_exception(AdapterError(503, code, "Codex connection lost"))
            self.pending.clear()
            self.writes.clear()
            try:
                while True:
                    self.outbox.get_nowait()
            except Empty:
                pass
            self.outbox.put(None)
        try:
            terminate_process(self.proc, 1)
        except OSError:
            pass
        self.on_lost(self, code)

    def close(self):
        self._fail()
        for worker in self.workers:
            if worker is not current_thread():
                worker.join(timeout=1)
