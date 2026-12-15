"""Filesystem boundary for client-selected workspaces and uploaded chat media."""

import os
import stat
import subprocess
from unicodedata import category

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.discovery import find_cli
from hyperade_drop import is_plain_local
from hyperade_drop.fs import Directory
from hyperade_drop.protocol import plain_segment


def create_workspace(parent, name, git_init):
    try:
        # Windows keeps parent handles open without delete sharing; POSIX uses mkdirat.
        with Directory(parent) as directory:
            path = directory.path / name
            if os.name == "nt":
                path.mkdir()
            else:
                directory.same_location()
                os.mkdir(name, dir_fd=directory.scan_path)
            if (not git_init or not is_plain_local(path) or not (git := find_cli("git", windows_suffixes=(".exe",)))
                    or not os.path.isabs(git) or (os.name == "nt" and not git.lower().endswith(".exe"))):
                return False
            try:
                with Directory(path) as child:
                    return subprocess.run(
                        [git, "init", "--template="], cwd=child.path, stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
                        env={k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")},
                    ).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                return False
    except FileExistsError as exc:
        raise AdapterError(409, "already_exists", "Workspace already exists") from exc
    except OSError as exc:
        raise AdapterError(400, "invalid_request", "Could not create workspace under this parent") from exc


def _mime(head):
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def resolve_media(vault, media_id):
    try:
        folder = vault / media_id
        with Directory(folder) as directory, os.scandir(directory.scan_path) as entries:
            file = next(entries, None)
            if (file is None or next(entries, None) is not None or not plain_segment(file.name)
                    or any(category(ch) == "Cc" for ch in file.name)):
                raise OSError("Invalid media entry")
            path = directory.path / file.name
            before = directory.file_stat(file.name)
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or not is_plain_local(path, file=True)):
                raise OSError("Unsafe media file")
            if os.name == "nt":
                source = path.open("rb")
            else:
                source = os.fdopen(os.open(file.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                           dir_fd=directory.scan_path), "rb")
            with source:
                info = os.fstat(source.fileno())
                if info.st_nlink != 1 or not os.path.samestat(info, before):
                    raise OSError("Media file changed")
                directory.same_location()
                return {"media_id": media_id, "name": file.name, "path": str(path),
                        "mime": _mime(source.read(12)), "size": info.st_size}
    except OSError as exc:
        raise AdapterError(404, "media_not_found", "Uploaded media not found") from exc
