"""Mesh v2 authenticated HTTP bodies. The optional backend is never imported at module load."""

import io
import re
import struct
from http.client import HTTPMessage

CIPHER = "chacha20-poly1305"
CONTENT_TYPE = "application/vnd.hyperade.aead.v2"
INNER_TYPE = "X-HyperADE-Inner-Type"
INNER_LENGTH = "X-HyperADE-Inner-Length"
INNER_STATUS = "X-HyperADE-Inner-Status"
HEADER_STREAM_ID = "X-HyperADE-Stream-Id"
BODYLESS_STATUSES = frozenset((204, 205, 304))
STREAM_LIMIT = 1 << 60
FRAME_LIMIT = 1 << 31
MAX_PLAINTEXT = 256 << 10
FINAL = 1
_HEADER = struct.Struct(">BI")
_TAG = 16
_OVERHEAD = _HEADER.size + _TAG


class CryptoUnavailableError(RuntimeError):
    """The optional ChaCha20-Poly1305 implementation is unavailable."""


def _backend(key):
    try:
        from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    except (ImportError, OSError) as exc:
        raise CryptoUnavailableError("Mesh encryption requires cryptography") from exc
    try:
        return ChaCha20Poly1305(key), InvalidTag
    except UnsupportedAlgorithm as exc:
        raise CryptoUnavailableError("ChaCha20-Poly1305 is unavailable") from exc


def is_available() -> bool:
    try:
        _backend(bytes(32))
    except CryptoUnavailableError:
        return False
    return True


def parse_stream_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= STREAM_LIMIT:
        raise ValueError("Invalid mesh stream ID")
    return int(value)


def _fields(*values):
    return b"".join(struct.pack(">I", len(value)) + value for value in values)


def _exact(source, count):
    data = source.read(count)
    if len(data) == count:
        return data
    pending = bytearray(data)
    while len(pending) < count:
        block = source.read(count - len(pending))
        if not block:
            raise ValueError("Truncated mesh body")
        pending.extend(block)
    return bytes(pending)


class FrameCipher:
    """One direction of one HTTP exchange. Sequence numbers are implicit on the wire."""

    def __init__(self, key, session_id, direction, method, raw_target, status, stream_id):
        if (len(session_id) != 16 or direction not in (0, 1) or type(stream_id) is not int
                or not 0 < stream_id < STREAM_LIMIT):
            raise ValueError("Invalid mesh frame context")
        self._cipher, self._invalid_tag = _backend(key)
        self._stream_id = stream_id
        self._prefix = _fields(b"hyperade-aead-v2", session_id, bytes([direction]), method.encode("ascii"),
                               raw_target.encode("utf-8"), struct.pack(">H", status), struct.pack(">Q", stream_id))
        self._seq = 0
        self._finished = False

    def _context(self, flags, size):
        if flags & ~FINAL or size > MAX_PLAINTEXT:
            raise ValueError("Invalid mesh frame header")
        if self._finished or self._seq >= FRAME_LIMIT:
            raise ValueError("Mesh frame sequence exhausted")
        seq = self._seq
        self._seq += 1
        self._finished = bool(flags & FINAL)
        aad = self._prefix + _fields(struct.pack(">I", seq), bytes([flags]), struct.pack(">I", size))
        return struct.pack(">QI", self._stream_id, seq), aad

    def seal(self, plaintext, *, final=False):
        flags, size = FINAL if final else 0, len(plaintext)
        nonce, aad = self._context(flags, size)
        return _HEADER.pack(flags, size) + self._cipher.encrypt(nonce, plaintext, aad)

    def encode(self, source, length, *, block_size=MAX_PLAINTEXT, verify=None):
        """Frame an exact-length body without reading a whole upload or download into memory."""
        if length < 0 or not 0 < block_size <= MAX_PLAINTEXT:
            raise ValueError("Invalid mesh body length")
        if isinstance(source, bytes):
            source = io.BytesIO(source)
        while True:
            block = _exact(source, min(length, block_size))
            if verify:
                verify()
            length -= len(block)
            yield self.seal(block, final=length == 0)
            if not length:
                return

    def decode(self, source, *, wire_length=None, length=None):
        """Never read past Content-Length. Without it the caller supplies an EOF-delimited body."""
        held = b""
        while True:
            if wire_length is not None and wire_length < _OVERHEAD:
                raise ValueError("Truncated mesh body")
            flags, size = _HEADER.unpack(_exact(source, _HEADER.size))
            nonce, aad = self._context(flags, size)  # Check flags and size before any variable read.
            if wire_length is not None:
                wire_length -= size + _OVERHEAD
                if wire_length < 0:
                    raise ValueError("Truncated mesh frame")
            if length is not None:
                length -= size
                if length < 0:
                    raise ValueError("Excess mesh plaintext")
            try:
                block = self._cipher.decrypt(nonce, _exact(source, size + _TAG), aad)
            except self._invalid_tag:
                raise ValueError("Mesh frame authentication failed") from None
            if flags & FINAL:
                if length or (wire_length if wire_length is not None else source.read(1)):
                    raise ValueError("Invalid mesh body end")
                yield held or block
                return
            if length == 0:
                # Fixed-length consumers (notably Drop) commit on their last byte.
                # Withhold it until even a separate empty FINAL has been verified.
                held = held or block
            else:
                yield block

    def reader(self, source, *, wire_length=None, length=None, prime=False):
        frames = self.decode(source, wire_length=wire_length, length=length)
        return io.BufferedReader(_FrameSource(frames, prime))


