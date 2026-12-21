"""Read-only transcript projection; cached rows are reused only after prefix verification."""

import os
import re
import stat
from collections import OrderedDict
from hashlib import blake2b
from pathlib import Path
from threading import Lock

from hyperade_adapter_base import strict_json_loads

from .transport import MAX_LINE


def _reserved_id(name):
    if os.name != "nt":
        return False
    check = getattr(os.path, "isreserved", None)
    if check is not None:
        return check(name)
    # Transcript IDs already exclude spaces, $, superscripts and path separators.
    return bool(re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9]", name.partition(".")[0], re.I))


def _safe(path, directory=False):
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("Linked transcript path")
        if part != path or directory:
            if not stat.S_ISDIR(info.st_mode):
                raise OSError("Expected a directory")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Expected an unlinked regular transcript")
    return info


def _clean_user_text(text):
    start, stop = "<USER_REQUEST>", "</USER_REQUEST>"
    if not text.startswith(start):
        return text
    first = text.find(stop)
    if first < 0:
        return text
    # Each backward search consumes its block; never copy the shrinking prefix.
    end = len(text)
    while not text.endswith(stop, 0, end):
        for tag in ("USER_SETTINGS_CHANGE", "ADDITIONAL_METADATA"):
            if text.endswith(f"</{tag}>", 0, end):
                pos = text.rfind(f"\n<{tag}>", first + len(stop), end)
                if pos < 0:
                    return text
                end = pos
                while end and text[end - 1].isspace():
                    end -= 1
                break
        else:
            return text
    stripped_meta = end < len(text)
    if not stripped_meta and first < end - len(stop):
        return text
    return text[len(start):end - len(stop)].strip()


def _message(line):
    try:
        row = strict_json_loads(line, max_bytes=MAX_LINE)
        role = {"USER_INPUT": "user", "PLANNER_RESPONSE": "assistant"}.get(row.get("type"))
        raw = row.get("text") or row.get("content") or row.get("data")
        if isinstance(raw, dict):
            raw = raw.get("text") or raw.get("content")
        if isinstance(raw, list):
            raw = "\n".join(part["text"] for part in raw if isinstance(part, dict)
                            and isinstance(part.get("text"), str))
        if role and isinstance(raw, str):
            text = raw.strip()
            if role == "user":
                text = _clean_user_text(text)
            return {"role": role, "text": text} if text else None
    except (ValueError, TypeError, AttributeError):
        return None


class TranscriptStore:
    def __init__(self, brain_dir, workspace_roots=()):
        self.brain = Path(os.path.abspath(brain_dir))
        self.roots = tuple(dict.fromkeys(os.path.abspath(os.path.expanduser(p)) for p in workspace_roots))
        self.cache, self.lock = OrderedDict(), Lock()

    def list_workspaces(self):
        return [{"id": p, "name": Path(p).name or p, "path": p} for p in self.roots if os.path.isdir(p)]

    def _transcript(self, thread_id):
        if (not isinstance(thread_id, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}", thread_id)
                or thread_id.endswith(".") or _reserved_id(thread_id)):
            raise OSError("Invalid transcript ID")
        return self.brain / thread_id / ".system_generated" / "logs" / "transcript.jsonl"

    def timestamps(self):
        stamps = {}
        try:
            _safe(self.brain, directory=True)
            entries = list(self.brain.iterdir())
        except OSError:
            return stamps
        for entry in entries:
            try:
                stamps[entry.name] = _safe(self._transcript(entry.name)).st_mtime
            except OSError:
                pass
        return stamps

    def read(self, thread_id):
        with self.lock:
            try:
                path = self._transcript(thread_id)
                info = _safe(path)
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                with os.fdopen(fd, "rb") as source:
                    actual = os.fstat(source.fileno())
                    if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                            or not os.path.samestat(info, actual)
                            or not os.path.samestat(_safe(path), actual)):
                        raise OSError("Transcript changed before read")
                    return self._project(thread_id, source), actual.st_mtime
            except OSError:
                self.cache.pop(thread_id, None)
                return None, 0

    def _project(self, thread_id, source):
        offset, old_hash, cached = self.cache.pop(thread_id, (0, None, ()))
        digest, remaining = blake2b(), offset
        while remaining and (chunk := source.read(min(remaining, 65536))):
            digest.update(chunk)
            remaining -= len(chunk)
        if offset and (remaining or digest.digest() != old_hash):
            source.seek(0)
            offset, digest, cached = 0, blake2b(), ()
        rows = list(cached)
        while line := source.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE:
                # Commit the discarded bytes to the prefix hash only at a newline.
                skipped, candidate = 0, digest.copy()
                while line:
                    skipped += len(line)
                    candidate.update(line)
                    if line.endswith(b"\n"):
                        offset, digest = offset + skipped, candidate
                        break
                    line = source.readline(65536)
                if not line:
                    break
                continue
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            digest.update(line)
            if row := _message(line):
                rows.append(row)
        self.cache[thread_id] = (offset, digest.digest(), tuple(rows))
        if len(self.cache) > 64:
            self.cache.popitem(last=False)
        return [dict(row) for row in rows]
