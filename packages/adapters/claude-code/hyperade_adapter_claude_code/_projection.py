from datetime import datetime, timezone
from hashlib import sha256
from itertools import chain, islice
import os
from pathlib import Path
import stat
from threading import Lock
from time import monotonic
from hyperade_adapter_base import AdapterError, strict_json_loads
from hyperade_adapter_base.protocol import history_messages, text_output
LINE_LIMIT = 4 << 20

def offset(cursor, limit):
    if isinstance(cursor, str) and cursor.isascii() and cursor.isdecimal():
        digits = cursor.lstrip("0")
        cursor = int(digits or "0") if len(digits) <= 20 else 10**20
    if (cursor is not None and (type(cursor) is not int or cursor < 0)) or type(limit) is not int or limit < 1:
        raise AdapterError(400, "invalid_request", "Expected a nonnegative decimal cursor and positive limit")
    return cursor or 0
def frame(raw):
    try:
        return obj(strict_json_loads(raw, max_bytes=LINE_LIMIT))
    except ValueError:
        return {}
def obj(value):
    return value if isinstance(value, dict) else {}
def blocks(content):
    if isinstance(content, str):
        yield 0, content
    elif isinstance(content, list):
        for index, item in enumerate(map(obj, content)):
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                yield index, item["text"]
def stamp(seconds=None):
    return (datetime.now(timezone.utc) if seconds is None else
            datetime.fromtimestamp(seconds, timezone.utc)).isoformat(timespec="microseconds")
def title(text):
    return " ".join(text.split())[:80] or "Claude Code session"
def workspace(path):
    if not path:
        return None
    key = sha256(os.path.normcase(path).encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return {"id": key, "name": Path(path).name or path, "path": path}
def clean(info, kind):
    return kind(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
def entries(path, limit):
    try:
        if not all(clean(p.lstat(), stat.S_ISDIR) for p in (*reversed(path.parents), path)):
            return
        with os.scandir(path) as found:
            yield from islice(found, limit)
    except OSError:
        return
def session(path):
    if not all(clean(p.lstat(), stat.S_ISDIR) for p in reversed(path.parents)):
        return None
    expected = path.lstat()  # DirEntry.stat has no file identity on Windows.
    if not clean(expected, stat.S_ISREG):
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) |
                          getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)), "rb") as source:
        opened = os.fstat(source.fileno())
        if not clean(opened, stat.S_ISREG) or not os.path.samestat(expected, opened):
            return None
        head = source.read((512 if expected.st_size <= (512 << 10) else 64) << 10)
        lines = head.split(b"\n")
        if expected.st_size > len(head):
            offset = max(len(head), expected.st_size - (448 << 10))
            source.seek(offset - 1)
            tail = source.read((448 << 10) + 1).split(b"\n")
            lines = lines[:-1] + tail[1:]
    name, cwd, history = None, None, []
    for raw in lines:
        row = frame(raw)
        value, role = row.get("cwd"), row.get("type")
        if not cwd and isinstance(value, str) and "\0" not in value and os.path.isabs(value):
            cwd = os.path.normpath(value)
        if role not in ("user", "assistant") or row.get("isSidechain") is True:
            continue
        content = obj(row.get("message")).get("content")
        history.append((role, content))
        if role == "user" and name is None and isinstance(text := text_output(content), str) and text.strip():
            name = title(text)
    return {"id": path.stem, "title": name or title(""), "messages": history_messages(history, limit=128),
            "running": False, "updated_at": stamp(expected.st_mtime), "cwd": cwd}

class Projection:
    def __init__(self, root):
        self.root = Path(os.path.abspath(root))
        self.lock, self.cached, self.expires = Lock(), {}, 0
    def read(self):
        with self.lock:
            if monotonic() < self.expires:
                return self.cached
            candidates = []
            folders = (entries(Path(folder.path), 256) for folder in entries(self.root, 128))
            for entry in islice(chain.from_iterable(folders), 4096):
                if not entry.name.endswith(".jsonl"):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if clean(info, stat.S_ISREG):
                        candidates.append((info.st_mtime_ns, entry.path))
                except OSError:
                    continue
            found = {}
            for _, path in sorted(candidates, reverse=True)[:96]:
                try:
                    item = session(Path(path))
                    if item is not None:
                        found.setdefault(item["id"], item)
                except (OSError, ValueError, OverflowError):
                    continue
            self.cached, self.expires = found, monotonic() + 2
            return found
