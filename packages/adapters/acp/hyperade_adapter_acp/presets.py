"""Built-in and opt-in ACP CLI definitions."""

from pathlib import PureWindowsPath
import re

from hyperade_adapter_base import strict_json_loads
from hyperade_protocol import validate_adapter_id

ACP_PRESETS = {
    "opencode": {"display_name": "OpenCode", "command": "opencode", "args": ("acp",)},
    "gemini-cli": {"display_name": "Gemini CLI", "command": "gemini", "args": ("--acp",)},
    "kimi-code": {"display_name": "Kimi Code", "command": "kimi", "args": ("acp",), "experimental": True},
    "qwen-code": {"display_name": "Qwen Code", "command": "qwen", "args": ("--acp",), "experimental": True},
}
_RESERVED = {*ACP_PRESETS, "agy-acp", "claude-code", "codex", "pi-rpc", "dsh"}
_ARG = re.compile(r"[\w.:/@+\[\]\\=-]+", re.ASCII)
_COMMAND = re.compile(r"[\w.:/\\+@ -]+", re.ASCII)


def load_custom_acp_presets(raw_json):
    if raw_json is None or raw_json == "":
        return []
    rows = strict_json_loads(raw_json, max_bytes=65536)
    if not isinstance(rows, list) or len(rows) > 32:
        raise ValueError("Expected a list of up to 32 ACP presets")
    result, seen = [], set(_RESERVED)
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"id", "display_name", "command", "args"}:
            raise ValueError("Invalid ACP preset fields")
        aid = validate_adapter_id(row["id"])
        label, command, args = (row[k] for k in ("display_name", "command", "args"))
        if (aid in seen or not isinstance(label, str) or not label.strip() or not label.isprintable()
                or len(label) > 100 or not isinstance(command, str) or command != command.strip()
                or len(command) > 1024 or not _COMMAND.fullmatch(command)
                or command.startswith(("-", "\\", "//"))
                or ".." in PureWindowsPath(command).parts
                or (any(c in command for c in "/\\:") and not (
                    command.startswith("/") or PureWindowsPath(command).is_absolute()))
                or not isinstance(args, list) or len(args) > 32
                or not all(isinstance(a, str) and len(a) <= 1024 and _ARG.fullmatch(a) for a in args)):
            raise ValueError("Invalid or conflicting ACP preset")
        seen.add(aid)
        result.append(dict(row, args=tuple(args)))
    return result
