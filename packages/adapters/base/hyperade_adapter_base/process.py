"""Shared subprocess framing and safe Windows launcher arguments."""

from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
from threading import Event, Lock, Thread
from time import monotonic

from .protocol import AdapterError, ROOM_TOKEN


def close_before(service, deadline):
    """Pass one absolute deadline down the embedded stack, including legacy close() hooks.

    A slow OS call cannot be cancelled safely. Its sole owner keeps cleaning
    up after the caller's budget expires; never dispatch a second close.
    """
    if deadline is None:
        return service.close()

    def shutdown():
        try:
            if hasattr(type(service), "close_until"):
                service.close_until(deadline)
            else:
                service.close()
        except Exception:
            logging.getLogger(__name__).warning("Local service shutdown failed: %s", type(service).__name__)

    worker = Thread(target=shutdown, name="local-shutdown", daemon=True)
    worker.start()
    worker.join(timeout=max(0.0, deadline - monotonic()))


def claim_stops(runs):
    """Under the adapter lock claim only turns not already owned by a stop."""
    stopping = [run for run in runs if not run.cancelled]
    for run in stopping:
        run.cancelled = True
    return stopping


@dataclass
class ProcessTurn:
    process: object
    thread: dict
    initial: str
    request_id: str | None
    model: str | None
    effort: str | None
    blocks: object
    room: object = None
    cancelled: bool = False
    done: Event = field(default_factory=Event)
    ready: Event = field(default_factory=Event)
    reply: list[str] = field(default_factory=list)


def launch_turn(spawn, argv, cwd, room=None, extra_env=None):
    options = {}
    if room:
        argv.extend(room.configure("claude-code"))
        if any(ROOM_TOKEN.search(v) for v in argv):
            raise AdapterError(400, "invalid_request", "Invalid Room argument")
    if room or extra_env:
        env = room.env.copy() if room else os.environ.copy()
        env.update(extra_env or ())
        options["env"] = env
    child = start_process_group(spawn, windows_command(argv), cwd=cwd, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    if room:
        room.child = child
    return child


def discard_process(child):
    if child is None:
        return
    try:
        try:
            child.stdin.close()
        finally:
            terminate_process(child, 2)
    finally:
        for pipe in (child.stdout, child.stderr):
            pipe.close()


def windows_command(argv, system=None):
    if not isinstance(argv, Sequence) or isinstance(argv, (str, bytes, bytearray)) or not argv:
        raise AdapterError(400, "invalid_request", "Expected a non-empty argument sequence")
    try:
        cli, *args = argv
        cli = os.fsdecode(cli)
    except (TypeError, ValueError, AttributeError) as exc:
        raise AdapterError(400, "invalid_request", "Invalid launcher path") from exc
    if any(not isinstance(arg, str) for arg in args):
        raise AdapterError(400, "invalid_request", "Expected string arguments")
    if system is None:
        if os.name != "nt":
            return argv
        system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    if not cli.strip() or not cli.isprintable():
        raise AdapterError(400, "invalid_request", "Unsafe Windows launcher path")
    suffix = Path(cli.rstrip(" .")).suffix.lower()
    if suffix not in (".cmd", ".bat", ".ps1"):
        return argv
    batch = suffix != ".ps1"
    path = re.sub(r"^[A-Za-z]:", "", cli)
    if (re.search(r'["<>|*?:]', path) or any(part.endswith((" ", ".")) for part in re.split(r"[/\\]", path))
            or (batch and re.search(r"[%!^&]", cli))):
        raise AdapterError(400, "invalid_request", "Unsafe Windows launcher path")
    for arg in args:
        # Only raw batch quoting risks escaping the closing quote.
        if (not arg.isprintable() or not arg.strip() or not re.fullmatch(r"[\w.:/\\@+\[\]= -]+", arg)
                or (batch and " " in arg and arg.endswith("\\"))):
            raise AdapterError(400, "invalid_request", "Unsafe argument for a Windows launcher")
    if not batch:
        return [str(system / "WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile",
                "-ExecutionPolicy", "Bypass", "-File", cli, *args]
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
                if child.stdin.write(prompt) != len(prompt):
                    input_failed.set()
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
    return code, input_failed.is_set() or writer.is_alive()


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
                for sig, fallback in ((signal.SIGTERM, child.terminate), (signal.SIGKILL, child.kill)):
                    try:
                        os.killpg(tree, sig)
                    except ProcessLookupError:
                        continue
                    except PermissionError:
                        # Darwin can report EPERM for a group of zombies.
                        if child.poll() is not None:
                            continue
                        fallback()
                    if sig == signal.SIGTERM:
                        with suppress(subprocess.TimeoutExpired):
                            child.wait(timeout=grace)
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
