"""Read-only relative file suggestions for an already registered workspace."""

import os
from pathlib import Path
import stat

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment
from hyperade_drop.fs import Directory
from hyperade_git_diff.policy import is_sensitive_path, target_info, workspace_path
from hyperade_git_ops.runner import AGENT_DIRS, Git, GitOpError
from hyperade_git_ops.worktree import _protected
from hyperade_protocol import encode_json

_SCAN_LIMIT = 5000
_REPLY_LIMIT = 256 << 10


def _allowed(name):
    return plain_segment(name) and not (sensitive_segment(name) or is_sensitive_path(name) or _protected(name))


def _scan(root):
    pending, names = [Path()], []
    remaining = _SCAN_LIMIT
    while pending:
        parent = pending.pop()
        try:
            # Re-open under pinned, no-follow parents even if a queued directory changed.
            with Directory(root / parent) as directory, os.scandir(directory.scan_path) as entries:
                for entry in entries:
                    remaining -= 1
                    if _allowed(entry.name):
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            info = None
                        if info and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            path = parent / entry.name
                            if stat.S_ISDIR(info.st_mode):
                                pending.append(path)
                            elif stat.S_ISREG(info.st_mode):
                                names.append(path.as_posix())
                    if not remaining:
                        return names, True
        except OSError:
            continue
    return names, False


def _names(root):
    marker = root / ".git"
    if marker.is_file() or (marker / "HEAD").is_file():
        try:
            raw = Git(root, timeout=5).run("ls-files", "-co", "--exclude-standard", "-z", "--")
        except GitOpError as exc:
            if exc.code != "git_unavailable":
                # Never undo Git's ignore policy by walking after a timeout or output overflow.
                if exc.code in ("git_timeout", "git_output_limit"):
                    return [], True
                raise AdapterError(exc.status, exc.code, "Cannot list workspace files") from None
        else:
            paths = raw.decode("utf-8", "surrogateescape").split("\0")
            return (path for path in paths if all(map(_allowed, path.split("/")))), False
    return _scan(root)


def _rank(path, query):
    if path.startswith(query):
        return 0
    if query in path:
        return 1
    chars = iter(path)
    if all(c in chars for c in query):
        return 2
    return None


def suggest_files(root, q, limit):
    if len(q) > 200 or not 1 <= limit <= 100:
        raise ValueError("Invalid file query")
    if any(root.is_relative_to(Path.home() / name) for name in AGENT_DIRS):
        raise AdapterError(404, "not_found", "Workspace not found")
    try:
        root = workspace_path(root)
        paths, truncated = _names(root)
    except (OSError, ValueError):
        raise AdapterError(404, "not_found", "Workspace not found") from None
    query = q.casefold()
    matches = sorted((rank, folded, path) for path in paths
                     if (rank := _rank(folded := path.casefold(), query)) is not None)
    files = []
    remaining = _REPLY_LIMIT - len(encode_json({"files": [], "truncated": False}))
    for _, _, path in matches:
        if files and files[-1] == path:  # Unmerged index entries can repeat.
            continue
        try:
            if target_info(root, path) is None:
                continue
        except (OSError, ValueError):
            continue
        remaining -= len(encode_json(path)) + bool(files)
        if len(files) == limit or remaining < 0:
            truncated = True
            break
        files.append(path)
    return {"files": files, "truncated": truncated}
