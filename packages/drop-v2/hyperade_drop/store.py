"""Thread-safe upload session API; HTTP routing belongs to the caller."""

import bisect
import hashlib
import os
import re
import secrets
import stat
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from .fs import Directory, Part, sweep_part
from .protocol import (
    BUFFER_SIZE, CHUNK_SIZE, IDLE_SECONDS, MAX_SESSIONS, NODE_ID, TEMP_PREFIX,
    DropError, checked_session, chunk_bounds, collision_name, plain_segment, validate_init,
)

_TEMP_NAME = re.compile(re.escape(TEMP_PREFIX) + r"[^/\\]+\.(?:part|tmp)", re.I)
_CHECKPOINT = re.compile(re.escape(TEMP_PREFIX) + r"([0-9a-f]{32})\.part(\.meta)?")


@dataclass
class _Session:
    name: str
    size: int
    part: Part
    expires_at: float = 0
    received: int = 0
    pending_hash: str | None = None
    digest: object = field(default_factory=hashlib.sha256)
    busy: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def verify_prefix(self):
        digest = hashlib.sha256()
        os.lseek(self.part.fd, 0, os.SEEK_SET)
        left = self.received
        while left and not self.cancel_event.is_set():
            block = os.read(self.part.fd, min(left, BUFFER_SIZE))
            if not block:
                return False
            digest.update(block)
            left -= len(block)
        if self.cancel_event.is_set() or digest.hexdigest() != self.pending_hash:
            return False
        self.part.rewind(self.received)
        self.digest = digest
        return True

    def save(self, session_id, expires_at, advance=0, digest=None):
        received = self.received + advance
        digest = digest or self.digest
        try:
            info = os.fstat(self.part.fd)
            self.part.directory.write_json(self.part.name + ".meta", dict(
                session_id=session_id, name=self.name, size=self.size, received=received,
                chunk_size=CHUNK_SIZE, expires_at=expires_at, identity=[info.st_dev, info.st_ino],
                prefix_sha256=digest.hexdigest(),
            ))
        except OSError:
            if advance:
                self.part.rewind(self.received)
            raise DropError(500, "Could not save upload checkpoint") from None
        self.expires_at, self.received, self.digest = expires_at, received, digest

    def remove_meta(self):
        with suppress(FileNotFoundError):
            self.part.directory.unlink(self.part.name + ".meta")


