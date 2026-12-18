"""Small, sanitized receipts for checks that never send a turn."""

import json
import subprocess
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Thread
from time import monotonic

from .events import utc_now
from .process import start_process_group, terminate_process, windows_command
from .protocol import AdapterError

LOGIN = "needs_login"
READY = "ready"
ERROR = "error"
MISSING = "not_installed"
VERSION_ONLY = "程序可启动（未提供登录态检测，将在首次使用时确认）"
PROBE_ERRORS = {
    "timeout": "CLI 检测超时，请稍后重试。",
    "nonzero_exit": "CLI 检查命令返回了非零退出码。",
    "unsafe_permissions": "程序路径或执行权限未通过安全检查。",
    "probe_failed": "无法启动 CLI 或完成握手。",
}
_STOP = ContextVar("probe_stop", default=())


@contextmanager
def stop_probe_on(event):
    """Bind shutdown to this probe without changing adapter signatures."""
    if event is None or event in _STOP.get():
        yield
        return
    token = _STOP.set((*_STOP.get(), event))
    try:
        yield
    finally:
        _STOP.reset(token)


def probe_cancelled():
    return any(event.is_set() for event in _STOP.get())


def check_probe_cancelled():
    if probe_cancelled():
        raise FutureTimeout("Probe cancelled")


def wait_probe(wait, timeout):
    if not _STOP.get():
        return wait(timeout=timeout)
    deadline = monotonic() + timeout
    while not probe_cancelled():
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            return wait(timeout=min(0.1, remaining))
        except (FutureTimeout, subprocess.TimeoutExpired):
            if monotonic() >= deadline:
                raise
    # The existing timeout cleanup also cancels the in-flight child/RPC.
    raise FutureTimeout("Probe cancelled or timed out")


def acquire_probe_lock(lock, timeout):
    def acquire(timeout):
        if not lock.acquire(timeout=timeout):
            raise FutureTimeout
        return True

    try:
        return wait_probe(acquire, max(0, timeout))
    except FutureTimeout:
        return False


def receipt(aid, started, status, message):
    return dict(adapter_id=aid, online=status == READY, probe_status=status, message=message,
                latency_ms=round((monotonic() - started) * 1000), checked_at=utc_now(),
                **({"needs_login": True} if status == LOGIN else {}))


def missing(aid, started):
    return receipt(aid, started, MISSING, "未找到可执行程序")


def probe_error(aid, started, exc=None, *, code="probe_failed"):
    """Classify at the failure site; never include exception text or child output."""
    if (isinstance(exc, (TimeoutError, FutureTimeout, subprocess.TimeoutExpired))
            or getattr(exc, "code", None) == "timed_out"):
        code = "timeout"
    elif isinstance(exc, PermissionError):
        code = "unsafe_permissions"
    elif isinstance(exc, subprocess.CalledProcessError):
        code = "nonzero_exit"
    return dict(receipt(aid, started, ERROR, PROBE_ERRORS[code]), reason_code=code)


def login_required(value):
    if isinstance(value, dict):
        if value.get("authenticated") is False or any(value.get(k) is True for k in
                                                      ("needsLogin", "authRequired", "requiresAuthentication")):
            return True
        value = " ".join(str(value.get(k, "")) for k in ("message", "status", "error"))
    lower = str(value).lower().replace("_", " ").replace("-", " ")
    return any(part in lower for part in ("authentication required", "auth required", "login required",
                                          "not logged in", "unauthenticated", "please log in", "not authenticated"))


def run_check(argv, timeout, *, spawn=subprocess.Popen, env=None, explicit=None):
    """Drain bounded diagnostic output and always destroy the owned process tree."""
    if timeout <= 0:
        raise TimeoutError
    from .discovery import launch_executable
    if not launch_executable(argv[0], explicit):
        raise ValueError("Executable is no longer a plain local file")
    check_probe_cancelled()
    child = start_process_group(spawn, windows_command(argv), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    output = bytearray()

    def drain():
        try:
            while chunk := child.stdout.read(4096):
                output.extend(chunk[:max(0, 8192 - len(output))])
        except (OSError, ValueError):
            pass

    reader = Thread(target=drain, daemon=True)
    reader.start()
    try:
        code = wait_probe(child.wait, timeout)
    finally:
        terminate_process(child, 0.2)
        reader.join(timeout=0.5)
        if not reader.is_alive():
            child.stdout.close()
    return code, output.decode(errors="replace")


def probe_version(aid, argv, timeout, **kwargs):
    started = monotonic()
    if not argv:
        return missing(aid, started)
    try:
        code, _ = run_check([*argv, "--version"], timeout, **kwargs)
        if code == 0:
            return receipt(aid, started, READY, VERSION_ONLY)
    except Exception as exc:
        return probe_error(aid, started, exc)
    return probe_error(aid, started, code="nonzero_exit")


def probe_rpc(aid, label, exe, open_rpc, method, timeout):
    """Own a short-lived RPC client and perform one read-only request."""
    started = monotonic()
    if not exe:
        return missing(aid, started)
    rpc = None
    try:
        check_probe_cancelled()
        rpc = open_rpc(exe, timeout)
        rpc.start()
        if isinstance(rpc.call(method), dict):
            return receipt(aid, started, READY, f"{label} 已握手就绪（未检测登录状态）")
    except (OSError, FutureTimeout, subprocess.TimeoutExpired, ValueError, AdapterError) as exc:
        return probe_error(aid, started, exc)
    finally:
        if rpc is not None:
            rpc.close()
    return probe_error(aid, started)


def probe_auth_status(aid, argv, timeout, **kwargs):
    started = monotonic()
    if not argv:
        return missing(aid, started)
    try:
        code, output = run_check([*argv, "auth", "status"], timeout, **kwargs)
        try:
            result = json.loads(output)
            logged = result.get("loggedIn") if isinstance(result, dict) else None
        except ValueError:
            logged = None
        if logged is False or login_required(output):
            return receipt(aid, started, LOGIN, "Claude Code 尚未登录，请运行 claude auth login")
        if code == 0 and (logged is True or "logged in" in output.lower()):
            return receipt(aid, started, READY, "Claude Code 已登录")
        if code != 0 and any(s in output.lower() for s in ("unknown command", "unknown subcommand",
                                                           "unrecognized command", "invalid command")):
            code, _ = run_check([*argv, "--version"], started + timeout - monotonic(), **kwargs)
            if code == 0:
                return receipt(aid, started, READY, VERSION_ONLY)
    except Exception as exc:
        return probe_error(aid, started, exc)
    return probe_error(aid, started, code="nonzero_exit" if code else "probe_failed")
