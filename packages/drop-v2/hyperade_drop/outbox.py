"""Explicit, expiring file grants; neither directory is a download namespace."""

import math
import os
import secrets
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from .fs import Directory, is_plain_local
from .protocol import MAX_FILE, SHARE_ID, TEMP_PREFIX, DownloadBody, DropError, plain_segment, range_bounds

INDEX = "index.json"
INDEX_LIMIT = 1 << 20
MAX_SHARES = 512
DEFAULT_TTL = 86400
MAX_TTL = 604800
MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".pdf": "application/pdf", ".txt": "text/plain",
    ".json": "application/json", ".csv": "text/csv", ".zip": "application/zip",
    ".mp4": "video/mp4", ".mp3": "audio/mpeg", ".svg": "image/svg+xml", ".html": "text/html",
}
PREVIEWABLE = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf", "text/plain"})
ATTACHMENT = "attachment; filename*=UTF-8''"


def valid_name(name, sensitive_segment):
    return (isinstance(name, str) and len(name) <= 255 and plain_segment(name) and "\x7f" not in name
            and len(name.encode("utf-8")) <= 255 and not sensitive_segment(name)
            and name.casefold() != INDEX and not name.casefold().startswith(TEMP_PREFIX))


def _mime(name):
    return MIME.get(Path(name).suffix.lower(), "application/octet-stream")


