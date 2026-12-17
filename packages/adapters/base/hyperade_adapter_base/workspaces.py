"""Node-created roots supplement each adapter's own workspace discovery."""

from pathlib import Path
import re
from threading import Lock
from unicodedata import category

from .protocol import AdapterError

_RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[1-9\u00b9\u00b2\u00b3]|LPT[1-9\u00b9\u00b2\u00b3]|CONIN\$|CONOUT\$", re.I)
_SENSITIVE = {".ssh", ".git", ".gnupg", ".aws", ".codex", ".claude", ".gemini", ".agents", ".config"}


def workspace_request(payload):
    if (not isinstance(payload, dict) or payload.keys() - {"name", "parent_id", "git_init"}
            or type(payload.get("git_init", False)) is not bool
            or ("parent_id" in payload and (not isinstance(payload["parent_id"], str)
                                            or not payload["parent_id"].strip()))):
        raise AdapterError(400, "invalid_request", "Expected name, optional parent_id and boolean git_init")
    name = payload.get("name")
    if (not isinstance(name, str) or not name or name != name.rstrip(" .")
            or re.search(r'[<>:"/\\|?*%]', name)
            or any(category(ch) in {"Cc", "Cs"} for ch in name)
            or len(name.encode("utf-8")) > 255
            or _RESERVED.fullmatch(name.split(".", 1)[0].rstrip(" "))
            or name.lower() in _SENSITIVE or name.lower().startswith(".env")):
        raise AdapterError(400, "invalid_request", "Expected a safe workspace directory name")
    return name, payload.get("parent_id"), payload.get("git_init", False)


def path_workspace(path):
    return {"id": str(path), "name": Path(path).name or str(path), "path": str(path)}


class WorkspaceCatalog:
    def __init__(self, describe=path_workspace):
        self._describe, self._entries, self._lock = describe, {}, Lock()

    def register(self, path, verify):
        with self._lock:
            self._entries[path] = verify
        return self._describe(str(path))

    def unregister(self, root):
        with self._lock:
            self._entries = {p: verify for p, verify in self._entries.items() if not Path(p).is_relative_to(root)}

    def list(self):
        with self._lock:
            entries = tuple(self._entries.items())
        return [self._describe(str(path)) for path, verify in entries if verify(path)]
