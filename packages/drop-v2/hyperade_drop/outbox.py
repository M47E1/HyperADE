"""Explicit grants for completed files. A filename is never a download capability."""

import hashlib
import mimetypes
import os
import re
import secrets
import stat
import time
from contextlib import ExitStack
from functools import cached_property
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from urllib.parse import quote

from .fs import Directory, is_plain_local
from .protocol import BUFFER_SIZE, TEMP_PREFIX, DropError, plain_segment

DEFAULT_TTL = 86400
MAX_TTL = 604800
_INDEX = "index.json"
_INDEX_LIMIT = 4 << 20
_PREVIEWS = {"image/jpeg", "image/png", "image/webp", "image/gif", "text/plain",
             "text/markdown", "application/pdf", "application/json"}


def _identity(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("Not a single regular file")
    # Windows stat and fstat disagree on ctime after a rename; use creation time there.
    stamp = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp]


def _copy(stream, length, write, verify=None):
    buffer = memoryview(bytearray(BUFFER_SIZE))
    while length:
        count = stream.readinto(buffer[:length])
        if not count:
            raise OSError("Incomplete download")
        if verify:
            verify()
        write(buffer[:count])
        length -= count


def _fingerprint(stream, grant=None):
    # copy2 can preserve every Windows stat field across an in-place rewrite.
    identity = _identity(os.fstat(stream.fileno()))
    if grant and identity != grant["identity"]:
        raise OSError("Shared file replaced")
    digest = hashlib.sha256()
    _copy(stream, identity[2], digest.update)
    if _identity(os.fstat(stream.fileno())) != identity:
        raise OSError("File changed while hashing")
    sha256 = digest.hexdigest()
    if grant and sha256 != grant["sha256"]:
        raise OSError("Shared file changed")
    return identity, sha256


def _mime(name):
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def download_headers(name, size, byte_range):
    """Derive the response locally on either side of the proxy."""
    headers = {"Content-Type": _mime(name), "Accept-Ranges": "bytes",
               "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
               "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"}
    if byte_range is None:
        return 200, headers, 0, size
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", byte_range)
    if match and (match[1] or match[2]):
        start = int(match[1]) if match[1] else max(0, size - int(match[2]))
        end = min(size - 1, int(match[2])) if match[1] and match[2] else size - 1
        if start <= end:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            return 206, headers, start, end - start + 1
    headers["Content-Range"] = f"bytes */{size}"
    return 416, headers, 0, 0


class Download:
    """Own the open file or upstream exchange until the final downstream write."""

    def __init__(self, stack, stream, length, verify=None):
        self.stack, self.stream, self.length, self.verify = stack, stream, length, verify

    def write_to(self, write):
        _copy(self.stream, self.length, write, self.verify)

    def send(self, handler, status, headers):
        with self.stack:
            try:
                handler.send_response(status)
                for name, value in headers.items():
                    handler.send_header(name, value)
                handler.send_header("Content-Length", str(self.length))
                handler.end_headers()
                self.write_to(handler.wfile.write)
            except (OSError, HTTPException):
                # Once headers are sent, a short body must not become a second response.
                handler.close_connection = True


