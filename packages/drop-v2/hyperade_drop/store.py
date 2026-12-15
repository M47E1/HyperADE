"""Thread-safe upload session API; HTTP routing belongs to the caller."""

import bisect
import os
import re
import secrets
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .fs import Directory, Part, sweep_part
from .protocol import (
    BUFFER_SIZE, CHUNK_SIZE, IDLE_SECONDS, MAX_SESSIONS, NODE_ID, TEMP_PREFIX,
    DropError, checked_session, chunk_bounds, collision_name, plain_segment, validate_init,
)

_PART_NAME = re.compile(re.escape(TEMP_PREFIX) + r"[^/\\]+\.part", re.I)


@dataclass
class _Session:
    name: str
    size: int
    part: Part
    touched: float
    received: int = 0
    busy: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)


class DropSessionStore:
    def __init__(self, directory, *, node_id="local", idle_seconds=IDLE_SECONDS,
                 max_sessions=MAX_SESSIONS, scan_orphans=True, clock=time.monotonic):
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
            self.reap()

    def _lookup(self, session_id):
        session = self._sessions.get(session_id)
        if session is None or session.cancel_event.is_set():
            raise DropError(404, "Unknown session")
        if not session.busy and self.clock() - session.touched >= self.idle_seconds:
            self._discard(session_id)
            raise DropError(404, "Unknown session")
        return session

    def _discard(self, session_id):
        session = self._sessions.pop(session_id)
        try:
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
                self._sessions[session_id] = _Session(name, size, part, self.clock())
                break
            else:
                raise DropError(503, "Could not allocate upload session")
        return 201, dict(session_id=session_id, node_id=self.node_id, name=name,
                         size=size, chunk_size=CHUNK_SIZE)

    def status(self, session_id):
        session_id = checked_session(session_id)
        with self._lock:
            session = self._lookup(session_id)
            if not session.busy:
                session.touched = self.clock()
            return 200, dict(ok=True, session_id=session_id, node_id=self.node_id, name=session.name,
                             size=session.size, received=session.received, chunk_size=CHUNK_SIZE, busy=session.busy)

    def chunk(self, session_id, offset, size, source):
        session_id = checked_session(session_id)
        chunk_bounds(offset, size)
        with self._lock:
            session = self._lookup(session_id)
            if session.busy or offset != session.received:
                raise DropError(409, "Unexpected chunk offset or active chunk")
            if size > session.size - offset:
                raise DropError(413, "Chunk exceeds declared file size")
            session.busy = True

        completed = False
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
                left -= len(data)
            completed = True
        finally:
            with self._lock:
                if session.cancel_event.is_set():
                    self._discard(session_id)
                else:
                    if completed:
                        session.received = offset + size
                    else:
                        try:
                            session.part.rewind(offset)
                        except OSError:
                            self._discard(session_id)
                    session.touched = self.clock()
                    session.busy = False

        if session.cancel_event.is_set():
            raise DropError(409, "Session canceled")
        return 200, dict(ok=True, session_id=session_id, received=offset + size, size=session.size)

    def finish(self, session_id):
        session_id = checked_session(session_id)
        with self._lock:
            session = self._lookup(session_id)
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
                session.part.close()
                return 201, dict(ok=True, node_id=self.node_id, name=name, size=session.size,
                                 saved_at=time.time())
        raise DropError(409, "No available filename")

    def cancel(self, session_id):
        session_id = checked_session(session_id)
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                if session.busy:
                    session.cancel_event.set()
                elif not self._discard(session_id):
                    raise DropError(500, "Could not remove partial file")
        return 200, {"ok": True}

    def _reap_sessions(self):
        now = self.clock()
        for session_id, session in tuple(self._sessions.items()):
            if self._closing or (not session.busy and now - session.touched >= self.idle_seconds):
                if session.busy:
                    session.cancel_event.set()
                else:
                    self._discard(session_id)

    def reap(self, closing=False):
        with self._lock:
            self._closing |= bool(closing)
            self._reap_sessions()
            if not self.scan_orphans:
                return
            live = {session.part.name.lower() for session in self._sessions.values()}
        cutoff = time.time() - self.idle_seconds
        try:
            with Directory(self.directory) as directory, os.scandir(directory.scan_path) as entries:
                for entry in entries:
                    name = entry.name.lower()
                    if name not in live and _PART_NAME.fullmatch(entry.name):
                        try:
                            # Exclude same-store creations after the snapshot; sweep_part
                            # independently checks age, file identity and handle exclusivity.
                            if entry.stat(follow_symlinks=False).st_mtime > cutoff:
                                continue
                            with self._lock:
                                if any(s.part.name.lower() == name for s in self._sessions.values()):
                                    continue
                                sweep_part(directory, entry.name, cutoff)
                        except OSError:
                            pass
        except OSError:
            pass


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
