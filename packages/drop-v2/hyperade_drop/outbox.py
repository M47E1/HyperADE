"""Explicit grants for completed files. A filename is never a download capability."""

import hashlib
import mimetypes
import os
import re
import secrets
import stat
import time
from collections import OrderedDict
from contextlib import ExitStack
from functools import cached_property
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from typing import NamedTuple
from urllib.parse import quote

from .fs import Directory, is_plain_local
from .protocol import BUFFER_SIZE, MAX_FILE, TEMP_PREFIX, DropError, plain_segment

DEFAULT_TTL = 86400
MAX_TTL = 604800
_INDEX = "index.json"
_INDEX_LIMIT = 4 << 20
_VERIFIED_LIMIT = 32  # At most 25 MiB of block digests for 100 GiB grants.
_PREVIEWS = {"image/jpeg", "image/png", "image/webp", "image/gif", "text/plain",
             "text/markdown", "application/pdf", "application/json"}

if os.name == "nt":
    import ctypes as C
    import msvcrt
    from ctypes import wintypes as W

    from .fs import _bind

    class _BasicInfo(C.Structure):
        _fields_ = [
            ("created", C.c_longlong), ("accessed", C.c_longlong), ("written", C.c_longlong),
            ("changed", C.c_longlong), ("attributes", W.DWORD),
        ]

    _basic_info = _bind("GetFileInformationByHandleEx", W.BOOL, W.HANDLE, C.c_int, C.POINTER(_BasicInfo), W.DWORD)


def _handle_stamp(stream):
    fd = stream.fileno()
    info = os.fstat(fd)
    stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if os.name == "nt":
        # Python 3.10 reports creation time as ctime. FileBasicInfo also exposes ChangeTime.
        basic = _BasicInfo()
        try:
            ok = _basic_info(msvcrt.get_osfhandle(fd), 0, C.byref(basic), C.sizeof(basic))
        except OSError:
            return None
        if not ok or basic.changed <= 0:
            return None
        stamp += (basic.created, basic.written, basic.changed, basic.attributes)
    return stamp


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


