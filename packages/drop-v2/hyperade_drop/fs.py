"""Pinned receive directories and exclusive, non-overwriting part files."""

import json
import os
import re
import secrets
import stat
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from .protocol import TEMP_PREFIX, plain_segment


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
            self.fd = None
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
            self.scan_path = self.fd = fd

    def same_location(self):
        if os.name != "nt":
            with Directory(self.path) as other:
                if not os.path.samestat(os.fstat(self.scan_path), os.fstat(other.scan_path)):
                    raise _unsafe()

    def _entry(self, name):
        return _LONG + str(self.path / name) if os.name == "nt" else name

    def file_stat(self, name):
        return os.lstat(self._entry(name), dir_fd=self.fd)

    def unlink(self, name):
        os.unlink(self._entry(name), dir_fd=self.fd)

    @contextmanager
    def open_read(self, name, *, delete=False):
        """Open a single-link regular file under this parent, never an alias."""
        if not plain_segment(name):
            raise _unsafe()
        if os.name == "nt":
            path = self.path / name
            # Deny in-place writes. A removal handle also pins the name until deletion.
            handle = _win_open(path, access=0x80000000 | (_DELETE if delete else 0), share=1 if delete else 5)
            try:
                _, actual = _win_verify(handle, path, single=True, expand=True)
                if actual.name.casefold() != name.casefold():
                    raise _unsafe()
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
            except BaseException:
                _close(handle)
                raise
        else:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=self.fd)
        try:
            stream = os.fdopen(fd, "rb", buffering=0)
        except BaseException:
            os.close(fd)  # The CRT owns the HANDLE after open_osfhandle succeeds.
            raise
        with stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not os.path.samestat(info, self.file_stat(name))):
                raise _unsafe()
            self.same_location()
            yield stream

    def delete_open(self, name, stream):
        """Remove the verified handle, never unlink a public name after a stat."""
        if os.name == "nt":
            _win_delete(msvcrt.get_osfhandle(stream.fileno()))
            return

        # POSIX has no unlink-by-fd. Claim the entry in a private directory,
        # then check what actually moved. Restore a raced entry without overwriting.
        staging = TEMP_PREFIX + secrets.token_hex(16)
        os.mkdir(staging, 0o700, dir_fd=self.fd)
        try:
            private = os.open(staging, _DIR, dir_fd=self.fd)
            try:
                os.rename(name, "file", src_dir_fd=self.fd, dst_dir_fd=private)
                try:
                    moved = os.lstat("file", dir_fd=private)
                    if moved.st_nlink != 1 or not os.path.samestat(moved, os.fstat(stream.fileno())):
                        raise _unsafe()
                    os.unlink("file", dir_fd=private)
                except OSError:
                    os.link("file", name, src_dir_fd=private, dst_dir_fd=self.fd, follow_symlinks=False)
                    os.unlink("file", dir_fd=private)
                    raise
            finally:
                os.close(private)
        finally:
            with suppress(OSError):  # Keep the staged file if the original name was reclaimed.
                os.rmdir(staging, dir_fd=self.fd)

    def read_json(self, name, limit=8192):
        with self.open_read(name) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Drop metadata too large")
        return json.loads(data)

    def write_json(self, name, value, limit=8192):
        data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        if len(data) > limit:
            raise OSError("Drop metadata too large")
        self.same_location()
        temp = TEMP_PREFIX + secrets.token_hex(16) + ".tmp"
        fd = os.open(self._entry(temp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            os.replace(self._entry(temp), self._entry(name), src_dir_fd=self.fd, dst_dir_fd=self.fd)
        except BaseException:
            self.unlink(temp)
            raise


def is_plain_local(path: Path, *, file: bool = False) -> bool:
    try:
        path = Path(path)
        with Directory(path.parent if file else path) as directory:
            if file:
                if os.name == "nt":
                    if not plain_segment(path.name):
                        return False
                    child = directory.path / path.name
                    handle = _win_open(child, share=3)
                    try:
                        _win_verify(handle, child, expand=True)
                    finally:
                        _close(handle)
                elif not path.name or not stat.S_ISREG(directory.file_stat(path.name).st_mode):
                    return False
        return True
    except (OSError, ValueError, TypeError):
        return False


class Part:
    def __init__(self, directory: Path, name: str, *, resume=False):
        self.directory = Directory(directory)
        self.name = name
        try:
            if os.name == "nt":
                path = self.directory.path / name
                handle = _win_open(path, 0x80000000 | _WRITE | _DELETE, share=0, create=3 if resume else 1)
                try:
                    _win_verify(handle, path, single=True)
                    self.fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
                except BaseException:
                    try:
                        if not resume:
                            _win_delete(handle)
                    finally:
                        _close(handle)
                    raise
            else:
                parent = self.directory.scan_path
                flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
                if not resume:
                    flags |= os.O_CREAT | os.O_EXCL
                self.fd = os.open(name, flags, 0o600, dir_fd=parent)
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._posix_match(single=True)
                except BaseException:
                    try:
                        if not resume:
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


def sweep_part(directory: Directory, name: str, cutoff: float):
    """Delete only a stale, opened, unshared regular part."""
    if not plain_segment(name):
        return
    before = directory.file_stat(name)
    if not stat.S_ISREG(before.st_mode) or before.st_mtime > cutoff:
        return
    if os.name == "nt":
        path = directory.path / name
        handle = _win_open(path, _DELETE, share=0)
        try:
            info, _ = _win_verify(handle, path, single=True)
            written = (info.written.dwHighDateTime << 32) | info.written.dwLowDateTime
            if written <= (cutoff + 11644473600) * 10_000_000:
                _win_delete(handle)
        finally:
            _close(handle)
    else:
        fd = os.open(name, _PART, dir_fd=directory.scan_path)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = os.fstat(fd)
            if (
                stat.S_ISREG(current.st_mode) and current.st_nlink == 1
                and current.st_mtime <= cutoff and os.path.samestat(before, current)
                and os.path.samestat(current, directory.file_stat(name))
            ):
                os.unlink(name, dir_fd=directory.scan_path)
        finally:
            os.close(fd)
