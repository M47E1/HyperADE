"""Shared subprocess framing and safe Windows launcher arguments."""

import os
from pathlib import Path
import re
import signal
import subprocess
from threading import Event, Lock, Thread

from .protocol import AdapterError


def windows_command(argv, system=None):
    if system is None:
        if os.name != "nt":
            return argv
        system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    cli, *args = argv
    suffix = Path(cli).suffix.lower()
    if suffix not in (".cmd", ".bat", ".ps1"):
        return argv
    if any(not re.fullmatch(r"[\w.:/\\@+\[\]= -]+", arg, re.ASCII) or not arg.strip() for arg in args):
        raise AdapterError(400, "invalid_request", "Unsafe argument for a Windows launcher")
    if suffix == ".ps1":
        return [str(system / "WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile",
                "-ExecutionPolicy", "Bypass", "-File", cli, *args]
    if re.search(r'["%!^&|<>\x00-\x1f]', cli):
        raise AdapterError(400, "invalid_request", "Unsafe Windows batch launcher path")
    # cmd parses a raw command line, not Windows CRT argv quoting.
    quoted = " ".join(f'"{arg}"' if " " in arg else arg for arg in args)
    return f'{subprocess.list2cmdline([str(system / "cmd.exe")])} /d /v:off /s /c ""{cli}" {quoted}"'


def bounded_lines(pipe, limit):
    while raw := pipe.readline(limit + 2):
        if len(raw.rstrip(b"\r\n")) <= limit and (len(raw) < limit + 2 or raw.endswith(b"\n")):
            yield raw.rstrip(b"\r\n")
        elif not raw.endswith(b"\n"):
            while (raw := pipe.readline(65536)) and not raw.endswith(b"\n"):
                pass


def stream_prompt(child, prompt, limit, receive, *, exit_timeout=None):
    """Pump all three pipes concurrently; exit_timeout applies only after stdout EOF."""
    input_failed = Event()

    def write():
        try:
            with child.stdin:
                child.stdin.write(prompt)
        except (OSError, ValueError):
            input_failed.set()

    def drain():
        try:
            with child.stderr:
                while child.stderr.read(4096):
                    pass
        except OSError:
            pass

    writer = Thread(target=write, daemon=True)
    writer.start()
    Thread(target=drain, daemon=True).start()
    with child.stdout:
        for raw in bounded_lines(child.stdout, limit):
            receive(raw)
    code = child.wait() if exit_timeout is None else child.wait(timeout=exit_timeout)
    writer.join(0.2)
    return code, input_failed.is_set()


def spawn_kwargs():
    # CREATE_SUSPENDED: do not execute launcher code until it is in the job.
    return {"creationflags": 0x00000004} if os.name == "nt" else {"start_new_session": True}


def start_process_group(spawn, argv, *, hide_window=False, **kwargs):
    flags = spawn_kwargs()
    if os.name == "nt" and hide_window:
        flags["creationflags"] |= subprocess.CREATE_NO_WINDOW
    child = spawn(argv, **kwargs, **flags)
    try:
        attach_process_tree(child, suspended=os.name == "nt")
    except OSError:
        try:
            terminate_process(child, 1)
        finally:
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()
        raise
    return child


def attach_process_tree(child, *, suspended=True):
    if not issubclass(type(child), subprocess.Popen) or type(getattr(child, "pid", None)) is not int:
        return
    if os.name == "nt":
        if getattr(child, "_handle", None) is None:
            return
        from ._winjob import assign
        child._hyperade_tree = assign(child, suspended)
    elif os.getpgid(child.pid) == child.pid:
        child._hyperade_tree = child.pid
    child._hyperade_tree_lock = Lock()


def close_process_tree(child, grace):
    if issubclass(type(child), subprocess.Popen) and getattr(child, "_hyperade_tree_lock", None) is not None:
        terminate_process(child, grace)


def terminate_process(child, grace):
    lock = getattr(child, "_hyperade_tree_lock", None)
    if lock is None or not issubclass(type(child), subprocess.Popen):
        return _terminate_child(child, grace)
    with lock:
        tree = getattr(child, "_hyperade_tree", None)
        if tree is None:
            return _terminate_child(child, grace)
        child._hyperade_tree = None
        try:
            if os.name == "nt":
                from ._winjob import terminate
                terminate(tree)
            else:
                try:
                    os.killpg(tree, signal.SIGTERM)
                    child.wait(timeout=grace)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    pass
                try:
                    os.killpg(tree, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            child.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            return False
        return True


def _terminate_child(child, grace):
    try:
        child.terminate()
        try:
            child.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=grace)
    except ProcessLookupError:
        return True
    except subprocess.TimeoutExpired:
        return False
    return True
