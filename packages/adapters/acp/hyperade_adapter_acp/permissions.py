"""One-shot ACP decisions. None leaves the request with the operator."""

import json
import os
from pathlib import PureWindowsPath
import re

from hyperade_adapter_base.blocks import redact

_EXEC = re.compile(r"delete|remove|move|exec|shell|command|terminal|bash|cmd|rename|truncate|unlink|"
                   r"\brun|\b(?:rm|mv|sh)\b|执行|删除|移动", re.I)
_WRITE = re.compile(r"edit|write|create|patch|append|replace|update|save|修改|编辑|写入|创建", re.I)
_PRIVATE = re.compile(r"\.(?:env|git\b|ssh\b|aws\b|gnupg\b|codex\b|claude\b|hyperade-private\b|sqlite|"
                      r"npmrc\b|netrc\b|pem\b|key\b|token\b|pfx\b)|auth\.json|nodes\.json|id_rsa|id_ed25519|"
                      r"credential|secret|password|api[_-]?key|token\b|private[_-]?key", re.I)


def always_ask(tool):
    # Mirrors rooms.ALWAYS_ASK_TOOLS without importing the state store into an adapter.
    return any(re.search(r"ExitPlanMode|AskUserQuestion", str(tool.get(key, "")), re.I)
               for key in ("title", "name", "toolName", "tool_name", "tool", "kind"))


def permission_action(policy, root, tool):
    if policy == "default" or always_ask(tool):
        return None
    kind = tool.get("kind")
    title = " ".join(str(tool.get(k, "")) for k in ("title", "name", "toolName", "tool_name", "tool"))
    inputs = tool.get("rawInput")
    command = isinstance(inputs, dict) and "command" in inputs
    content = tool.get("content")
    parts = [p for p in content if isinstance(p, dict)] if isinstance(content, list) else []
    execute = command or _EXEC.search(title) or any(p.get("type") == "terminal" for p in parts)
    diffs = [p for p in parts if p.get("type") == "diff"]
    if policy == "read_only":
        if kind not in ("read", "search", "fetch", "think") or execute or diffs or _WRITE.search(title):
            return "reject_once"
        return None

    auto = policy == "workspace_auto"
    if auto and (kind != "edit" or execute or any(p.get("newText") is None for p in diffs)):
        return None
    raw = json.dumps(tool, ensure_ascii=False)
    sensitive = None if auto else "reject_once"
    if _PRIVATE.search(raw) or redact(raw) != raw:
        return sensitive
    locations = tool.get("locations", [])
    if not isinstance(locations, list) or auto and not locations:
        return None
    paths = [row.get("path") if isinstance(row, dict) else None for row in locations]
    paths.extend(p.get("path") for p in diffs)
    if isinstance(inputs, dict):
        paths.extend(inputs[k] for k in ("path", "file_path", "filePath") if k in inputs)
    try:
        root = root.resolve()
        for path in paths:
            if not isinstance(path, str) or not path.strip() or not path.isprintable():
                return None
            if "://" in path or path.startswith(("//", "\\\\")) or os.name != "nt" and PureWindowsPath(path).drive:
                return None
            target = (root / path.replace("\\", "/")).resolve()
            if auto and root not in target.parents:
                return None
            if _PRIVATE.search(str(target)):
                return sensitive
    except (OSError, RuntimeError, ValueError):
        return None
    return "allow_once"
