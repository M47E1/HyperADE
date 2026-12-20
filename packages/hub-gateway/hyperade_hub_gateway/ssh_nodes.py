"""Owner-managed SSH hosts. OpenSSH owns credentials; the Hub owns both SSH processes."""

import errno
import hashlib
import hmac
import http.client
import importlib.util
import os
import re
import secrets
import shlex
import socket
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from threading import Event, Thread, Timer, current_thread
from time import monotonic

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.discovery import find_cli
from hyperade_adapter_base.process import start_process_group, terminate_process
from hyperade_drop.fs import Directory
from hyperade_loopback_auth.fs import read_private, write_private
from hyperade_mesh_auth import format_public_key, parse_public_key
from hyperade_ops_dx.export_thread import _redact
from hyperade_protocol import ADAPTER_IDS, decode_json, encode_json, validate_node_id
from hyperade_state_store import events, inbox, rooms, search, tasks

from . import inbox_service
from .remote import RemoteNode, reply


SSH_ROOT = "/api/mesh/ssh"
_RESOURCE = re.compile(SSH_ROOT + r"/([a-z0-9][a-z0-9_-]{0,31})(/reconnect)?")
_HOST = re.compile(r"[A-Za-z0-9._:@\[\]-]{1,253}")
_USER = re.compile(r"[A-Za-z0-9._-]{1,64}")
_REG_ID = re.compile(r"[0-9a-f]{16,64}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PYZ_NAME = "hyperade-node.pyz"
_MAX_PYZ_BYTES = 8 << 20
_INPUT_FIELDS = {"id", "host", "port", "user", "name"}
_STORED_FIELDS = _INPUT_FIELDS | {"registration_id", "pending_removal", "pending_cleanup", "last_good_pyz_sha256"}
_LOOPBACK = "127.0.0.1"
_BACKOFF = (2, 5, 15, 30)
_GRACE = 120
_ALIVE = ("-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3")
_TUNNEL = ("-N", "-o", "ExitOnForwardFailure=yes", "-o", "ForwardX11=no", "-o", "Tunnel=no", *_ALIVE)
_EXE_HASH = "hashlib.sha256(os.fsencode(sys.executable)).hexdigest()"
_VERSION = f"import hashlib, os, sys; print(sys.version_info[:2]); print(sys.executable); print({_EXE_HASH})"
_PIN = f"import hashlib, os, sys\nif {_EXE_HASH} != sys.argv.pop(1): raise SystemExit(1)\n"
_HOME = ("printf", "'%s'", '"$HOME"')
# None denotes the validated remote HOME, not the Hub user's home.
_PYTHONS = ("python3", "/opt/homebrew/bin/python3", "/usr/local/bin/python3", None, "/usr/bin/python3")
_HOME_PYTHON = "/.local/bin/python3"
_PATH_HINT = "Use an absolute ASCII path without spaces, shell characters or dot segments."
_PYTHON_PATH = "Unsupported remote interpreter path. " + _PATH_HINT
_HOME_PATH = "Unsupported remote HOME for the user-local interpreter. " + _PATH_HINT
# Only fixed reasons cross the bootstrap boundary, never remote filenames or tracebacks.
_BOOTSTRAP_HINTS = {
    b"hyperade:cache_access": "Remote cache directory inaccessible or not writable; check permissions and disk space.",
    b"hyperade:cache_unsafe": "Unsafe remote cache; check links, ownership and permissions (agent directory: 0700).",
    b"hyperade:fd_missing": "Remote /dev/fd and private copy unavailable; check procfs and cache access.",
    b"hyperade:fd_mismatch": "Remote /dev/fd fallback does not identify the verified archive; launch refused.",
}

# OpenSSH joins the remote argv into a shell command. Quote only fixed Python
# programs; no host, user, display name or local path ever enters those programs.
_CACHE = """\
import errno, hashlib, os, secrets, stat, sys, time
from pathlib import Path
if sys.version_info < (3, 10):
    raise SystemExit(1)
directory = Path.home()
posix = os.name == "posix"
nofollow = os.O_NOFOLLOW if posix else 0
flags = os.O_RDONLY | nofollow | (os.O_DIRECTORY if posix else 0)

def fail(reason):
    print("hyperade:" + reason, flush=True)
    raise SystemExit(1)

def cache_io(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except (FileNotFoundError, FileExistsError):
        raise  # Normal cache misses and concurrent creates have their own handling.
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            fail("cache_unsafe")
        fail("cache_access")

fd = cache_io(os.open, directory, flags) if posix else None

def local(path):
    try:
        info = cache_io(path.lstat)
    except FileNotFoundError:
        return path
    if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
        fail("cache_unsafe")
    return path

def private_file(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    if posix:
        return info.st_uid == os.geteuid() and not info.st_mode & 0o077
    return not getattr(info, "st_file_attributes", 0) & 0x400

def opened(name, mode=os.O_RDONLY, *, base=None):
    file = cache_io(os.open, name, mode | nofollow | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
                    0o600, dir_fd=fd if base is None else base)
    if not private_file(os.fstat(file)):
        fail("cache_unsafe")
    return file

launching = "--parent-stdin" in sys.argv
def check_parent():
    if not launching and "--watch-parent" not in sys.argv:
        return
    # No input is sent before bind. A non-PTY SSH command can outlive its pipe.
    if posix:
        import select
        if select.select([sys.stdin], [], [], 0)[0] and not os.read(sys.stdin.fileno(), 1):
            raise SystemExit(1)
    else:
        import ctypes, msvcrt
        pipe = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
        if not ctypes.windll.kernel32.PeekNamedPipe(pipe, None, 0, None, None, None):
            raise SystemExit(1)

def acquire(lock, timeout=2):
    deadline = time.monotonic() + timeout
    while True:
        check_parent()
        try:
            if posix:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                import msvcrt
                msvcrt.locking(lock, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            if not timeout:
                return False
            if time.monotonic() >= deadline:
                raise SystemExit(1)
            time.sleep(.05)

cancelled = False
for part in (".cache", "hyperade", "agent"):
    if part == "agent":
        # Pin the parent and lock BEFORE creating/opening the removable directory.
        lock = "pyz.lock" if posix else local(directory / "pyz.lock")
        cache_lock = opened(lock, os.O_RDWR | os.O_CREAT)
        try:
            acquire(cache_lock, 5)
        except SystemExit:
            if not launching:
                raise
            # Only open the existing pinned directory to drop our unique lease.
            cancelled = True
    directory /= part
    parent = fd
    try:
        if not cancelled:
            cache_io(os.mkdir, part if posix else local(directory), 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    if posix:
        fd = cache_io(os.open, part, flags, dir_fd=parent)
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & (0o077 if part == "agent" else 0o022):
            fail("cache_unsafe")
        if part != "agent":
            os.close(parent)
    elif not local(directory).is_dir():
        fail("cache_unsafe")

def path(name):
    return name if posix else local(directory / name)

def discard(name):
    try:
        os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        pass

def stage_path(tag):
    if len(tag) != 32 or any(c not in "0123456789abcdef" for c in tag):
        raise SystemExit(1)
    return path("run-" + tag + ".stage")

def fresh(marker):
    return abs(time.time() - os.fstat(marker.fileno()).st_mtime) < 120

if cancelled:
    discard(stage_path(sys.argv[2]))
    raise SystemExit(1)
"""
_DIGEST = _CACHE + """\
expected = sys.argv[1]
target = path(expected + ".pyz")
stage = stage_path(sys.argv[2]) if len(sys.argv) > 2 else None

def write_marker():
    file = opened(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(file, "wb") as marker:
            marker.write(expected.encode("ascii"))
            marker.flush()
            os.fsync(marker.fileno())
    except OSError:
        discard(stage)  # Only our exclusively created, incomplete lease.
        raise

def reserve():
    if stage is not None:  # Standalone cache fills have no pending launch.
        cache_io(write_marker)  # Includes errors reported on close.

def digest(stream):
    sha = hashlib.sha256()
    for block in iter(lambda: stream.read(65536), b""):
        sha.update(block)
    return sha.hexdigest()

def cached():
    try:
        with os.fdopen(opened(target), "rb") as source:
            return digest(source)
    except FileNotFoundError:
        return "missing"
"""
_REAP_LIVE = """\
import re

def reap_live():
    # Live pins contain a digest, not a node ID. Under pyz.lock no new agent
    # can start; a single busy node guard makes ALL such pins ambiguous.
    live = [name for name in os.listdir(fd if posix else directory)
            if re.fullmatch("run-[0-9a-f]{32}[.]live", name)]
    if not live:
        return
    for name in os.listdir(parent if posix else directory.parent):
        if re.fullmatch("node-[a-z0-9_-]+[.]lock", name.casefold()):
            lock = name if posix else directory.parent / name
            if not private_file(os.lstat(lock, dir_fd=parent)):
                return
            with os.fdopen(opened(lock, os.O_RDWR, base=parent), "r+b") as guard:
                if not acquire(guard.fileno(), 0):
                    return
    for name in live:
        entry = name if posix else directory / name
        if not private_file(os.lstat(entry, dir_fd=fd)):
            continue
        with os.fdopen(opened(entry), "rb") as marker:
            owned = re.fullmatch(b"[0-9a-f]{64}", marker.read(65))
        if owned:  # Never infer ownership of an empty legacy marker from its age.
            discard(entry)

try:
    reap_live()
except OSError:
    pass  # An unavailable lock or a disappearing marker can wait until next startup.
"""
_CHECK = _DIGEST + _REAP_LIVE + """\
actual = cached()
if actual == expected:
    reserve()
print(actual)
"""
_COMPATIBLE = _DIGEST + """\
import ast, zipfile
# Old archives have no manifest. Inspect, but do not import, the entry point
# and v1 route contract using the interpreter that would run this archive.
with os.fdopen(opened(target), "rb") as source:
    if digest(source) != expected:
        raise SystemExit(1)
    with zipfile.ZipFile(source) as archive:
        for module in ("__main__", "hyperade_node_agent/__init__", "hyperade_node_agent/app",
                       "hyperade_node_agent/server", "hyperade_mesh_auth/__init__", "hyperade_protocol/__init__"):
            archive.getinfo(module + ".py")
        entry = archive.read("hyperade_node_agent/__main__.py")
        compile(entry, "__main__.py", "exec")
        main = next(node for node in ast.parse(entry).body if isinstance(node, ast.FunctionDef) and node.name == "main")
        options = {n.value for n in ast.walk(main) if isinstance(n, ast.Constant)}
        routes = ast.parse(archive.read("hyperade_node_agent/routes.py"))
        prefix = next(n.value for n in routes.body if isinstance(n, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == "PREFIX" for t in n.targets))
        if ("stop_requested" not in {arg.arg for arg in main.args.kwonlyargs}
                or not {"--host", "--port", "--parent-stdin", "--ephemeral-peer",
                        "--parent-stdin-grace", "--node-id"} <= options
                or not isinstance(prefix, ast.Constant) or prefix.value != "/node/v1/"):
            raise SystemExit(1)
reserve()
print(expected)
"""
_UPLOAD = _DIGEST + """\
tmp = path(secrets.token_hex(16) + ".tmp")
file = opened(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL)
try:
    with os.fdopen(file, "w+b") as dest:
        while block := sys.stdin.buffer.read(65536):
            cache_io(dest.write, block)
        cache_io(dest.flush)
        cache_io(os.fsync, dest.fileno())
        dest.seek(0)
        if digest(dest) != expected:
            raise SystemExit(1)
    # A sibling may have won between check and upload. Always drain stdin.
    if cached() != expected:
        cache_io(os.replace, tmp, target, src_dir_fd=fd, dst_dir_fd=fd)
    reserve()
    print(expected)
finally:
    discard(tmp)
"""
_CLEANUP = _CACHE + _REAP_LIVE + """\
names = os.listdir(fd if posix else directory)
kept = set()
for entry in names:
    if entry.endswith(".live") and not entry.startswith("run-"):
        kept.add(entry)
        continue
    if entry.startswith("run-") and entry.endswith((".live", ".stopping", ".stage")):
        try:
            with os.fdopen(opened(path(entry)), "rb") as marker:
                if entry.endswith(".stage") and not fresh(marker):
                    continue
                pinned = marker.read(65)
        except FileNotFoundError:
            continue
        kept.update((entry, entry.rsplit(".", 1)[0] + ".pyz"))
        if pinned:  # Legacy agents have an empty marker and a private run copy.
            kept.add(pinned.decode("ascii") + ".pyz")
for entry in names:
    if entry not in kept:
        discard(entry if posix else directory / entry)
if not kept and (not posix or os.path.samestat(os.fstat(fd), os.stat("agent", dir_fd=parent, follow_symlinks=False))):
    try:
        os.rmdir("agent" if posix else directory, dir_fd=parent)
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.EBUSY):
            raise
"""

# The guard lives outside the removable cache. A replacement must acquire it
# before opening Drop, even if a previous Hub vanished during the EOF grace.
_GUARD = """\
lock = "node-" + sys.argv[-1] + ".lock"
guard = opened(lock if posix else local(directory.parent / lock), os.O_RDWR | os.O_CREAT, base=parent)
"""
_UNSTAGE = _CACHE + """\
discard(stage_path(sys.argv[1]))
"""
_RUN = _CACHE + _GUARD + """\
run = "run-" + sys.argv[1]
def forget():
    for suffix in (".live", ".stopping", ".pyz"):
        discard(path(run + suffix))
"""
_STOP = _RUN + """\
discard(stage_path(sys.argv[1]))
# Signal stop without unpinning the archive while the agent drains.
try:
    os.replace(path(run + ".live"), path(run + ".stopping"), src_dir_fd=fd, dst_dir_fd=fd)
except FileNotFoundError:
    pass
acquire(guard)
forget()
"""
_AGENT_ALIVE = _RUN + """\
if acquire(guard, 0):
    forget()
    print("dead")
else:
    print("alive")
"""
_LAUNCH = _DIGEST + _GUARD + """\
import inspect, shutil
tag = sys.argv[2]
live = path("run-" + tag + ".live")
tmp = path("run-" + tag + ".pyz")
try:
    acquire(guard)
    with os.fdopen(opened(stage), "rb") as marker:
        if not fresh(marker) or marker.read(65) != expected.encode("ascii"):
            raise SystemExit(1)
    check_parent()
    cache_io(os.replace, stage, live, src_dir_fd=fd, dst_dir_fd=fd)
finally:
    discard(stage)
file = None
try:
    file = opened(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL)
    with os.fdopen(file, "w+b", closefd=not posix) as dest, os.fdopen(opened(target), "rb") as source:
        shutil.copyfileobj(source, dest)
        dest.seek(0)
        if digest(dest) != expected:
            raise SystemExit(1)
    def stopped():
        try:
            os.stat(live, dir_fd=fd, follow_symlinks=False)
            return False
        except FileNotFoundError:
            return True
    verified = str(tmp)
    if posix:
        try:
            archive = os.fstat(file)
            for candidate in ("/proc/self/fd/" + str(file), "/dev/fd/" + str(file)):
                try:
                    info = os.stat(candidate)
                except OSError:
                    continue
                if os.path.samestat(archive, info):
                    verified = candidate
                    break
            else:
                # BSD fdescfs can report a device rather than the verified archive.
                if not os.path.samestat(archive, os.lstat(tmp, dir_fd=fd)):
                    fail("fd_mismatch")
                verified = str(directory / tmp)
        except OSError:
            fail("fd_missing")
    # Only the per-node guard and the digest pin live for the whole session.
    os.close(cache_lock)
    sys.argv = [verified, *sys.argv[3:]]
    sys.path.insert(0, sys.argv[0])
    try:
        from zipimport import zipimporter
        if not zipimporter(verified).is_package("hyperade_node_agent"):
            raise ImportError()
        from hyperade_node_agent.__main__ import main
        inspect.signature(main).bind(stop_requested=stopped)
    except (ImportError, SyntaxError, AttributeError, TypeError):
        # Includes ZipImportError. Runtime and node-state failures are not build receipts.
        print("pyz_launch_failed:" + expected, flush=True)
        raise SystemExit(70)
    check_parent()
    main(stop_requested=stopped)
finally:
    if posix and file is not None:
        os.close(file)
    discard(tmp)
    discard(live)
    discard(path("run-" + tag + ".stopping"))
"""


def _load_prebuilt(package):
    def read(folder, name, limit):
        # Directory.open_read pins a single-link regular file without following links.
        with folder.open_read(name) as stream:
            size = os.fstat(stream.fileno()).st_size
            if not 0 < size <= limit:
                raise ValueError
            data = stream.read(size + 1)
            if len(data) != size:
                raise ValueError
            return data

    try:
        with Directory(package) as folder:
            checksum = read(folder, _PYZ_NAME + ".sha256", 66)
            data = read(folder, _PYZ_NAME, _MAX_PYZ_BYTES)
    except (OSError, ValueError):
        raise AdapterError(503, "ssh_builder_unavailable",
                           "Missing or unsafe prebuilt SSH node archive or checksum") from None
    digest = hashlib.sha256(data).hexdigest()
    if (not re.fullmatch(rb"[0-9a-f]{64}(?:\r?\n)?", checksum)
            or not hmac.compare_digest(checksum[:64], digest.encode("ascii"))):
        raise AdapterError(503, "ssh_checksum_mismatch", "Invalid SHA-256 for prebuilt SSH node archive")
    return data, digest


@cache
def _build_source(script):
    spec = importlib.util.spec_from_file_location("build_node_pyz", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_node_pyz_bytes()


def _build():
    # Never look up a builder via the working directory or PATH.
    package = Path(__file__).resolve().parent
    if package.parent.name == "hub-gateway" and package.parents[1].name == "packages":
        script = package.parents[2] / "scripts" / "build_node_pyz.py"
        if script.is_file() and script.resolve() == script:
            return _build_source(script)
    return _load_prebuilt(package)


def _valid_user(value):
    return isinstance(value, str) and not value.startswith("-") and _USER.fullmatch(value)


def _valid_host(value):
    if not isinstance(value, str) or not _HOST.fullmatch(value):
        return False
    # Support user@host but not URI user:password syntax or an option after @.
    user, sep, host = value.rpartition("@")
    return bool(host and not host.startswith("-") and (not sep or _valid_user(user)))


def parse_ssh_config_hosts(path=None) -> list[str]:
    config = Path(path) if path is not None else Path.home() / ".ssh" / "config"
    hosts = {}
    try:
        with config.open(encoding="utf-8-sig", errors="replace") as lines:
            for line in lines:
                match = re.match(r"^\s*Host(?:\s*=\s*|\s+)(.*)", line, re.I)
                if not match:
                    continue  # No Include expansion, Match execution or identity lookup.
                try:
                    aliases = shlex.split(match[1], comments=True)
                except ValueError:
                    continue
                for alias in aliases:
                    if _valid_host(alias):
                        hosts[alias] = None
    except FileNotFoundError:
        pass
    return list(hosts)


def _port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("Invalid port")
    return value


def _spec(value, *, require_name=False, stored=False):
    allowed = _STORED_FIELDS if stored else _INPUT_FIELDS
    if not isinstance(value, dict) or value.keys() - allowed:
        raise ValueError("Invalid SSH settings")
    host = value.get("host")
    if not _valid_host(host):
        raise ValueError("Invalid SSH host")
    result = {"host": host}
    if "port" in value:
        result["port"] = _port(value["port"])
    if "user" in value:
        user = value["user"]
        if not _valid_user(user) or "@" in host:
            raise ValueError("Invalid SSH user")
        result["user"] = user
    if require_name or "name" in value:
        name = value.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 80 or not name.isprintable():
            raise ValueError("Invalid SSH name")
        result["name"] = name
    if "id" in value:
        result["id"] = validate_node_id(value["id"])
    if "registration_id" in value:
        reg = value["registration_id"]
        if not isinstance(reg, str) or not _REG_ID.fullmatch(reg):
            raise ValueError("Invalid SSH registration ID")
        result["registration_id"] = reg
    if "pending_removal" in value:
        if type(value["pending_removal"]) is not bool:
            raise ValueError("Invalid SSH pending removal flag")
        result["pending_removal"] = value["pending_removal"]
    if "pending_cleanup" in value:
        tag = value["pending_cleanup"]
        if not result.get("pending_removal") or tag is not None and (
                not isinstance(tag, str) or not re.fullmatch("[0-9a-f]{32}", tag)):
            raise ValueError("Invalid SSH cleanup marker")
        result["pending_cleanup"] = tag
    if "last_good_pyz_sha256" in value:
        digest = value["last_good_pyz_sha256"]
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError("Invalid SSH archive digest")
        result["last_good_pyz_sha256"] = digest
    return result


def _error(code, status=502, *, diagnostic=None):
    error = AdapterError(status, code, "SSH host operation failed")
    error.diagnostic = diagnostic
    return error


def _ssh_error(stderr, fallback, exit_code=None):
    detail = stderr.lower()
    if any(s in detail for s in (b"host key verification failed", b"host identification has changed",
                                 b"unknown host key", b"strict checking")):
        fallback = "unknown_host_key"
    elif any(s in detail for s in (b"permission denied", b"authentication failed", b"no supported authentication")):
        fallback = "ssh_auth_required"
    error = _error(fallback)
    error.exit_code = exit_code
    error.command_missing = exit_code in (126, 127) or (
        exit_code == 1 and b"python3" in detail and b"not found" in detail)
    # Classify the original bytes, but retain only a sanitized, byte-bounded
    # diagnostic. Neither the exception message nor the API includes stderr.
    safe = _redact(stderr.decode("utf-8", "replace"))
    safe = re.sub(r"(?:[A-Za-z]:|~)?[/\\][^\r\n]*", "[PATH]", safe)
    error.diagnostic = safe.encode("utf-8")[:1024].decode("utf-8", "ignore")
    return error


def _safe_path(path):
    return (isinstance(path, str) and len(path) <= 1024 and re.fullmatch(r"(?:/[A-Za-z0-9_.-]+)+", path)
            and ".." not in path and "." not in path.split("/"))


def _python_command(path, program, *args):
    if program is _VERSION:
        allowed = isinstance(path, str) and (path in _PYTHONS or (
            path.endswith(_HOME_PYTHON) and _safe_path(path.removesuffix(_HOME_PYTHON))))
    else:
        allowed = _safe_path(path)
    if not allowed:
        raise _error("ssh_probe_failed", diagnostic=_PYTHON_PATH)
    return [shlex.quote(path), "-c", shlex.quote(program), *map(shlex.quote, args)]


@dataclass(frozen=True)
class _Interpreter:
    path: str
    fingerprint: str

    def command(self, program, *args):
        # Even a working PATH may change between non-interactive SSH sessions.
        return _python_command(self.path, _PIN + program, self.fingerprint, *args)


class _LaunchFailure(AdapterError):
    def __init__(self, digest):
        super().__init__(502, "ssh_agent_failed", "SSH host operation failed")
        self.digest = digest


@contextmanager
def _deadline(child, seconds):
    # A Windows pipe cannot use select; even a blocked stdin write must be cancellable.
    timer = Timer(seconds, terminate_process, args=(child, 1))
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


@dataclass
class _Agent:
    port: int
    public_key: str
    tag: str
    process: subprocess.Popen
    expires: float | None = None
    digest: str | None = None
    rolled_back: bool = False


@dataclass
class _Link:
    spec: dict
    saved: bool
    stop: Event = field(default_factory=Event)
    ready: Event = field(default_factory=Event)
    error: tuple[str, int] | None = None
    diagnostic: str | None = None
    worker: Thread | None = None
    online_since: float | None = None
    agent: _Agent | None = None
    channel: ExitStack = field(default_factory=ExitStack)
    interpreter: _Interpreter | None = None
    failed_sha: str | None = None
    rollback_attempts: set[str] = field(default_factory=set)
    reused_orphan: bool = False
    removing: bool = False


class SshNodeManager:
    """One cancellable supervisor per entry; no network handshake holds the mesh lock."""

    def __init__(self, hub, *, ssh_bin="ssh", pyz_builder=_build):
        self.hub, self.ssh_bin, self.pyz_builder = hub, ssh_bin, pyz_builder
        self.path = hub.data / "ssh-nodes.json"
        self._links, self._children, self._workers = {}, {}, set()
        self._closed = False
        self._load_error = False
        self._reserved_failed_ids = set()
        self._deferred = []
        self._search_owners = {}

    @property
    def load_error(self):
        return self._load_error or bool(self._deferred)

    def is_blocked(self, node_id):
        return (self._load_error or node_id in self._reserved_failed_ids or node_id in self._links
                or node_id in getattr(self.hub, "_recovering_mesh_ids", ()))

    def snapshot_ids(self):
        """Return (known_ssh_node_ids, registry_unreadable) including entries not yet restored into _links."""
        registrations, error = self.snapshot_registrations()
        return set(registrations), error

    def snapshot_registrations(self):
        registrations, _, error = self.snapshot_ownership()
        return registrations, error

    def _read_registry(self):
        self.path.lstat()
        registry = decode_json(read_private(self.path, max_bytes=1 << 20))
        if (not isinstance(registry, dict) or registry.keys() - {"search_owners"} != {"schema", "nodes"}
                or type(registry["schema"]) is not int or registry["schema"] != 1
                or not isinstance(registry["nodes"], list)):
            raise ValueError("Invalid SSH registry")
        owners = registry.get("search_owners", {})
        if not isinstance(owners, dict) or any(not isinstance(v, str) or not _SHA256.fullmatch(v)
                                               for v in owners.values()):
            raise ValueError("Invalid SSH search ownership")
        return registry["nodes"], owners

    def _search_stamp(self, spec):
        # A private clean-start record belongs to one database and one SSH registration.
        try:
            info = self.hub.store.path.stat()
        except OSError:
            return None
        if not info.st_ino:
            return None
        identity = [info.st_dev, info.st_ino, spec["id"], spec["registration_id"],
                    spec["host"], spec.get("port"), spec.get("user")]
        return hashlib.sha256(encode_json(identity)).hexdigest()

    def _claim_search(self, db, spec, owners):
        node_id, reg = spec["id"], spec["registration_id"]
        if spec.get("pending_removal") or node_id in self.hub._unowned_search_ids:
            return
        stamp = self._search_stamp(spec)
        # Repair a missing stamp from the exact live binding, never a conflicting stamp.
        if stamp and owners.get(node_id, stamp) == stamp and (
                search.owns_ssh(db, node_id, reg, stamp) or search.claim_ssh(db, node_id, reg, stamp)):
            owners[node_id] = stamp
            return
        # Refuse even the first write; only existing rows need durable quarantine.
        self.hub._unowned_search_ids.add(node_id)
        if search.has_index(db, node_id):
            search.quarantine_nodes(db, (node_id,))

    def snapshot_ownership(self):
        """Snapshot SSH generations and independently verified, generation-less search owners."""
        registrations, verified, _, error = self.snapshot_for_recovery()
        return registrations, verified if verified is not None else set(), error

    def snapshot_for_recovery(self, *, registry=None):
        """An active legacy registration can reconnect, but cannot claim old search rows."""
        registrations = {}
        if registry is None:
            registrations.update(dict.fromkeys(self._reserved_failed_ids))
            registrations.update((key, link.spec.get("registration_id")) for key, link in self._links.items())
        candidates, active_legacy = {}, set()
        try:
            nodes, owners = self._read_registry() if registry is None else registry
            invalid = self._load_error
            seen = set()
            for row in nodes:
                try:
                    spec = _spec(row, require_name=True, stored=True)
                    node_id = spec["id"]
                except (KeyError, ValueError, TypeError, AdapterError):
                    invalid = True
                    continue
                if node_id in seen:
                    invalid = True
                seen.add(node_id)
                registrations[node_id] = spec.get("registration_id")
                if node_id not in owners:
                    if spec.get("pending_removal"):
                        continue
                    active_legacy.add(node_id)
                if registrations[node_id] and self.hub.store is not None:
                    stamp = self._search_stamp(spec)
                    if stamp is None and node_id in owners:
                        invalid = True
                    elif stamp and owners.get(node_id, stamp) == stamp:
                        candidates[node_id] = stamp
        except FileNotFoundError:
            # No file is normal for Mesh-only hubs, but is not a verified empty owner list.
            return registrations, None, set(), self._load_error
        except (OSError, KeyError, ValueError, TypeError, AdapterError):
            return registrations, set(), set(), True
        verified = set()
        if not invalid and self.hub.store is not None:
            mesh = {row["id"] for row in self.hub.registry["nodes"]}
            with self.hub.store.transaction() as db:
                # A missing file stamp may match an existing binding but cannot create one on upgrade.
                stamped = (candidates.keys() & owners.keys()) - mesh - {self.hub.local_id}
                search.migrate_ssh_owners(db, ((node, registrations[node], owners[node]) for node in stamped))
                verified = {node for node, stamp in candidates.items()
                            if search.owns_ssh(db, node, registrations[node], stamp)}
        return registrations, verified, active_legacy, invalid

    def __contains__(self, node_id):
        return node_id in self._links

    def generation(self, node_id):
        link = self._links.get(node_id)
        stop = getattr(link, "stop", None)
        if link is None or (stop is not None and stop.is_set()) or link.spec.get("pending_removal"):
            return None
        return link.spec.get("registration_id", "")

    def _live(self, link=None):
        if self.hub.demo_mode:
            raise _error("setup_disabled_in_demo", 409)
        if self._closed or self.hub.closed.is_set() or link and link.stop.is_set():
            raise _error("ssh_stopped", 503)
        if self._load_error:
            raise _error("ssh_registry_unavailable", 503)

    def _check_mesh_recovery(self, node_id):
        if node_id in getattr(self.hub, "_recovering_mesh_ids", ()):
            raise _error("node_id_already_registered", 409)

    def _reserve(self, spec, *, saved):
        node_id = spec["id"]
        self._check_mesh_recovery(node_id)
        if (node_id == self.hub.local_id or node_id in self._links or node_id in self._reserved_failed_ids
                or node_id in self.hub.remote
                or node_id in getattr(self.hub, "_pending_mesh_cleanup", ())
                or any(p["id"] == node_id for p in self.hub.registry["nodes"])
                or self.hub.ephemeral.get(node_id) is not None):
            raise _error("node_id_already_registered", 409)
        link = self._links[node_id] = _Link(spec, saved)
        # Only an explicit new connection while the registry was missing can retire
        # its isolated orphan on removal. Never infer this intent from a restored row.
        link.reused_orphan = (not saved and self.hub._ssh_snapshot_incomplete
                              and node_id in self.hub._unowned_search_ids)
        return link

    def _reserve_restore(self, spec):
        prior = self._reserved_failed_ids
        self._reserved_failed_ids = set()
        try:
            return self._reserve(spec, saved=True)
        finally:
            self._reserved_failed_ids = prior

    def _foreign_owner(self, db, node_id, reg, link):
        owner = search.ssh_owner(db, node_id)
        if not owner or owner[0] != reg:
            return owner
        if link and (owner[1] != self._search_owners.get(node_id) or owner[1] != self._search_stamp(link.spec)):
            return owner

    def _purge_revoked(self, node_id, reg):
        self._check_mesh_recovery(node_id)
        if self.hub.store is None:
            self.hub._scrub_node_memory(node_id)
            return
        link = self._links.get(node_id)
        scrub = False
        try:
            with self.hub.store.transaction() as db:
                other = self._foreign_owner(db, node_id, reg, link)
                guarded = node_id in self.hub._unowned_search_ids
                if link and link.saved and guarded and (not other or link.reused_orphan) and search.has_index(db, node_id):
                    search.quarantine_nodes(db, (node_id,))
                    db.execute("INSERT OR IGNORE INTO ssh_search_retirements(node_id) VALUES (?)", (node_id,))
                if other:
                    # A stale backup can remove its own registration, never node-wide state.
                    if other[0] != reg:
                        tasks.revoke_node(db, node_id, reg, include_legacy=False)
                    return
                scrub = True
                search.purge_nodes(db, {node_id}, reg)
                tasks.revoke_node(db, node_id, reg)
                # A refused first write is guarded only for this registration, not the next one.
                empty_guard = guarded and not search.has_index(db, node_id) and not db.execute(
                    "SELECT 1 FROM search_quarantine WHERE node_id=?", (node_id,)).fetchone()
                if empty_guard:
                    db.execute("DELETE FROM ssh_search_owners WHERE node_id=? AND registration_id=?", (node_id, reg))
                events.purge_node(db, node_id)
                cancelled_room = rooms.revoke_node(db, node_id)
                cancelled_inbox = inbox.cancel_node(db, node_id)
        finally:
            # Never take the EventLog lock under the store lock, including on retry.
            if scrub:
                self.hub._scrub_node_memory(node_id)
        if empty_guard:
            self.hub._unowned_search_ids.discard(node_id)
        inbox_service.discard_decision_handlers(self.hub, cancelled_room)
        self.hub.log.reset(self.hub.store)
        if cancelled_inbox or cancelled_room:
            inbox_service.broadcast_inbox_updated(self.hub)

    def restore(self):
        with self.hub.lock, self.hub.ephemeral.cv:
            if self._closed or self.hub.closed.is_set() or self.hub.demo_mode or self._links:
                return
            self._load_error = False
            self._deferred.clear()
            backfilled = False
            seen_ids = set()
            try:
                nodes, self._search_owners = self._read_registry()
                for row in nodes:
                    if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
                        seen_ids.add(row["id"])
                if self.hub._ssh_snapshot_incomplete:
                    # The first read may have failed before restore. Recheck this exact snapshot
                    # before reserving IDs, claiming fresh indexes or processing pending removals.
                    snapshot = self.snapshot_for_recovery(registry=(nodes, self._search_owners))
                    if snapshot[-1]:
                        raise ValueError("Incomplete SSH registry")
                    self.hub._load_mesh_generations(ssh_snapshot=snapshot)
                for row in nodes:
                    spec = _spec(row, require_name=True, stored=True)
                    if spec["id"] in getattr(self.hub, "_recovering_mesh_ids", ()):
                        # Keep the private row, but never bind, launch or purge this ID during recovery.
                        self._deferred.append(row)
                        continue
                    if "registration_id" not in spec:
                        spec["registration_id"] = secrets.token_hex(16)
                        backfilled = True
                    self._reserve_restore(spec)
            except FileNotFoundError:
                self._reserved_failed_ids.clear()
                self._search_owners.clear()
                return
            except (OSError, KeyError, ValueError, TypeError, AdapterError, sqlite3.Error):
                # A damaged/private registry must not prevent local Hub startup or free its IDs for reuse.
                self._reserved_failed_ids.update(seen_ids | set(self._links))
                self._links.clear()
                self._load_error = True
                return
            active = [link for link in self._links.values() if not link.spec.get("pending_removal")]
            store = self.hub.store if active else None
            try:
                # Publish the whole registry before committing any new reservation. A failed
                # write rolls back the batch; a file-only clean claim can be retried on boot.
                with store.transaction() if store is not None else nullcontext() as db:
                    owners = self._search_owners.copy()
                    if db is not None:
                        for link in active:
                            self._claim_search(db, link.spec, owners)
                    if backfilled or owners != self._search_owners:
                        self._save(owners=owners)
                    if db is not None:
                        for link in active:
                            node_id, reg = link.spec["id"], link.spec["registration_id"]
                            if search.ssh_revoked(db, node_id, reg) or self._foreign_owner(db, node_id, reg, link):
                                link.stop.set()  # Removable, but never launch it or bind legacy tasks.
                            else:
                                tasks.bind_node_generation(db, node_id, reg)
            except (OSError, AdapterError, sqlite3.Error):
                self._reserved_failed_ids.update(seen_ids | set(self._links))
                self._links.clear()
                self._load_error = True
                return
            self._reserved_failed_ids.clear()
            for node_id, link in list(self._links.items()):
                if "pending_cleanup" in link.spec:
                    link.stop.set()  # Wait for explicit retry, never launch or silently forget it.
                elif link.spec.get("pending_removal"):
                    try:
                        self._purge_revoked(node_id, link.spec.get("registration_id", ""))
                        self._save(removing=link)
                        link.saved = False
                        del self._links[node_id]
                    except (sqlite3.Error, OSError, AdapterError):
                        pass  # Keep reserved until remove() succeeds.
                elif not link.stop.is_set():
                    self._start(link)

    def _save(self, *, adding=None, removing=None, owners=None):
        nodes = self._deferred + [link.spec for link in self._links.values()
                                  if link is not removing and (link.saved or link is adding)]
        source = self._search_owners if owners is None else owners
        owners = {row["id"]: source[row["id"]] for row in nodes if row["id"] in source}
        # Restore already holds the store transaction; only a new connection needs one here.
        store = self.hub.store if adding is not None and not adding.saved else None
        with store.transaction() if store is not None else nullcontext() as db:
            if db is not None:
                self._claim_search(db, adding.spec, owners)
            registry = {"schema": 1, "nodes": nodes}
            if owners:
                registry["search_owners"] = owners
            data = encode_json(registry)
            if len(data) > 1 << 20:
                raise _error("ssh_registry_full", 409)
            write_private(self.path, data)
        self._search_owners = owners

    def rows(self):
        # Do not expose SSH aliases or login names through general mesh state.
        with self.hub.lock:
            return [{"id": key, "name": link.spec["name"], "transport": "ssh"}
                    for key, link in self._links.items() if link.saved and not link.spec.get("pending_removal")]

    def _describe(self, link):
        client = self.hub.remote.get(link.spec["id"])
        row = dict(link.spec, transport="ssh", online=bool(client and client.connected),
                   error=link.error[0] if link.error else None)
        row.pop("last_good_pyz_sha256", None)
        row.pop("pending_cleanup", None)
        if client and link.agent and link.agent.rolled_back:
            row["warning"] = "pyz_rolled_back"
        return row

    def _argv(self, spec, options, accept):
        if type(accept) is not bool:
            raise ValueError("Expected a boolean host key decision")
        exe = self.ssh_bin
        if exe == "ssh":
            exe = find_cli("ssh", windows_suffixes=(".exe",))
            if not exe:
                raise _error("ssh_unavailable", 503)
        argv = list(exe) if isinstance(exe, (list, tuple)) else [os.fspath(exe)]
        argv.extend(("-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                     "-o", "StrictHostKeyChecking=" + ("accept-new" if accept else "yes"),
                     "-T", "-o", "ControlPath=none", "-o", "ForwardAgent=no", "-o", "PermitLocalCommand=no",
                     *options))
        if "port" in spec:
            argv.extend(("-p", str(spec["port"])))
        if "user" in spec:
            argv.extend(("-l", spec["user"]))
        return [*argv, "--", spec["host"]]

    @contextmanager
    def _child(self, spec, command=(), *, link=None, options=(), accept=False, capture=False):
        if command:
            options = (*options, "-o", "ClearAllForwardings=yes")
        argv = self._argv(spec, options, accept)
        with self.hub.lock:
            self._live(link)
        try:
            # The shared launcher assigns suspended children to _winjob on Windows
            # and creates an owned process group on POSIX (spawn outside hub.lock).
            child = start_process_group(
                subprocess.Popen, [*argv, *command], hide_window=True,
                stdin=subprocess.PIPE if command or capture else subprocess.DEVNULL,
                stdout=subprocess.PIPE if command or capture else subprocess.DEVNULL,
                stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
                env={k: v for k, v in os.environ.items() if not k.upper().startswith("HYPERADE_")})
        except OSError:
            raise _error("ssh_unavailable", 503) from None
        try:
            with self.hub.lock:
                self._live(link)
                self._children[child] = link
        except BaseException:
            terminate_process(child, 1)
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()
            raise
        try:
            yield child
        finally:
            terminate_process(child, 1)
            with self.hub.lock:
                self._children.pop(child, None)
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()

    def _run(self, spec, program, *args, link=None, accept=False, data=None, error="ssh_bootstrap_failed",
             cache_error=None, interpreter=None):
        if program is _VERSION:
            command = _python_command(args[0], _VERSION)
        elif program is _HOME:
            command = _HOME
        elif program:
            python = interpreter or (link and link.interpreter) or self._find_python(spec, link=link)[0]
            if program is _CLEANUP:
                args = ("--watch-parent",)
            command = python.command(program, *args)
        else:
            command = ()
        options = () if program else ("-G", *_TUNNEL)
        with self._child(spec, command, link=link, options=options, accept=accept, capture=True) as child:
            def read(pipe):
                limit = 8192 if program else 65536
                result = pipe.read(limit + 1)
                if len(result) > limit:
                    terminate_process(child, 1)
                    raise _error(error)
                return result

            try:
                with _deadline(child, 60 if data else 15), ThreadPoolExecutor(max_workers=2) as readers:
                    stdout = readers.submit(read, child.stdout)
                    stderr = readers.submit(read, child.stderr)
                    broken_pipe = False
                    if program is not _CLEANUP:
                        try:
                            with child.stdin:
                                if data:
                                    child.stdin.write(data)
                        except OSError as exc:
                            # Early exit can report EINVAL on Windows, including on close.
                            if not (isinstance(exc, BrokenPipeError) or os.name == "nt" and exc.errno == errno.EINVAL):
                                raise
                            broken_pipe = True
                    code = child.wait()
                    diagnostic = stderr.result()
                    if code:
                        failure = _ssh_error(diagnostic, error, code)
                        if code == 1 and isinstance(program, str) and program.startswith(_CACHE):
                            reason = stdout.result().rstrip(b"\r\n")
                            hint = _BOOTSTRAP_HINTS.get(reason)
                            if hint:
                                failure.diagnostic = hint
                                if reason in (b"hyperade:cache_access", b"hyperade:cache_unsafe"):
                                    failure.code = cache_error or error
                        raise failure
                    if broken_pipe:
                        raise _error(error)
                    output = stdout.result()
                    return output if program is _HOME else output.strip()
            except OSError:
                raise _error(error) from None

    def _find_python(self, spec, *, link=None, accept=False):
        old = False
        diagnostic = None
        for path in _PYTHONS:
            if path is None:
                raw = self._run(spec, _HOME, link=link, error="ssh_probe_failed")
                if not raw.isascii() or not _safe_path(home := raw.decode("ascii")):
                    diagnostic = diagnostic or _HOME_PATH
                    continue
                path = home + _HOME_PYTHON
            try:
                raw = self._run(spec, _VERSION, path, link=link, accept=accept if path == "python3" else False,
                                error="ssh_probe_failed")
            except AdapterError as exc:
                if exc.code == "ssh_probe_failed" and getattr(exc, "command_missing", False):
                    continue  # Command unavailable, not an SSH, host-key or authentication failure.
                raise
            match = re.fullmatch(rb"\(([0-9]{1,3}), *([0-9]{1,3})\)\r?\n([^\r\n]+)\r?\n([0-9a-f]{64})", raw)
            if not match:
                continue
            version = int(match[1]), int(match[2])
            if version < (3, 10):
                old = True
                continue
            if not match[3].isascii() or not _safe_path(executable := match[3].decode("ascii")):
                diagnostic = _PYTHON_PATH
                continue
            fingerprint = hashlib.sha256(match[3]).hexdigest()
            if fingerprint == match[4].decode("ascii"):
                return _Interpreter(executable, fingerprint), version
        if old:
            raise _error("remote_python_too_old", 400, diagnostic=diagnostic)
        raise _error("ssh_probe_failed", diagnostic=diagnostic)

    def probe(self, spec, accept_new_host_key=False, *, _link=None):
        python, version = self._find_python(_spec(spec, stored=_link is not None),
                                            link=_link, accept=accept_new_host_key)
        if _link is not None:
            _link.interpreter = python
        return {"ok": True, "python_version": list(version)}

    def _check_forwarding(self, link):
        # ClearAllForwardings would also erase our own -L, and a same-UID writer
        # to ssh_config already controls ProxyCommand. Check the effective config
        # before upload/launch and again immediately prior to opening -L.
        config = self._run(link.spec, None, link=link, error="ssh_config_failed")
        if re.search(rb"(?im)^\s*(?:local|remote|dynamic)forward\b", config):
            raise _error("ssh_extra_forwarding", 400)

    def ensure_remote_pyz(self, spec, pyz_bytes, sha256_hex, *, _link=None, _tag=None):
        spec = _spec(spec, stored=_link is not None)
        if hashlib.sha256(pyz_bytes).hexdigest() != sha256_hex:
            raise _error("ssh_checksum_mismatch")
        python = _link.interpreter if _link else self._find_python(spec)[0]
        expected = sha256_hex.encode("ascii")
        args = (sha256_hex,) if _tag is None else (sha256_hex, _tag)
        if self._run(spec, _CHECK, *args, link=_link, interpreter=python) != expected:
            if self._run(spec, _UPLOAD, *args, link=_link, interpreter=python, data=pyz_bytes,
                         error="ssh_checksum_mismatch", cache_error="ssh_bootstrap_failed") != expected:
                raise _error("ssh_checksum_mismatch")
        return f"~/.cache/hyperade/agent/{sha256_hex}.pyz"

    @staticmethod
    def _bound(agent):
        with _deadline(agent, 20):
            line = agent.stdout.readline(4097)
            if hint := _BOOTSTRAP_HINTS.get(line.rstrip(b"\r\n")):
                raise _error("ssh_agent_failed", diagnostic=hint)
            failure = re.fullmatch(rb"pyz_launch_failed:([0-9a-f]{64})\r?\n", line)
            if failure:
                try:
                    if agent.wait(timeout=2) == 70:
                        raise _LaunchFailure(failure[1].decode("ascii"))
                except subprocess.TimeoutExpired:
                    pass
                raise _error("ssh_agent_failed")
        if not line.endswith(b"\n"):
            raise _error("ssh_agent_failed")
        info = decode_json(line, max_bytes=4096)
        if not isinstance(info, dict) or info.get("host") != _LOOPBACK:
            raise _error("ssh_agent_failed")
        return (_port(info["port"]), validate_node_id(info["node_id"]),
                format_public_key(parse_public_key(info["public_key"])))

    def _retire(self, link):
        # Never signal a PID obtained from the network. Only the matching
        # instance observes this marker, and the helper waits for its lock.
        link.channel.close()
        if link.agent:
            self._run(link.spec, _STOP, link.agent.tag, link.spec["id"], link=link, error="ssh_agent_busy")
            link.agent = None

    @contextmanager
    def _reservation(self, link):
        tag = secrets.token_hex(16)
        try:
            yield tag
        finally:
            # Cancellation between SSH calls has no running launcher to see EOF.
            # If the Hub or transport is gone, the short lease expires instead.
            if link.stop.is_set() and not link.agent:
                with suppress(AdapterError, OSError):
                    self._run(link.spec, _UNSTAGE, tag, interpreter=link.interpreter)

    def _serve(self, link, accept):
        spec = link.spec
        # Consume the previous strike. Any intervening outcome other than a
        # confirmed failure of this same build breaks the consecutive streak.
        previous, link.failed_sha = link.failed_sha, None
        if link.agent:
            self._check_forwarding(link)
            if link.agent.expires is None or monotonic() < link.agent.expires:
                try:
                    return self._forward(link)
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, http.client.HTTPException, AdapterError):
                    if link.stop.is_set():
                        raise
                    if link.agent.expires is None and link.agent.process.poll() is not None:
                        link.agent.expires = monotonic() + _GRACE
                        link.channel.close()
                    if link.agent.expires is None:
                        raise
                    if monotonic() < link.agent.expires:
                        state = self._run(link.spec, _AGENT_ALIVE, link.agent.tag, link.spec["id"],
                                          link=link, error="ssh_agent_busy")
                        if state != b"dead":
                            raise
                        link.channel.close()
                        link.agent = None
            if link.agent:
                self._retire(link)

        self.probe(spec, accept, _link=link)
        # Even the first upload must match a known host key, as must every retry.
        self._check_forwarding(link)
        data, digest = self.pyz_builder()
        try:
            with self._reservation(link) as tag:
                self.ensure_remote_pyz(spec, data, digest, _link=link, _tag=tag)
                self._launch(link, digest, tag=tag)
        except _LaunchFailure as exc:
            self._live(link)
            if exc.digest != digest:
                raise
            link.failed_sha = digest
            good = spec.get("last_good_pyz_sha256")
            if previous != digest or not good or good == digest or digest in link.rollback_attempts:
                raise
            link.failed_sha = None
            with self._reservation(link) as tag:
                if self._run(spec, _COMPATIBLE, good, tag, link=link) != good.encode("ascii"):
                    raise _error("ssh_checksum_mismatch")
                self._live(link)
                link.rollback_attempts.add(digest)
                self._launch(link, good, tag=tag, rolled_back=True)
        self._check_forwarding(link)
        self._forward(link)

    def _launch(self, link, digest, *, tag, rolled_back=False):
        spec = link.spec
        hub_key = format_public_key(self.hub.public)
        command = link.interpreter.command(
            _LAUNCH, digest, tag, "--host", _LOOPBACK, "--port", "0", "--parent-stdin",
            "--parent-stdin-grace", str(_GRACE), "--ephemeral-peer", hub_key, "--node-id", spec["id"])
        try:
            process = link.channel.enter_context(self._child(spec, command, link=link, options=_ALIVE))
            port, remote_id, key = self._bound(process)
            if remote_id != spec["id"] or key == hub_key:
                raise _error("ssh_agent_failed")
            link.agent = _Agent(port, key, tag, process, digest=digest, rolled_back=rolled_back)
        except BaseException as exc:
            link.channel.close()
            if not link.stop.is_set():
                try:
                    self._run(spec, _STOP, tag, spec["id"], link=link, error="ssh_agent_busy")
                except (AdapterError, OSError, http.client.HTTPException):
                    if isinstance(exc, _LaunchFailure):
                        raise  # Never fall back if retirement or SSH verification failed.
            raise

    def _forward(self, link):
        spec, agent = link.spec, link.agent
        with socket.socket() as sock:
            sock.bind((_LOOPBACK, 0))
            port = sock.getsockname()[1]
        forward = (*_TUNNEL, "-L", f"{_LOOPBACK}:{port}:{_LOOPBACK}:{agent.port}")
        with self._child(spec, link=link, options=forward) as tunnel:
            peer = dict(id=spec["id"], name=spec["name"], transport="ssh", tailscale_ip=_LOOPBACK,
                        port=port, public_key=agent.public_key, adapters=ADAPTER_IDS,
                        registration_id=spec.get("registration_id", ""))
            client = RemoteNode(peer, self.hub._self(pairing=True)["id"], self.hub.seed,
                                on_connection_change=self.hub._remote_connection_changed)
            try:
                self._monitor(link, client, tunnel)
            finally:
                with self.hub.lock:
                    if self.hub.remote.get(spec["id"]) is client:
                        del self.hub.remote[spec["id"]]
                        self.hub._mesh_changed()
                client.close()
                if hasattr(client, "pump"):
                    client.pump.join(timeout=2)

    def _authenticate(self, link, client, tunnel):
        # One absolute deadline across connect, pinned handshake and signed
        # status, including a peer that keeps sending partial HTTP responses.
        deadline = monotonic() + 12
        if link.agent.expires is not None:
            deadline = min(deadline, link.agent.expires)
        timeout = client.timeout
        timer = Timer(max(0, deadline - monotonic()), client.close)
        timer.daemon = True
        timer.start()
        try:
            while True:
                self._live(link)
                remaining = deadline - monotonic()
                if remaining <= 0 or tunnel.poll() is not None or client.stopped.is_set():
                    raise _error("ssh_forward_failed")
                client.timeout = min(timeout, remaining)
                try:
                    client.refresh_adapters()
                    break
                except (ConnectionRefusedError, TimeoutError):
                    link.stop.wait(min(.1, remaining))
        finally:
            timer.cancel()
            client.timeout = timeout
            client.close_idle()
        if monotonic() >= deadline or client.stopped.is_set() or tunnel.poll() is not None:
            raise _error("ssh_forward_failed")

    def _monitor(self, link, client, tunnel):
        node_id = link.spec["id"]
        reg = link.spec.get("registration_id", "")
        self._authenticate(link, client, tunnel)
        replay = {"due": None, "deadline": None}
        with self.hub.lock:
            self._live(link)
            if link.spec.get("pending_removal") or self._links.get(node_id) is not link:
                raise _error("ssh_stopped", 503)
            pending = ()
            if self.hub.store is not None:
                with self.hub.store.transaction() as db:
                    pending = tasks.pending(db, node_id, node_generation=reg)
            # refresh_adapters completed a pinned Mesh handshake and verified
            # the peer ID and key in the authenticated status snapshot.
            good = link.spec.get("last_good_pyz_sha256")
            digest = link.agent.digest
            if not digest or not _SHA256.fullmatch(digest):
                raise _error("ssh_checksum_mismatch")
            if not link.saved or digest != good:
                link.spec["last_good_pyz_sha256"] = digest
                try:
                    self._save(adding=link)
                except BaseException:
                    if good is None:
                        link.spec.pop("last_good_pyz_sha256")
                    else:
                        link.spec["last_good_pyz_sha256"] = good
                    raise
                link.saved = True
            self.hub.remote[node_id] = client
            if pending:
                now = monotonic()
                replay["due"], replay["deadline"] = now + 0.12, now + 0.5

                def source(since):
                    with ExitStack() as stack:
                        stream = client.events(since)
                        if hasattr(stream, "close"):
                            stack.callback(stream.close)
                        for event in stream:
                            if replay["due"] is not None:
                                replay["due"] = min(replay["deadline"], monotonic() + 0.05)
                            yield event
            else:
                source = client.events
            client.pump = Thread(target=self.hub._pump, args=(node_id, source, client), daemon=True)
            client.pump.start()
            link.error = None
            link.diagnostic = None
            link.online_since = monotonic()
            link.ready.set()
            self.hub._mesh_changed()
        last_online = monotonic()
        while True:
            wait_s = .25
            if pending:
                now = monotonic()
                if now >= replay["due"] or now >= replay["deadline"]:
                    queued, pending = pending, ()
                    replay["due"] = None
                    with self.hub.lock:
                        if not link.spec.get("pending_removal") and self._links.get(node_id) is link:
                            self.hub._start_reconciliation(queued)
                else:
                    wait_s = min(.25, max(.01, replay["due"] - now))
            if link.stop.wait(wait_s):
                break
            if client.connected:
                last_online = monotonic()
                if link.agent.expires is not None:
                    link.agent.expires = last_online + _GRACE
            lost_parent = link.agent.expires is None and link.agent.process.poll() is not None
            if lost_parent or tunnel.poll() is not None or monotonic() - last_online > 45:
                raise _error("ssh_disconnected")

    def _supervise(self, link, accept):
        attempt = 0
        try:
            while not link.stop.is_set():
                link.online_since = None
                try:
                    self._serve(link, accept)
                    return
                except AdapterError as exc:
                    error = (exc.code, exc.status)
                    diagnostic = getattr(exc, "diagnostic", None)
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, http.client.HTTPException):
                    error = ("ssh_connect_failed", 502)
                    diagnostic = None
                # A failed -L alone should not close a healthy agent's stdin.
                if link.agent and link.agent.expires is None and link.agent.process.poll() is not None:
                    link.agent.expires = monotonic() + _GRACE
                    link.channel.close()
                failed_initial = False
                with self.hub.lock:
                    if link.stop.is_set():
                        return
                    link.error = error
                    link.diagnostic = diagnostic
                    if not link.saved:
                        failed_initial = True
                    else:
                        link.ready.set()
                if failed_initial:
                    if link.agent:
                        try:
                            self._retire(link)
                        except (AdapterError, OSError, http.client.HTTPException):
                            pass
                    return
                accept = False
                if link.online_since is not None and monotonic() - link.online_since > _BACKOFF[-1]:
                    attempt = 0
                if link.stop.wait(_BACKOFF[attempt]):
                    return
                attempt = min(attempt + 1, len(_BACKOFF) - 1)
        finally:
            link.channel.close()
            with self.hub.lock:
                node_id = link.spec["id"]
                if not link.saved and not link.spec.get("pending_removal") and self._links.get(node_id) is link:
                    del self._links[node_id]
                self._workers.discard(current_thread())
                link.ready.set()

    def _start(self, link, accept=False):
        link.worker = Thread(target=self._supervise, args=(link, accept), daemon=True)
        link.worker.start()
        self._workers.add(link.worker)

    def _result(self, link):
        link.ready.wait()
        with self.hub.lock:
            self._live(link)
            if link.error or not link.saved:
                raise _error(*(link.error or ("ssh_connect_failed", 502)), diagnostic=link.diagnostic)
            return self._describe(link)

    def connect(self, spec, accept_new_host_key=False):
        spec = _spec(spec, require_name=True)
        spec.setdefault("id", "ssh-" + secrets.token_hex(8))
        spec["registration_id"] = secrets.token_hex(16)
        if type(accept_new_host_key) is not bool:
            raise ValueError("Expected a boolean host key decision")
        with self.hub.lock, self.hub.ephemeral.cv:
            self._live()
            link = self._reserve(spec, saved=False)
            self._start(link, accept_new_host_key)
        return self._result(link)

    def _get(self, node_id):
        self._live()
        node_id = validate_node_id(node_id)
        self._check_mesh_recovery(node_id)
        link = self._links.get(node_id)
        if link is None:
            raise _error("not_found", 404)
        return link

    def _cancel(self, link):
        link.stop.set()
        client = self.hub.remote.pop(link.spec["id"], None)
        if client:
            client.close()
        return [child for child, owner in self._children.items() if owner is link]

    @staticmethod
    def _terminate(children, *, deadline=None):
        for child in children:
            wait = 1 if deadline is None else min(1, max(0.05, deadline - monotonic()))
            terminate_process(child, wait)

    def reconnect(self, node_id):
        with self.hub.lock:
            old = self._get(node_id)
            if not old.saved or old.stop.is_set() or old.spec.get("pending_removal"):
                raise _error("ssh_connecting", 409)
            children = self._cancel(old)
        self._terminate(children)
        if old.worker is not None:
            old.worker.join()
        with self.hub.lock:
            if self._get(node_id) is not old or old.spec.get("pending_removal") or not old.saved:
                raise _error("ssh_stopped", 409)
            if old.agent and old.agent.expires is None:
                old.agent.expires = monotonic() + _GRACE
            link = self._links[node_id] = _Link(
                old.spec, True, agent=old.agent, interpreter=old.interpreter,
                failed_sha=old.failed_sha, rollback_attempts=old.rollback_attempts, reused_orphan=old.reused_orphan)
            self._start(link)
        return self._result(link)

    def remove(self, node_id, cleanup_remote=False):
        if type(cleanup_remote) is not bool:
            raise ValueError("Expected a boolean cleanup decision")
        with self.hub.lock:
            link = self._get(node_id)
            if link.removing:
                raise _error("ssh_removing", 409)
            children = self._cancel(link)
            link.removing = True
            link.spec["pending_removal"] = True
            if cleanup_remote:
                link.spec.setdefault("pending_cleanup", link.agent.tag if link.agent else None)
        try:
            self._terminate(children)
            if link.worker is not None:
                link.worker.join()
            with self.hub.lock:
                if self._get(node_id) is not link:
                    raise _error("ssh_stopped", 409)
                # The supervisor may have finished binding while it was being cancelled.
                tag = link.agent.tag if link.agent else link.spec.get("pending_cleanup")
                if cleanup_remote:
                    link.spec["pending_cleanup"] = tag
                was_saved = link.saved
                if was_saved:
                    self._save()

            # No SSH operation holds the mesh lock. Keep the registration and
            # its search owner intact until the requested remote work succeeds.
            stop_error = None
            if tag:
                try:
                    self._run(link.spec, _STOP, tag, node_id, interpreter=link.interpreter, error="ssh_agent_busy")
                    link.agent = None
                except AdapterError as exc:
                    if cleanup_remote:
                        raise
                    stop_error = exc  # A local-only removal is still possible offline.
            if cleanup_remote:
                self._run(link.spec, _CLEANUP, interpreter=link.interpreter, error="ssh_cleanup_failed")

            with self.hub.lock:
                if self._get(node_id) is not link:
                    raise _error("ssh_stopped", 409)
                if "pending_cleanup" in link.spec:
                    del link.spec["pending_cleanup"]
                    if was_saved:
                        self._save()  # From here a restart can finish local revocation alone.
                self._purge_revoked(node_id, link.spec.get("registration_id", ""))
                if was_saved:
                    self._save(removing=link)
                    link.saved = False
                del self._links[node_id]
                if was_saved:
                    self.hub._mesh_changed()
            if stop_error:
                raise stop_error
            return {"removed": True, "node_id": node_id, "cleanup_remote": cleanup_remote}
        finally:
            with self.hub.lock:
                link.removing = False

    def pause(self, *, demo=False, deadline=None):
        acquired = (self.hub.lock.acquire() if deadline is None
                    else self.hub.lock.acquire(timeout=max(0.0, deadline - monotonic())))
        if acquired:
            try:
                if demo and not self.hub.demo_mode:
                    return
                for link in list(self._links.values()):
                    self._cancel(link)
                self._links.clear()
                children = tuple(self._children)
            finally:
                self.hub.lock.release()
        else:
            if demo and not self.hub.demo_mode:
                return
            with suppress(RuntimeError):
                for link in list(self._links.values()):
                    with suppress(BaseException):
                        link.stop.set()
            children = ()
            with suppress(RuntimeError):
                children = tuple(list(self._children))
        self._terminate(children, deadline=deadline)

    def close(self, *, deadline=None):
        self._closed = True
        acquired = (self.hub.lock.acquire() if deadline is None
                    else self.hub.lock.acquire(timeout=max(0.0, deadline - monotonic())))
        if acquired:
            try:
                workers = tuple(self._workers)
            finally:
                self.hub.lock.release()
        else:
            workers = ()
            with suppress(RuntimeError):
                workers = tuple(list(self._workers))
        self.pause(deadline=deadline)
        for worker in workers:
            if deadline is None:
                worker.join()
            else:
                worker.join(timeout=max(0.0, deadline - monotonic()))

    def route(self, method, path, query, payload):
        self._live()
        node = _RESOURCE.fullmatch(path)
        if (not node or node[1] not in self) and path not in (SSH_ROOT, SSH_ROOT + "/config-hosts", SSH_ROOT + "/probe"):
            return reply({"error": "not_found"}, 404)
        if method == "DELETE" and node and not node[2] and node[1] in self:
            if query not in ("", "cleanup_remote=0", "cleanup_remote=1"):
                raise ValueError("Invalid cleanup request")
            return reply(self.remove(node[1], cleanup_remote=query == "cleanup_remote=1"))
        if query:
            raise ValueError("Unexpected SSH query")
        if method == "GET":
            if path == SSH_ROOT:
                with self.hub.lock:
                    return reply({"nodes": [self._describe(link) for link in self._links.values()]})
            if path == SSH_ROOT + "/config-hosts":
                return reply({"hosts": parse_ssh_config_hosts()})
        if method == "POST":
            if path in (SSH_ROOT, SSH_ROOT + "/probe"):
                accept = payload.pop("accept_new_host_key", False)
                if path == SSH_ROOT:
                    return reply(self.connect(payload, accept), 201)
                return reply(self.probe(payload, accept))
            if node and node[2]:
                if payload:
                    raise ValueError("Unexpected reconnect payload")
                return reply(self.reconnect(node[1]))
        return reply({"error": "method_not_allowed"}, 405)
