"""Bounded Git CLI for the fixed worktree operations. No shell or raw API arguments."""

import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from threading import Thread
from time import monotonic

_LIMIT = 4 << 20
_FILTER = r"filter\..*\.(?:clean|smudge|process|required)"
_FILTER_QUERY = r"^filter\..*\.(clean|smudge|process|required)$"
_BAD = re.compile(r'[<>:"|?*\x00-\x1f\x7f-\x9f\ud800-\udfff]')
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$", re.I)
_DENIED_NAMES = {".ssh", ".git", ".gitconfig", ".gitmodules", ".gnupg", ".aws", ".config",
                 ".codex", ".claude", ".claude.json", ".gemini", ".agents", ".hyperade-private",
                 ".scratch", "receipts", "nodes.json", "notify.json", "peers.json", "workspaces.json", "setup.json"}
_DENIED_ENV = ("GIT_", "LD_PRELOAD", "DYLD_")


class GitOpError(RuntimeError):
    def __init__(self, status, code, message, *, returncode=None, **details):
        super().__init__(message)
        self.status, self.code, self.returncode, self.details = status, code, returncode, details


def forbidden():
    return GitOpError(403, "forbidden", "Worktree or path is not allowed")


def invalid(message):
    return GitOpError(400, "invalid_request", message)


def display(raw):
    return os.fsdecode(raw).encode("utf-8", "replace").decode("utf-8")


def _plain(name):
    return (name not in ("", ".", "..") and name == name.rstrip(" .") and not _BAD.search(name)
            and not _DEVICE.fullmatch(name.split(".", 1)[0].rstrip()))


def _private(name):
    return (name in _DENIED_NAMES or ".sqlite" in name or "~" in name  # no Windows short-name aliases
            or name.endswith((".key", ".pem", ".pfx", ".token", ".db", ".db-wal", ".db-shm", ".lock"))
            or name.startswith((".claude.json", "id_rsa", "id_ed25519", ".token-")))


def sensitive_segment(name):
    name = name.casefold().rstrip(" .")
    return _private(name) or name.startswith(".env") or name == "node_modules"


def relative(value, *, allow_env=False):
    parts = value.replace("\\", "/").split("/")
    if ".." in value or any(not _plain(part) or _private(part.casefold()) for part in parts):
        raise forbidden()
    for index, part in enumerate(parts):
        if part.casefold().startswith(".env") and not (allow_env and index == len(parts) - 1):
            raise forbidden()
    return parts