def download_headers(name):
    return {"Content-Type": _mime(name), "Content-Disposition": ATTACHMENT + quote(name, safe=""),
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store", "Accept-Ranges": "bytes"}


def _identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


class Outbox:
    def __init__(self, directory, drop, *, sensitive_segment, clock=time.time):
        self.directory, self.drop = Path(directory), Path(drop)
        self.sensitive_segment, self.clock = sensitive_segment, clock
        self.lock = threading.RLock()

    def _root_safe(self, root):
        return root.is_absolute() and not any(self.sensitive_segment(part) for part in root.parts[1:])

    @contextmanager
    def _index(self):
        if not self._root_safe(self.directory) or not is_plain_local(self.directory.parent):
            raise DropError(403, "Unsafe outbox directory")
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            with Directory(self.directory) as directory:
                if (not self._root_safe(directory.path) or os.path.normcase(directory.path) == os.path.normcase(self.drop)
                        or self.drop.exists() and os.path.samefile(directory.path, self.drop)):
                    raise DropError(403, "Unsafe outbox directory")
                try:
                    rows = directory.read_json(INDEX, INDEX_LIMIT)
                except FileNotFoundError:
                    rows = {}
                if not isinstance(rows, dict) or len(rows) > MAX_SHARES:
                    raise ValueError("Invalid outbox index")
                yield directory, rows
        except (OSError, ValueError, OverflowError, RecursionError):
            raise DropError(500, "Outbox is unavailable") from None

    def _open(self, source, name):
        if source not in ("drop", "outbox") or not valid_name(name, self.sensitive_segment):
            raise DropError(400, "Invalid share source or filename")
        root = self.drop if source == "drop" else self.directory
        path = root / name
        try:
            with Directory(root) as directory:
                if not self._root_safe(root) or not self._root_safe(directory.path):
                    raise PermissionError
                if not is_plain_local(path, file=True):
                    # Preserve 404 for absent files, but reject unsafe existing entries.
                    directory.file_stat(name)
                    raise PermissionError
                return directory.open_file(name)
        except FileNotFoundError:
            raise DropError(404, "Unknown file") from None
        except OSError:
            raise DropError(403, "Unsafe share file") from None

    def share(self, payload):
        if not isinstance(payload, dict) or not {"source", "name"} <= payload.keys() <= {"source", "name", "ttl_seconds"}:
            raise DropError(400, "Expected source, name and optional ttl_seconds")
        source, name, ttl = payload["source"], payload["name"], payload.get("ttl_seconds", DEFAULT_TTL)
        if type(ttl) is not int or not 0 < ttl <= MAX_TTL:
            raise DropError(400, "Invalid share TTL")
        with self.lock, self._index() as (directory, rows), self._open(source, name) as stream:
            now = self.clock()
            active = {key: row for key, row in rows.items() if self._live(key, row, now)}
            if len(active) >= MAX_SHARES:
                raise DropError(429, "Too many active shares")
            signature = _identity(os.fstat(stream.fileno()))
            if not 0 <= signature[2] <= MAX_FILE:
                raise DropError(413, "Share exceeds size limit")
            share_id = secrets.token_hex(16)
            while share_id in rows:
                share_id = secrets.token_hex(16)
            row = {"name": name, "source": source, "identity": signature,
                   "created_at": now, "expires_at": now + ttl}
            active[share_id] = row
            directory.replace_json(INDEX, active)
            return self._item(share_id, row)

    def _live(self, key, row, now):
        return (isinstance(key, str) and SHARE_ID.fullmatch(key) and isinstance(row, dict)
                and row.get("source") in ("drop", "outbox")
                and valid_name(row.get("name"), self.sensitive_segment)
                and all(type(row.get(x)) in (int, float) and math.isfinite(row[x])
                        for x in ("created_at", "expires_at"))
                and now < row["expires_at"]
                and isinstance(row.get("identity"), list) and len(row["identity"]) == 4
                and all(type(x) is int for x in row["identity"]) and 0 <= row["identity"][2] <= MAX_FILE)

    @staticmethod
    def _item(share_id, row):
        mime = _mime(row["name"])
        return {"share_id": share_id, "name": row["name"], "size": row["identity"][2], "mime": mime,
                "created_at": row["created_at"], "expires_at": row["expires_at"], "previewable": mime in PREVIEWABLE}

    def list(self):
        items = []
        with self.lock, self._index() as (_, rows):
            now = self.clock()
            for key, row in rows.items():
                if self._live(key, row, now):
                    try:
                        with self._open(row["source"], row["name"]) as stream:
                            if _identity(os.fstat(stream.fileno())) == row["identity"]:
                                items.append(self._item(key, row))
                    except DropError:
                        continue
        return {"items": sorted(items, key=lambda item: item["created_at"], reverse=True)}

    def revoke(self, share_id):
        with self.lock, self._index() as (directory, rows):
            row = rows.pop(share_id, None)
            if not self._live(share_id, row, float("-inf")):
                raise DropError(404, "Unknown share")
            directory.replace_json(INDEX, rows)
            if row["source"] == "outbox" and not any(
                self._live(key, other, self.clock()) and other["source"] == "outbox"
                and other["identity"] == row["identity"] for key, other in rows.items()
            ):
                try:
                    directory.remove_file(row["name"], lambda info: _identity(info) == row["identity"])
                except FileNotFoundError:
                    pass
                except OSError:
                    return {"ok": True, "cleanup_failed": True}
        return {"ok": True}

    def download(self, share_id, range_value):
        if not isinstance(share_id, str) or not SHARE_ID.fullmatch(share_id):
            raise DropError(404, "Unknown share")
        with self.lock, self._index() as (_, rows):
            row = rows.get(share_id)
            if not self._live(share_id, row, self.clock()):
                raise DropError(404, "Unknown share")
            try:
                stream = self._open(row["source"], row["name"])
            except DropError:
                raise DropError(404, "Unknown share") from None
            try:
                identity = row["identity"]
                if _identity(os.fstat(stream.fileno())) != identity:
                    raise DropError(404, "Unknown share")
                size = identity[2]
                headers = download_headers(row["name"])
                try:
                    start, end = range_bounds(range_value, size)
                except DropError:
                    stream.close()
                    return 416, dict(headers, **{"Content-Range": f"bytes */{size}"}), b""
                if range_value is not None:
                    headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
                stream.seek(start)

                def checked_read(count):
                    if _identity(os.fstat(stream.fileno())) != identity:
                        raise OSError("Shared file changed during download")
                    block = stream.read(count)
                    # Check before emitting this block, especially the last one:
                    # the transport must close with bytes still outstanding.
                    if _identity(os.fstat(stream.fileno())) != identity:
                        raise OSError("Shared file changed during download")
                    return block

                return (206 if range_value is not None else 200), headers, DownloadBody(end - start, checked_read, stream.close)
            except BaseException:
                stream.close()
                raise
