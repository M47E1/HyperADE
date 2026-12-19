"""Resolve Windows launchers without Python 3.10 which's implicit CWD search."""

import os
import re
import shutil
import stat
import subprocess
from collections import deque
from pathlib import Path

from .protocol import AdapterError


_LAUNCHERS = {".exe", ".com", ".cmd", ".bat", ".ps1"}
UNCHANGED = object()


def running_wsl_distros() -> list[str]:
    """Inventory only: never enter a distribution or start its VM."""
    if os.name != "nt":
        return []
    try:
        result = subprocess.run(
            ["wsl.exe", "--list", "--quiet", "--running"],
            executable=os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "wsl.exe"),
            shell=False, timeout=3, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode or not result.stdout:
            return []
        raw = result.stdout
        # Some launchers return UTF-8 lines with extra NULs rather than wide CRLF.
        wide = raw.startswith(b"\xff\xfe") or (b"\0" in raw and b"\r\n" not in raw)
        encoding = "utf-16-le" if wide else "utf-8-sig"
        text = raw.decode(encoding).lstrip("\ufeff").replace("\0", "")
        return [name for line in text.splitlines() if (name := line.strip()) and name.isprintable()]
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return []


def local_executable_path(raw):
    """Validate the path shape separately from installation or file access."""
    try:
        raw = os.fsdecode(raw)
        if not raw or not raw.isprintable() or re.search(r'''["'%!^`$&|<>;*?]''', raw):
            return None
        path = Path(raw)
        if not path.is_absolute() or ".." in path.parts:
            return None
        if os.name == "nt":
            if (not re.fullmatch(r"[A-Za-z]:\\", path.anchor)
                    or path.suffix.lower() not in _LAUNCHERS
                    or any(":" in p or p.endswith((" ", ".")) for p in path.parts[1:])):
                return None
            from ctypes import windll
            if windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
                return None
        elif path.anchor != "/":
            return None
        return path
    except (OSError, TypeError, ValueError):
        return None


def plain_executable(raw, *, allow_links=False, resolve_target=False, rejected=None):
    """Check every component and optionally return the validated POSIX link target."""
    def unsafe():
        if rejected is not None:
            rejected.add("unsafe_permissions")
        return None

    if (path := local_executable_path(raw)) is None:
        return None
    posix = os.name != "nt"
    follow = posix and allow_links
    root = target = Path(path.anchor)
    pending = deque(path.parts[1:])
    hops = 0
    try:
        while True:
            if follow and target.parent == root and target.name in ("proc", "sys", "dev"):
                return unsafe()
            info = target.lstat()
            if getattr(info, "st_file_attributes", 0) & 0x400:
                return unsafe()
            if stat.S_ISLNK(info.st_mode):
                if not follow:
                    return unsafe()
                if hops >= 40:
                    return None  # Like ELOOP, not a permissions rejection.
                hops += 1
                link = os.readlink(target)
                target = root if link.startswith("/") else target.parent
                # Expand in place: collapsing ".." early could hide a writable directory.
                pending.extendleft(reversed(link.lstrip("/").split("/")))
            else:
                if posix and info.st_mode & stat.S_IWOTH and (not pending or not info.st_mode & stat.S_ISVTX):
                    return unsafe()
                if not pending:
                    break
                if not stat.S_ISDIR(info.st_mode):
                    return None
            part = pending.popleft()
            target = target.parent if part == ".." else target / part
        if follow and local_executable_path(target) is None:
            return unsafe()
        if not stat.S_ISREG(info.st_mode) or not os.access(target, os.X_OK):
            return unsafe()
        return str(target if follow and resolve_target else path)
    except PermissionError:
        return unsafe()
    except OSError:
        return None


def launch_executable(cached, explicit):
    """Revalidate a saved override at use time, without falling back to PATH."""
    if cached and explicit is not None:
        # A rescan may have followed a link that replaced the saved file.
        approved = plain_executable(explicit)
        return approved if approved == str(cached) else None
    return cached


def require_launch_executable(cached, explicit, message, *, code="offline"):
    if not (exe := launch_executable(cached, explicit)):
        raise AdapterError(503, code, message)
    return exe