class Outbox:
    def __init__(self, directory, drop_dir, *, sensitive_segment, clock=time.time):
        self.directory, self.drop_dir = Path(directory), Path(drop_dir)
        self.sensitive_segment, self.clock, self._lock = sensitive_segment, clock, Lock()
        if not is_plain_local(self.directory.parent):
            raise DropError(400, "Unsafe outbox parent")
        self.directory.mkdir(mode=0o700, exist_ok=True)
        if (not is_plain_local(self.directory) or not is_plain_local(self.drop_dir)
                or self.directory.samefile(self.drop_dir)):
            raise DropError(400, "Expected a separate local outbox")

    @cached_property
    def _grants(self):
        # Load on first use. A broken index must neither block Node startup nor
        # be mistaken for an empty one and overwritten on the next share.
        try:
            with Directory(self.directory) as folder:
                try:
                    grants = folder.read_json(_INDEX, _INDEX_LIMIT)
                except FileNotFoundError:
                    return {}
            if not isinstance(grants, dict):
                raise ValueError
            for sid, row in grants.items():
                if not isinstance(row, dict) or row.keys() != {
                    "source", "name", "identity", "sha256", "created_at", "expires_at"
                }:
                    raise ValueError
                self._root(row["source"], row["name"])
                identity, created, expires = row["identity"], row["created_at"], row["expires_at"]
                if (not re.fullmatch("[0-9a-f]{32}", sid) or not re.fullmatch("[0-9a-f]{64}", row["sha256"])
                        or not isinstance(identity, list) or len(identity) != 5
                        or not all(type(n) is int for n in identity) or identity[2] < 0
                        or type(created) not in (int, float) or type(expires) not in (int, float)
                        or not 0 <= created < expires <= created + MAX_TTL):
                    raise ValueError
            return grants
        except (OSError, ValueError, TypeError, RecursionError, DropError):
            raise DropError(503, "Outbox index unavailable") from None

    def _root(self, source, name):
        if source not in ("drop", "outbox") or not isinstance(name, str) or not plain_segment(name) or "\x7f" in name:
            raise DropError(400, "Invalid source or filename")
        leaf = name.casefold()
        if (self.sensitive_segment(name) or leaf.startswith(TEMP_PREFIX) or leaf.endswith((".part", ".part.meta"))
                or source == "outbox" and leaf == _INDEX):
            raise DropError(403, "File cannot be shared")
        return self.drop_dir if source == "drop" else self.directory

    def _live(self):
        now = self.clock()
        return {sid: row for sid, row in self._grants.items() if row["expires_at"] > now}

    def _save(self, grants):
        with Directory(self.directory) as folder:
            folder.write_json(_INDEX, grants, _INDEX_LIMIT)
        self._grants = grants

    @staticmethod
    def _item(sid, row):
        mime = _mime(row["name"])
        return dict(share_id=sid, name=row["name"], source=row["source"], size=row["identity"][2],
                    mime=mime, created_at=row["created_at"], expires_at=row["expires_at"],
                    previewable=mime in _PREVIEWS)

    def items(self):
        with self._lock:
            return [self._item(sid, row) for sid, row in reversed(self._live().items())]

    def share(self, data, *, allow_drop=False):
        if not isinstance(data, dict) or data.keys() - {"source", "name", "ttl_seconds"}:
            raise DropError(400, "Expected source, name and optional ttl_seconds")
        source, name, ttl = data.get("source"), data.get("name"), data.get("ttl_seconds", DEFAULT_TTL)
        if source == "drop" and not allow_drop:
            raise DropError(403, "Local desktop session required")
        if type(ttl) is not int or not 1 <= ttl <= MAX_TTL:
            raise DropError(400, "Invalid share lifetime")
        root = self._root(source, name)
        with ExitStack() as stack:
            try:
                folder = stack.enter_context(Directory(root))
                stream = stack.enter_context(folder.open_read(name))
                identity, digest = _fingerprint(stream)
                stack.enter_context(self._lock)
                if _identity(folder.file_stat(name)) != identity:
                    raise OSError("File replaced")
            except FileNotFoundError:
                raise DropError(404, "File not found") from None
            except OSError:
                raise DropError(403, "Unsafe file") from None
            sid, now = secrets.token_hex(16), self.clock()
            row = dict(name=name, source=source, identity=identity, sha256=digest, created_at=now, expires_at=now + ttl)
            self._save(self._live() | {sid: row})
            return self._item(sid, row)

    def revoke(self, sid):
        with self._lock:
            grants = self._live()
            row = grants.pop(sid, None)
            if not row:
                raise DropError(404, "Unknown share")
            self._save(grants)
            cleanup = row["source"] == "outbox" and not self._referenced(row)
        return {"ok": True, "file_removed": cleanup and self._remove_unused(row)}

    def _referenced(self, row):
        return any(r["identity"] == row["identity"] for r in self._live().values())

    def _remove_unused(self, row):
        name = row["name"]
        try:
            with Directory(self.directory) as folder, folder.open_read(name, delete=True) as stream:
                _fingerprint(stream, row)
                with self._lock:
                    if self._referenced(row):  # Another share may have arrived while hashing.
                        return False
                    folder.delete_open(name, stream)
                    return True
        except OSError:
            return False  # Revocation has already been persisted.

    def download(self, sid, byte_range=None):
        with self._lock:
            row = self._grants.get(sid)
            if not row or row["expires_at"] <= self.clock():
                raise DropError(404, "Unknown share")
        name, expected = row["name"], row["identity"]
        with ExitStack() as stack:
            try:
                folder = stack.enter_context(Directory(self._root(row["source"], name)))
                stream = stack.enter_context(folder.open_read(name))

                def verify():
                    if (self._grants.get(sid) is not row or row["expires_at"] <= self.clock()
                            or _identity(os.fstat(stream.fileno())) != expected
                            or _identity(folder.file_stat(name)) != expected):
                        raise OSError("Shared file no longer available")

                _fingerprint(stream, row)
                verify()
                status, headers, start, length = download_headers(name, expected[2], byte_range)
                stream.seek(start)
                return status, headers, Download(stack.pop_all(), stream, length, verify)
            except OSError:
                raise DropError(404, "Shared file unavailable") from None
