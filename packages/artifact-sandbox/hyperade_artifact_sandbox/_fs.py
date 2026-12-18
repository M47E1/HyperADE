"""Read-only handle walks. No name is followed through a symlink or reparse point."""

import errno
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .policy import plain_segment, sensitive_segment


def valid_path(path):
    if not path.is_absolute() or not all(
        plain_segment(part) and not sensitive_segment(part) for part in path.parts[1:]
    ):
        return False
    if os.name == "nt":
        return bool(re.fullmatch(r"[A-Za-z]:\\", path.anchor))
    return path.anchor == "/"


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

    _create = _bind("CreateFileW", W.HANDLE, W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p,
                    W.DWORD, W.DWORD, W.HANDLE)
    _close = _bind("CloseHandle", W.BOOL, W.HANDLE)
    _type = _bind("GetFileType", W.DWORD, W.HANDLE)
    _info = _bind("GetFileInformationByHandle", W.BOOL, W.HANDLE, C.POINTER(_Info))
    _final = _bind("GetFinalPathNameByHandleW", W.DWORD, W.HANDLE, W.LPWSTR, W.DWORD, W.DWORD)
    _long_name = _bind("GetLongPathNameW", W.DWORD, W.LPCWSTR, W.LPWSTR, W.DWORD)
    _drive = _bind("GetDriveTypeW", W.UINT, W.LPCWSTR)
    _device = _bind("QueryDosDeviceW", W.DWORD, W.LPCWSTR, W.LPWSTR, W.DWORD)
    _LONG = "\\\\?\\"

    def _local_drive(path):
        buf = C.create_unicode_buffer(1024)
        return _drive(path.anchor) in (2, 3, 5, 6) and bool(
            _device(path.drive, buf, len(buf)) and re.fullmatch(r"\\Device\\[^\\]+", buf.value, re.I)
        )

    def _long_child(path):
        raw = _LONG + str(path)
        size = _long_name(raw, None, 0)
        if not 0 < size <= 32768:
            raise OSError("Unsafe artifact path")
        buf = C.create_unicode_buffer(size)
        if not 0 < _long_name(raw, buf, size) < size or not buf.value.startswith(_LONG):
            raise OSError("Unsafe artifact path")
        expanded = Path(buf.value[len(_LONG):])
        if not valid_path(expanded) or expanded.parent != path.parent:
            raise OSError("Unsafe artifact path")
        return expanded

    def _verify(handle, path, directory, *, expand=False):
        info = _Info()
        if (
            not _info(handle, C.byref(info)) or _type(handle) != 1 or info.attrs & (0x400 | 0x40)
            or bool(info.attrs & 0x10) != directory or (not directory and info.links != 1)
        ):
            raise OSError("Unsafe file handle")
        if expand:
            path = _long_child(path)
        size = _final(handle, None, 0, 0)
        if not 0 < size <= 32768:
            raise OSError("Unsafe final path")
        buf = C.create_unicode_buffer(size)
        if not 0 < _final(handle, buf, size, 0) < size or not buf.value.startswith(_LONG):
            raise OSError("Unsafe final path")
        actual = Path(buf.value[len(_LONG):])
        if not valid_path(actual) or actual != path or (not expand and actual.parts[1:] != path.parts[1:]):
            raise OSError("Unsafe final path")
        return actual

    def _win_open(path, directory, *, read=False, expand=False):
        handle = _create(
            _LONG + str(path), 0x80000000 if read else 0, 1 if read else 3,
            None, 3, 0x00200000 | 0x02000000, None,
        )
        if handle == C.c_void_p(-1).value:
            raise C.WinError(C.get_last_error())
        try:
            actual = _verify(handle, path, directory, expand=expand)
        except BaseException:
            _close(handle)
            raise
        return handle, actual

    def normalize_path(path, *, directory=False):
        if not valid_path(path) or not _local_drive(path) or (not directory and not path.name):
            raise OSError("Unsafe artifact path")
        # Metadata-only. Expand each entry after checking its raw handle, with
        # all earlier components pinned. Never walk through a reparse point.
        with ExitStack() as stack:
            handle, current = _win_open(Path(path.anchor), True)
            stack.callback(_close, handle)
            for index, part in enumerate(path.parts[1:], 1):
                handle, current = _win_open(current / part, directory or index < len(path.parts) - 1,
                                            expand=True)
                stack.callback(_close, handle)
            return current

    @contextmanager
    def _open_checked(path):
        if not _local_drive(path):
            raise OSError("Unsafe volume")
        with ExitStack() as stack:
            for parent in reversed(path.parents):
                handle, _ = _win_open(parent, True)
                stack.callback(_close, handle)
            handle, _ = _win_open(path, False, read=True)
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            except BaseException:
                _close(handle)
                raise
            stack.callback(os.close, fd)

            def current():
                _verify(handle, path, False)
                # Python 3.10's pathname stat may reopen with share mode zero.
                # Use the already verified handle while its name and ancestors are pinned.
                return os.fstat(fd)

            yield fd, current

else:
    _DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def normalize_path(path, *, directory=False):
        return path

    @contextmanager
    def _open_checked(path):
        with ExitStack() as stack:
            parent = os.open("/", _DIR)
            stack.callback(os.close, parent)
            for part in path.parts[1:-1]:
                parent = os.open(part, _DIR, dir_fd=parent)
                stack.callback(os.close, parent)
            named = os.lstat(path.name, dir_fd=parent)
            if not stat.S_ISREG(named.st_mode):
                raise OSError("Unsafe artifact file")
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            if not os.path.samestat(named, os.fstat(fd)):
                raise OSError("Artifact changed")

            def current():
                item = os.lstat(path.name, dir_fd=parent)
                # Check that the original directory path still names this inode.
                with ExitStack() as verify:
                    check = os.open("/", _DIR)
                    verify.callback(os.close, check)
                    for part in path.parts[1:-1]:
                        check = os.open(part, _DIR, dir_fd=check)
                        verify.callback(os.close, check)
                    if not os.path.samestat(os.fstat(parent), os.fstat(check)):
                        raise OSError("Artifact directory changed")
                return item

            yield fd, current


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def checked_read(path, cap, expected=None):
    """Inspect at mint; at read, require the minted file identity and size."""
    if not valid_path(path) or not path.name:
        raise OSError("Unsafe artifact path")
    with _open_checked(path) as (fd, current):
        before = os.fstat(fd)
        named = current()
        stamp = _stamp(before)
        if (
            not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size < 0
            or not os.path.samestat(before, named) or stamp != _stamp(named)
        ):
            raise OSError("Unsafe artifact file")
        if before.st_size > cap:
            raise OSError(errno.EFBIG, "Artifact too large")
        if expected is None:
            return stamp
        if stamp != expected:
            raise OSError("Artifact changed")
        data = bytearray()
        while len(data) <= before.st_size:
            block = os.read(fd, min(64 << 10, before.st_size + 1 - len(data)))
            if not block:
                break
            data.extend(block)
        after = os.fstat(fd)
        named = current()
        if (
            len(data) != before.st_size or after.st_nlink != 1
            or not os.path.samestat(before, after) or not os.path.samestat(after, named)
            or stamp != _stamp(after) or stamp != _stamp(named)
        ):
            raise OSError("Artifact changed")
        return bytes(data)
