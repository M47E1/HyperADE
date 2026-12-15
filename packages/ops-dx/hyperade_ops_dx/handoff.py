"""Stage a completed Drop v2 file as Node Agent media, or plan a relay."""

import os
import stat
import tempfile
from pathlib import Path
from threading import Lock
from unicodedata import category

from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_drop.fs import Directory, is_plain_local
from hyperade_drop.protocol import TEMP_PREFIX, DropError, clean_drop_name, plain_segment
from hyperade_protocol import validate_node_id

_VAULT_LOCK = Lock()  # Serializes raw-vault writers in this process; NodeApp owns its own lock.
_TEXT_TYPES = {
    ".md": "text/markdown", ".txt": "text/plain", ".json": "application/json",
    ".csv": "text/csv", ".log": "text/plain", ".pdf": "application/pdf", ".html": "text/html",
}


def _checked_name(name):
    if (not isinstance(name, str) or not plain_segment(name) or any(category(ch) == "Cc" for ch in name)
            or sensitive_segment(name) or name.casefold().startswith(TEMP_PREFIX) or name.casefold().endswith(".part")):
        raise ValueError("Expected a plain, completed, non-sensitive Drop filename")
    try:
        if clean_drop_name(name) == name:
            return name
    except DropError as exc:
        raise ValueError("Invalid Drop filename") from exc
    raise ValueError("Expected the canonical Drop filename")


def _limit(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a nonnegative integer")
    return value


def _mime(name, raw):
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return _TEXT_TYPES.get(Path(name).suffix.lower(), "application/octet-stream")


def _open_drop(directory, name):
    if os.name != "nt":
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory.scan_path)

    import msvcrt
    from hyperade_drop.fs import _close, _win_open, _win_verify

    path = directory.path / name
    # Open and verify the same handle, including the expanded name (no 8.3 aliases).
    handle = _win_open(path, access=0x80000000, share=1)
    try:
        _, actual = _win_verify(handle, path, single=True, expand=True)
        if actual.name.casefold() != name.casefold():
            raise PermissionError("Drop filename aliases are not allowed")
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close(handle)
        raise


def read_drop_file(drop_dir, filename, *, max_bytes=25 << 20) -> tuple[str, bytes, str]:
    name = _checked_name(filename)
    limit = _limit(max_bytes, "max_bytes")
    with Directory(Path(drop_dir).absolute()) as directory:
        before = directory.file_stat(name)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or not is_plain_local(directory.path / name, file=True)):
            raise PermissionError("Unsafe Drop file")
        if before.st_size > limit:
            raise ValueError("Drop file exceeds max_bytes")
        with os.fdopen(_open_drop(directory, name), "rb", buffering=0) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or not os.path.samestat(before, opened):
                raise PermissionError("Drop file changed while opening")
            if opened.st_size > limit:
                raise ValueError("Drop file exceeds max_bytes")
            raw = stream.read(min(limit + 1, opened.st_size + 1))
            if len(raw) > limit:
                raise ValueError("Drop file exceeds max_bytes")
            after = os.fstat(stream.fileno())
            if (after.st_nlink != 1 or after.st_mtime_ns != opened.st_mtime_ns or len(raw) != opened.st_size
                    or after.st_size != opened.st_size or not os.path.samestat(after, directory.file_stat(name))):
                raise PermissionError("Drop file changed while reading")
            directory.same_location()
    return name, raw, _mime(name, raw)


def _check_quota(vault, size, max_total_bytes, max_files):
    count = 1  # The incoming upload consumes one file slot, even when empty.

    def scan(directory, *, top=False):
        nonlocal count, size
        with os.scandir(directory.scan_path) as entries:
            for entry in entries:
                # Windows directory enumeration does not populate st_nlink.
                info = directory.file_stat(entry.name)
                if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise PermissionError("Unsafe media entry")
                if top and stat.S_ISDIR(info.st_mode):
                    with Directory(directory.path / entry.name) as child:
                        scan(child)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    count, size = count + 1, size + info.st_size
                    check()
                else:
                    raise PermissionError("Unsafe media entry")

    def check():
        if count > max_files or size > max_total_bytes:
            raise DropError(413, "Media vault quota exceeded")

    check()
    scan(vault, top=True)


def _save_media(vault_path, name, raw, max_total_bytes, max_files):
    if not is_plain_local(vault_path):
        raise PermissionError("Unsafe media vault")
    with _VAULT_LOCK, Directory(vault_path) as vault:
        _check_quota(vault, len(raw), max_total_bytes, max_files)
        vault.same_location()
        folder = Path(tempfile.mkdtemp(prefix="upload-", dir=vault.path))
        created = False
        try:
            with Directory(folder) as child:
                path = child.path / name
                try:
                    if os.name == "nt":
                        stream = path.open("xb")
                    else:
                        stream = open(name, "xb", opener=lambda leaf, flags: os.open(
                            leaf, flags | os.O_NOFOLLOW, 0o600, dir_fd=child.scan_path))
                    created = True
                    with stream:
                        stream.write(raw)
                except BaseException:
                    if created:
                        if os.name == "nt":
                            path.unlink()
                        else:
                            os.unlink(name, dir_fd=child.scan_path)
                    raise
        except BaseException:
            if os.name == "nt":
                folder.rmdir()
            else:
                os.rmdir(folder.name, dir_fd=vault.scan_path)
            raise
    return {"media_id": folder.name, "name": name, "size": len(raw)}


def stage_drop_to_media(drop_dir, filename, media_target, *, max_bytes=25 << 20,
                        max_total_bytes=128 << 20, max_files=64) -> dict:
    """Stage into NodeApp or an offline, exclusively owned media vault.

    For a running NodeApp, pass the object, not the path to its media vault.
    NodeApp.save_media() shares the _media_lock with other uploads; a bare
    path does not share that lock or coordinate with other processes.
    """
    name, raw, mime = read_drop_file(drop_dir, filename, max_bytes=max_bytes)
    save = getattr(media_target, "save_media", None)
    if callable(save):
        saved = save(name, raw)
    else:
        saved = _save_media(Path(media_target).absolute(), name, raw,
                            _limit(max_total_bytes, "max_total_bytes"), _limit(max_files, "max_files"))
    return {"media_id": saved["media_id"], "name": saved["name"], "size": saved["size"],
            "mime": mime, "source_drop_name": filename}


def plan_cross_node_handoff(source_node_id, target_node_id, filename, size, *, max_bytes=25 << 20) -> dict:
    """Return logical, node-relative paths; staging assigns the actual upload ID."""
    source = validate_node_id(source_node_id)
    target = validate_node_id(target_node_id)
    name = _checked_name(filename)
    if _limit(size, "size") > _limit(max_bytes, "max_bytes"):
        raise ValueError("Drop file exceeds max_bytes")
    relay = source != target
    plan = {"mode": "remote_relay" if relay else "local_stage",
            "source_node_id": source, "target_node_id": target, "filename": name,
            "size": size, "requires_relay": relay, "target_media_path": f"media/{{media_id}}/{name}"}
    if relay:
        plan["source_drop_path"] = f"drop/{name}"
    return plan
