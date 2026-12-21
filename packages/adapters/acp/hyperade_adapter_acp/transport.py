"""Resident ACP v1 transport. A replacement connection never inherits writes."""

import json
import os
import subprocess
from concurrent.futures import Future, TimeoutError
from itertools import count
from queue import Empty, Queue
from threading import Event, Lock, Thread, current_thread
from time import monotonic, sleep

from hyperade_adapter_base import AdapterError, strict_json_loads
from hyperade_adapter_base.discovery import launch_executable
from hyperade_adapter_base.probe import acquire_probe_lock, check_probe_cancelled, login_required, wait_probe
from hyperade_adapter_base.process import close_process_tree, start_process_group, terminate_process, windows_command
from hyperade_ops_dx.usage_ledger import classify_quota_failure, extract_retry_after

MAX_LINE = 4 << 20
UNCERTAIN = {"disconnected", "protocol_error", "timed_out"}
_SAFE_RETRY_METHODS = frozenset({
    "initialize", "session/load", "session/new",
    "session/set_mode", "session/set_config_option", "session/set_model",
})
_MAX_SHORT_BACKOFF_S = 5.0


class AcpConnection:
    def __init__(self, argv, spawn, on_update, on_lost=None, on_permission=None, *, extra_env=None, sleeper=None):
        argv = windows_command(argv)
        options = {"env": os.environ.copy() | dict(extra_env)} if extra_env else {}
        try:
            self.proc = start_process_group(spawn, argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, **options)
        except OSError as exc:
            raise AdapterError(503, "offline", "Cannot start ACP") from exc
        self.on_update, self.ready = on_update, False
        self.image = False
        self.on_lost, self.on_permission = on_lost, on_permission
        self._sleeper = sleeper
        self.dead, self.lock, self.outbox = Event(), Lock(), Queue()
        self.ids, self.pending = count(1), {}
        self.workers = [Thread(target=self._worker, args=(fn, pipe), daemon=True) for fn, pipe in (
            (self._read, self.proc.stdout), (self._write, self.proc.stdin), (self._drain, self.proc.stderr),
        )]
        for worker in self.workers:
            worker.start()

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

    def _submit(self, fields, request=False):
        with self.lock:
            if not self.alive:
                raise AdapterError(503, "disconnected", "ACP connection is closed")
            if request:
                fields["id"] = next(self.ids)
            try:
                wire = json.dumps(dict(fields, jsonrpc="2.0"), allow_nan=False).encode() + b"\n"
            except (TypeError, ValueError) as exc:
                raise AdapterError(400, "invalid_request", "Invalid ACP payload") from exc
            if len(wire) > MAX_LINE:
                raise AdapterError(400, "invalid_request", "ACP payload is too large")
            future = None
            if request:
                future = self.pending[fields["id"]] = Future()
            self.outbox.put(wire)
            return future

    def begin(self, method, params):
        return self._submit({"method": method, "params": params}, request=True)

    def wait(self, future, timeout):
        try:
            return wait_probe(future.result, timeout)
        except TimeoutError as exc:
            self._fail()
            raise AdapterError(504, "timed_out", "ACP request timed out") from exc

    def call(self, method, params, timeout):
        deadline = monotonic() + timeout
        try:
            return self.wait(self.begin(method, params), timeout)
        except AdapterError as exc:
            retry = getattr(exc, "retry_after_s", None)
            if (exc.code != "rate_limited" or method not in _SAFE_RETRY_METHODS
                    or retry is None or not (0 < retry <= _MAX_SHORT_BACKOFF_S)):
                raise
            remaining = deadline - monotonic()
            if remaining <= retry or not self.alive:
                raise
            (self._sleeper or sleep)(retry)
            remaining = deadline - monotonic()
            if remaining <= 0 or not self.alive:
                raise
            return self.wait(self.begin(method, params), remaining)

    def cancel(self, session_id):
        self._submit({"method": "session/cancel", "params": {"sessionId": session_id}})

    def reply_permission(self, request, option_id=None):
        outcome = {"outcome": "cancelled"} if option_id is None else {"outcome": "selected", "optionId": option_id}
        self._submit({"id": request, "result": {"outcome": outcome}})

    def flush(self):
        with self.lock:
            if not self.alive:
                return
            barrier = Event()
            self.outbox.put(barrier)
        barrier.wait(0.25)

    def _read(self):
        try:
            while not self.dead.is_set():
                line = self.proc.stdout.readline(MAX_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_LINE or not line.endswith(b"\n"):
                    raise ValueError("Invalid ACP frame")
                msg = strict_json_loads(line, max_bytes=MAX_LINE)
                if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                    raise ValueError("Invalid ACP envelope")
                if isinstance(msg.get("method"), str):
                    if "id" in msg:
                        # A callback can reply later; only an explicit False means unhandled.
                        if (msg["method"] == "session/request_permission" and self.on_permission is not None
                                and self.on_permission(self, msg["id"], msg.get("params")) is not False):
                            continue
                        self._submit({"id": msg["id"], "error": {
                            "code": -32601, "message": "Client method not supported",
                        }})
                    elif msg["method"] == "session/update":
                        p = msg["params"]
                        self.on_update(self, p["sessionId"], p["update"])
                    continue
                if type(msg.get("id")) is not int or ("result" in msg) == ("error" in msg):
                    raise ValueError("Invalid ACP response")
                error = _rpc_error(msg["error"]) if "error" in msg else None
                with self.lock:
                    future = self.pending.pop(msg["id"], None)
                    if future is not None:
                        if error:
                            future.set_exception(error)
                        else:
                            future.set_result(msg["result"])
        except (AdapterError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            self._fail("protocol_error")
        finally:
            self._fail()

    def _write(self):
        try:
            while (wire := self.outbox.get()) is not None and not self.dead.is_set():
                if isinstance(wire, Event):
                    wire.set()
                    continue
                if self.proc.stdin.write(wire) != len(wire):
                    raise OSError("Short ACP write")
                self.proc.stdin.flush()
        except (OSError, ValueError):
            self._fail()

    def _drain(self):
        try:
            while self.proc.stderr.read(4096):
                pass
        except (OSError, ValueError):
            pass

    def _fail(self, code="disconnected"):
        with self.lock:
            if self.dead.is_set():
                return
            self.dead.set()
            for future in self.pending.values():
                future.set_exception(AdapterError(503, code, "ACP connection lost"))
            self.pending.clear()
            try:
                while True:
                    self.outbox.get_nowait()
            except Empty:
                pass
            self.outbox.put(None)
        try:
            if isinstance(self.proc, subprocess.Popen):
                close_process_tree(self.proc, 1)
            else:
                terminate_process(self.proc, 1)
        except OSError:
            pass
        if self.on_lost is not None:
            self.on_lost(self)

    def close(self):
        self._fail()
        for worker in self.workers:
            if worker is not current_thread():
                worker.join(timeout=1)


def _quota_data(code, data):
    if isinstance(data, str):
        return classify_quota_failure(code, data).is_quota_error
    if not isinstance(data, dict):
        return False
    for fields in (data, data.get("error")):
        if not isinstance(fields, dict):
            continue
        for key in ("code", "error_code", "status", "statusCode", "status_code"):
            if key in fields and classify_quota_failure(fields[key], None).is_quota_error:
                return True
        for key in ("message", "detail", "reason", "error"):
            if isinstance(fields.get(key), str) and classify_quota_failure(None, fields[key]).is_quota_error:
                return True
    return False


def _rpc_error(error):
    message, code = str(error.get("message", "ACP RPC failed")), error.get("code")
    if code in (-32601, "unsupported"):
        return AdapterError(400, "unsupported", message)
    if code == -32800:
        return AdapterError(400, "cancelled", message)
    data = error.get("data", "")
    if classify_quota_failure(code, error.get("message")).is_quota_error or _quota_data(code, data):
        retry_after = extract_retry_after(data, error.get("message"))
        return AdapterError(429, "rate_limited", message, retry_after_s=retry_after)
    lower = (message + " " + str(data)).lower().replace("_", " ")
    if code in (-32000, 401) or any(s in lower for s in ("auth required", "authentication required", "sign in")):
        return AdapterError(503, "auth_required", message)
    if code == 504 or any(s in lower for s in ("timed out", "timeout", "deadline exceeded")):
        return AdapterError(504, "timed_out", message)
    if code == 409 or any(s in lower for s in ("busy", "already in progress")):
        return AdapterError(409, "session_busy", message)
    if "cancelled" in lower or "canceled" in lower:
        return AdapterError(400, "cancelled", message)
    if code in (404, -32002) or "not found" in lower:
        return AdapterError(404, "not_found", message)
    return AdapterError(400, "rpc_error", message)


class AcpClient:
    def __init__(self, argv, on_update, *, spawn=None, timeout=15, on_lost=None, on_permission=None, explicit=None):
        self.argv = list(argv)
        self.explicit = explicit
        self.spawn, self.on_update, self.timeout = spawn or subprocess.Popen, on_update, timeout
        self.on_lost, self.on_permission = on_lost, on_permission
        self.connections, self.closed, self.lock = {}, False, Lock()

    @property
    def conn(self):
        return self.connections.get(("default", ()))

    def connection(self, timeout=None, *, policy="default", extra_env=()):
        # A session mode (especially bypassPermissions) must not leak into a default turn.
        key = policy, extra_env
        deadline = None if timeout is None else monotonic() + timeout
        if not (self.lock.acquire() if timeout is None else acquire_probe_lock(self.lock, timeout)):
            raise AdapterError(504, "timed_out", "ACP connection is busy")
        try:
            if self.closed or not self.argv or not self.argv[0]:
                raise AdapterError(503, "offline", "ACP is not available")
            if conn := self.connections.get(key):
                if (conn.alive and launch_executable(self.argv[0], self.explicit)
                        and (timeout is None or not getattr(conn, "needs_login", False))):
                    return conn
                self.connections.pop(key).close()
            if not launch_executable(self.argv[0], self.explicit):
                raise AdapterError(503, "offline", "ACP executable is no longer a plain local file")
            check_probe_cancelled()
            conn = AcpConnection(self.argv, self.spawn, self.on_update, self.on_lost, self.on_permission,
                                 extra_env=extra_env)
            try:
                remaining = self.timeout if deadline is None else min(self.timeout, deadline - monotonic())
                if remaining <= 0:
                    raise AdapterError(504, "timed_out", "ACP connection timed out")
                result = conn.call("initialize", {
                    "protocolVersion": 1, "clientCapabilities": {},
                    "clientInfo": {"name": "hyperade", "version": "1.4.0"},
                }, remaining)
                if not isinstance(result, dict) or result.get("protocolVersion") != 1:
                    raise AdapterError(502, "protocol_error", "ACP v1 was not negotiated")
                caps = result.get("agentCapabilities")
                prompt = caps.get("promptCapabilities") if isinstance(caps, dict) else None
                conn.image = isinstance(prompt, dict) and prompt.get("image") is True
                conn.needs_login = login_required(result)
            except AdapterError:
                conn.close()
                raise
            conn.ready = True
            self.connections[key] = conn
            return conn
        finally:
            self.lock.release()

    connect = connection

    def close(self):
        with self.lock:
            self.closed = True
            for conn in self.connections.values():
                conn.close()
            self.connections.clear()
