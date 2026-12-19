"""Signed ephemeral handshake and directional HMAC request authentication."""

import hashlib
import heapq
import hmac
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace

from . import aead, ed25519
from .signing import (
    HEADER_NONCE, HEADER_TIMESTAMP, VerifyResult, _ReplayCache, _body_hash,
    _fresh, _header_fields, _limits, _node, _stamp_nonce, _target,
)
from .x25519 import shared_secret, x25519

HEADER_SESSION_ID = "X-HyperADE-Session-Id"
HEADER_MAC = "X-HyperADE-MAC"
DEFAULT_TTL_SECONDS = 1800
_HEX = {size: re.compile(rf"[0-9a-f]{{{size}}}") for size in (32, 64, 128)}
_HANDSHAKE = b"hyperade-mesh-handshake-v1\n"
_V2 = b"hyperade-mesh-v2 "


def _hex(value, size):
    if not isinstance(value, str) or not _HEX[size].fullmatch(value):
        raise ValueError("invalid lowercase hexadecimal field")
    return value


def _positive(value):
    if type(value) is not int or value < 1:
        raise ValueError("expected a positive integer")
    return value


def hkdf_sha256(ikm: bytes, *, salt=b"", info=b"", length=32) -> bytes:
    if type(length) is not int or not 0 <= length <= 255 * 32:
        raise ValueError("invalid HKDF output length")
    key = hmac.digest(salt or bytes(32), ikm, "sha256")
    blocks = []
    previous = b""
    for counter in range(1, (length + 31) // 32 + 1):
        previous = hmac.digest(key, previous + info + bytes([counter]), "sha256")
        blocks.append(previous)
    return b"".join(blocks)[:length]


@dataclass(frozen=True)
class ClientHello:
    initiator: str
    responder: str
    timestamp: str
    nonce: str
    ephemeral: str
    signature: str

    def _fields(self):
        _node(self.initiator)
        _node(self.responder)
        if not isinstance(self.timestamp, str) or not isinstance(self.nonce, str):
            raise ValueError("missing handshake timestamp or nonce")
        _stamp_nonce(self.timestamp, self.nonce)
        _hex(self.nonce, 32)
        _hex(self.ephemeral, 64)
        return self.initiator, self.responder, self.timestamp, self.nonce, self.ephemeral

    def _message(self):
        return _HANDSHAKE + b"initiator\n" + "\n".join(self._fields()).encode("ascii")


@dataclass(frozen=True)
class ClientHelloV2(ClientHello):
    version: int
    ciphers: list[str]

    def _message(self):
        if type(self.version) is not int or self.version != 2 or self.ciphers != [aead.CIPHER]:
            raise ValueError("Invalid mesh v2 offer")
        fields = (*self._fields(), ",".join(self.ciphers))
        return b"hyperade-mesh-v2\ninitiator\n" + "\n".join(fields).encode("ascii")


@dataclass(frozen=True)
class ServerHello:
    ephemeral: str
    ttl_seconds: int
    signature: str

    def _fields(self, hello):
        _hex(self.ephemeral, 64)
        _positive(self.ttl_seconds)
        digest = hashlib.sha256(hello._message() + bytes.fromhex(_hex(hello.signature, 128))).hexdigest()
        return f"{digest}\n{self.ephemeral}\n{self.ttl_seconds}"

    def _message(self, hello):
        return _HANDSHAKE + b"responder\n" + self._fields(hello).encode("ascii")


@dataclass(frozen=True)
class ServerHelloV2(ServerHello):
    version: int
    cipher: str

    def _message(self, hello):
        if type(self.version) is not int or self.version != 2 or self.cipher != aead.CIPHER:
            raise ValueError("Invalid mesh v2 selection")
        return b"hyperade-mesh-v2\nresponder\n" + f"{self._fields(hello)}\n{self.cipher}".encode("ascii")


class StreamExhausted(ValueError):
    """A fresh handshake is required before sending another request."""


class _Streams:
    WINDOW = 4096
    MASK = (1 << WINDOW) - 1

    def __init__(self):
        self.lock = threading.Lock()
        self.next_stream_id = 1
        self.max_seen = self.bits = 0

    def exhausted(self):
        with self.lock:
            return self.next_stream_id >= aead.STREAM_LIMIT

    def allocate(self):
        with self.lock:
            if self.next_stream_id >= aead.STREAM_LIMIT:
                raise StreamExhausted("Mesh stream IDs exhausted")
            stream_id = self.next_stream_id
            self.next_stream_id += 1
            return stream_id

    def admit(self, stream_id):
        # Called only under the session store lock, after MAC and nonce verification.
        if type(stream_id) is not int or not 0 < stream_id < aead.STREAM_LIMIT:
            return False
        delta = stream_id - self.max_seen
        if delta > 0:
            self.bits = 0 if delta >= self.WINDOW else (self.bits << delta) & self.MASK
            self.max_seen = stream_id
            delta = 0
        if delta <= -self.WINDOW or self.bits & (1 << -delta):
            return False
        self.bits |= 1 << -delta
        return True


@dataclass(frozen=True)
class Session:
    session_id: str
    session_key: bytes = field(repr=False)
    ttl_seconds: int
    peer_id: str
    _send: bytes = field(repr=False)
    _receive: bytes = field(repr=False)
    aead_i2r: bytes = field(default=b"", repr=False)
    aead_r2i: bytes = field(default=b"", repr=False)
    _streams: _Streams | None = field(default=None, repr=False, compare=False)

    @property
    def version(self):
        return 2 if self._streams is not None else 1

    def frames(self, method, target, stream_id, *, status=0):
        if self.version != 2:
            raise ValueError("Not an encrypted mesh session")
        key = self.aead_r2i if status else self.aead_i2r
        return aead.FrameCipher(key, bytes.fromhex(self.session_id), int(bool(status)), method, target, status, stream_id)


def _derive(private, hello, reply, *, initiator):
    remote_share = reply.ephemeral if initiator else hello.ephemeral
    peer_id = hello.responder if initiator else hello.initiator
    shared = shared_secret(private, bytes.fromhex(remote_share))
    transcript = reply._message(hello)
    if isinstance(hello, ClientHelloV2):
        transcript = hello._message() + bytes.fromhex(hello.signature) + transcript + bytes.fromhex(reply.signature)
        material = hkdf_sha256(shared, salt=hashlib.sha256(transcript).digest(), info=_V2 + b"session", length=48)
        key, sid = material[:32], material[32:].hex()

        def derive(label):
            return hmac.digest(key, _V2 + label, "sha256")

        outgoing, incoming = derive(b"mac_i2r"), derive(b"mac_r2i")
        if not initiator:
            outgoing, incoming = incoming, outgoing
        return Session(sid, key, reply.ttl_seconds, peer_id, outgoing, incoming,
                       derive(b"aead_i2r"), derive(b"aead_r2i"), _Streams())
    digest = hashlib.sha256(transcript).digest()
    material = hkdf_sha256(shared, salt=digest, info=_HANDSHAKE + b"session", length=48)
    key, sid = material[:32], material[32:].hex()
    outgoing = hmac.digest(key, b"hyperade-mesh-v1 initiator-to-responder", "sha256")
    incoming = hmac.digest(key, b"hyperade-mesh-v1 responder-to-initiator", "sha256")
    if not initiator:
        outgoing, incoming = incoming, outgoing
    return Session(sid, key, reply.ttl_seconds, peer_id, outgoing, incoming)


class SessionStore:
    """In-memory TTL and FIFO eviction; acceptance is linearized against revocation."""

    def __init__(self, *, max_sessions=128, clock=time.monotonic):
        self._capacity, self._clock = _positive(max_sessions), clock
        self._entries = OrderedDict()
        self._expiry = []
        self._lock = threading.Lock()

    def _put(self, session, started):
        with self._lock:
            now = self._clock()
            while self._expiry and self._expiry[0][0] <= now:
                expires, key = heapq.heappop(self._expiry)
                entry = self._entries.get(key)
                if entry is not None and entry[1] == expires:
                    del self._entries[key]
            sid = session.session_id
            deadline = started + session.ttl_seconds
            if deadline <= now or sid in self._entries:
                raise ValueError("session expired or already exists")
            if len(self._entries) == self._capacity:
                self._entries.popitem(last=False)
            self._entries[sid] = session, deadline
            heapq.heappush(self._expiry, (deadline, sid))
            if len(self._expiry) > 2 * self._capacity:
                # Revocations and FIFO evictions can leave stale deadlines.
                self._expiry = [(end, key) for key, (_, end) in self._entries.items()]
                heapq.heapify(self._expiry)

    def _get(self, session_id):
        entry = self._entries.get(session_id)
        if entry is None:
            return None
        session, deadline = entry
        if deadline <= self._clock() or (session._streams and session._streams.exhausted()):
            del self._entries[session_id]
            return None
        return session

    def get(self, session_id: str) -> Session | None:
        with self._lock:
            return self._get(session_id)

    def revoke(self, session_id: str) -> bool:
        with self._lock:
            return self._entries.pop(session_id, None) is not None

    def revoke_peer(self, peer_id: str) -> int:
        with self._lock:
            now = self._clock()
            keys = [sid for sid, (session, deadline) in self._entries.items()
                    if session.peer_id == peer_id and deadline > now]
            for sid in keys:
                del self._entries[sid]
            return len(keys)


class ClientHandshake:
    """Build one signed offer, then consume its private ephemeral on finish."""

    def __init__(self, node_id, peer_id, private_seed, peer_public_key, store, *, clock=time.time,
                 max_ttl_seconds=DEFAULT_TTL_SECONDS, handshake_timeout=60, version=1):
        self._store, self._peer_public = store, peer_public_key
        self._max_ttl = _positive(max_ttl_seconds)
        self._timeout = _positive(handshake_timeout)
        self._started = store._clock()
        if _node(node_id) == _node(peer_id):
            raise ValueError("handshake requires two different nodes")
        self._private = secrets.token_bytes(32)
        self._lock = threading.Lock()
        stamp, nonce = _stamp_nonce(int(clock()), None)
        share = x25519(self._private).hex()
        if type(version) is not int or version not in (1, 2):
            raise ValueError("Unknown handshake version")
        fields = node_id, peer_id, stamp, nonce, share, ""
        unsigned = ClientHello(*fields) if version == 1 else ClientHelloV2(*fields, 2, [aead.CIPHER])
        self._hello = replace(unsigned, signature=ed25519.sign(private_seed, unsigned._message()).hex())

    @property
    def hello(self) -> ClientHello:
        return self._hello

    def finish(self, reply: ServerHello) -> Session:
        with self._lock:
            private, self._private = self._private, None
        if private is None or self._store._clock() - self._started >= self._timeout:
            raise ValueError("client handshake already consumed or expired")
        expected = ServerHelloV2 if isinstance(self.hello, ClientHelloV2) else ServerHello
        if type(reply) is not expected:
            raise ValueError("invalid server hello")
        message = reply._message(self.hello)
        if reply.ttl_seconds > self._max_ttl or not ed25519.verify(
            self._peer_public, message, bytes.fromhex(_hex(reply.signature, 128))
        ):
            raise ValueError("server handshake authentication failed")
        session = _derive(private, self.hello, reply, initiator=True)
        self._store._put(session, self._started)
        return session


class SessionAcceptor:
    """Verify each client offer once against the local trusted node registry."""

    def __init__(self, node_id, private_seed, key_lookup, store, *, ttl_seconds=DEFAULT_TTL_SECONDS,
                 skew_seconds=60, max_nonces=4096, clock=time.time):
        _limits(skew_seconds, max_nonces)
        self._node, self._seed, self._lookup, self._store = _node(node_id), private_seed, key_lookup, store
        self._ttl, self._skew, self._clock = _positive(ttl_seconds), skew_seconds, clock
        self._replay = _ReplayCache(max_nonces)

    def accept(self, hello: ClientHello) -> tuple[ServerHello, Session]:
        if not isinstance(hello, ClientHello) or hello.responder != self._node or hello.initiator == self._node:
            raise ValueError("invalid handshake recipient")
        message = hello._message()
        if not _fresh(hello.timestamp, self._clock(), self._skew):
            raise ValueError("stale client hello")
        key = self._lookup(hello.initiator)
        if not ed25519.verify(key, message, bytes.fromhex(_hex(hello.signature, 128))):
            raise ValueError("client handshake authentication failed")
        now = self._clock()
        if not _fresh(hello.timestamp, now, self._skew):
            raise ValueError("stale client hello")
        error = self._replay.admit(key, hello.nonce, int(hello.timestamp) + self._skew, now)
        if error:
            raise ValueError(error)
        started = self._store._clock()
        private = secrets.token_bytes(32)
        share = x25519(private).hex()
        unsigned = (ServerHelloV2(share, self._ttl, "", 2, aead.CIPHER)
                    if isinstance(hello, ClientHelloV2) else ServerHello(share, self._ttl, ""))
        reply = replace(unsigned, signature=ed25519.sign(self._seed, unsigned._message(hello)).hex())
        session = _derive(private, hello, reply, initiator=False)
        self._store._put(session, started)
        return reply, session


def _mac_message(sid, method, path, stamp, nonce, body, content_sha256, metadata_sha256, stream_id):
    method, path = _target(method, path)
    if content_sha256 is not None or metadata_sha256 is not None:
        if body != b"" or (content_sha256 is not None and metadata_sha256 is not None):
            raise ValueError("choose exactly one payload binding")
        mode, digest = (("content", content_sha256) if content_sha256 is not None
                        else ("metadata", metadata_sha256))
        _hex(digest, 64)
    else:
        mode, digest = "body", _body_hash(body)
    if stream_id is not None:
        return (f"hyperade-mesh-mac-v2\n{sid}\n{method}\n{path}\n{stamp}\n{nonce}\n"
                f"{stream_id}\n{mode}\n{digest}").encode("utf-8")
    return f"hyperade-mesh-mac-v1\n{sid}\n{method}\n{path}\n{stamp}\n{nonce}\n{mode}\n{digest}".encode("utf-8")


def sign_session_request(session: Session, method, path, body=b"", *, timestamp=None, nonce=None,
                         content_sha256=None, metadata_sha256=None) -> dict[str, str]:
    stamp, nonce = _stamp_nonce(timestamp, nonce)
    sid = _hex(session.session_id, 32)
    stream_id = session._streams.allocate() if session._streams else None
    message = _mac_message(sid, method, path, stamp, nonce, body, content_sha256, metadata_sha256, stream_id)
    mac = hmac.digest(session._send, message, "sha256").hex()
    headers = {HEADER_SESSION_ID: sid, HEADER_TIMESTAMP: stamp, HEADER_NONCE: nonce,
               HEADER_MAC: "hmac-sha256:" + mac}
    if stream_id is not None:
        headers[aead.HEADER_STREAM_ID] = str(stream_id)
    return headers


class SessionMacVerifier:
    def __init__(self, store, *, skew_seconds=60, max_nonces=4096, clock=time.time):
        _limits(skew_seconds, max_nonces)
        self._store, self._skew, self._clock = store, skew_seconds, clock
        self._replay = _ReplayCache(max_nonces)

    def verify(self, headers, method, path, body=b"", *, content_sha256=None, metadata_sha256=None) -> VerifyResult:
        try:
            sid, stamp, nonce, mac, stream = _header_fields(
                headers, (HEADER_SESSION_ID, HEADER_TIMESTAMP, HEADER_NONCE, HEADER_MAC),
                optional=(aead.HEADER_STREAM_ID,))
            _hex(sid, 32)
            _stamp_nonce(stamp, nonce)
            if not mac.startswith("hmac-sha256:"):
                raise ValueError("invalid MAC algorithm")
            candidate = bytes.fromhex(_hex(mac[12:], 64))
        except ValueError:
            return VerifyResult(False, error="invalid_headers")
        if not _fresh(stamp, self._clock(), self._skew):
            return VerifyResult(False, error="timestamp_out_of_window")
        session = self._store.get(sid)
        if session is None:
            return VerifyResult(False, error="unknown_or_expired_session")
        try:
            stream_id = aead.parse_stream_id(stream) if session.version == 2 else None
            if stream is not None and stream_id is None:
                raise ValueError("Unexpected stream ID")
            message = _mac_message(sid, method, path, stamp, nonce, body, content_sha256, metadata_sha256, stream_id)
        except ValueError:
            return VerifyResult(False, error="invalid_request")
        if not hmac.compare_digest(hmac.digest(session._receive, message, "sha256"), candidate):
            return VerifyResult(False, error="invalid_mac")
        with self._store._lock:
            if self._store._get(sid) is not session:
                return VerifyResult(False, error="unknown_or_expired_session")
            now = self._clock()
            if not _fresh(stamp, now, self._skew):
                return VerifyResult(False, error="timestamp_out_of_window")
            error = self._replay.admit(sid, nonce, int(stamp) + self._skew, now)
            if not error and session._streams and not session._streams.admit(stream_id):
                error = "replay"
        return VerifyResult(not error, session.peer_id if not error else None, error)
