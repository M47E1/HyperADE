"""Private, single-link token files. Never follow a path component indirectly."""

import errno
import os
import re
import secrets
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path


# Keep the credential package standalone, including when used without a launcher.
_AGENT_DIRS = tuple("." + name for name in ("claude", "codex"))
_PROTECTED = {*_AGENT_DIRS, *(name + ".json" for name in _AGENT_DIRS),
              "auth.json", ".credentials.json", "credentials.json", "oauth_creds.json"}


def _check_location(part):
    name = part.rstrip(" .").casefold()
    if name in _PROTECTED or (name.startswith("state_") and ".sqlite" in name):
        raise PermissionError("Protected startup location")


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


def _windows_reserved(name):
    if ":" in name or name.endswith((" ", ".")):
        return True
    check = getattr(os.path, "isreserved", None)
    if check is not None:
        return check(name)
    stem = name.partition(".")[0].rstrip(" ").upper()
    return (bool(re.search(r'[<>"/\\|?*\x00-\x1f]', name))
            or stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
            or bool(re.fullmatch(r"(?:COM|LPT)[1-9¹²³]", stem)))


def _path(path):
    path = Path(path) if path is not None else default_token_path()
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.is_absolute() or ".." in path.parts or not path.name:
        raise ValueError("invalid token path")
    for part in path.parts[1:]:
        _check_location(part)
    if os.name == "nt" and (len(path.drive) != 2 or not path.drive.endswith(":") or any(
        _windows_reserved(part) for part in path.parts[1:]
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


def ensure_state_dir(path):
    """Create missing components privately; never repair permissions on existing directories."""
    path = _path(path)
    if os.name == "nt":
        from . import _windows
        with _windows._parent_handles(path / ".anchor", create=True):
            pass
    else:
        # A node or Hub may be the first writer under the shared credential directory.
        state = default_token_path().parent
        if state in path.parents:
            with private_directory(state, create=True):
                pass
        with private_directory(path, create=True):
            pass
    return path


class InstanceBusy(RuntimeError):
    """Another Hub holds the data directory lock."""


class _InstanceLock(ExitStack):
    closed = False

    def __init__(self, path):
        super().__init__()
        self.path = path

    def verify_dir(self, directory):
        """Re-walk the configured name, not just the still-open original directory."""
        if self.closed or directory != self.path.parent:
            raise PermissionError("Hub data directory changed")
        try:
            if os.name == "nt":
                from . import _windows
                with _windows._parent_handles(self.path, create=False) as (handle, _):
                    valid = _windows._inspect(handle, directory=True) == self.identity
            else:
                pinned = os.fstat(self.parent)
                with _posix_parent(self.path, create=False) as fd:
                    valid = ((pinned.st_dev, pinned.st_ino) == self.identity
                             and os.path.samestat(pinned, os.fstat(fd))
                             and os.path.samestat(pinned, os.lstat(directory)))
        except OSError as exc:
            raise PermissionError("Cannot verify Hub data directory") from exc
        if not valid:
            raise PermissionError("Hub data directory changed")

    def anchored_dir(self):
        # Windows holds the entire chain and marker without FILE_SHARE_DELETE.
        if os.name == "nt":
            return self.path.parent
        for root in ("/proc/self/fd", "/dev/fd"):
            alias = Path(root) / str(self.parent)
            try:
                info = os.stat(f"{alias}/.")  # Must support child lookup, not just stat(fd).
            except OSError:
                continue
            if (info.st_dev, info.st_ino) == self.identity:
                return alias
        # StateStore runs recovery in its constructor; a post-open check is too late.
        raise PermissionError("Hub requires a usable directory fd anchor (/proc/self/fd or /dev/fd)")

    def file_stat(self, name, *, reserve=False):
        """Remember even a new file's identity before a path-based opener runs."""
        if not name or Path(name).name != name or name == "..":
            raise ValueError("Expected a single filename")
        entry = self.path.parent / name if os.name == "nt" else name
        at = {} if os.name == "nt" else {"dir_fd": self.parent}
        if reserve:
            try:
                fd = os.open(entry, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, **at)
            except FileExistsError:
                pass
            else:
                try:
                    return os.fstat(fd)
                finally:
                    os.close(fd)
        info = os.lstat(entry, **at)
        _safe_stat(info)
        return info

    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.closed = True


def instance_lock(path):
    """Keep both the directory and its marker locked until the instance is closed."""
    path = _path(path)
    held = _InstanceLock(path)
    try:
        if os.name == "nt":
            from . import _windows
            held.parent = held.enter_context(_windows.exclusive_file(path))
            held.identity = _windows._inspect(held.parent, directory=True)
        else:
            import fcntl

            parent = held.parent = held.enter_context(_posix_parent(path, create=False))
            info = os.fstat(parent)
            held.identity = info.st_dev, info.st_ino
            # A replaceable marker alone is never a sufficient lock.
            operation = fcntl.LOCK_EX | fcntl.LOCK_NB
            try:
                fcntl.flock(parent, operation)
            except OSError as exc:
                if exc.errno in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
                    raise PermissionError(exc.errno, "Hub requires a filesystem supporting directory flock") from exc
                raise
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(path.name, flags, 0o600, dir_fd=parent)
            held.callback(os.close, fd)
            info = os.fstat(fd)
            _safe_stat(info)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise PermissionError("lock must be owned by this user and mode 0600")
            fcntl.flock(fd, operation)
            if not os.path.samestat(info, os.lstat(path.name, dir_fd=parent)):
                raise PermissionError("lock file changed during startup")
        return held
    except BaseException as exc:
        held.close()
        if isinstance(exc, BlockingIOError) or getattr(exc, "winerror", None) == 32:
            raise InstanceBusy("Another Hub is already using this data directory. "
                               "Use the running Hub's listen address or choose a different --data-dir.") from None
        raise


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