def plain_stat(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise forbidden()
    return info


def directory(path, *, create=False, metadata=False):
    path = Path(path)
    if not path.is_absolute() or any(not _plain(p) for p in path.parts[1:]):
        raise forbidden()
    for parent in (*reversed(path.parents), path):
        if parent != Path(path.anchor):
            name = parent.name.casefold()
            if (_private(name) and not (metadata and name == ".git")) or name.startswith(".env"):
                raise forbidden()
        try:
            info = plain_stat(parent)
        except FileNotFoundError:
            if not create:
                raise
            try:
                parent.mkdir(mode=0o700)
            except FileExistsError:
                pass
            info = plain_stat(parent)
        if not stat.S_ISDIR(info.st_mode):
            raise forbidden()
    return path.resolve(strict=True)


def _git_env():
    env = {key: val for key, val in os.environ.items() if not key.upper().startswith(_DENIED_ENV)}
    return dict(env, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", GIT_CONFIG_NOSYSTEM="1",
                GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", LC_ALL="C")


class Git:
    def __init__(self, root, timeout=15, *, parent=None):
        if not math.isfinite(timeout) or timeout <= 0:
            raise invalid("Invalid Git timeout")
        self.deadline = parent.deadline if parent else monotonic() + timeout
        self.root = directory(root)
        exe = shutil.which("git.exe" if os.name == "nt" else "git") if parent is None else parent.command[0]
        if not exe:
            raise GitOpError(503, "git_unavailable", "Git is not available")
        exe = Path(exe).resolve(strict=True)
        if exe.is_relative_to(self.root):
            raise forbidden()
        self.env = dict(_git_env(), GIT_CEILING_DIRECTORIES=str(self.root.parent))
        # The hook path is fixed to the platform's null device, never a caller-controlled value.
        self.command = [str(exe), "--no-pager", "--literal-pathspecs", "--no-replace-objects",
                        "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
                        "-c", "core.attributesFile=" + os.devnull,
                        "-c", "core.untrackedCache=false", "-c", "core.autocrlf=false", "-c", "core.eol=lf",
                        "-c", "submodule.recurse=false", "-c", "protocol.allow=never",
                        "-c", "gc.auto=0", "-c", "maintenance.auto=false"]
        marker = plain_stat(self.root / ".git")
        if not (stat.S_ISDIR(marker.st_mode) or stat.S_ISREG(marker.st_mode) and marker.st_nlink == 1):
            raise forbidden()
        if not os.path.samefile(self.root, self.git_path("--show-toplevel")):
            raise invalid("Expected a Git workspace root")
        self.git_dir = directory(self.git_path("--absolute-git-dir"), metadata=True)
        self.common = directory(self.git_path("--git-common-dir"), metadata=True)
        _, keys = self._run("config", "--null", "--name-only", "--get-regexp", _FILTER_QUERY, codes=(0, 1))
        self.filter_options = []
        for raw in sorted(set(keys.split(b"\0")) - {b""}):
            key = os.fsdecode(raw)
            if not re.fullmatch(_FILTER, key) or not re.fullmatch(r"[A-Za-z0-9_./ -]+", key):
                raise forbidden()
            self.filter_options += ["-c", key + ("=false" if key.endswith(".required") else "=")]
        self.command += self.filter_options

    def remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise GitOpError(504, "git_timeout", "Git operation timed out")
        return remaining

    def git_path(self, option):
        return Path(os.fsdecode(self._run("rev-parse", "--path-format=absolute", option)[1].removesuffix(b"\n")))

    def _run(self, *args, codes=(0,)):
        # No public raw Git invocation. Only the local, read-only config query is accepted.
        if (args[0] not in {"rev-parse", "config", "worktree", "status", "diff", "ls-files", "rev-list", "branch", "symbolic-ref"}
                or args[0] == "diff" and args[:2] != ("diff", "--cached")
                or args[0] == "config" and args != ("config", "--null", "--name-only", "--get-regexp", _FILTER_QUERY)
                or any("\0" in arg for arg in args)):
            raise forbidden()
        return self._execute(args, codes=codes)

    def _execute(self, args, *, codes=(0,), env=None, stdin=subprocess.DEVNULL, classify_error=None):
        """Bounded transport for internal, fixed Git operations only."""
        return run_cli([*self.command, *args], self.root, self.env if env is None else env,
                       self.remaining, codes=codes, stdin=stdin, classify_error=classify_error)


def run_cli(command, root, env, remaining, *, codes=(0,), stdin=subprocess.DEVNULL, classify_error=None):
    remaining()
    try:
        child = subprocess.Popen(command, cwd=root, env=env,
                                 shell=False, stdin=stdin, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE if classify_error else subprocess.DEVNULL)
    except OSError:
        raise GitOpError(500, "git_failed", "Could not run Git") from None
    out, err, failed = bytearray(), bytearray(), []

    def drain(stream, buffer):
        try:
            with stream:
                while chunk := stream.read1(65536):
                    if len(buffer) + len(chunk) > _LIMIT:
                        failed.append("git_output_limit")
                        return
                    buffer.extend(chunk)
        except OSError:
            failed.append("git_failed")

    readers = [Thread(target=drain, args=(child.stdout, out), daemon=True)]
    if child.stderr is not None:
        readers.append(Thread(target=drain, args=(child.stderr, err), daemon=True))
    for reader in readers:
        reader.start()
    try:
        for reader in readers:
            reader.join(remaining())
            if reader.is_alive():
                raise GitOpError(504, "git_timeout", "Git operation timed out")
        if failed:
            raise GitOpError(500, failed[0], "Git output could not be read within safety limits")
        code = child.wait(timeout=remaining())
        if code not in codes:
            if classify_error and (error := classify_error(bytes(err))) is not None:
                raise error
            raise GitOpError(409, "git_failed", "Git rejected the operation", returncode=code)
        return code, bytes(out)
    except subprocess.TimeoutExpired:
        raise GitOpError(504, "git_timeout", "Git operation timed out") from None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=2)
