"""Read-only, bounded sampling of native JSONL transcripts."""

from datetime import datetime, timezone
from hashlib import sha256
from itertools import chain, islice
import os
from pathlib import Path
import stat
from threading import Lock

from .protocol import AdapterError


def offset(cursor, limit):
    if isinstance(cursor, str) and cursor.isascii() and cursor.isdecimal():
        digits = cursor.lstrip("0")
        cursor = int(digits or "0") if len(digits) <= 20 else 10**20
    if (cursor is not None and (type(cursor) is not int or cursor < 0)) or type(limit) is not int or limit < 1:
        raise AdapterError(400, "invalid_request", "Expected a nonnegative decimal cursor and positive limit")
    return cursor or 0


def stamp(seconds=None):
    return (datetime.now(timezone.utc) if seconds is None else
            datetime.fromtimestamp(seconds, timezone.utc)).isoformat(timespec="microseconds")


def title(text, fallback):
    return " ".join(text.split())[:80] or fallback


def workspace(path):
    if not path:
        return None
    key = sha256(os.path.normcase(path).encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return {"id": key, "name": Path(path).name or path, "path": path}


def clean(info, kind):
    return kind(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def entries(path, limit):
    try:
        if all(clean(p.lstat(), stat.S_ISDIR) for p in (*reversed(path.parents), path)):
            with os.scandir(path) as found:
                yield from islice(found, limit)
    except OSError:
        pass


def sample_lines(path, head, tail):
    """Keep whole lines, including a line crossing the head boundary in a small file."""
    if not all(clean(p.lstat(), stat.S_ISDIR) for p in reversed(path.parents)):
        raise OSError("Invalid transcript directory")
    expected = path.lstat()
    if not clean(expected, stat.S_ISREG) or expected.st_nlink != 1:
        raise OSError("Invalid transcript")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        opened = os.fstat(source.fileno())
        if not os.path.samestat(expected, opened) or opened.st_nlink != 1 or not clean(opened, stat.S_ISREG):
            raise OSError("Transcript changed")
        if opened.st_size <= head + tail:
            lines = source.read(head + tail).split(b"\n")
        else:
            lines = source.read(head).split(b"\n")[:-1]
            lines.append(None)  # A gap may hide any number of turn boundaries.
            source.seek(opened.st_size - tail - 1)
            lines.extend(source.read(tail + 1).split(b"\n")[1:])
    return opened.st_mtime, lines


def _recent(root):
    candidates = []
    folders = (entries(Path(folder.path), 256) for folder in entries(root, 128))
    for entry in islice(chain.from_iterable(folders), 4096):
        if not entry.name.endswith(".jsonl") or entry.name.lower().startswith(("auth.", "state_")):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if clean(info, stat.S_ISREG):
                candidates.append((info.st_mtime_ns, entry.path))
        except OSError:
            continue
    return [Path(path) for _, path in sorted(candidates, reverse=True)[:96]]


class TranscriptIndex:
    """Index summaries only. Open and project messages on demand, never by caller-supplied path."""

    def __init__(self, root):
        self.root = Path(os.path.abspath(root))
        self.lock, self.expires = Lock(), 0
        self.paths, self.cached = {}, {}

    def snapshot(self, now, project, thread_id):
        with self.lock:
            if now >= self.expires:
                self.paths, self.cached = {}, {}
                for path in _recent(self.root):
                    if path.stem in self.cached:
                        continue
                    try:
                        self.cached[path.stem] = project(path, detail=path.stem == thread_id)
                        self.paths[path.stem] = path
                    except (OSError, ValueError, OverflowError):
                        continue
                self.expires = now + 2
            if thread_id in self.cached and "messages" not in self.cached[thread_id]:
                try:
                    self.cached[thread_id] = project(self.paths[thread_id], detail=True)
                except (OSError, ValueError, OverflowError):
                    del self.cached[thread_id]
            return self.cached.copy()
