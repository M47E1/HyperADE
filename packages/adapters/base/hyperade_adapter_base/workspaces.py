"""Node-created roots supplement each adapter's own workspace discovery."""

from pathlib import Path
import re
import stat
from threading import Lock
from unicodedata import category, normalize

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


def _directory_id(path, *, remember=None, deleted=None):
    # Identity is for deduplication only. Never resolve an alias through a link.
    if ".." in path.parts:
        return None
    try:
        for part in (*reversed(path.parents), path):
            info = part.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                return None
            identity = (info.st_dev, info.st_ino) if info.st_ino else None
            if remember is not None:
                remember[part.parts] = identity
    except FileNotFoundError:
        # Require both spellings to be gone and the old nonzero IDs to agree.
        # Reusing the inode for an unrelated name must not evict that entry.
        if deleted is not None and (previous := deleted.get(path.parts)):
            return ("deleted", normalize("NFC", str(path)).casefold(), *previous)
        return None
    except (OSError, ValueError):
        return None
    return identity


class WorkspaceCatalog:
    def __init__(self, describe=path_workspace):
        self._describe, self._entries, self._lock = describe, {}, Lock()
        # Exact component tuples: WindowsPath keys fold case even on sensitive volumes.
        self._known = {}

    def register(self, path, verify):
        path = Path(path)
        with self._lock:
            identity = _directory_id(path, remember=self._known)
            for parts in self._entries:
                if parts == path.parts:
                    self._entries[parts] = verify
                    break
                existing = Path(*parts)
                if identity and _directory_id(existing, remember=self._known) == identity:
                    path = existing
                    break
            else:
                self._entries[path.parts] = verify
        return self._describe(str(path))

    def unregister(self, root):
        root = Path(root)
        with self._lock:
            # Worktree removal precedes this call. Remember verified ancestor spellings
            # too, so a nested workspace is removed even if its parent wasn't registered.
            depth = len(root.parts)
            identity = _directory_id(root, deleted=self._known)
            roots = {root.parts}
            if identity:
                candidates = {parts[:depth] for parts in self._entries if len(parts) >= depth}
                candidates.update(parts for parts in self._known if len(parts) == depth)
                for parts in candidates - roots:
                    if _directory_id(Path(*parts), deleted=self._known) == identity:
                        roots.add(parts)
            for mapping in (self._entries, self._known):
                for parts in tuple(mapping):
                    if parts[:depth] in roots:
                        del mapping[parts]

    def list(self):
        with self._lock:
            entries = tuple(self._entries.items())
        rows, seen = [], set()
        for parts, verify in entries:
            path = Path(*parts)
            if not verify(path):
                continue
            with self._lock:
                if self._entries.get(parts) is not verify:
                    continue
                identity = _directory_id(path, remember=self._known)
            if identity is not None:
                if identity in seen:
                    continue
                seen.add(identity)
            rows.append(self._describe(str(path)))
        return rows