def _block_size(size):
    # Aim for 1024 digests, but never buffer more than 4 MiB per block.
    span = 1024 * BUFFER_SIZE
    return min(4 << 20, max(1, (size + span - 1) // span) * BUFFER_SIZE)


def _block_digest(stream, length, whole):
    digest = hashlib.sha256()

    def update(data):
        digest.update(data)
        whole.update(data)

    _copy(stream, length, update)
    return digest.digest()


def _fingerprint(stream, grant=None):
    # copy2 can preserve every Windows stat field across an in-place rewrite.
    identity = _identity(os.fstat(stream.fileno()))
    if grant and identity != grant["identity"]:
        raise OSError("Shared file replaced")
    digest = hashlib.sha256()
    size = identity[2]
    # Local outbox files can exceed the Drop limit. Verify those without caching a block table.
    if grant and size <= MAX_FILE:
        packed = bytearray()
        step = _block_size(size)
        for pos in range(0, size, step):
            packed.extend(_block_digest(stream, min(step, size - pos), digest))
        blocks = bytes(packed)
    else:
        blocks = None
        _copy(stream, size, digest.update)
    if _identity(os.fstat(stream.fileno())) != identity:
        raise OSError("File changed while hashing")
    sha256 = digest.hexdigest()
    if grant and sha256 != grant["sha256"]:
        raise OSError("Shared file changed")
    return identity, sha256, blocks


class _Verified(NamedTuple):
    sha256: str
    identity: tuple[int, ...]
    stamp: tuple[int, ...]
    blocks: bytes


class _VerifiedRangeStream:
    """Return the very bytes hashed against the cached digests, never a second disk read."""

    def __init__(self, stream, entry, start, length, on_error):
        self._stream, self._entry, self._on_error = stream, entry, on_error
        self._remaining = length
        self._step = _block_size(entry.identity[2])
        self._block, self._offset = divmod(start, self._step)
        stream.seek(self._block * self._step)
        # Keep small ranges preflighted before headers; otherwise buffer just the first block.
        count = (self._offset + length - 1) // self._step + 1
        if count * self._step > 4 * BUFFER_SIZE:
            count = 1
        self._buf = b"".join(self._load_block() for _ in range(count))

    def _load_block(self):
        length = min(self._step, self._entry.identity[2] - self._block * self._step)
        index = self._block * 32
        try:
            block = self._stream.read(length)
            if len(block) != length:
                raise OSError("Incomplete download")
            if hashlib.sha256(block).digest() != self._entry.blocks[index:index + 32]:
                raise OSError("Shared file changed")
        except OSError:
            self._on_error()
            raise
        self._block += 1
        return block

    def _take(self, size):
        if not size or not self._remaining:
            return b""
        if not self._buf:
            self._buf = self._load_block()
        part = self._buf[self._offset:self._offset + min(size, self._remaining)]
        self._remaining -= len(part)
        self._offset += len(part)
        if not self._remaining or self._offset == len(self._buf):
            self._buf, self._offset = b"", 0
        return part

    def read(self, size=-1):
        want = self._remaining if size < 0 else min(size, self._remaining)
        parts = []
        while want:
            part = self._take(want)
            parts.append(part)
            want -= len(part)
        return b"".join(parts)

    def readinto(self, buf):
        view = memoryview(buf).cast("B")
        part = self._take(len(view))
        view[:len(part)] = part
        return len(part)


class _EvictingStream:
    """Catch failures before a remote reader gets to the per-frame verification callback."""

    def __init__(self, stream, length, on_error):
        self._stream, self._remaining, self._on_error = stream, length, on_error

    def _read(self, size, buf=None):
        want = self._remaining if size < 0 else min(size, self._remaining)
        if not want:
            return b"" if buf is None else 0
        try:
            if buf is None:
                result = self._stream.read(want)
                count = len(result)
            else:
                count = result = self._stream.readinto(buf[:want])
        except OSError:
            self._on_error()
            raise
        if not count:
            self._on_error()
        self._remaining -= count
        return result

    def read(self, size=-1):
        return self._read(size)

    def readinto(self, buf):
        view = memoryview(buf).cast("B")
        return self._read(len(view), view)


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

    def __init__(self, stack, stream, length, verify=None, *, on_error=None):
        self.stack, self.stream, self.length, self.verify = stack, stream, length, verify
        self._on_error = on_error

    def write_to(self, write):
        try:
            _copy(self.stream, self.length, write, self.verify)
        except OSError:
            if self._on_error:
                self._on_error()
            raise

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
        self._verified: OrderedDict[str, _Verified] = OrderedDict()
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
        live = {}
        for sid, row in self._grants.items():
            if row["expires_at"] > now:
                live[sid] = row
            else:
                self._verified.pop(sid, None)
        return live

    def _save(self, grants):
        with Directory(self.directory) as folder:
            folder.write_json(_INDEX, grants, _INDEX_LIMIT)
        self._grants = grants
        for sid in self._verified.keys() - grants.keys():
            del self._verified[sid]

    def _evict_verified(self, sid, expected_entry):
        with self._lock:
            if self._verified.get(sid) is expected_entry:
                self._verified.pop(sid, None)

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
                identity, digest, _ = _fingerprint(stream)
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
                self._verified.pop(sid, None)
                raise DropError(404, "Unknown share")
            entry = self._verified.get(sid)

        def evict():
            nonlocal entry
            if entry is not None:
                self._evict_verified(sid, entry)
                entry = None

        name, expected = row["name"], row["identity"]
        status, headers, start, length = download_headers(name, expected[2], byte_range)
        with ExitStack() as stack:
            try:
                folder = stack.enter_context(Directory(self._root(row["source"], name)))
                stream = stack.enter_context(folder.open_read(name))

                def check():
                    if (self._grants.get(sid) is not row or row["expires_at"] <= self.clock()
                            or _identity(os.fstat(stream.fileno())) != expected
                            or _identity(folder.file_stat(name)) != expected):
                        raise OSError("Shared file no longer available")

                def verify():
                    try:
                        check()
                    except OSError:
                        evict()
                        raise

                if status == 416:
                    check()
                    return status, headers, Download(stack.pop_all(), stream, 0, verify)

                stamp = _handle_stamp(stream)
                if (status == 206 and entry is not None and entry.stamp == stamp
                        and entry.sha256 == row["sha256"] and entry.identity == tuple(expected)):
                    check()
                    body = _VerifiedRangeStream(stream, entry, start, length, evict)
                    check()
                    with self._lock:
                        if self._verified.get(sid) is entry:
                            self._verified.move_to_end(sid)
                else:
                    evict()
                    _, _, blocks = _fingerprint(stream, row)
                    with self._lock:
                        check()
                        if stamp is not None and blocks is not None:
                            entry = _Verified(row["sha256"], tuple(expected), stamp, blocks)
                            self._verified[sid] = entry
                            self._verified.move_to_end(sid)
                            if len(self._verified) > _VERIFIED_LIMIT:
                                self._verified.popitem(last=False)
                    stream.seek(start)
                    body = _EvictingStream(stream, length, evict) if entry is not None else stream
                return status, headers, Download(stack.pop_all(), body, length, verify, on_error=evict)
            except OSError:
                evict()
                raise DropError(404, "Shared file unavailable") from None
