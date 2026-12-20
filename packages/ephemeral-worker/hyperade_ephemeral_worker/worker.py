"""Standalone reverse-tunnel worker. Targets local inference, Drop, and opt-in commands."""

import argparse
import base64
import csv
import errno
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import select
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import Future
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import quote, urlsplit


# Portable copies of the mesh's pure-Python primitives. Keep wire parity tested.

_P = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)
_ID = (0, 1, 1, 0)


def _add(p, q):
    x, y, z, t = p
    u, v, w, s = q
    a = (y - x) * (v - u) % _P
    b = (y + x) * (v + u) % _P
    c = 2 * _D * t * s % _P
    d = 2 * z * w % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _mul(scalar, point):
    result = _ID
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _equal(p, q):
    return (p[0] * q[2] - q[0] * p[2]) % _P == (p[1] * q[2] - q[1] * p[2]) % _P == 0


def _encode(p):
    x, y, z, _ = p
    inv = pow(z, -1, _P)
    return (y * inv % _P | ((x * inv % _P & 1) << 255)).to_bytes(32, "little")


def _decode(encoded):
    value = int.from_bytes(encoded, "little")
    y, parity = value & (2**255 - 1), value >> 255
    if y >= _P:
        raise ValueError("noncanonical Edwards point")
    yy = y * y % _P
    xx = (yy - 1) * pow(_D * yy + 1, -1, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if x * x % _P != xx:
        x = x * _I % _P
    if x * x % _P != xx or (x == 0 and parity):
        raise ValueError("invalid Edwards point")
    if x & 1 != parity:
        x = _P - x
    return x, y, 1, x * y % _P


_BASE = _decode((4 * pow(5, -1, _P) % _P).to_bytes(32, "little"))


def _bytes(value, size):
    return isinstance(value, bytes) and len(value) == size


def _public(pub):
    if not _bytes(pub, 32):
        raise ValueError("expected a 32-byte Ed25519 public key")
    point = _decode(pub)
    if _equal(point, _ID) or not _equal(_mul(L, point), _ID):
        raise ValueError("public key must be a nonidentity prime-order point")
    return point


def _expand(seed):
    digest = hashlib.sha512(seed).digest()
    scalar = (int.from_bytes(digest[:32], "little") & (2**254 - 8)) | 2**254
    return scalar, digest[32:]


def _hash_scalar(data):
    return int.from_bytes(hashlib.sha512(data).digest(), "little") % L

BASE_POINT = b"\x09" + bytes(31)


def _swap(bit, left, right):
    difference = -bit & (left ^ right)
    return left ^ difference, right ^ difference


def x25519(scalar: bytes, u_coordinate: bytes = BASE_POINT) -> bytes:
    if any(not isinstance(x, bytes) or len(x) != 32 for x in (scalar, u_coordinate)):
        raise ValueError("X25519 inputs must be 32-byte strings")
    k = (int.from_bytes(scalar, "little") & (2**254 - 8)) | 2**254
    x1 = (int.from_bytes(u_coordinate, "little") & (2**255 - 1)) % _P
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for shift in range(254, -1, -1):
        bit = (k >> shift) & 1
        x2, x3 = _swap(swap ^ bit, x2, x3)
        z2, z3 = _swap(swap ^ bit, z2, z3)
        swap = bit
        a, b = (x2 + z2) % _P, (x2 - z2) % _P
        aa, bb = a * a % _P, b * b % _P
        e = (aa - bb) % _P
        c, d = (x3 + z3) % _P, (x3 - z3) % _P
        da, cb = d * a % _P, c * b % _P
        x3 = (da + cb)**2 % _P
        z3 = x1 * (da - cb)**2 % _P
        x2 = aa * bb % _P
        z2 = e * (aa + 121665 * e) % _P
    x2, _ = _swap(swap, x2, x3)
    z2, _ = _swap(swap, z2, z3)
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")


def shared_secret(private: bytes, peer_public: bytes) -> bytes:
    shared = x25519(private, peer_public)
    if hmac.compare_digest(shared, bytes(32)):
        raise ValueError("invalid X25519 peer share")
    return shared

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

# Standalone equivalents of the anchored Drop directory and partial-file handles.

_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$", re.I)
_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class DropError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def reserved(name: str) -> bool:
    return _DEVICE.fullmatch(name.split(".", 1)[0].rstrip(" ")) is not None


def plain_segment(name: str) -> bool:
    return (
        bool(name) and name == name.rstrip(" .") and not _INVALID.search(name)
        and not reserved(name) and not any(0xD800 <= ord(c) <= 0xDFFF for c in name)
    )

def _unsafe():
    return OSError("Not a plain local path")


if os.name == "nt":
    import ctypes as C
    import msvcrt
    from ctypes import wintypes as W

    _kernel = C.WinDLL("kernel32", use_last_error=True)

    def _bind(name, result, *args):
        fn = getattr(_kernel, name)
        fn.restype, fn.argtypes = result, args
        return fn

    class _Info(C.Structure):
        _fields_ = [
            ("attrs", W.DWORD), ("created", W.FILETIME), ("accessed", W.FILETIME),
            ("written", W.FILETIME), ("volume", W.DWORD), ("size_high", W.DWORD),
            ("size_low", W.DWORD), ("links", W.DWORD), ("index_high", W.DWORD),
            ("index_low", W.DWORD),
        ]

    class _Rename(C.Structure):
        _fields_ = [
            ("replace", W.DWORD), ("root", W.HANDLE), ("length", W.DWORD),
            ("name", W.WCHAR * 1),
        ]

    _create = _bind("CreateFileW", W.HANDLE, W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p,
                    W.DWORD, W.DWORD, W.HANDLE)
    _close = _bind("CloseHandle", W.BOOL, W.HANDLE)
    _type = _bind("GetFileType", W.DWORD, W.HANDLE)
    _info = _bind("GetFileInformationByHandle", W.BOOL, W.HANDLE, C.POINTER(_Info))
    _final = _bind("GetFinalPathNameByHandleW", W.DWORD, W.HANDLE, W.LPWSTR, W.DWORD, W.DWORD)
    _long_name = _bind("GetLongPathNameW", W.DWORD, W.LPCWSTR, W.LPWSTR, W.DWORD)
    _drive = _bind("GetDriveTypeW", W.UINT, W.LPCWSTR)
    _device = _bind("QueryDosDeviceW", W.DWORD, W.LPCWSTR, W.LPWSTR, W.DWORD)
    _set = _bind("SetFileInformationByHandle", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)

    class _JobLimits(C.Structure):
        _fields_ = [(name, typ) for name, typ in (
            ("process_time", C.c_int64), ("job_time", C.c_int64), ("flags", W.DWORD),
            ("working_min", C.c_size_t), ("working_max", C.c_size_t), ("processes", W.DWORD),
            ("affinity", C.c_size_t), ("priority", W.DWORD), ("scheduling", W.DWORD),
        )]

    class _JobExtended(C.Structure):
        _fields_ = [("limits", _JobLimits), ("io", C.c_uint64 * 6), ("memory", C.c_size_t * 4)]

    class _ThreadEntry(C.Structure):
        _fields_ = [(name, W.DWORD) for name in ("size", "usage", "tid", "pid", "base", "delta", "flags")]

    _job_create = _bind("CreateJobObjectW", W.HANDLE, C.c_void_p, W.LPCWSTR)
    _job_set = _bind("SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
    _job_assign = _bind("AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)
    _job_kill = _bind("TerminateJobObject", W.BOOL, W.HANDLE, W.UINT)
    _snap_create = _bind("CreateToolhelp32Snapshot", W.HANDLE, W.DWORD, W.DWORD)
    _th_first = _bind("Thread32First", W.BOOL, W.HANDLE, C.POINTER(_ThreadEntry))
    _th_next = _bind("Thread32Next", W.BOOL, W.HANDLE, C.POINTER(_ThreadEntry))
    _th_open = _bind("OpenThread", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
    _th_pid = _bind("GetProcessIdOfThread", W.DWORD, W.HANDLE)
    _th_resume = _bind("ResumeThread", W.DWORD, W.HANDLE)

    def _win_job_assign(child):
        job = _job_create(None, None)
        if not job:
            raise C.WinError(C.get_last_error())
        try:
            limits = _JobExtended()
            limits.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not _job_set(job, 9, C.byref(limits), C.sizeof(limits)) or not _job_assign(job, int(child._handle)):
                raise C.WinError(C.get_last_error())
            snap = _snap_create(0x00000004, 0)
            if snap == C.c_void_p(-1).value:
                raise C.WinError(C.get_last_error())
            try:
                entry = _ThreadEntry(C.sizeof(_ThreadEntry))
                found = _th_first(snap, C.byref(entry))
                while found and entry.pid != child.pid:
                    entry.size = C.sizeof(_ThreadEntry)
                    found = _th_next(snap, C.byref(entry))
                if not found:
                    raise OSError("Suspended process thread not found")
                thread = _th_open(0x0802, False, entry.tid)
                if not thread:
                    raise C.WinError(C.get_last_error())
                try:
                    if _th_pid(thread) != child.pid or _th_resume(thread) != 1:
                        raise OSError("Could not resume supervised process")
                finally:
                    _close(thread)
            finally:
                _close(snap)
            return job
        except BaseException:
            _close(job)
            raise

    def _win_job_terminate(job):
        try:
            _job_kill(job, 1)
        finally:
            _close(job)

    _LONG = "\\\\?\\"
    _DELETE = 0x10000
    _WRITE = 0x40000000

    def _win_local_drive(path):
        if not re.fullmatch(r"[A-Za-z]:\\", path.anchor) or _drive(path.anchor) not in (2, 3, 5, 6):
            return False
        buf = C.create_unicode_buffer(1024)
        return bool(_device(path.drive, buf, len(buf)) and re.fullmatch(
            r"\\Device\\[^\\]+", buf.value, re.I
        ))

    def _win_long_child(path):
        raw = _LONG + str(path)
        size = _long_name(raw, None, 0)
        if not 0 < size <= 32768:
            raise _unsafe()
        buf = C.create_unicode_buffer(size)
        if not 0 < _long_name(raw, buf, size) < size or not buf.value.startswith(_LONG):
            raise _unsafe()
        long_path = Path(buf.value[len(_LONG):])
        if long_path.parent != path.parent or not plain_segment(long_path.name):
            raise _unsafe()
        return long_path

    def _win_open(path, access=0, share=7, create=3):
        # OPEN_REPARSE_POINT | BACKUP_SEMANTICS (the latter allows directories).
        handle = _create(_LONG + str(path), access, share, None, create,
                         0x00200000 | 0x02000000, None)
        if handle == C.c_void_p(-1).value:
            raise C.WinError(C.get_last_error())
        return handle

    def _win_verify(handle, path, *, directory=False, single=False, expand=False):
        info = _Info()
        if not _info(handle, C.byref(info)):
            raise C.WinError(C.get_last_error())
        if (
            _type(handle) != 1 or info.attrs & (0x400 | 0x40)
            or bool(info.attrs & 0x10) != directory or (single and info.links != 1)
        ):
            raise _unsafe()
        if expand:
            path = _win_long_child(path)
        size = _final(handle, None, 0, 0)
        if not size or size > 32768:
            raise _unsafe()
        buf = C.create_unicode_buffer(size)
        if not 0 < _final(handle, buf, size, 0) < size:
            raise _unsafe()
        actual, expected = buf.value, _LONG + str(path)
        if os.path.normcase(actual.rstrip("\\")) != os.path.normcase(expected.rstrip("\\")):
            raise _unsafe()
        return info, path

    def _win_delete(handle):
        flag = C.c_ubyte(1)
        if not _set(handle, 4, C.byref(flag), C.sizeof(flag)):
            raise C.WinError(C.get_last_error())

    def _win_rename(handle, dest):
        encoded = (_LONG + str(dest)).encode("utf-16-le")
        offset = _Rename.name.offset
        buf = C.create_string_buffer(max(C.sizeof(_Rename), offset + len(encoded) + 2))
        _Rename.from_buffer(buf).length = len(encoded)
        C.memmove(C.addressof(buf) + offset, encoded, len(encoded))
        if not _set(handle, 3, buf, C.sizeof(buf)):
            code = C.get_last_error()
            if code in (80, 183):
                raise FileExistsError("Destination exists")
            # Some filesystems report access denied for an occupied directory.
            if code == 5 and os.path.lexists(_LONG + str(dest)):
                raise FileExistsError("Destination exists")
            raise C.WinError(code)

else:
    import fcntl

    _DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    _PART = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class Directory(ExitStack):
    """Keep the receiving directory anchored for relative operations."""

    def __init__(self, path: Path):
        super().__init__()
        self.path = path
        try:
            self._open()
        except BaseException:
            self.close()
            raise

    def _open(self):
        path = self.path
        if not path.is_absolute() or ".." in path.parts:
            raise _unsafe()
        if os.name == "nt":
            if (
                not _win_local_drive(path)
                or not all(plain_segment(p) for p in path.parts[1:])
            ):
                raise _unsafe()
            current = Path(path.anchor)
            handle = _win_open(current, share=3)
            self.callback(_close, handle)
            _win_verify(handle, current, directory=True)
            for name in path.parts[1:]:
                # Expand just one entry under a pinned parent. Open the supplied
                # entry without following reparse points, not the expansion's target.
                child = current / name
                handle = _win_open(child, share=3)
                self.callback(_close, handle)
                _, current = _win_verify(handle, child, directory=True, expand=True)
            self.path = current
            self.scan_path = _LONG + str(current)
        else:
            if path.anchor != "/":
                raise _unsafe()
            fd = os.open("/", _DIR)
            try:
                for name in path.parts[1:]:
                    if not stat.S_ISDIR(os.lstat(name, dir_fd=fd).st_mode):
                        raise _unsafe()
                    child = os.open(name, _DIR, dir_fd=fd)
                    os.close(fd)
                    fd = child
            finally:
                self.callback(os.close, fd)
            self.scan_path = fd

    def same_location(self):
        if os.name != "nt":
            with Directory(self.path) as other:
                if not os.path.samestat(os.fstat(self.scan_path), os.fstat(other.scan_path)):
                    raise _unsafe()

    def file_stat(self, name):
        if os.name == "nt":
            return os.lstat(_LONG + str(self.path / name))
        return os.lstat(name, dir_fd=self.scan_path)

class Part:
    def __init__(self, directory: Path, name: str):
        self.directory = Directory(directory)
        self.name = name
        try:
            if os.name == "nt":
                path = self.directory.path / name
                handle = _win_open(path, _WRITE | _DELETE, share=0, create=1)
                try:
                    _win_verify(handle, path, single=True)
                    self.fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
                except BaseException:
                    try:
                        _win_delete(handle)
                    finally:
                        _close(handle)
                    raise
            else:
                parent = self.directory.scan_path
                self.fd = os.open(name, _PART | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._posix_match(single=True)
                except BaseException:
                    try:
                        self._posix_match(single=False)
                        os.unlink(name, dir_fd=parent)
                    except OSError:
                        pass
                    finally:
                        os.close(self.fd)
                    raise
        except BaseException:
            self.directory.close()
            raise

    def _posix_match(self, *, single):
        opened = os.fstat(self.fd)
        if (
            not stat.S_ISREG(opened.st_mode) or (single and opened.st_nlink != 1)
            or not os.path.samestat(opened, self.directory.file_stat(self.name))
        ):
            raise _unsafe()

    def write(self, data):
        view = memoryview(data)
        while view:
            written = os.write(self.fd, view)
            if written <= 0:
                raise OSError("Short file write")
            view = view[written:]

    def rewind(self, offset):
        os.ftruncate(self.fd, offset)
        os.lseek(self.fd, offset, os.SEEK_SET)

    def commit(self, name):
        if os.name == "nt":
            handle = msvcrt.get_osfhandle(self.fd)
            _win_verify(handle, self.directory.path / self.name, single=True)
            _win_rename(handle, self.directory.path / name)
        else:
            self.directory.same_location()
            self._posix_match(single=True)
            parent = self.directory.scan_path
            os.link(self.name, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            # The final name is already published. Never remove it on cleanup failure.
            try:
                self._posix_match(single=False)
                os.unlink(self.name, dir_fd=parent)
            except OSError:
                pass

    def discard(self):
        if os.name == "nt":
            _win_delete(msvcrt.get_osfhandle(self.fd))
        else:
            self._posix_match(single=False)
            os.unlink(self.name, dir_fd=self.directory.scan_path)

    def close(self):
        try:
            os.close(self.fd)
        finally:
            self.directory.close()


API = "/api/mesh/ephemeral/"
CHUNK_LIMIT = 8 << 20
CHAT_LIMIT = 4 << 20
RESPONSE_LIMIT = 8 << 20
MEDIA_LIMIT = 25 << 20
FILE_LIMIT = 100 << 30
EXEC_REQUEST_LIMIT = 16 << 10
EXEC_OUTPUT_LIMIT = 64 << 10
EXEC_RESPONSE_LIMIT = 1 << 20
EXEC_DEFAULT_TIMEOUT = 30
EXEC_MAX_TIMEOUT = 120
EXEC_MAX_ARGS = 64
EXEC_MAX_ARG_BYTES = 4096
EXEC_MAX_TOTAL_BYTES = 8192
_WIN_BATCH_SUFFIXES = (".bat", ".cmd", ".btm")
_RECENT_LIMIT = 14 << 10
WIRE_LIMIT = 4 * ((MEDIA_LIMIT + 2) // 3) + (16 << 10)
DROP_HEADERS = ("X-HyperADE-Drop-Session", "X-HyperADE-Drop-Offset", "X-HyperADE-Content-SHA256")
_HANDSHAKE = b"hyperade-mesh-handshake-v1\n"
_PREFIX = ".hyperade-drop-"
_ID_PATTERN = r"[a-z0-9][a-z0-9_-]{0,31}"
_OPENAI = {"compute_models": ("GET", "/v1/models"), "compute_chat": ("POST", "/v1/chat/completions")}
_REPLY_BUDGET = 12
_REPLY_BACKOFF = (0.25, 0.5, 1.0)


def endpoint_parts(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 2048
            or not value.isascii() or not value.isprintable() or re.search(r"[\s\\?#]", value)):
        raise ValueError("Invalid endpoint URL")
    url = urlsplit(value)
    host = url.hostname
    if (url.scheme not in ("http", "https") or not host or url.username is not None
            or url.netloc.endswith(":") or url.port == 0
            or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]*)*", url.path)
            or any(part in (".", "..") for part in url.path.split("/"))):
        raise ValueError("Invalid endpoint URL")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
                            r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*", host):
            raise ValueError("Invalid endpoint hostname") from None
        loop = host == "localhost"
    else:
        loop = address.is_loopback
    if url.scheme == "http" and (host not in ("localhost", "127.0.0.1") or url.port is None):
        raise ValueError("HTTP is limited to an explicit loopback port")
    return url, loop


def _hex(text, size):
    if not isinstance(text, str) or not re.fullmatch(rf"[0-9a-f]{{{size}}}", text):
        raise ValueError("Invalid hexadecimal wire field")
    return bytes.fromhex(text)


def public_key(seed):
    return _encode(_mul(_expand(seed)[0], _BASE))


def _sign(seed, pub, message):
    scalar, prefix = _expand(seed)
    r = _hash_scalar(prefix + message)
    encoded_r = _encode(_mul(r, _BASE))
    s = (r + _hash_scalar(encoded_r + pub + message) * scalar) % L
    return encoded_r + s.to_bytes(32, "little")


def _verify(public, message, signature):
    scalar = int.from_bytes(signature[32:], "little")
    r = _decode(signature[:32])
    a = _public(public)
    h = _hash_scalar(signature[:32] + public + message)
    return scalar < L and _equal(_mul(scalar, _BASE), _add(r, _mul(h, a)))


def _key_text(pub):
    return "ed25519:" + base64.b64encode(pub).decode("ascii")


def client_hello(node_id, hub_id, seed, private, now):
    if not all(re.fullmatch(_ID_PATTERN, node) for node in (node_id, hub_id)) or node_id == hub_id:
        raise ValueError("Invalid mesh identities")
    pub = public_key(seed)
    fields = (node_id, hub_id, str(int(now)), secrets.token_hex(16), x25519(private).hex())
    message = _HANDSHAKE + b"initiator\n" + "\n".join(fields).encode("ascii")
    signature = _sign(seed, pub, message)
    hello = dict(zip(("initiator", "responder", "timestamp", "nonce", "ephemeral"), fields))
    hello["signature"] = signature.hex()
    return _key_text(pub), hello, hashlib.sha256(message + signature).hexdigest()


def finish_hello(server, transcript_digest, private, pinned):
    if not isinstance(server, dict) or server.keys() != {"ephemeral", "ttl_seconds", "signature"}:
        raise ValueError("Invalid server hello")
    ttl = server["ttl_seconds"]
    if type(ttl) is not int or not 60 <= ttl <= 86400:
        raise ValueError("Invalid session TTL")
    share = _hex(server["ephemeral"], 64)
    signature = _hex(server["signature"], 128)
    transcript = _HANDSHAKE + f"responder\n{transcript_digest}\n{server['ephemeral']}\n{ttl}".encode("ascii")
    if not _verify(pinned, transcript, signature):
        raise ValueError("Hub identity verification failed")
    material = hkdf_sha256(shared_secret(private, share), salt=hashlib.sha256(transcript).digest(),
                           info=_HANDSHAKE + b"session", length=48)
    key = hmac.digest(material[:32], b"hyperade-mesh-v1 initiator-to-responder", "sha256")
    return material[32:].hex(), key


def mac_headers(session, key, method, path, raw, now):
    stamp, nonce = str(int(now)), secrets.token_hex(16)
    digest = hashlib.sha256(raw).hexdigest()
    message = f"hyperade-mesh-mac-v1\n{session}\n{method}\n{path}\n{stamp}\n{nonce}\nbody\n{digest}"
    mac = hmac.digest(key, message.encode("ascii"), "sha256").hex()
    return {"X-HyperADE-Session-Id": session, "X-HyperADE-Timestamp": stamp, "X-HyperADE-Mesh-Nonce": nonce,
            "X-HyperADE-MAC": "hmac-sha256:" + mac}


def _dump(data):
    return json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _reject_constant(_):
    raise ValueError("Invalid JSON constant")


def _object(raw):
    value = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError("Expected JSON object")
    return value


def _binary(value, limit):
    if not isinstance(value, str) or len(value) > 4 * ((limit + 2) // 3):
        raise ValueError("Encoded body exceeds limit")
    data = base64.b64decode(value, validate=True)
    if len(data) > limit:
        raise ValueError("Decoded body exceeds limit")
    return data


def _encoded(data):
    return base64.b64encode(data).decode("ascii")


def _result(status, obj):
    return status, {"Content-Type": "application/json"}, _dump(obj)


def _fail(status):
    return _result(status, {"error": "worker_request_failed"})


def compute_content_type(value):
    # Never relay an active browser document or arbitrary response headers.
    if isinstance(value, str):
        mime = value.partition(";")[0].strip().lower()
        if mime in ("application/json", "text/plain"):
            return mime
    return "application/octet-stream"


def validate_exec_request(data):
    if not isinstance(data, dict) or "argv" not in data or data.keys() - {"argv", "timeout_seconds"}:
        raise ValueError("Invalid command request")
    argv = data["argv"]
    if not isinstance(argv, list) or not 1 <= len(argv) <= EXEC_MAX_ARGS:
        raise ValueError("Invalid command arguments")
    total = 0
    for i, item in enumerate(argv):
        if not isinstance(item, str) or "\x00" in item:
            raise ValueError("Invalid command argument")
        if i == 0:
            if not item.strip():
                raise ValueError("Empty command executable")
            base = item.replace("\\", "/").rsplit("/", 1)[-1].rstrip(" .").lower()
            if base.endswith(_WIN_BATCH_SUFFIXES):
                raise ValueError("Batch script executables are not allowed")
        size = len(item.encode("utf-8"))
        if size > EXEC_MAX_ARG_BYTES:
            raise ValueError("Command argument exceeds limit")
        total += size
        if total > EXEC_MAX_TOTAL_BYTES:
            raise ValueError("Command arguments exceed total limit")
    timeout = data.get("timeout_seconds", EXEC_DEFAULT_TIMEOUT)
    if type(timeout) is not int or not 1 <= timeout <= EXEC_MAX_TIMEOUT:
        raise ValueError("Invalid command timeout")
    return list(argv), timeout


def _spawn_exec(argv, env):
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                  shell=False, env=env)
    if os.name == "nt":
        # CREATE_SUSPENDED keeps the child paused until attached to the Job Object.
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | 0x00000004
    else:
        kwargs["start_new_session"] = True
    child = subprocess.Popen(argv, **kwargs)
    job = None
    if (os.name == "nt" and issubclass(type(child), subprocess.Popen)
            and getattr(child, "_handle", None) is not None and type(getattr(child, "pid", None)) is int):
        try:
            job = _win_job_assign(child)
        except BaseException:
            try:
                child.kill()
                child.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
            for pipe in (child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()
            raise
    elif os.name != "nt" and issubclass(type(child), subprocess.Popen) and type(getattr(child, "pid", None)) is int:
        try:
            if os.getpgid(child.pid) == child.pid:
                child._exec_pgid = child.pid
        except OSError:
            pass
    return child, job


def _terminate_exec(child, job):
    if job is not None:
        try:
            _win_job_terminate(job)
        except OSError:
            pass
    elif os.name != "nt" and issubclass(type(child), subprocess.Popen) and type(getattr(child, "pid", None)) is int:
        pgid = getattr(child, "_exec_pgid", None)
        if pgid is None:
            try:
                if os.getpgid(child.pid) == child.pid:
                    pgid = child.pid
            except ProcessLookupError:
                pgid = None
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            else:
                deadline = time.monotonic() + 0.5
                if child.poll() is None:
                    try:
                        child.wait(timeout=max(0.0, deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        pass
                while time.monotonic() < deadline:
                    try:
                        os.killpg(pgid, 0)
                    except (ProcessLookupError, PermissionError):
                        break
                    time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    try:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.kill()
        child.wait(timeout=1)
    except (OSError, subprocess.SubprocessError):
        pass


def _bounded(response, limit, deadline):
    size = response.length
    if size is not None and size > limit:
        raise ValueError("Response too large")
    data = bytearray()
    while time.monotonic() < deadline:
        block = response.read1(min(65536, limit + 1 - len(data)))
        if not block:
            if size is not None and size != len(data):
                raise ValueError("Incomplete response")
            return bytes(data)
        data.extend(block)
        if len(data) > limit:
            raise ValueError("Response too large")
    raise TimeoutError("Response timed out")


def gpu_probe():
    try:
        probe = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader,nounits"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=2, check=True, shell=False, encoding="utf-8", errors="replace")
        name, used, total = next(csv.reader(probe.stdout.splitlines()))
        return {"gpu_name": name.strip(), "vram_used_mb": int(used), "vram_total_mb": int(total)}
    except (OSError, subprocess.SubprocessError, ValueError, StopIteration, csv.Error):
        return {}


def _filename(name):
    if (not isinstance(name, str) or not name.isprintable() or not plain_segment(name)
            or name.startswith((" ", ".")) or len(name.encode("utf-8")) > 255
            or len(name.encode("utf-16-le")) > 320
            or Path(name).suffix.lower() in {".lnk", ".url", ".scf", ".pif"}):
        raise ValueError("Invalid Drop filename")
    return name


def _unique_regular(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & 0x400)


def _default_drop_dir():
    content = Path("/content")
    if content.is_dir():
        return content / "hyperade-drop"
    return Path(os.path.realpath(tempfile.mkdtemp(prefix="hyperade-drop-")))


class Drop:
    """One worker owns the upload sessions; no path is accepted from a task."""
    def __init__(self, root, node_id):
        self.root, self.node_id = Path(root).absolute(), node_id
        if not self.root.exists():
            # Only create the configured leaf under an already anchored parent.
            with Directory(self.root.parent) as parent:
                if os.name == "nt":
                    (parent.path / self.root.name).mkdir(mode=0o700, exist_ok=True)
                else:
                    try:
                        os.mkdir(self.root.name, 0o700, dir_fd=parent.scan_path)
                    except FileExistsError:
                        pass
        self.directory = Directory(self.root)
        if os.name != "nt":
            try:
                info = os.fstat(self.directory.scan_path)
                if info.st_uid != os.getuid() or info.st_mode & 0o022:
                    raise PermissionError("Drop directory must be owned by the worker user and not shared for writing")
            except BaseException:
                self.directory.close()
                raise
        self.sessions = {}

    def _discard(self, sid):
        row = self.sessions.pop(sid)
        try:
            row["part"].discard()
        except OSError:
            pass
        finally:
            row["part"].close()

    def prune(self):
        now = time.monotonic()
        for sid, row in tuple(self.sessions.items()):
            if now - row["touched"] > 900:
                self._discard(sid)

    def close(self):
        try:
            for sid in tuple(self.sessions):
                self._discard(sid)
        finally:
            self.directory.close()

    def _read(self, name):
        folder = self.directory
        folder.same_location()
        if os.name == "nt":
            path = folder.path / name
            handle = _win_open(path, 0x80000000, share=1)
            try:
                _win_verify(handle, path, single=True)
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            except BaseException:
                _close(handle)
                raise
        else:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder.scan_path)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not _unique_regular(info) or not os.path.samestat(info, folder.file_stat(name)):
                raise PermissionError("Unsafe Drop file")
            if info.st_size > MEDIA_LIMIT:
                return _fail(413)
            raw = stream.read(MEDIA_LIMIT + 1)
            if len(raw) > MEDIA_LIMIT:
                return _fail(413)
        return 200, {"Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": quote(name, safe=""),
                     "X-HyperADE-Media-Mime": "application/octet-stream"}, raw

    def _recent(self):
        self.directory.same_location()
        latest, truncated, deadline = [], False, time.monotonic() + 0.2
        with os.scandir(self.directory.scan_path) as entries:
            for i, entry in enumerate(entries):
                if i >= 20000 or time.monotonic() >= deadline:
                    truncated = True
                    break
                try:
                    name = _filename(entry.name)
                    # Windows DirEntry.stat does not populate the hard-link count.
                    info = (self.directory.file_stat(name) if os.name == "nt"
                            else entry.stat(follow_symlinks=False))
                    if _unique_regular(info):
                        latest.append((info.st_mtime, name, info.st_size))
                        latest = sorted(latest, reverse=True)[:25]
                except (ValueError, OSError):
                    continue
        payload = {"files": [dict(name=n, size=s, mtime=t) for t, n, s in latest], "truncated": truncated}
        status, headers, raw = _result(200, payload)
        while len(raw) > _RECENT_LIMIT:
            payload["files"].pop()
            payload["truncated"] = True
            status, headers, raw = _result(200, payload)
        return status, headers, raw

    def handle(self, op, headers, raw):
        self.prune()
        if op == "recent":
            return self._recent()
        if op == "chunk":
            sid, stamp, digest = (headers.get(field) for field in DROP_HEADERS)
            _hex(sid, 32)
            _hex(digest, 64)
            if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{1,20}", stamp) or not raw:
                return _fail(400)
            if len(raw) > CHUNK_LIMIT:
                return _fail(413)
            if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), digest):
                return _fail(400)
            row = self.sessions.get(sid)
            if row is None:
                return _fail(404)
            offset = int(stamp)
            if offset != row["received"]:
                return _fail(409)
            if offset + len(raw) > row["size"]:
                return _fail(413)
            try:
                row["part"].write(raw)
            except OSError:
                self._discard(sid)
                raise
            row.update(received=offset + len(raw), touched=time.monotonic())
            return _result(200, dict(ok=True, session_id=sid, received=row["received"], size=row["size"]))
        data = _object(raw)
        if op == "read" and data.keys() == {"filename"}:
            return self._read(_filename(data["filename"]))
        if op == "init" and data.keys() == {"name", "size"}:
            name, size = _filename(data["name"]), data["size"]
            if type(size) is not int or size <= 0:
                return _fail(400)
            if size > FILE_LIMIT or size + sum(row["size"] for row in self.sessions.values()) > FILE_LIMIT:
                return _fail(413)
            if len(self.sessions) >= 16:
                return _fail(429)
            self.directory.same_location()
            try:
                self.directory.file_stat(name)
            except FileNotFoundError:
                pass
            else:
                return _fail(409)
            sid = secrets.token_hex(16)
            self.sessions[sid] = dict(name=name, size=size, received=0, touched=time.monotonic(),
                                      part=Part(self.directory.path, _PREFIX + sid + ".part"))
            return _result(201, dict(session_id=sid, node_id=self.node_id, name=name, size=size,
                                     chunk_size=CHUNK_LIMIT))
        if op not in ("status", "finish", "cancel") or data.keys() != {"session_id"}:
            return _fail(400)
        sid = data["session_id"]
        _hex(sid, 32)
        row = self.sessions.get(sid)
        if op == "cancel":
            if row is not None:
                self._discard(sid)
            return _result(200, {"ok": True})
        if row is None:
            return _fail(404)
        name, size = row["name"], row["size"]
        if op == "status":
            row["touched"] = time.monotonic()
            return _result(200, dict(ok=True, session_id=sid, node_id=self.node_id, name=name, size=size,
                                     received=row["received"], chunk_size=CHUNK_LIMIT, busy=False))
        if row["received"] != size:
            return _fail(409)
        row["part"].commit(name)
        del self.sessions[sid]
        row["part"].close()
        return _result(201, dict(ok=True, node_id=self.node_id, name=name, size=size, saved_at=time.time()))


class TunnelRejected(Exception):
    def __init__(self, status):
        super().__init__(f"Hub rejected worker request ({status})")
        self.status = status


class Worker:
    def __init__(self, endpoint_url, invite_token, hub_node_id, hub_public_key, *,
                 openai_port=8000, drop_dir=None, probe=gpu_probe, provider="cloud", clock=time.time,
                 allow_commands=False):
        self.endpoint, _ = endpoint_parts(endpoint_url)
        if type(openai_port) is not int or not 1 <= openai_port <= 65535:
            raise ValueError("Invalid local inference port")
        if type(allow_commands) is not bool:
            raise ValueError("Invalid allow_commands flag")
        if not re.fullmatch(_ID_PATTERN, hub_node_id):
            raise ValueError("Invalid Hub node ID")
        _hex(invite_token, 64)
        if not isinstance(hub_public_key, str) or not hub_public_key.startswith("ed25519:"):
            raise ValueError("Invalid Hub key")
        self.pinned = _binary(hub_public_key[8:], 32)
        _public(self.pinned)
        if _key_text(self.pinned) != hub_public_key:
            raise ValueError("Noncanonical Hub key")
        self.invite_token, self.hub_id = invite_token, hub_node_id
        self.port, self.drop_dir, self.probe, self.provider, self.clock = openai_port, drop_dir, probe, provider, clock
        self.allow_commands, self._session_exec = allow_commands, False
        self._session_lock = threading.Lock()
        self._http_slots = threading.BoundedSemaphore(2)
        self._conn_gen = 0
        self._connecting = False
        self._session_deadline = None
        self.stopping = threading.Event()
        self._signal_stop = False
        self.node_id = "ephemeral-" + secrets.token_hex(10)
        self.sid, self.key, self.drop, self.rtt_ms = None, None, None, None

    def _http(self, method, path, raw, headers, *, timeout, limit):
        factory = http.client.HTTPSConnection if self.endpoint.scheme == "https" else http.client.HTTPConnection
        deadline = time.monotonic() + timeout
        cancellable = path != API + "disconnect"
        cancelled = threading.Event()
        result = Future()
        active_lock = threading.Lock()
        active = None

        def check_cancelled():
            if cancelled.is_set() or (cancellable and self._stopped()):
                raise InterruptedError("Worker request cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Worker request timed out")
            return remaining

        def dial(address, timeout, source_address):
            # Only this thread owns the connecting socket. Do not publish it
            # until connected, even to interrupt a stalled Winsock connect.
            nonlocal active
            check_cancelled()
            error = OSError("No endpoint address")
            for family, kind, proto, _, target in socket.getaddrinfo(*address, type=socket.SOCK_STREAM):
                check_cancelled()
                sock = None
                try:
                    sock = socket.socket(family, kind, proto)
                    sock.setblocking(False)
                    code = sock.connect_ex(target)
                    while code in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR):
                        _, ready, failed = select.select([], [sock], [sock], min(0.1, check_cancelled()))
                        if ready or failed:
                            code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if code:
                        raise OSError(code, "Worker connection failed")
                    with active_lock:
                        sock.settimeout(check_cancelled())
                        transport = sock.dup()  # Retain a shutdown handle through TLS and response detach.
                        active = sock
                        return transport
                except OSError as exc:
                    error = exc
                finally:
                    if sock is not None and sock is not active:
                        sock.close()
            raise error

        def exchange():
            nonlocal active
            try:
                with closing(factory(self.endpoint.hostname, self.endpoint.port, timeout=timeout)) as conn:
                    conn._create_connection = dial
                    conn.connect()
                    conn.auto_open = 0
                    check_cancelled()
                    conn.request(method, self.endpoint.path.rstrip("/") + path, raw, headers)
                    with conn.getresponse() as response:
                        if response.status != 200:
                            raise TunnelRejected(response.status)
                        body = _object(_bounded(response, limit, deadline))
                result.set_result(body)
            except BaseException as exc:
                result.set_exception(exc)
            finally:
                with active_lock:
                    sock, active = active, None
                try:
                    if sock is not None:
                        sock.close()
                finally:
                    self._http_slots.release()

        # A timed-out resolver keeps its slot until it actually exits.
        if not self._http_slots.acquire(blocking=False):
            raise TimeoutError("Worker network requests busy")
        try:
            thread = threading.Thread(target=exchange, daemon=True)
            thread.start()
        except BaseException:
            self._http_slots.release()
            raise
        while thread.is_alive():
            stopping = cancellable and self._stopped()
            remaining = deadline - time.monotonic()
            if stopping or remaining <= 0:
                cancelled.set()
                with active_lock:
                    if active is not None:
                        try:
                            active.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                thread.join(0.1)
                if stopping:
                    raise InterruptedError("Worker request cancelled")
                raise TimeoutError("Worker request timed out")
            thread.join(min(0.1, remaining))
        return result.result()

    def _post(self, op, data, *, signed=True, timeout=6, limit=65536):
        path = API + op
        raw = _dump(data)
        headers = {"Content-Type": "application/json"}
        if signed:
            with self._session_lock:
                sid, key = self.sid, self.key
            if not sid:
                raise ValueError("Worker is not connected")
            headers.update(mac_headers(sid, key, "POST", path, raw, self.clock()))
        return self._http("POST", path, raw, headers, timeout=timeout, limit=limit)

    def connect(self):
        with self._session_lock:
            if self.sid or self._connecting or self.invite_token is None or self.stopping.is_set():
                raise ValueError("Worker cannot connect twice")
            self._conn_gen += 1
            gen = self._conn_gen
            invite_token = self.invite_token
            self._connecting = True
        staged_drop = None
        try:
            # Validate an explicit destination before spending the single-use invite.
            if self.drop is None and self.drop_dir is not None:
                staged_drop = Drop(self.drop_dir, self.node_id)
            seed, private = secrets.token_bytes(32), secrets.token_bytes(32)
            public, hello, digest = client_hello(self.node_id, self.hub_id, seed, private, self.clock())
            del seed
            start = time.monotonic()
            info = self._post("connect", dict(invite_token=invite_token, public_key=public, client_hello=hello),
                              signed=False)
            with self._session_lock:
                self.invite_token = None
            sid, key = finish_hello(info["server_hello"], digest, private, self.pinned)
            if sid != info.get("session_id") or self.node_id != info.get("node_id"):
                raise ValueError("Hub session does not match verified handshake")
            scopes = info.get("scopes")
            scopes = scopes if isinstance(scopes, list) else ()
            self.rtt_ms = (time.monotonic() - start) * 1000
            allow_drop = "drop" in scopes
            if allow_drop and self.drop is None and staged_drop is None:
                try:
                    staged_drop = Drop(_default_drop_dir(), self.node_id)
                except (OSError, ValueError):
                    self._notify_disconnect(sid, key)
                    raise
            with self._session_lock:
                if self.stopping.is_set() or self._conn_gen != gen:
                    raise ValueError("Worker is stopping" if self.stopping.is_set() else "Worker disconnected")
                self.sid, self.key = sid, key
                # Only the verified hello sets the lifetime; poll retries cannot extend it.
                self._session_deadline = start + info["server_hello"]["ttl_seconds"]
                self._session_exec = self.allow_commands and "exec" in scopes
                if allow_drop and staged_drop is not None:
                    self.drop, staged_drop = staged_drop, None
            return info
        finally:
            with self._session_lock:
                self._connecting = False
            if staged_drop is not None:
                try:
                    staged_drop.close()
                except OSError:
                    pass

    def _local(self, kind, raw=b""):
        method, path = _OPENAI[kind]
        if method == "POST":
            if len(raw) > CHAT_LIMIT:
                return _fail(413)
            if _object(raw).get("stream") is True:
                return _result(400, {"error": "streaming_not_supported"})
        elif raw:
            return _fail(400)
        timeout = 2 if method == "GET" else 20
        if (expires := self._session_deadline) is not None:
            timeout = min(timeout, expires - time.monotonic())
            if timeout <= 0:
                return _fail(503)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            deadline = time.monotonic() + timeout
            headers = {"Accept": "application/json, text/plain"}
            if method == "POST":
                headers["Content-Type"] = "application/json"
            conn.request(method, path, raw if method == "POST" else None, headers)
            with conn.getresponse() as response:
                if not 200 <= response.status <= 599 or 300 <= response.status < 400:
                    return _fail(502)
                return (response.status,
                        {"Content-Type": compute_content_type(response.getheader("Content-Type"))},
                        _bounded(response, RESPONSE_LIMIT, deadline))
        except (OSError, http.client.HTTPException, ValueError):
            return _fail(502)
        finally:
            conn.close()

    def telemetry(self):
        try:
            gpu = self.probe()
        except (OSError, ValueError, subprocess.SubprocessError):
            gpu = {}
        info = {k: gpu[k] for k in ("gpu_name", "vram_used_mb", "vram_total_mb")
                if isinstance(gpu, dict) and k in gpu}
        info.update(provider=self.provider, openai_proxy_ready=False, drop_enabled=self.drop is not None)
        if self.rtt_ms is not None:
            info["rtt_ms"] = self.rtt_ms
        try:
            status, _, raw = self._local("compute_models")
            if status == 200:
                rows = _object(raw).get("data")
                if isinstance(rows, list):
                    info["openai_proxy_ready"] = True
                    model = next((row["id"] for row in rows if isinstance(row, dict)
                                  and isinstance(row.get("id"), str) and 0 < len(row["id"]) <= 256
                                  and row["id"].isprintable()), None)
                    if model:
                        info["model_id"] = model
        except (ValueError, RecursionError):
            pass
        return info

    def _on_signal(self, *_):
        # A Python signal can interrupt Event.wait while its condition lock is held.
        self._signal_stop = True

    def _stopped(self):
        expires = self._session_deadline
        if self._signal_stop or (expires is not None and time.monotonic() >= expires):
            self.stopping.set()
            self._signal_stop = False
        return self.stopping.is_set()

    def _wait(self, seconds):
        while seconds > 0 and not self._stopped():
            interval = min(0.1, seconds)
            self.stopping.wait(interval)
            seconds -= interval
        return self._stopped()

    def _exec(self, raw, *, session_id=None):
        if self._stopped():
            return _result(503, {"error": "worker_stopping"})
        argv, timeout = validate_exec_request(_object(raw))
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("HYPERADE_")}
        out_buf, err_buf = bytearray(), bytearray()
        out_trunc, err_trunc = [False], [False]
        started_readers = []
        started = time.monotonic()
        timed_out = cancelled = False
        child = job = None
        try:
            with self._session_lock:
                if self._stopped():
                    return _result(503, {"error": "worker_stopping"})
                if not (self.allow_commands and self.sid and (session_id is None or self.sid == session_id)
                        and self.key is not None and self._session_exec):
                    return _result(403, {"error": "commands_not_allowed"})
                try:
                    child, job = _spawn_exec(argv, env)
                except FileNotFoundError:
                    return _result(400, {"error": "command_not_found"})

            def drain(pipe, buf, flag):
                if pipe is None:
                    return
                try:
                    while block := pipe.read(8192):
                        room = EXEC_OUTPUT_LIMIT - len(buf)
                        if room > 0:
                            buf.extend(block[:room])
                        if len(block) > room:
                            flag[0] = True
                except (OSError, ValueError):
                    pass

            for pipe, buf, flag in ((child.stdout, out_buf, out_trunc), (child.stderr, err_buf, err_trunc)):
                reader = threading.Thread(target=drain, args=(pipe, buf, flag), daemon=True)
                reader.start()
                started_readers.append((pipe, reader))
            started = time.monotonic()
            deadline = started + timeout
            while child.poll() is None:
                if self._stopped():
                    cancelled = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                self.stopping.wait(min(0.05, remaining))
        finally:
            if child is not None:
                active_job, job = job, None
                try:
                    _terminate_exec(child, active_job)
                finally:
                    join_deadline = time.monotonic() + 2.0
                    for _, reader in started_readers:
                        reader.join(timeout=max(0.0, join_deadline - time.monotonic()))
                    for pipe in (child.stdout, child.stderr):
                        # Skip closing pipes still owned by a stuck daemon reader to avoid
                        # deadlocking on BufferedReader's lock or racing on reused raw fds.
                        if pipe is not None and not any(p is pipe and r.is_alive() for p, r in started_readers):
                            try:
                                pipe.close()
                            except OSError:
                                pass
        if cancelled:
            return _result(503, {"error": "worker_stopping"})
        code = None if timed_out else child.returncode
        return _result(200, {
            "ok": not timed_out and code == 0,
            "exit_code": code,
            "stdout": bytes(out_buf).decode("utf-8", "replace"),
            "stderr": bytes(err_buf).decode("utf-8", "replace"),
            "stdout_truncated": out_trunc[0],
            "stderr_truncated": err_trunc[0],
            "timed_out": timed_out,
            "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
        })

    def task(self, job):
        if not isinstance(job, dict) or job.keys() != {"task_id", "kind", "headers", "body_b64"}:
            raise ValueError("Invalid task")
        tid = job["task_id"]
        _hex(tid, 32)
        kind, headers = job["kind"], job["headers"]
        try:
            if kind in _OPENAI:
                result = self._local(kind, _binary(job["body_b64"], CHAT_LIMIT))
            elif (isinstance(kind, str) and kind in {"drop_" + op for op in
                    ("init", "chunk", "finish", "cancel", "recent", "status", "read")}
                    and isinstance(headers, dict) and self.drop is not None):
                raw = _binary(job["body_b64"], CHUNK_LIMIT if kind == "drop_chunk" else 65536)
                result = self.drop.handle(kind[5:], headers, raw)
            elif kind == "exec":
                with self._session_lock:
                    sid, key, granted = self.sid, self.key, self._session_exec
                if not (self.allow_commands and sid and key is not None and granted):
                    result = _result(403, {"error": "commands_not_allowed"})
                elif self._stopped():
                    result = _result(503, {"error": "worker_stopping"})
                else:
                    result = self._exec(_binary(job["body_b64"], EXEC_REQUEST_LIMIT), session_id=sid)
            else:
                result = _fail(404)
        except (ValueError, TypeError, RecursionError):
            result = _fail(400)
        except FileNotFoundError:
            result = _fail(404)
        except FileExistsError:
            result = _fail(409)
        except PermissionError:
            result = _fail(403)
        except OSError:
            result = _fail(502)
        status, allowed_headers, raw = result
        return dict(task_id=tid, status=status, headers=allowed_headers, body_b64=_encoded(raw))

    def poll_once(self, *, wait_seconds=10, telemetry=None):
        state = self.telemetry() if telemetry is None else telemetry
        return self._post("poll", dict(wait_seconds=wait_seconds, telemetry=state), timeout=20, limit=WIRE_LIMIT)

    def send_reply(self, result):
        deadline = time.monotonic() + _REPLY_BUDGET
        for attempt in range(len(_REPLY_BACKOFF) + 1):
            start = time.monotonic()
            if self._stopped() or start >= deadline:
                break
            try:
                answer = self._post("reply", result, timeout=deadline - start)
            except TunnelRejected as exc:
                if exc.status == 401:
                    raise
                # An expired task (404) or another permanent rejection must not
                # terminate the session. Retry only transient Hub admission errors.
                if exc.status not in (429, 503) or attempt == len(_REPLY_BACKOFF):
                    break
                wait = _REPLY_BACKOFF[attempt]
                if time.monotonic() + wait >= deadline or self._wait(wait):
                    break
            else:
                self.rtt_ms = (time.monotonic() - start) * 1000
                return answer
        return None

    def stop(self):
        self.stopping.set()
        with self._session_lock:
            self._conn_gen += 1

    def disconnect(self):
        with self._session_lock:
            self._conn_gen += 1
            sid, key = self.sid, self.key
            self.sid = self.key = None
            self._session_deadline = None
            self._session_exec = False
        if sid and key is not None:
            self._notify_disconnect(sid, key)

    def _notify_disconnect(self, sid, key):
        try:
            path, raw = API + "disconnect", _dump({})
            headers = {"Content-Type": "application/json",
                       **mac_headers(sid, key, "POST", path, raw, self.clock())}
            self._http("POST", path, raw, headers, timeout=0.5 if self.stopping.is_set() else 3, limit=65536)
        except (OSError, http.client.HTTPException, ValueError, TunnelRejected, RuntimeError):
            pass

    def run(self):
        previous = {}
        try:
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGINT, signal.SIGTERM):
                    previous[sig] = signal.signal(sig, self._on_signal)
            if not self.sid and not self._stopped():
                try:
                    self.connect()
                except InterruptedError:
                    if not self._stopped():
                        raise
            last_probe, telemetry = float("-inf"), None
            while self.sid and not self._stopped():
                try:
                    if time.monotonic() - last_probe >= 10:
                        telemetry, last_probe = self.telemetry(), time.monotonic()
                        if self.drop:
                            self.drop.prune()
                    if self._stopped():
                        break
                    polled = self.poll_once(wait_seconds=1, telemetry=telemetry)
                    if not self._stopped() and (job := polled.get("task")) is not None:
                        self.send_reply(self.task(job))
                except TunnelRejected as exc:
                    if exc.status in (401, 403, 404, 409, 410):
                        break
                    self._wait(1)
                except (OSError, http.client.HTTPException, ValueError, RecursionError):
                    self._wait(1)
        finally:
            try:
                try:
                    self._stopped()
                    self.disconnect()
                finally:
                    drop, self.drop = self.drop, None
                    if drop is not None:
                        drop.close()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint-url", required=True)
    parser.add_argument("--invite-token", required=True)
    parser.add_argument("--hub-node-id", required=True)
    parser.add_argument("--hub-public-key", required=True)
    parser.add_argument("--openai-port", type=int, default=8000)
    parser.add_argument("--drop-dir")
    parser.add_argument("--provider", default="cloud")
    parser.add_argument("--allow-commands", action="store_true")
    args = parser.parse_args()
    try:
        Worker(**vars(args)).run()
    except (ValueError, OSError, http.client.HTTPException, TunnelRejected):
        parser.exit(1, "Worker could not start or authenticate to the Hub.\n")


if __name__ == "__main__":
    main()
