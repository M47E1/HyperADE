"""Wire validation for the streaming drop protocol."""

import re
import time

CHUNK_SIZE = 8 << 20
MAX_CHUNK = 16 << 20
MAX_FILE = 100 << 30
BUFFER_SIZE = 64 << 10
IDLE_SECONDS = 15 * 60
MAX_SESSIONS = 16
TEMP_PREFIX = ".hyperade-drop-"
BLOCKED_EXTENSIONS = frozenset({".lnk", ".url", ".scf", ".pif"})
HEADER_SESSION = "X-HyperADE-Drop-Session"
HEADER_OFFSET = "X-HyperADE-Drop-Offset"
SHARE_ID = re.compile(r"[a-f0-9]{32}")

_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$", re.I)
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SESSION = re.compile(r"[a-fA-F0-9]{32}")
NODE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


class DropError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def range_bounds(value, size):
    """Return (start, exclusive end) for one HTTP byte range."""
    if value is None:
        return 0, size
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value, re.I)
    if match and size:
        first, last = match.groups()
        if first:
            start = int(first)
            end = min(size, int(last) + 1) if last else size
            if start < end:
                return start, end
        elif last and int(last):
            return max(0, size - int(last)), size
    raise DropError(416, "Invalid or unsatisfiable byte range")


class DownloadBody:
    """A length-delimited stream whose owner must call close(), even on disconnect."""

    def __init__(self, length, read, close):
        self.length, self.read, self.close = length, read, close

    def write_to(self, output):
        left = self.length
        while left:
            count = min(left, BUFFER_SIZE)
            data = self.read(count)
            if not 0 < len(data) <= count:
                raise OSError("Incomplete download")
            output.write(data)
            left -= len(data)


def reserved(name: str) -> bool:
    return _DEVICE.fullmatch(name.split(".", 1)[0].rstrip(" ")) is not None


def plain_segment(name: str) -> bool:
    return (
        bool(name) and name == name.rstrip(" .") and not _INVALID.search(name)
        and not reserved(name) and not any(0xD800 <= ord(c) <= 0xDFFF for c in name)
    )


def _split(name: str) -> tuple[str, str]:
    stem, dot, ext = name.rpartition(".")
    return (stem, dot + ext) if dot else (name, "")


def _fit(stem: str, tail: str) -> str:
    # The UTF-8 bound also keeps names usable on ordinary POSIX filesystems.
    wide = 320 - len(tail.encode("utf-16-le"))
    narrow = 255 - len(tail.encode("utf-8"))
    if min(wide, narrow) < 0:
        raise DropError(400, "Filename extension is too long")
    head = []
    for char in stem:
        wide -= 4 if ord(char) > 0xFFFF else 2
        narrow -= len(char.encode("utf-8"))
        if min(wide, narrow) < 0:
            break
        head.append(char)
    return "".join(head).rstrip(" .") + tail


def collision_name(name: str, number: int) -> str:
    stem, ext = _split(name)
    candidate = _fit(stem, f" ({number}){ext}")
    return candidate.lstrip(" ")


def clean_drop_name(raw: str) -> str:
    if (
        not isinstance(raw, str) or len(raw) > 2048
        or any(0xD800 <= ord(c) <= 0xDFFF for c in raw)
    ):
        raise DropError(400, "Invalid filename")
    leaf = re.split(r"[/\\]", raw)[-1].strip(" ").rstrip(" .")
    if not leaf or leaf.lower().startswith(TEMP_PREFIX):
        raise DropError(400, "Invalid filename")
    name = _INVALID.sub("_", leaf)
    stem, ext = _split(name)
    if ext.lower() in BLOCKED_EXTENSIONS:
        raise DropError(400, "Blocked filename extension")
    if reserved(name):
        stem = "_" + stem
    # Leave room for collision numbering; preserve the original extension.
    if len(ext.encode("utf-16-le")) > 308 or len(ext.encode("utf-8")) > 249:
        raise DropError(400, "Filename extension is too long")
    name = _fit(stem, ext)
    if reserved(name):
        name = _fit("_" + stem, ext)
    if (
        not plain_segment(name) or name.lower().startswith(TEMP_PREFIX)
        or _split(name)[1].lower() in BLOCKED_EXTENSIONS
    ):
        raise DropError(400, "Invalid filename")
    return name


def validate_init(data: dict) -> tuple[str, int]:
    if not isinstance(data, dict) or data.keys() != {"name", "size"}:
        raise DropError(400, "Expected name and size")
    size = data["size"]
    if type(size) is not int or size <= 0:
        raise DropError(400, "Invalid file size")
    if size > MAX_FILE:
        raise DropError(413, "File exceeds size limit")
    return clean_drop_name(data["name"]), size


def checked_session(value: str) -> str:
    if not isinstance(value, str) or not _SESSION.fullmatch(value):
        raise DropError(400, "Invalid session ID")
    return value.lower()


def validate_session_id(data: dict) -> str:
    if not isinstance(data, dict) or data.keys() != {"session_id"}:
        raise DropError(400, "Expected session_id")
    return checked_session(data["session_id"])


def _decimal(value, field: str) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        digits = value.lstrip("0")
        if len(digits) <= 20:
            return int(digits or "0")
        if field == "chunk size":
            raise DropError(413, "Chunk exceeds size limit")
    raise DropError(400, f"Invalid {field}")


def chunk_bounds(offset, size) -> None:
    if type(offset) is not int or offset < 0:
        raise DropError(400, "Invalid chunk offset")
    if type(size) is not int or size <= 0:
        raise DropError(400, "Invalid chunk size")
    if size > MAX_CHUNK:
        raise DropError(413, "Chunk exceeds size limit")


def validate_chunk_headers(session_id, offset, content_length, content_type,
                           transfer_encoding) -> tuple[str, int, int]:
    if not isinstance(content_type, str) or content_type.lower() != "application/octet-stream":
        raise DropError(415, "Expected application/octet-stream")
    if transfer_encoding is not None:
        raise DropError(400, "Transfer-Encoding is not supported")
    session_id = checked_session(session_id)
    offset = _decimal(offset, "chunk offset")
    size = _decimal(content_length, "chunk size")
    chunk_bounds(offset, size)
    return session_id, offset, size


class ChunkInput:
    """Read at most the declared body length, never into a following request."""

    def __init__(self, stream, sock, size, timeout=90):
        chunk_bounds(0, size)
        self.reader = getattr(stream, "read1", stream.read)
        self.sock = sock
        self.remaining = size
        self.deadline = time.monotonic() + timeout

    def read(self, limit=BUFFER_SIZE) -> bytes:
        count = min(limit, self.remaining, BUFFER_SIZE)
        if count <= 0:
            return b""
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise DropError(408, "Chunk deadline exceeded")
        old = self.sock.gettimeout() if self.sock is not None else None
        try:
            if self.sock is not None:
                self.sock.settimeout(min(remaining, 15))
            data = self.reader(count)
        except TimeoutError:
            raise DropError(408, "Chunk read timed out") from None
        finally:
            if self.sock is not None:
                self.sock.settimeout(old)
        if time.monotonic() >= self.deadline:
            raise DropError(408, "Chunk deadline exceeded")
        if not isinstance(data, bytes) or not 0 < len(data) <= count:
            raise DropError(400, "Invalid or incomplete chunk body")
        self.remaining -= len(data)
        return data
