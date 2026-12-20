"""Fail closed on unsafe workspace paths and private file names."""

import os
import re
import stat
from pathlib import Path

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
AGENT_DIRS = tuple(f".{agent}" for agent in ("codex", "claude"))
_IDENTITY = ("auth.json", ".credentials.json", "credentials.json", "oauth_creds.json",
             *(name + ".json" for name in AGENT_DIRS))
_AGENT_PREFIXES = tuple(name + "-" for name in AGENT_DIRS)
_PRIVATE = frozenset((".git", ".ssh", ".gnupg", "node_modules", ".scratch", ".hyperade-private", "receipts",
                      ".env", "nodes.json", "ssh-nodes.json", "notify.json", "setup.json", "secrets.json", "stt.json",
                      "automations-secrets.json", ".gitconfig", "bridge.json", "tracker.json", "channels.json",
                      *AGENT_DIRS, *_IDENTITY))
_SECRETS = (".key", ".pem", ".token", ".pfx", ".p12", ".part", ".db", ".db-wal", ".db-shm", ".lock")
_INVALID = re.compile(r'[<>:"|?*\x00-\x1f\x7f-\x9f\ud800-\udfff]')
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$", re.I)


def is_sensitive_path(rel_path) -> bool:
    raw = os.fspath(rel_path)
    if os.name != "nt" and "\\" in raw:
        return True
    for name in re.split(r"[/\\]", raw.casefold()):
        name = name.rstrip(" .")
        if (name in _PRIVATE or name.startswith(_IDENTITY) or name.startswith(_AGENT_PREFIXES)
                or ".sqlite" in name or name.endswith(_SECRETS)
                or name.startswith((".env.", ".token-", "id_rsa", "id_ed25519", "state.db"))):
            return True
    return False


def _plain(name):
    return (name not in ("", ".", "..") and name == name.rstrip(" .")
            and not _INVALID.search(name) and not _DEVICE.fullmatch(name.split(".", 1)[0].rstrip()))


def relative_path(value):
    raw = os.fspath(value)
    if not isinstance(raw, str):
        raise ValueError("Invalid relative path")
    if os.name == "nt":
        raw = raw.replace("\\", "/")
    elif "\\" in raw:
        raise ValueError("Invalid relative path")
    parts = raw.split("/")
    if not all(_plain(name) and name.casefold() != ".git" for name in parts):
        raise ValueError("Invalid relative path")
    return "/".join(parts)


def _info(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Indirect paths are not allowed")
    return info


def workspace_path(value):
    raw = os.fspath(value)
    if (not isinstance(raw, str) or not raw or ".." in re.split(r"[/\\]", raw)
            or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", raw)):
        raise ValueError("Invalid workspace")
    root = Path(os.path.abspath(raw))
    if not all(_plain(part) and part.casefold() != ".git" for part in root.parts[1:]):
        raise ValueError("Invalid workspace")
    try:
        for part in (*reversed(root.parents), root):
            if not stat.S_ISDIR(_info(part).st_mode):
                raise ValueError("Invalid workspace")
        # A regular gitfile is permitted for worktrees and submodule roots.
        _info(root / ".git")
    except FileNotFoundError as exc:
        if Path(exc.filename) != root / ".git":
            raise ValueError("Workspace does not exist") from None
    return root


def target_info(root, relative, *, allow_directory=False):
    parts = relative_path(relative).split("/")
    path = root
    for i, part in enumerate(parts):
        path /= part
        try:
            info = _info(path)
        except FileNotFoundError:
            return None
        if allow_directory and i == len(parts) - 1 and stat.S_ISDIR(info.st_mode):
            return info
        if (stat.S_ISDIR if i < len(parts) - 1 else stat.S_ISREG)(info.st_mode):
            continue
        raise ValueError("Path must identify a regular file")
    return info