class _FrameSource(io.RawIOBase):
    """Return at most one authenticated frame per raw read, including on live SSE."""

    def __init__(self, frames, prime):
        self._frames = frames
        self._buffer = memoryview(next(frames) if prime else b"")

    def readable(self):
        return True

    def readinto(self, buffer):
        while not self._buffer:
            block = next(self._frames, None)
            if block is None:
                return 0
            self._buffer = memoryview(block)
        count = min(len(buffer), len(self._buffer))
        buffer[:count] = self._buffer[:count]
        self._buffer = self._buffer[count:]
        return count


def outer_headers(headers, length, *, block_size=MAX_PLAINTEXT, status=None):
    """None denotes the chunked live event stream, not an empty body."""
    if status in BODYLESS_STATUSES and length != 0:
        raise ValueError("Invalid bodyless mesh response length")
    result = {}
    inner = "application/octet-stream"
    skip = ("content-length", "transfer-encoding", INNER_TYPE.lower(), INNER_LENGTH.lower(), INNER_STATUS.lower())
    for key, value in headers.items():
        if key.lower() == "content-type":
            inner = value
        elif key.lower() not in skip:
            result[key] = value
    result.update({"Content-Type": CONTENT_TYPE, INNER_TYPE: inner})
    if status in BODYLESS_STATUSES:
        result[INNER_STATUS] = str(status)
    if length is None:
        result["Transfer-Encoding"] = "chunked"
    else:
        if length < 0 or not 0 < block_size <= MAX_PLAINTEXT:
            raise ValueError("Invalid mesh body length")
        frames = max(1, (length + block_size - 1) // block_size)
        result[INNER_LENGTH] = str(length)
        result["Content-Length"] = str(length + frames * _OVERHEAD)
    return result


def inner_status(outer_status, headers):
    """Unwrap HTTP bodyless statuses transported inside outer 200 to carry an authenticated FINAL frame."""
    statuses = headers.get_all(INNER_STATUS, [])
    if not statuses:
        if outer_status in BODYLESS_STATUSES:
            raise ValueError("Bodyless encrypted mesh status must be wrapped")
        return outer_status
    if len(statuses) != 1 or outer_status != 200 or not re.fullmatch(r"[0-9]{3}", statuses[0]):
        raise ValueError("Invalid encrypted mesh status")
    code = int(statuses[0])
    if code not in BODYLESS_STATUSES:
        raise ValueError("Invalid encrypted mesh status")
    return code


def inner_headers(headers):
    """Restore plaintext framing and retain raw duplicate application headers for downstream checks."""
    types = headers.get_all(INNER_TYPE, [])
    lengths = headers.get_all(INNER_LENGTH, [])
    if (headers.get_all("Content-Type") != [CONTENT_TYPE] or len(types) != 1
            or not re.fullmatch(r"[\x20-\x7e]+", types[0]) or "Content-Encoding" in headers
            or len(lengths) > 1 or lengths and not re.fullmatch(r"[0-9]{1,20}", lengths[0])):
        raise ValueError("Invalid encrypted mesh headers")
    inner = HTTPMessage()
    skip = ("content-type", "content-length", INNER_TYPE.lower(), INNER_LENGTH.lower(), INNER_STATUS.lower())
    for key, value in headers.items():
        if key.lower() not in skip:
            inner[key] = value
    inner["Content-Type"] = types[0]
    if lengths:
        inner["Content-Length"] = lengths[0]
    return inner


class Response:
    """Present authenticated plaintext to existing bounded, line and readinto consumers."""

    def __init__(self, response, cipher, *, status=None):
        headers = response.headers
        self.headers = inner_headers(headers)
        self.status = response.status if status is None else status
        self.length = int(self.headers["Content-Length"]) if "Content-Length" in self.headers else None
        if response.chunked:
            if (headers.get_all("Transfer-Encoding") != ["chunked"] or "Content-Length" in headers
                    or self.length is not None or self.headers.get_content_type() != "text/event-stream"):
                raise ValueError("Invalid encrypted event framing")
        elif (self.headers.get_content_type() == "text/event-stream" or response.length is None
              or headers.get_all("Content-Length") != [str(response.length)] or "Transfer-Encoding" in headers):
            raise ValueError("Invalid encrypted response length")
        if self.status in BODYLESS_STATUSES and self.length != 0:
            raise ValueError("Invalid bodyless encrypted response")
        # Authenticate the status before callers act on it (including 409 and empty 416).
        self._reader = cipher.reader(response, wire_length=response.length, length=self.length, prime=True)

    def getheaders(self):
        return self.headers.items()

    def read(self, size=-1):
        return self._reader.read(size)

    def readline(self, size=-1):
        return self._reader.readline(size)

    def readinto(self, buffer):
        try:
            return self._reader.readinto(buffer)
        except ValueError as exc:
            # A streaming proxy must close, not append an error after sending headers.
            raise OSError("Invalid mesh download") from exc
