"""Resolve Windows launchers without Python 3.10 which's implicit CWD search."""

import os
import re
import shutil
from pathlib import Path


def find_cli(name, explicit=None, *, windows_suffixes=None):
    if explicit is not None:
        path = os.fsdecode(explicit)
        return path if os.name != "nt" or Path(path).is_absolute() else None
    if os.name != "nt":
        return shutil.which(name)
    extensions = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
    suffixes = windows_suffixes or [ext for ext in extensions if re.fullmatch(r"\.[A-Za-z0-9]+", ext)]
    suffix = Path(name).suffix
    if suffix.lower() in {ext.lower() for ext in suffixes}:
        name, suffixes = name[:-len(suffix)], (suffix,)
    cwd = os.path.normcase(os.path.realpath(os.getcwd()))
    for entry in os.get_exec_path():
        if (Path(entry).is_absolute() and os.path.isdir(entry)
                and os.path.normcase(os.path.realpath(entry)) != cwd):
            for suffix in suffixes:
                candidate = os.path.join(entry, name + suffix)
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    return candidate
    return None
