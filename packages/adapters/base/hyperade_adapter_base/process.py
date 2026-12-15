"""Shared subprocess framing and safe Windows launcher arguments."""

from pathlib import Path
import re
import subprocess

from .protocol import AdapterError


def windows_command(argv, system):
    cli, *args = argv
    suffix = Path(cli).suffix.lower()
    if suffix not in (".cmd", ".bat", ".ps1"):
        return argv
    if any(not re.fullmatch(r"[\w.:/@+\[\]-]+", arg, re.ASCII) for arg in args):
        raise AdapterError(400, "invalid_request", "Unsafe argument for a Windows launcher")
    if suffix == ".ps1":
        return [str(system / "WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile",
                "-ExecutionPolicy", "Bypass", "-File", cli, *args]
    if re.search(r'["%!^&|<>\x00-\x1f]', cli):
        raise AdapterError(400, "invalid_request", "Unsafe Windows batch launcher path")
    # cmd parses a raw command line, not Windows CRT argv quoting.
    return f'{subprocess.list2cmdline([str(system / "cmd.exe")])} /d /v:off /s /c ""{cli}" {" ".join(args)}"'


def bounded_lines(pipe, limit):
    while raw := pipe.readline(limit + 2):
        if len(raw.rstrip(b"\r\n")) <= limit and (len(raw) < limit + 2 or raw.endswith(b"\n")):
            yield raw.rstrip(b"\r\n")
        elif not raw.endswith(b"\n"):
            while (raw := pipe.readline(65536)) and not raw.endswith(b"\n"):
                pass


def terminate_process(child, grace):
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
