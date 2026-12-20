"""Manage per-user desktop shortcuts and optional foreground Hub services."""

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import plistlib
import secrets
import shlex
import shutil
import subprocess
import sys
from typing import NamedTuple

from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_drop.fs import Directory, Part, is_plain_local

_ROOT = Path(__file__).resolve().parents[3]
_TEMPLATES = _ROOT / "packaging"
_PROTECTED = {".bashrc", ".zshrc", *("." + agent for agent in ("claude", "codex"))}


class Entry(NamedTuple):
    path: Path
    data: bytes
    executable: bool = False
    enabled: bytes | None = None
    legacy: bytes | None = None
    legacy_enabled: bytes | None = None


def _absolute(path):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or not str(path).isprintable():
        raise ValueError("Expected an absolute path without traversal or control characters")
    return path


def check_location(path):
    if any(part.casefold() in _PROTECTED or sensitive_segment(part) for part in _absolute(path).parts):
        raise ValueError("Protected desktop location")


def _desktop_arg(arg):
    # Exec quoting is decoded *after* the desktop file's own backslash escapes.
    quoted = "".join(("\\" if c in '"`$\\' else "") + c for c in arg)
    return '"' + quoted.replace("\\", "\\\\").replace("%", "%%") + '"'


def _unit_arg(arg):
    # systemd expands both specifiers and environment variables inside quotes.
    quoted = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return '"' + quoted + '"'


def _port(value):
    if not value.isascii() or not value.isdecimal() or not 1024 <= int(value) <= 65535:
        raise argparse.ArgumentTypeError("Expected a port in 1024..65535")
    return int(value)


