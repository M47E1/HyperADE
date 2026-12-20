"""Validation shared by environment and GUI ACP setup."""

import re
from pathlib import PureWindowsPath

from .constants import ADAPTER_IDS
from .validation import validate_adapter_id

_RESERVED = frozenset(ADAPTER_IDS)
_NEW_BUILTINS = frozenset(("goose", "auggie", "cline", "copilot", "claude-acp"))
_ARG = re.compile(r"[\w.:/@+\[\]\\=-]+", re.ASCII)
_COMMAND = re.compile(r"[\w.:/\\+@ -]+", re.ASCII)


def validate_custom_acp(rows):
    return _validate(rows, _RESERVED)


def partition_stored_acp(rows, conflicts):
    """Only persisted presets predating the new built-ins may collide with them."""
    presets = _validate(rows, _RESERVED - _NEW_BUILTINS)
    saved = _validate(conflicts, {row["id"] for row in presets})
    if any(row["id"] not in _NEW_BUILTINS for row in saved):
        raise ValueError("Invalid ACP conflict")
    active = [row for row in presets if row["id"] not in _NEW_BUILTINS]
    return active, [row for row in presets if row["id"] in _NEW_BUILTINS] + saved


def acp_conflict_views(node_rows, setup_rows=()):
    """Compare private presets before projecting them: even args-only differences matter."""
    def view(row, source):
        return dict(id=row["id"], display_name=row["display_name"], command=row["command"], source=source)

    result = [view(row, "both" if row in setup_rows else "node") for row in node_rows]
    result.extend(view(row, "setup") for row in setup_rows if row not in node_rows)
    return result


def _validate(rows, reserved):
    if not isinstance(rows, list) or len(rows) > 32:
        raise ValueError("Expected a list of up to 32 ACP presets")
    result, seen = [], set(reserved)
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"id", "display_name", "command", "args"}:
            raise ValueError("Invalid ACP preset fields")
        aid = validate_adapter_id(row["id"])
        label, command, args = (row[k] for k in ("display_name", "command", "args"))
        if (aid in seen or not isinstance(label, str) or not label.strip() or not label.isprintable()
                or len(label) > 100 or not isinstance(command, str) or command != command.strip()
                or len(command) > 1024 or not _COMMAND.fullmatch(command)
                or command.startswith(("-", "\\", "//"))
                or any(part in (".", "..") for part in re.split(r"[/\\]", command))
                or ".." in PureWindowsPath(command).parts
                or (any(c in command for c in "/\\:") and not (
                    command.startswith("/") or PureWindowsPath(command).is_absolute()))
                or not isinstance(args, list) or len(args) > 32
                or not all(isinstance(a, str) and len(a) <= 1024 and _ARG.fullmatch(a) for a in args)):
            raise ValueError("Invalid or conflicting ACP preset")
        seen.add(aid)
        result.append(dict(row, args=list(args)))
    return result