def cli_fallbacks(name, *, rejected=None):
    """Return OS-specific candidates in preference order."""
    home = Path.home()
    if os.name != "nt":
        bins = [home / ".local/bin", home / ".npm-global/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
        if name == "claude":
            bins.insert(1, home / ".claude/local")
        return [p / name for p in bins]
    local = Path(os.environ.get("LOCALAPPDATA") or ".")
    roaming = Path(os.environ.get("APPDATA") or ".")
    npm = [roaming / "npm" / (name + ".cmd")]
    user_bin = home / ".local/bin" / (name + ".exe")
    if name == "codex":
        versions = []
        for p in (local / "OpenAI/Codex/bin").glob("*/codex.exe") if local.is_absolute() else ():
            if plain_executable(p, rejected=rejected):
                try:
                    versions.append((p.parent.stat().st_mtime_ns, p.parent.name, p))
                except OSError:
                    continue
        return [p for _, _, p in sorted(versions, reverse=True)] + npm + [local / "Programs/Codex/codex.exe"]
    if name == "agy":
        return [local / p for p in ("Programs/Antigravity/bin/agy.exe", "Programs/Antigravity/agy.exe",
                                    "Antigravity/bin/agy.exe", "Google/Antigravity/bin/agy.exe")]
    if name == "claude":
        return [user_bin, home / ".claude/local/claude.exe", *npm, local / "Programs/Claude/claude.exe"]
    return [*npm, user_bin]


def find_cli(name, explicit=None, *, windows_suffixes=None, fallback_paths=(), rejected=None):
    """Resolve as usual; diagnostics may collect rejection codes, never candidate paths."""
    if explicit is not None:
        posix = os.name != "nt"
        return plain_executable(explicit, allow_links=posix, resolve_target=posix, rejected=rejected)
    if os.name != "nt":
        for entry in os.get_exec_path():
            if not os.path.isabs(entry):
                continue
            if candidate := shutil.which(name, path=entry):
                if executable := plain_executable(candidate, allow_links=True, rejected=rejected):
                    return executable
            elif rejected is not None and os.path.isfile(os.path.join(entry, name)):
                rejected.add("unsafe_permissions")
        for item in fallback_paths:
            if executable := plain_executable(item, allow_links=True, rejected=rejected):
                return executable
        return None
    extensions = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
    suffixes = windows_suffixes or [ext for ext in extensions if re.fullmatch(r"\.[A-Za-z0-9]+", ext)]
    suffix = Path(name).suffix
    if suffix.lower() in {ext.lower() for ext in suffixes}:
        name, suffixes = name[:-len(suffix)], (suffix,)
    cwd = os.path.normcase(os.path.realpath(os.getcwd()))
    for entry in os.get_exec_path():
        # Do not auto-probe VS Code's Copilot launcher as a standalone ACP CLI.
        if name.lower() == "copilot" and Path(entry).name.lower() == "copilot-shim":
            if rejected is not None:
                rejected.add("shim_skipped")
            continue
        if (Path(entry).is_absolute() and os.path.isdir(entry)
                and os.path.normcase(os.path.realpath(entry)) != cwd):
            for suffix in suffixes:
                candidate = os.path.join(entry, name + suffix)
                if os.path.isfile(candidate):
                    if os.access(candidate, os.X_OK):
                        return candidate
                    if rejected is not None:
                        rejected.add("unsafe_permissions")
    return next((p for item in fallback_paths if (p := plain_executable(item, rejected=rejected))), None)


def discover_cli(name, explicit=None, *, windows_suffixes=None, rejected=None):
    return find_cli(name, explicit, windows_suffixes=windows_suffixes, rejected=rejected,
                    fallback_paths=cli_fallbacks(name, rejected=rejected) if explicit is None else ())


def prepare_cli_change(name, current, explicit, before_apply, *, windows_suffixes=None):
    """Resolve and persist an override while the caller holds its adapter locks."""
    selected = current if explicit is UNCHANGED else explicit
    exe = discover_cli(name, selected, windows_suffixes=windows_suffixes)
    if before_apply is not None:
        before_apply()
    return exe, selected
