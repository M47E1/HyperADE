"""Private, single-link token files. Never follow a path component indirectly."""

import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path


def default_token_path(app_name: str = "HyperADE") -> Path:
    if (not isinstance(app_name, str) or app_name in ("", ".", "..")
            or any(c in app_name for c in "/\\:\0")):
        raise ValueError("app_name must be one directory component")
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", ""))
        if not base.is_absolute():
            raise ValueError("LOCALAPPDATA must be absolute")
        return base / app_name / "loopback.token"
    base = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not base.is_absolute():
        base = Path.home() / ".local" / "state"
    return base / app_name.lower() / "loopback.token"


def _path(path):
    path = Path(path) if path is not None else default_token_path()
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.is_absolute() or ".." in path.parts or not path.name or path.is_reserved():
        raise ValueError("invalid token path")
    if os.name == "nt" and (len(path.drive) != 2 or not path.drive.endswith(":") or any(
        ":" in part or part.endswith((" ", ".")) or Path(part).is_reserved()
        for part in path.parts[1:]
    )):
        raise ValueError("use an ordinary local Windows path")
    return path


def _safe_stat(info, *, directory=False):
    matches = stat.S_ISDIR if directory else stat.S_ISREG
    if (getattr(info, "st_file_attributes", 0) & 0x400
            or stat.S_ISLNK(info.st_mode) or not matches(info.st_mode)):
        raise PermissionError("unsafe token path component")
    if not directory and info.st_nlink != 1:
        raise PermissionError("token must have exactly one link")


@contextmanager
def _posix_parent(path, *, create):
    # Anchor traversal to open directories; lstat alone is not race safe.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = path.anchor
    _safe_stat(os.lstat(root), directory=True)
    fd = os.open(root, flags)
    try:
        for part in path.parent.parts[1:]:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            _safe_stat(os.lstat(part, dir_fd=fd), directory=True)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("token parent must be owned by this user and mode 0700")
        yield fd
    finally:
        os.close(fd)


def _read_fd(fd, *, max_bytes=None):
    with os.fdopen(fd, "rb", buffering=0) as stream:
        # On Windows link count and reparse attributes are checked by Win32.
        info = os.fstat(stream.fileno())
        size = info.st_size
        if not stat.S_ISREG(info.st_mode) or (size != 64 if max_bytes is None else size > max_bytes):
            raise ValueError("Invalid private file size")
        data = stream.read(size)
        if len(data) != size or os.fstat(stream.fileno()).st_size != size:
            raise ValueError("Private file changed while reading")
    return data


def _write_fd(fd, data):
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _posix_write(path, data):
    with _posix_parent(path, create=True) as parent:
        try:
            _safe_stat(os.lstat(path.name, dir_fd=parent))
        except FileNotFoundError:
            pass
        temp = ".token-" + secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temp, flags, 0o600, dir_fd=parent)
        try:
            _write_fd(fd, data)
            os.replace(temp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            os.unlink(temp, dir_fd=parent)
            raise


def write_private(path, data):
    path = _path(path)
    if os.name == "nt":
        from . import _windows
        _windows.write_private(path, data)
    else:
        _posix_write(path, data)


@contextmanager
def private_directory(path, *, create=False):
    """Open a user-only directory, without changing an existing directory's permissions."""
    path = _path(path)
    if os.name == "nt":
        from . import _windows
        with _windows.private_directory(path, create=create):
            yield
    else:
        with _posix_parent(path / ".anchor", create=create):
            yield


def read_private(path, *, max_bytes=None):
    path = _path(path)
    if os.name == "nt":
        from . import _windows
        return _windows.read_private(path, max_bytes=max_bytes)
    with _posix_parent(path, create=False) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            _safe_stat(info)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise PermissionError("token file must be owned by this user and mode 0600")
        except BaseException:
            os.close(fd)
            raise
        return _read_fd(fd, max_bytes=max_bytes)