def _entries(launcher, service, port=None):
    home = _absolute(Path.home())
    python, script = str(_absolute(sys.executable)), str(_absolute(launcher))
    command = [python, "-I", "-S", "-B", script]
    listen = ["--listen", f"127.0.0.1:{port}"] if port is not None else []
    if sys.platform == "darwin":
        shortcut = "#!/bin/sh\nexec " + shlex.join([*command, "up", "--app", *listen]) + "\n"
        yield Entry(home / "Applications/HyperADE.command", shortcut.encode(), executable=True)
        if service:
            name = "io.hyperade.hub.plist"
            agent = plistlib.loads((_TEMPLATES / "macos" / (name + ".tmpl")).read_bytes())
            paths = {"{{PYTHON}}": python, "{{LAUNCHER}}": script}
            agent["ProgramArguments"] = [paths.get(arg, arg) for arg in agent["ProgramArguments"]]
            agent["ProgramArguments"].extend(listen)
            legacy = {k: v for k, v in agent.items() if k not in ("WorkingDirectory", "EnvironmentVariables")}
            if env := {k: v for k, v in agent.get("EnvironmentVariables", {}).items() if k != "PATH"}:
                legacy["EnvironmentVariables"] = env
            yield Entry(home / "Library/LaunchAgents" / name, plistlib.dumps(agent),
                        enabled=plistlib.dumps(dict(agent, RunAtLoad=True)),
                        legacy=plistlib.dumps(legacy), legacy_enabled=plistlib.dumps(dict(legacy, RunAtLoad=True)))
    else:
        if "=" in python:
            raise ValueError("XDG Exec does not allow '=' in the executable name")

        def render(path, quote):
            template = (_TEMPLATES / "linux" / path.name).read_text(encoding="utf-8")
            if listen:
                suffix = " " + " ".join(map(quote, listen))
                template = "\n".join(line + suffix if line.startswith(("Exec=", "ExecStart=")) else line
                                     for line in template.split("\n"))
            return Entry(path, template.replace("{{COMMAND}}", " ".join(map(quote, command))).encode())

        data = _absolute(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
        yield render(data / "applications/hyperade.desktop", _desktop_arg)
        if service:
            config = _absolute(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
            unit = render(config / "systemd/user/hyperade-hub.service", _unit_arg)
            # Derive v1.0.0 bytes from our template, never normalize a user's unit.
            added = (b'Environment="PATH=', b"# Keep CWD-based adapters out of HOME and the Hub's private state.",
                     b"StateDirectory=", b"StateDirectoryMode=", b"WorkingDirectory=")
            legacy = b"".join(line for line in unit.data.splitlines(keepends=True) if not line.startswith(added))
            yield unit._replace(legacy=legacy)


def local_directory(path, *, create):
    """Validate every ancestor before creating a missing component. Never resolve a link."""
    check_location(path)
    if is_plain_local(path):
        return True
    if not path.name:
        raise ValueError("Unsafe desktop directory")
    if not local_directory(path.parent, create=create):
        return False
    with Directory(path.parent) as parent:
        try:
            parent.file_stat(path.name)
        except FileNotFoundError:
            if not create:
                return False
            if os.name == "nt":
                path.mkdir(mode=0o700)  # Directory pins Windows parents against replacement.
            else:
                os.mkdir(path.name, 0o700, dir_fd=parent.fd)
    if not is_plain_local(path):
        raise ValueError("Unsafe desktop directory")
    return True


def _publish(entry, data, parent, previous):
    # Publish without clobbering a name that appeared after the ownership check.
    part = Part(parent.path, ".hyperade-" + secrets.token_hex(16) + ".tmp")
    try:
        part.write(data)
        if entry.executable and os.name == "posix":
            os.fchmod(part.fd, 0o700)
        if previous is not None:
            parent.delete_open(entry.path.name, previous)
            previous.close()  # Windows completes verified deletion on handle close.
        part.commit(entry.path.name)
    except BaseException:
        part.discard()
        raise
    finally:
        part.close()


def _apply(entries, *, remove, enable):
    # Validate the entire selection before touching any existing entry. Only exact
    # renderings (including either LaunchAgent login setting) belong to us.
    pending = []
    with ExitStack() as stack:
        for entry in entries:
            path = entry.path
            if not local_directory(path.parent, create=not remove):
                continue
            parent = stack.enter_context(Directory(path.parent))
            previous = None
            data = entry.enabled if enable and entry.enabled else entry.data
            if is_plain_local(path, file=True):
                previous = stack.enter_context(parent.open_read(path.name, delete=True))
                owned = (entry.data, entry.enabled, entry.legacy, entry.legacy_enabled)
                old = previous.read(max(len(value) for value in owned if value is not None) + 1)
                if old not in owned:
                    raise ValueError(f"Refusing to modify an unrelated or edited {path.name}")
                if old == entry.legacy_enabled:
                    data = entry.enabled
                if not remove and (old == data or old == entry.enabled):
                    continue
            else:
                try:
                    parent.file_stat(path.name)
                except FileNotFoundError:
                    if remove:
                        continue
                else:
                    raise ValueError(f"Unsafe desktop entry: {path.name}")
            pending.append((entry, data, parent, previous))

        for entry, data, parent, previous in pending:
            parent.same_location()
            if remove:
                parent.delete_open(entry.path.name, previous)
            else:
                _publish(entry, data, parent, previous)


def main(argv=None, *, launcher=None):
    parser = argparse.ArgumentParser(prog="hyperade desktop", description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    install = actions.add_parser("install", allow_abbrev=False)
    install.add_argument("--enable-service", action="store_true", help="also install and start the user service")
    for action in (install, actions.add_parser("remove", allow_abbrev=False)):
        action.add_argument("--service", action="store_true", help="include the user service file")
        action.add_argument("--port", type=_port, help="Hub loopback port (1024..65535)")
    args = parser.parse_args(argv)
    if sys.platform not in ("linux", "darwin"):
        print("Desktop installation unsupported here. On Windows use the native shell and installer.", file=sys.stderr)
        return 2
    try:
        enable = getattr(args, "enable_service", False)
        entries = list(_entries(launcher or _ROOT / "scripts/hyperade.py", args.service or enable, args.port))
        if enable:
            tool = "launchctl" if sys.platform == "darwin" else "systemctl"
            executable = shutil.which(tool)
            if not executable:
                raise ValueError(f"{tool} not found; use --service to install the file only")
        _apply(entries, remove=args.action == "remove", enable=enable)
        if enable:
            unit = entries[-1].path
            if not is_plain_local(unit.parent) or not is_plain_local(unit, file=True):
                raise ValueError("Unsafe service file")
            command = (["bootstrap", f"gui/{os.getuid()}", str(unit)] if sys.platform == "darwin"
                       else ["--user", "enable", "--now", unit.name])
            subprocess.run([executable, *command], check=True, shell=False)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"hyperade desktop: {exc}", file=sys.stderr)
        return 2
    print("HyperADE desktop files " + ("installed." if args.action == "install" else "removed."))
    return 0
