"""Resolve Windows launchers without Python 3.10 which's implicit CWD search."""

import os
import re
import shutil
import stat
from pathlib import Path

from .protocol import AdapterError


_LAUNCHERS = {".exe", ".com", ".cmd", ".bat", ".ps1"}
UNCHANGED = object()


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


def plain_executable(raw, *, allow_links=False):
    """Check a local executable. Only automatic discovery opts into POSIX links."""
    if (path := local_executable_path(raw)) is None:
        return None
    try:
        target = Path(os.path.realpath(path, strict=True)) if allow_links and os.name != "nt" else path
        for item in (*reversed(target.parents), target):
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                return None
            if os.name != "nt" and info.st_mode & stat.S_IWOTH and (
                item == target or not info.st_mode & stat.S_ISVTX
            ):
                return None
        return str(path) if stat.S_ISREG(info.st_mode) and os.access(target, os.X_OK) else None
    except OSError:
        return None


def launch_executable(cached, explicit):
    """Revalidate a saved override at use time, without falling back to PATH."""
    return plain_executable(cached) if cached and explicit is not None else cached


def require_launch_executable(cached, explicit, message, *, code="offline"):
    if not (exe := launch_executable(cached, explicit)):
        raise AdapterError(503, code, message)
    return exe


def cli_fallbacks(name):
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
            if plain_executable(p):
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


def find_cli(name, explicit=None, *, windows_suffixes=None, fallback_paths=()):
    if explicit is not None:
        return plain_executable(explicit)
    if os.name != "nt":
        for entry in os.get_exec_path():
            if os.path.isabs(entry) and (candidate := shutil.which(name, path=entry)):
                if executable := plain_executable(candidate, allow_links=True):
                    return executable
        return next((p for item in fallback_paths if (p := plain_executable(item, allow_links=True))), None)
    extensions = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
    suffixes = windows_suffixes or [ext for ext in extensions if re.fullmatch(r"\.[A-Za-z0-9]+", ext)]
    suffix = Path(name).suffix
    if suffix.lower() in {ext.lower() for ext in suffixes}:
        name, suffixes = name[:-len(suffix)], (suffix,)
    cwd = os.path.normcase(os.path.realpath(os.getcwd()))
    for entry in os.get_exec_path():
        # Do not auto-probe VS Code's Copilot launcher as a standalone ACP CLI.
        if name.lower() == "copilot" and Path(entry).name.lower() == "copilot-shim":
            continue
        if (Path(entry).is_absolute() and os.path.isdir(entry)
                and os.path.normcase(os.path.realpath(entry)) != cwd):
            for suffix in suffixes:
                candidate = os.path.join(entry, name + suffix)
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    return candidate
    return next((p for item in fallback_paths if (p := plain_executable(item))), None)


def discover_cli(name, explicit=None, *, windows_suffixes=None):
    return find_cli(name, explicit, windows_suffixes=windows_suffixes,
                    fallback_paths=cli_fallbacks(name) if explicit is None else ())


def prepare_cli_change(name, current, explicit, before_apply, *, windows_suffixes=None):
    """Resolve and persist an override while the caller holds its adapter locks."""
    selected = current if explicit is UNCHANGED else explicit
    exe = discover_cli(name, selected, windows_suffixes=windows_suffixes)
    if before_apply is not None:
        before_apply()
    return exe, selected