class DropSessionStore:
    def __init__(self, directory, *, node_id="local", idle_seconds=IDLE_SECONDS,
                 max_sessions=MAX_SESSIONS, scan_orphans=True, clock=time.time):
        if not isinstance(node_id, str) or not NODE_ID.fullmatch(node_id):
            raise ValueError("Invalid node ID")
        if idle_seconds <= 0 or type(max_sessions) is not int or max_sessions <= 0:
            raise ValueError("Invalid session limits")
        self.directory = Path(directory)
        try:
            with Directory(self.directory):
                pass
        except (OSError, ValueError):
            raise DropError(400, "Unsafe receive directory") from None
        self.node_id = node_id
        self.idle_seconds = idle_seconds
        self.max_sessions = min(max_sessions, MAX_SESSIONS)
        self.scan_orphans = scan_orphans
        self.clock = clock
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.RLock()
        self._closing = False
        if scan_orphans:
            self._scan(recover=True)

    def _checkpoint(self, session_id):
        # Take the same exclusive lock as a writer before inspecting either file.
        name = f"{TEMP_PREFIX}{session_id}.part"
        part = Part(self.directory, name, resume=True)
        session = None
        try:
            data = part.directory.read_json(name + ".meta")
            filename, size = validate_init({"name": data["name"], "size": data["size"]})
            received, expiry, prefix = data["received"], data["expires_at"], data["prefix_sha256"]
            info = os.fstat(part.fd)
            if (data["session_id"] != session_id or filename != data["name"] or data["chunk_size"] != CHUNK_SIZE
                    or data["identity"] != [info.st_dev, info.st_ino]
                    or type(received) is not int or not 0 <= received <= min(size, info.st_size)
                    or not re.fullmatch("[0-9a-f]{64}", prefix)
                    or type(expiry) not in (int, float) or not self.clock() < expiry < float("inf")):
                raise ValueError("Invalid or expired checkpoint")
            session = _Session(filename, size, part, expiry, received, pending_hash=prefix)
            return session
        except (FileNotFoundError, KeyError, TypeError, ValueError, RecursionError, DropError):
            part.discard()
            with suppress(FileNotFoundError):
                part.directory.unlink(name + ".meta")
        finally:
            if session is None:
                part.close()

    @contextmanager
    def _ready(self, session_id):
        """Yield under the store lock, but never hold it while hashing a restored file."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.cancel_event.is_set():
                raise DropError(404, "Unknown session")
            if not session.busy and self.clock() >= session.expires_at:
                self._discard(session_id)
                raise DropError(404, "Unknown session")
            if session.pending_hash is None:
                yield session
                return
            if session.busy:
                raise DropError(409, "Verifying upload checkpoint")
            session.busy = True

        try:
            valid = session.verify_prefix()
        except OSError:
            valid = None  # Transient I/O failure: keep the checkpoint for retry.
        with self._lock:
            session.busy = False
            if valid is False or session.cancel_event.is_set():
                self._discard(session_id)
                raise DropError(404, "Unknown session")
            if self._closing:
                self._sessions.pop(session_id).part.close()
                raise DropError(503, "Drop store is closing")
            if valid is None:
                raise DropError(500, "Could not verify upload checkpoint")
            session.pending_hash = None
            session.expires_at = self.clock() + self.idle_seconds
            yield session

    def _discard(self, session_id):
        session = self._sessions.pop(session_id)
        try:
            session.remove_meta()
            session.part.discard()
        except OSError:
            # Leave unverifiable/unavailable entries for a later safe sweep.
            return False
        finally:
            session.part.close()
        return True

    def init(self, data):
        name, size = validate_init(data)
        with self._lock:
            if self._closing:
                raise DropError(503, "Drop store is closing")
            self._reap_sessions()
            if len(self._sessions) >= self.max_sessions:
                raise DropError(429, "Too many active drops")
            for _ in range(10):
                session_id = secrets.token_hex(16)
                try:
                    part = Part(self.directory, f"{TEMP_PREFIX}{session_id}.part")
                except FileExistsError:
                    continue
                except OSError:
                    raise DropError(500, "Could not create partial file") from None
                session = self._sessions[session_id] = _Session(name, size, part)
                try:
                    session.save(session_id, self.clock() + self.idle_seconds)
                except DropError:
                    self._discard(session_id)
                    raise
                break
            else:
                raise DropError(503, "Could not allocate upload session")
        return 201, dict(session_id=session_id, node_id=self.node_id, name=name,
                         size=size, chunk_size=CHUNK_SIZE)

    def status(self, session_id):
        session_id = checked_session(session_id)
        with self._ready(session_id) as session:
            if not session.busy:
                session.save(session_id, self.clock() + self.idle_seconds)
            return 200, dict(ok=True, session_id=session_id, node_id=self.node_id, name=session.name,
                             size=session.size, received=session.received, chunk_size=CHUNK_SIZE, busy=session.busy,
                             prefix_sha256=session.digest.hexdigest())

    def chunk(self, session_id, offset, size, source):
        session_id = checked_session(session_id)
        chunk_bounds(offset, size)
        with self._ready(session_id) as session:
            if session.busy or offset != session.received:
                raise DropError(409, "Unexpected chunk offset or active chunk")
            if size > session.size - offset:
                raise DropError(413, "Chunk exceeds declared file size")
            session.busy = True

        digest = session.digest.copy()
        try:
            left = size
            while left:
                if session.cancel_event.is_set():
                    raise DropError(409, "Session canceled")
                count = min(left, BUFFER_SIZE)
                try:
                    data = source.read(count)
                except TimeoutError:
                    raise DropError(408, "Chunk read timed out") from None
                except OSError:
                    raise DropError(400, "Could not read chunk body") from None
                if not isinstance(data, bytes) or not 0 < len(data) <= count:
                    raise DropError(400, "Invalid or incomplete chunk body")
                try:
                    session.part.write(data)
                except OSError:
                    raise DropError(500, "Could not write chunk") from None
                digest.update(data)
                left -= len(data)
        finally:
            with self._lock:
                self._end_chunk(session_id, session, size, digest if not left else None)
        return 200, dict(ok=True, session_id=session_id, received=offset + size, size=session.size)

    def _end_chunk(self, session_id, session, size, digest):
        """Commit or roll back under the same lock as cancel. Idle time starts here."""
        session.busy = False
        if session.cancel_event.is_set():
            self._discard(session_id)
            raise DropError(409, "Session canceled")
        expiry = self.clock() + self.idle_seconds
        try:
            if digest is None:
                session.part.rewind(session.received)
                session.save(session_id, expiry)
            else:
                session.save(session_id, expiry, size, digest)
        except OSError:
            self._discard(session_id)
            raise DropError(500, "Could not roll back chunk") from None
        finally:
            if self._closing and session_id in self._sessions:
                self._sessions.pop(session_id).part.close()

    def finish(self, session_id):
        session_id = checked_session(session_id)
        with self._ready(session_id) as session:
            if session.busy or session.received != session.size:
                raise DropError(409, "Upload is incomplete")
            for number in range(1000):
                name = session.name if number == 0 else collision_name(session.name, number)
                try:
                    session.part.commit(name)
                except FileExistsError:
                    continue
                except OSError:
                    self._discard(session_id)
                    raise DropError(500, "Could not publish received file") from None
                self._sessions.pop(session_id)
                with suppress(OSError):
                    session.remove_meta()
                session.part.close()
                return 201, dict(ok=True, node_id=self.node_id, name=name, size=session.size,
                                 saved_at=time.time())
        raise DropError(409, "No available filename")

    def cancel(self, session_id):
        session_id = checked_session(session_id)
        with self._lock:
            session = self._sessions.get(session_id)
            try:
                if session is None:
                    # An overflow checkpoint may not be resident in this store.
                    with suppress(FileNotFoundError):
                        session = self._checkpoint(session_id)
                        if session:
                            self._sessions[session_id] = session
                if session and session.busy:
                    session.remove_meta()
                    session.cancel_event.set()
                elif session and not self._discard(session_id):
                    raise DropError(500, "Could not remove partial file")
            except OSError:
                raise DropError(500, "Could not cancel upload") from None
        return 200, {"ok": True}

    def _reap_sessions(self):
        now = self.clock()
        for session_id, session in tuple(self._sessions.items()):
            if self._closing or (not session.busy and now >= session.expires_at):
                if session.busy:
                    session.cancel_event.set()
                else:
                    self._discard(session_id)

    def close(self):
        """Release handles for a restart, preserving committed checkpoints."""
        with self._lock:
            self._closing = True
            for sid, session in tuple(self._sessions.items()):
                if not session.busy:
                    with suppress(OSError):
                        self._sessions.pop(sid).part.close()

    def reap(self, closing=False):
        with self._lock:
            self._closing |= bool(closing)
            self._reap_sessions()
        if self.scan_orphans:
            self._scan()

    def _scan(self, *, recover=False):
        cutoff = time.time() - self.idle_seconds
        with suppress(OSError), Directory(self.directory) as folder, os.scandir(folder.scan_path) as entries:
            for entry in entries:
                name = entry.name
                match = _CHECKPOINT.fullmatch(name)
                if match and match[1] in self._sessions:
                    continue
                with suppress(OSError):
                    if match and not match[2]:
                        session = self._checkpoint(match[1])
                        if session is None:
                            continue
                        if recover and len(self._sessions) < self.max_sessions:
                            self._sessions[match[1]] = session
                        else:
                            session.part.close()
                    elif match:
                        try:
                            folder.file_stat(name[:-5])
                        except FileNotFoundError:
                            sweep_part(folder, name, float("inf"))
                    elif _TEMP_NAME.fullmatch(name):
                        sweep_part(folder, name, cutoff)


def recent_files(root, *, limit=25, scan_limit=20000, budget_seconds=0.2) -> tuple[list[dict], bool]:
    """Return recent plain files and whether the scan was incomplete."""
    if limit < 0 or scan_limit < 0 or budget_seconds < 0:
        raise ValueError("Invalid listing limits")
    if limit == 0:
        return [], False
    deadline = time.monotonic() + budget_seconds
    latest: list[tuple[int, str, int]] = []
    truncated = False
    try:
        with Directory(Path(root)) as directory, os.scandir(directory.scan_path) as entries:
            for index, entry in enumerate(entries):
                if index >= scan_limit or time.monotonic() >= deadline:
                    truncated = True
                    break
                name = entry.name
                if name.lower().startswith(TEMP_PREFIX) or not plain_segment(name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400:
                    bisect.insort(latest, (info.st_mtime_ns, name, info.st_size))
                    if len(latest) > limit:
                        latest.pop(0)
    except (OSError, ValueError):
        return [], True
    return [
        {"name": name, "size": size, "mtime": ns / 1_000_000_000}
        for ns, name, size in reversed(latest)
    ], truncated
