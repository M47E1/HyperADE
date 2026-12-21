"""Bounded static asset cache and isolated custom theme images."""

import gzip
import hashlib
import mimetypes
import os
import re
import secrets
import stat
from pathlib import Path
from xml.etree import ElementTree

from hyperade_artifact_sandbox import SVG_CSP
from hyperade_artifact_sandbox._fs import _open_checked, _stamp, normalize_path, valid_path
from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment
from hyperade_drop.fs import Part, is_plain_local

THEME_LIMIT = 6 << 20
THEME_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".svg": "image/svg+xml"}
HASHED = re.compile(r"[-.](?:[a-f0-9]{8,64}|(?=[a-zA-Z0-9_-]*[A-Z0-9])[a-zA-Z0-9_-]{8,16})\.[a-zA-Z0-9.]+$")
TEXT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
              ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
              ".json": "application/json; charset=utf-8", ".webmanifest": "application/manifest+json; charset=utf-8",
              ".svg": "image/svg+xml; charset=utf-8", ".txt": "text/plain; charset=utf-8",
              ".md": "text/markdown; charset=utf-8"}
CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
LOCAL_PREVIEW_CSP = CSP + "; frame-src 'self' http://127.0.0.1:*"


def safe_read(path, limit):
    if not valid_path(path) or not path.name:
        raise OSError("Unsafe asset path")
    path = normalize_path(path.parent, directory=True) / path.name
    with _open_checked(path) as (fd, current):
        before = os.fstat(fd)
        stamp = _stamp(before)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit
                or stamp != _stamp(current())):
            raise OSError("Unsafe asset file")
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(before.st_size + 1)
        after = os.fstat(fd)
        if len(data) != before.st_size or after.st_nlink != 1 or stamp != _stamp(after) or stamp != _stamp(current()):
            raise OSError("Asset changed during read")
        return data


def plain_directory(path):
    try:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400
    except OSError:
        return False


def _gzip_ok(header):
    weights = {}
    for entry in header.lower().split(","):
        name, _, params = entry.strip().partition(";")
        match = re.search(r"(?:^|;)\s*q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)\s*(?:;|$)", params)
        weights[name.strip()] = float(match[1]) if match else float(not params)
    return weights.get("gzip", weights.get("*", 0)) > 0


class AssetCache:
    def __init__(self, root):
        self.files = {}
        self.build_id = ""
        root = Path(root).absolute()
        budget = 64 << 20
        # Reject indirect ancestors before os.walk; safe_read still pins every file.
        if not valid_path(root) or not is_plain_local(root):
            return
        for directory, dirs, files in os.walk(root):
            dirs[:] = [name for name in dirs if plain_directory(Path(directory) / name)
                       and plain_segment(name) and not sensitive_segment(name)]
            for name in files:
                path = Path(directory) / name
                url = "/" + path.relative_to(root).as_posix()
                try:
                    data = safe_read(path, min(8 << 20, budget))
                except (OSError, ValueError):
                    continue
                mime = "application/javascript" if url == "/sw.js" else TEXT_TYPES.get(path.suffix.lower())
                zipped = gzip.compress(data, compresslevel=6, mtime=0) if mime else None
                mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
                budget -= len(data) + len(zipped or b"")
                digest = hashlib.sha256(data).hexdigest()[:32]
                if url == "/index.html":
                    self.build_id = digest
                tag = 'W/"' + digest + '"'
                policy = ("public, max-age=31536000, immutable" if url.startswith("/assets/")
                          and HASHED.search(name) else "no-cache")
                self.files[url] = data, zipped, mime, tag, policy
                if budget <= 0 or len(self.files) >= 8192:
                    return

    @property
    def validation_error(self):
        # Check the loaded result, including budget exhaustion and rejected index files.
        if "/index.html" not in self.files:
            return ("Missing or unsafe /index.html. Use the physical web directory (realpath), "
                    "without symlinks or reparse points.")
        return None

    def get(self, path, headers, *, allow_loopback_preview=False):
        if path not in self.files and (path.startswith("/assets/") or "." in path.rsplit("/", 1)[-1]):
            return 404, {}, b""
        entry = self.files.get(path, self.files.get("/index.html"))
        if entry is None:
            return 404, {}, b""
        data, zipped, mime, tag, policy = entry
        out = {"Content-Type": mime, "ETag": tag, "Cache-Control": policy, "X-Content-Type-Options": "nosniff"}
        if mime.startswith("text/html"):
            out["Content-Security-Policy"] = LOCAL_PREVIEW_CSP if allow_loopback_preview else CSP
        if zipped is not None:
            out["Vary"] = "Accept-Encoding"
            if _gzip_ok(headers.get("Accept-Encoding", "")):
                out["Content-Encoding"], data = "gzip", zipped
        candidates = [x.strip().removeprefix("W/") for x in headers.get("If-None-Match", "").split(",")]
        return (304, out, b"") if "*" in candidates or tag[2:] in candidates else (200, out, data)


def image_matches(mime, data):
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
    if mime == "image/webp":
        return (len(data) >= 20 and data[:4] == b"RIFF" and data[8:16] in
                (b"WEBPVP8 ", b"WEBPVP8L", b"WEBPVP8X") and int.from_bytes(data[4:8], "little") == len(data) - 8)
    text = data.decode("utf-8")
    return "<!" not in text and ElementTree.fromstring(text).tag == "{http://www.w3.org/2000/svg}svg"


def upload_theme(root, name, mime, data):
    if not plain_segment(name) or sensitive_segment(name) or len(name) > 160:
        raise ValueError("Unsafe theme filename")
    suffix = Path(name).suffix.lower()
    if len(data) > THEME_LIMIT or suffix not in THEME_TYPES or THEME_TYPES[suffix] != mime or not image_matches(mime, data):
        raise ValueError("Unsupported theme image")
    stem = re.sub(r"[^a-zA-Z0-9_-]+", "-", Path(name).stem).strip("-_")[:64] or "theme"
    key = secrets.token_hex(12)
    filename = f"theme-{stem}-{key}{suffix}"
    part = Part(root, f".hyperade-drop-{key}.part")
    try:
        part.write(data)
        part.commit(filename)
    except BaseException:
        part.discard()
        raise
    finally:
        part.close()
    return filename


def serve_theme(root, name):
    mime = THEME_TYPES.get(Path(name).suffix.lower())
    if mime and plain_segment(name) and not sensitive_segment(name):
        try:
            out = {"Content-Type": mime, "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
            if mime == "image/svg+xml":
                out["Content-Security-Policy"] = SVG_CSP
            return 200, out, safe_read(root / name, THEME_LIMIT)
        except (OSError, ValueError):
            pass
    return 404, {}, b""
