"""Win32 token I/O. Imported only on Windows."""

import ctypes as c
import msvcrt
import os
import re
import secrets
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as w

from .fs import _read_fd, _safe_stat

_K = c.WinDLL("kernel32", use_last_error=True)
_A = c.WinDLL("advapi32", use_last_error=True)
_PTR = c.c_void_p
_INVALID = _PTR(-1).value
_READ, _WRITE = 0x80000000, 0x40000000
_OPEN, _CREATE = 3, 1
_REPARSE, _BACKUP = 0x00200000, 0x02000000


class _SecurityAttributes(c.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", _PTR), ("inherit", w.BOOL)]


class _FileInfo(c.Structure):
    _fields_ = [("attributes", w.DWORD), ("created", w.FILETIME),
                ("accessed", w.FILETIME), ("written", w.FILETIME),
                ("volume", w.DWORD), ("size_hi", w.DWORD), ("size_lo", w.DWORD),
                ("links", w.DWORD), ("index_hi", w.DWORD), ("index_lo", w.DWORD)]


class _RenameInfo(c.Structure):
    _fields_ = [("replace", w.DWORD), ("root", w.HANDLE), ("length", w.DWORD),
                ("name", w.WCHAR * 1)]


def _api(dll, name, restype, *argtypes):
    fn = getattr(dll, name)
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


_create_file = _api(_K, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD,
                    c.POINTER(_SecurityAttributes), w.DWORD, w.DWORD, w.HANDLE)
_create_directory = _api(_K, "CreateDirectoryW", w.BOOL, w.LPCWSTR, c.POINTER(_SecurityAttributes))
_info = _api(_K, "GetFileInformationByHandle", w.BOOL, w.HANDLE, c.POINTER(_FileInfo))
_volume_info = _api(_K, "GetVolumeInformationByHandleW", w.BOOL, w.HANDLE,
                    w.LPWSTR, w.DWORD, _PTR, _PTR, c.POINTER(w.DWORD), w.LPWSTR, w.DWORD)
_file_type = _api(_K, "GetFileType", w.DWORD, w.HANDLE)
_set_info = _api(_K, "SetFileInformationByHandle", w.BOOL, w.HANDLE, c.c_int, _PTR, w.DWORD)
_current_process = _api(_K, "GetCurrentProcess", w.HANDLE)
_close = _api(_K, "CloseHandle", w.BOOL, w.HANDLE)
_free = _api(_K, "LocalFree", _PTR, _PTR)
_open_token = _api(_A, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
_token_info = _api(_A, "GetTokenInformation", w.BOOL, w.HANDLE, w.DWORD, _PTR,
                   w.DWORD, c.POINTER(w.DWORD))
_sid_text = _api(_A, "ConvertSidToStringSidW", w.BOOL, _PTR, c.POINTER(_PTR))
_sddl = _api(_A, "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL,
             w.LPCWSTR, w.DWORD, c.POINTER(_PTR), _PTR)
_to_sddl = _api(_A, "ConvertSecurityDescriptorToStringSecurityDescriptorW", w.BOOL,
                _PTR, w.DWORD, w.DWORD, c.POINTER(_PTR), _PTR)
_get_security = _api(_A, "GetSecurityInfo", w.DWORD, w.HANDLE, c.c_int, w.DWORD,
                     _PTR, _PTR, _PTR, _PTR, c.POINTER(_PTR))


def _check(result):
    if not result:
        raise c.WinError(c.get_last_error())


def _open(path, access, share, disposition, flags, security=None):
    handle = _create_file(str(path), access, share, security, disposition, flags, None)
    if handle == _INVALID:
        raise c.WinError(c.get_last_error())
    return handle


def _inspect(handle, *, directory=False):
    info = _FileInfo()
    _check(_info(handle, c.byref(info)))
    if (info.attributes & 0x400 or bool(info.attributes & 0x10) != directory
            or _file_type(handle) != 1 or (not directory and info.links != 1)):
        raise PermissionError("unsafe token file or directory handle")


def _user_sid():
    token = w.HANDLE()
    _check(_open_token(_current_process(), 0x0008, c.byref(token)))
    try:
        size = w.DWORD()
        _token_info(token, 1, None, 0, c.byref(size))  # TokenUser size query
        if not size.value:
            raise c.WinError(c.get_last_error())
        buf = c.create_string_buffer(size.value)
        _check(_token_info(token, 1, buf, size.value, c.byref(size)))
        sid = c.cast(buf, c.POINTER(_PTR))[0]  # TOKEN_USER starts with a PSID.
        text = _PTR()
        _check(_sid_text(sid, c.byref(text)))
        try:
            return c.wstring_at(text)
        finally:
            _free(text)
    finally:
        _close(token)


@contextmanager
def _security():
    sid = _user_sid()
    descriptor = _PTR()
    _check(_sddl(f"O:{sid}D:P(A;;FA;;;{sid})", 1, c.byref(descriptor), None))
    try:
        yield _SecurityAttributes(c.sizeof(_SecurityAttributes), descriptor, False)
    finally:
        _free(descriptor)


def _descriptor_text(descriptor):
    text = _PTR()
    _check(_to_sddl(descriptor, 1, 5, c.byref(text), None))  # Owner + DACL
    try:
        return c.wstring_at(text)
    finally:
        _free(text)


def _dacl_text(text):
    # Ignore descriptor bookkeeping bits, not the protection bit or ACE flags.
    return re.sub(r"D:P(?:AI|AR)*(?=\()", "D:P", text)


def _check_private(handle, expected):
    descriptor = _PTR()
    status = _get_security(handle, 1, 5, None, None, None, None, c.byref(descriptor))
    if status:
        raise c.WinError(status)
    try:
        if _dacl_text(_descriptor_text(descriptor)) != _dacl_text(_descriptor_text(expected.descriptor)):
            raise PermissionError("token owner or protected DACL does not match current user")
    finally:
        _free(descriptor)


def _rename(handle, path):
    name = str(path).encode("utf-16-le")
    length = max(c.sizeof(_RenameInfo), _RenameInfo.name.offset + len(name) + 2)
    buffer = c.create_string_buffer(length)
    info = _RenameInfo.from_buffer(buffer)
    info.replace, info.length = 1, len(name)
    c.memmove(c.addressof(buffer) + _RenameInfo.name.offset, name, len(name))
    _check(_set_info(handle, 3, buffer, length))  # FileRenameInfo


def _discard(handle):
    delete_pending = w.BOOL(True)
    _set_info(handle, 4, c.byref(delete_pending), c.sizeof(delete_pending))  # FileDispositionInfo


def _mkdir_private(path, security):
    if not _create_directory(str(path), c.byref(security)):
        error = c.get_last_error()
        if error != 183:  # ERROR_ALREADY_EXISTS
            raise c.WinError(error)


@contextmanager
def _parent_handles(path, *, create):
    with ExitStack() as stack:
        security = None
        for directory in reversed(path.parents):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                if not create or directory.parent == directory:
                    raise
                if security is None:
                    security = stack.enter_context(_security())
                _mkdir_private(directory, security)
                info = directory.lstat()
            _safe_stat(info, directory=True)
            # Deny deletion/rename while walking the remaining components.
            handle = _open(directory, 0x80, 3, _OPEN, _REPARSE | _BACKUP)
            stack.callback(_close, handle)
            _inspect(handle, directory=True)
        if create:
            flags = w.DWORD()
            _check(_volume_info(handle, None, 0, None, None, c.byref(flags), None, 0))
            if not flags.value & 0x8:  # FILE_PERSISTENT_ACLS
                raise PermissionError("token volume must support persistent ACLs")
        yield


@contextmanager
def private_directory(path, *, create):
    with _parent_handles(path, create=False), _security() as security:
        if create:
            _mkdir_private(path, security)
        handle = _open(path, _READ, 3, _OPEN, _REPARSE | _BACKUP)
        try:
            _inspect(handle, directory=True)
            _check_private(handle, security)
            yield
        finally:
            _close(handle)


def exclusive_file(path):
    with _parent_handles(path, create=False), _security() as security:
        # OPEN_ALWAYS + FILE_SHARE_READ: exactly one writer, no replacement.
        # Read-only directory snapshots can still inspect the empty marker.
        handle = _open(path, _READ | _WRITE, 1, 4, _REPARSE, c.byref(security))
        try:
            _inspect(handle)
            _check_private(handle, security)
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            _close(handle)
            raise
        try:
            return os.fdopen(fd, "r+b", buffering=0)
        except BaseException:
            os.close(fd)  # open_osfhandle transferred ownership to the CRT.
            raise


def read_private(path, *, max_bytes=None):
    with _parent_handles(path, create=False):
        handle = _open(path, _READ, 1, _OPEN, _REPARSE)
        try:
            _inspect(handle)
            with _security() as security:
                _check_private(handle, security)
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close(handle)
            raise
        return _read_fd(fd, max_bytes=max_bytes)


def write_private(path, data):
    with _parent_handles(path, create=True):
        try:
            _safe_stat(path.lstat())
        except FileNotFoundError:
            pass
        temp = path.with_name(".token-" + secrets.token_hex(16))
        with _security() as security:
            handle = _open(temp, _WRITE | 0x10000, 0, _CREATE, _REPARSE, c.byref(security))  # DELETE
            try:
                _inspect(handle)
                _check_private(handle, security)
                fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
            except BaseException:
                _discard(handle)
                _close(handle)
                raise
            with os.fdopen(fd, "wb") as stream:
                try:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                    _rename(handle, path)
                except BaseException:
                    _discard(handle)
                    raise
