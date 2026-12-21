"""HyperADE extension CLI, verified archive installer, scaffolder, and check runner."""

import argparse
import ctypes
import errno
import gzip
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import logging
import os
import re
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import zlib
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from tempfile import mkdtemp
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import Request

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox.policy import plain_segment
from hyperade_drop import is_plain_local
from hyperade_drop.fs import Directory
from hyperade_hub_gateway.extensions import (
    ExtensionScanFailed, ExtensionStateStore, TrustRequired, WarningsConfirmationRequired,
    _check_tree_names, _directory_path, _remove_contents, extension_tree_sha256,
)
from hyperade_hub_gateway.paths import default_data_dir
from hyperade_hub_gateway.setup import SetupStore, merge_dirs
from hyperade_hub_gateway.updater import DOWNLOAD_HOSTS, RELEASES, Redirect, assert_url
from hyperade_loopback_auth import DEFAULT_HOST, DEFAULT_PORT, ENV_TOKEN, HEADER_TOKEN, checked, current, verify_peer
from hyperade_loopback_auth.fs import write_private
from hyperade_notify.proxy import open_outbound
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES, decode_json, encode_json
from hyperade_protocol._extension_runtime import resolve_ext_dirs
from hyperade_protocol.extensions import UI_SLOT_KINDS, validate_ext_id, validate_extension_manifest

from . import ext_scanner as _ext_scanner
from .ext_scanner import _MAX_SOURCE, _read_bounded, scan_extension

MAX_CATALOG_BYTES, MAX_ARCHIVE_BYTES, MAX_EXTRACT_BYTES, MAX_EXTRACT_FILES = 1 << 20, 16 << 20, 32 << 20, 512
MAX_ARCHIVE_DEPTH, MAX_ARCHIVE_PATH_LEN = 32, 512
TEMPLATES = ("rag", "feed", "compute", "api")
RESERVED_EXT_IDS = frozenset({"catalog", "install", "scaffold", "reload"})
ENV_REGISTRY_URL = "HYPERADE_EXT_REGISTRY_URL"
_CHUNK, _TIMEOUT, _MAX_REDIRECT_BODY, _MAX_COMPILE_BYTES = 64 << 10, 15, 4096, MAX_EXTRACT_BYTES
_LOG = logging.getLogger(__name__)
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_CATALOG_REQ = frozenset({"id", "name", "version", "url", "sha256"})
_CATALOG_OPT = frozenset({"description", "slots", "author"})
_EXCL_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class ExtCliError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


class _BoundedReader:
    def __init__(self, stream, limit: int):
        self._stream, self._left = stream, limit

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(self._left + 1 if size is None or size < 0 else min(size, self._left + 1))
        self._left -= len(data)
        if self._left < 0:
            raise ExtCliError(400, "archive_too_large", "Extracted archive exceeds size limit")
        return data


def _check_ext_id(value: object) -> str:
    try:
        ext_id = validate_ext_id(value)
    except ValueError:
        raise ExtCliError(400, "invalid_ext_id", "Invalid extension ID") from None
    if ext_id in RESERVED_EXT_IDS:
        raise ExtCliError(400, "invalid_ext_id", f"Extension ID '{ext_id}' is reserved")
    return ext_id


def _validate_version(value: object) -> str:
    if not isinstance(value, str) or not _VERSION_RE.fullmatch(value) or ".." in value:
        raise ExtCliError(400, "invalid_version", "Invalid version tag")
    return value


def _validate_sha256(value: object) -> str:
    if not isinstance(value, str):
        raise ExtCliError(400, "invalid_sha256", "Invalid SHA-256 digest")
    normalized = value.lower()
    if not _SHA256_RE.fullmatch(normalized):
        raise ExtCliError(400, "invalid_sha256", "Invalid SHA-256 digest")
    return normalized


def _strip_win_prefix(text: str) -> str:
    if os.name == "nt":
        if text.startswith("\\\\?\\UNC\\"):
            return "\\\\" + text[8:]
        if text.startswith("\\\\?\\"):
            return text[4:]
    return text


def _win_long_path(text: str) -> str:
    if os.name != "nt" or not text:
        return text
    try:
        from ctypes import wintypes
        fn = ctypes.windll.kernel32.GetLongPathNameW
        fn.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        fn.restype = wintypes.DWORD
        prefix = "\\\\?\\" if len(text) >= 248 and not text.startswith("\\\\") else ""
        src = prefix + text
        size = fn(src, None, 0)
        if 0 < size <= 32768:
            buf = ctypes.create_unicode_buffer(size)
            if 0 < fn(src, buf, size) < size:
                return _strip_win_prefix(buf.value)
    except (OSError, AttributeError, ValueError):
        pass
    return _strip_win_prefix(text)


def _canon_path(raw: str | os.PathLike) -> str:
    cur = Path(os.path.abspath(os.fspath(raw)))
    tail: list[str] = []
    while cur != cur.parent and not os.path.lexists(cur):
        tail.append(cur.name)
        cur = cur.parent
    rcur = Path(_strip_win_prefix(os.path.realpath(str(cur))))
    rtail: list[str] = []
    while rcur != rcur.parent and not os.path.exists(rcur):
        rtail.append(rcur.name)
        rcur = rcur.parent
    base = _win_long_path(str(rcur))
    if rtail:
        base = os.path.join(base, *reversed(rtail))
    if tail:
        base = os.path.join(base, *reversed(tail))
    return os.path.normcase(os.path.normpath(_strip_win_prefix(base)))


def _norm_logical(raw: str | os.PathLike) -> str:
    return os.path.normcase(os.path.normpath(_strip_win_prefix(os.path.abspath(os.fspath(raw)))))


def _protected_agent_dirs() -> tuple[str, ...]:
    candidates: list[str] = []
    with suppress(RuntimeError, OSError):
        candidates.append(str(Path.home()))
    with suppress(RuntimeError, OSError):
        exp = os.path.expanduser("~")
        if exp and exp != "~":
            candidates.append(exp)
    for key in ("HOME", "USERPROFILE"):
        val = os.environ.get(key, "").strip()
        if val:
            candidates.append(val)
    drive = os.environ.get("HOMEDRIVE", "").strip()
    hpath = os.environ.get("HOMEPATH", "").strip()
    if drive and hpath:
        candidates.append(drive + hpath)
    roots: list[str] = []
    seen: set[str] = set()
    for raw_home in candidates:
        if not raw_home or not os.path.isabs(raw_home):
            continue
        home_logical = _norm_logical(raw_home)
        home_canon = _canon_path(raw_home)
        for agent in ("claude", "codex"):
            dot = "." + agent
            for entry in (
                os.path.normcase(os.path.normpath(os.path.join(home_logical, dot))),
                os.path.normcase(os.path.normpath(os.path.join(home_canon, dot))),
                _canon_path(os.path.join(home_logical, dot)),
                _canon_path(os.path.join(home_canon, dot)),
            ):
                if entry not in seen:
                    seen.add(entry)
                    roots.append(entry)
    return tuple(roots)


def _reject_protected_dir(raw: str | os.PathLike, *, reject_containing: bool = False) -> None:
    roots = _protected_agent_dirs()
    if not roots:
        return

    def _check(candidate: str | os.PathLike, *, check_containing: bool = False) -> None:
        for resolved in (_norm_logical(candidate), _canon_path(candidate)):
            for root in roots:
                if resolved == root or resolved.startswith(root + os.sep):
                    raise ExtCliError(403, "unsafe_directory", "Refusing to write inside a protected agent directory")
                if check_containing:
                    prefix = resolved if resolved.endswith(os.sep) else resolved + os.sep
                    if root.startswith(prefix):
                        raise ExtCliError(403, "unsafe_directory", "Refusing to write inside a protected agent directory")

    _check(raw, check_containing=reject_containing)
    abs_path = Path(os.path.abspath(os.fspath(raw)))
    for anc in (*abs_path.parents, abs_path):
        try:
            info = anc.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR):
            _check(anc, check_containing=(reject_containing and anc == abs_path))


def _validate_https(url: object, allowed_hosts=None):
    if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in url):
        raise ExtCliError(400, "invalid_url", "URL must be a plain HTTPS URL without control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ExtCliError(400, "invalid_url", "Malformed URL") from None
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.fragment or port == 0):
        raise ExtCliError(400, "invalid_url", "URL must be an HTTPS origin without credentials or fragment")
    netloc = parts.netloc.lower()
    try:
        assert_url(url, allowed_hosts if allowed_hosts is not None else frozenset({netloc}))
    except ValueError:
        raise ExtCliError(400, "origin_denied", "URL host is not allowed") from None
    return parts, netloc


def _set_stream_timeout(fp, remaining: float) -> None:
    cur = fp
    for _ in range(4):
        raw = getattr(cur, "raw", None)
        sock = getattr(raw, "_sock", None) or getattr(cur, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            with suppress(OSError):
                sock.settimeout(remaining)
            return
        nxt = getattr(cur, "fp", None)
        if nxt is None or nxt is cur:
            return
        cur = nxt


class _BoundedRedirect(Redirect):
    max_redirections = 5

    def __init__(self, hosts, deadline: float):
        super().__init__(hosts, True)
        self.deadline = deadline
        self._hops = 0

    @staticmethod
    def _close_fp(fp) -> None:
        if fp is not None:
            with suppress(OSError):
                fp.close()

    @classmethod
    def _drain_and_close(cls, fp, deadline: float | None = None) -> None:
        if fp is None:
            return
        try:
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return
                _set_stream_timeout(fp, remaining)
            with suppress(OSError):
                fp.read1(_MAX_REDIRECT_BODY) if hasattr(fp, "read1") else fp.read(_MAX_REDIRECT_BODY)
        finally:
            cls._close_fp(fp)

    def http_error_302(self, req, fp, code, msg, headers):
        location = next((v for k, v in headers.items() if k.lower() in ("location", "uri")), None) if headers else None
        if location is None:
            return None
        self._hops += 1
        if self._hops > self.max_redirections:
            self._drain_and_close(fp, self.deadline)
            raise HTTPError(req.full_url, code, self.inf_msg + msg, headers, None)
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            self._close_fp(fp)
            raise TimeoutError()
        try:
            newurl = urljoin(req.full_url, location)
            new = self.redirect_request(req, fp, code, msg, headers, newurl)
        except BaseException:
            self._close_fp(fp)
            raise
        if new is None:
            self._close_fp(fp)
            return None
        if self.deadline - monotonic() <= 0:
            self._close_fp(fp)
            raise TimeoutError()
        self._drain_and_close(fp, self.deadline)
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError()
        return self.parent.open(new, timeout=min(_TIMEOUT, remaining))

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _resolve_registry(registry_url: str | None = None, release_tag: str | None = None):
    raw = registry_url if registry_url is not None else (os.environ.get(ENV_REGISTRY_URL) or None)
    if release_tag is not None:
        _validate_version(release_tag)
    if raw is not None:
        _, netloc = _validate_https(raw)
        return raw, frozenset({netloc})
    suffix = (f"/download/{quote(release_tag, safe='')}/registry.json"
              if release_tag is not None else "/latest/download/registry.json")
    return RELEASES + suffix, DOWNLOAD_HOSTS


def _download(url: str, limit: int, *, allowed_hosts=DOWNLOAD_HOSTS, fetch=None) -> bytes:
    _validate_https(url, allowed_hosts)
    if fetch is not None:
        try:
            data = fetch(url, limit)
        except ExtCliError:
            raise
        except (HTTPError, URLError, TimeoutError, OSError):
            raise ExtCliError(502, "download_failed", "Failed to download resource") from None
        if not isinstance(data, (bytes, bytearray)):
            raise ExtCliError(502, "download_failed", "Invalid download response")
        if len(data) > limit:
            raise ExtCliError(413, "payload_too_large", "Downloaded resource exceeds size limit")
        return bytes(data)

    req = Request(url, headers={"User-Agent": "HyperADE-Ext", "Accept": "*/*"})
    deadline, buf = monotonic() + _TIMEOUT, bytearray()
    try:
        with open_outbound(req, opener_handlers=(_BoundedRedirect(allowed_hosts, deadline),), timeout=_TIMEOUT) as resp:
            _validate_https(resp.geturl(), allowed_hosts)
            if resp.status != 200:
                raise ExtCliError(502, "download_failed", f"Unexpected HTTP status {resp.status}")
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                _set_stream_timeout(resp, remaining)
                chunk = resp.read1(_CHUNK) if hasattr(resp, "read1") else resp.read(_CHUNK)
                if monotonic() > deadline:
                    raise TimeoutError()
                if not chunk:
                    return bytes(buf)
                buf.extend(chunk)
                if len(buf) > limit:
                    raise ExtCliError(413, "payload_too_large", "Downloaded resource exceeds size limit")
    except ExtCliError:
        raise
    except HTTPError as exc:
        code = exc.code
        exc.close()
        raise ExtCliError(502, "download_failed", f"Upstream returned HTTP {code}") from None
    except ValueError:
        raise ExtCliError(400, "origin_denied", "Redirect to disallowed origin") from None
    except (URLError, TimeoutError, OSError):
        raise ExtCliError(502, "download_failed", "Network download failed") from None


def fetch_catalog(registry_url: str | None = None, *, release_tag: str | None = None, fetch=None) -> dict:
    url, allowed = _resolve_registry(registry_url, release_tag)
    try:
        raw = _download(url, MAX_CATALOG_BYTES, allowed_hosts=allowed, fetch=fetch)
    except ExtCliError as exc:
        if exc.status == 502:
            raise ExtCliError(502, "catalog_unavailable", "Extension catalog unavailable") from None
        raise
    try:
        data = decode_json(raw, max_bytes=MAX_CATALOG_BYTES)
        if (not isinstance(data, dict) or data.keys() != {"schema", "modules"}
                or type(data["schema"]) is not int or data["schema"] != 1 or not isinstance(data["modules"], list)):
            raise ValueError()
        modules, seen = [], set()
        for item in data["modules"]:
            if not isinstance(item, dict) or not _CATALOG_REQ <= item.keys() or item.keys() - _CATALOG_REQ - _CATALOG_OPT:
                raise ValueError()
            ext_id = validate_ext_id(item["id"])
            if ext_id in seen:
                raise ValueError()
            seen.add(ext_id)
            name, ver, mod_url, digest = item["name"], item["version"], item["url"], item["sha256"]
            if (not isinstance(name, str) or not 1 <= len(name) <= 80
                    or not isinstance(ver, str) or not _VERSION_RE.fullmatch(ver) or ".." in ver
                    or not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest)):
                raise ValueError()
            _validate_https(mod_url, allowed)
            row = {"id": ext_id, "name": name, "version": ver, "url": mod_url, "sha256": digest}
            for key, lim in (("description", 500), ("author", 80)):
                if key in item:
                    if not isinstance(item[key], str) or len(item[key]) > lim:
                        raise ValueError()
                    row[key] = item[key]
            if "slots" in item:
                slots = item["slots"]
                if not isinstance(slots, list) or len(slots) > 16 or not all(isinstance(s, str) and s in UI_SLOT_KINDS for s in slots):
                    raise ValueError()
                row["slots"] = list(slots)
            modules.append(row)
    except (ValueError, TypeError, ExtCliError):
        raise ExtCliError(502, "invalid_catalog", "Invalid extension catalog format") from None
    return {"schema": 1, "modules": modules}


def _safe_name(name: str) -> bool:
    try:
        _check_tree_names((name,))
        return True
    except ValueError:
        return False


def _member_parts(raw: object, *, is_dir: bool) -> list[str]:
    if (not isinstance(raw, str) or not raw or len(raw) > MAX_ARCHIVE_PATH_LEN + int(is_dir)
            or raw.startswith("/") or "\\" in raw or ":" in raw or _CTRL_RE.search(raw)):
        raise ExtCliError(400, "unsafe_archive_entry", "Archive contains an unsafe path")
    if is_dir and raw.endswith("/"):
        raw = raw[:-1]
    elif raw.endswith("/"):
        raise ExtCliError(400, "unsafe_archive_entry", "Archive file ends with separator")
    if not raw or len(raw.encode("utf-8")) > MAX_ARCHIVE_PATH_LEN:
        raise ExtCliError(400, "unsafe_archive_entry", "Archive path exceeds maximum length")
    parts = raw.split("/")
    if not parts or len(parts) > MAX_ARCHIVE_DEPTH or any(p in ("", ".", "..") or not _safe_name(p) for p in parts):
        raise ExtCliError(400, "unsafe_archive_entry", "Archive contains a disallowed path segment")
    return parts


def _plan_entries(entries: list[tuple[list[str], bool]], ext_id: str | None) -> bool:
    if not entries:
        raise ExtCliError(400, "empty_archive", "Archive is empty")
    strip = False
    if not any(len(p) == 1 and not d for p, d in entries) and len(tops := {p[0] for p, _ in entries}) == 1:
        top = next(iter(tops))
        if any(p == [top, "extension.json"] and not d for p, d in entries):
            if ext_id is not None:
                if top != ext_id:
                    raise ExtCliError(400, "invalid_archive_layout", "Archive wrapper folder does not match ID")
                strip = True
            else:
                with suppress(ValueError):
                    validate_ext_id(top)
                    strip = True
    seen_files: set[tuple[str, ...]] = set()
    canonical_dirs: dict[tuple[str, ...], str] = {}
    for parts, is_dir in entries:
        rel = parts[1:] if strip else parts
        if not rel:
            continue
        key = tuple(p.casefold() for p in rel)
        for i in range(1, len(key)):
            prefix = key[:i]
            if prefix in seen_files:
                raise ExtCliError(400, "duplicate_archive_entry", "Archive directory collides with file")
            prev = canonical_dirs.get(prefix)
            if prev is not None and prev != rel[i - 1]:
                raise ExtCliError(400, "duplicate_archive_entry", "Archive contains conflicting directory casing")
            canonical_dirs[prefix] = rel[i - 1]
        if is_dir:
            if key in seen_files:
                raise ExtCliError(400, "duplicate_archive_entry", "Archive directory collides with file")
            prev = canonical_dirs.get(key)
            if prev is not None and prev != rel[-1]:
                raise ExtCliError(400, "duplicate_archive_entry", "Archive contains conflicting directory casing")
            canonical_dirs[key] = rel[-1]
        else:
            if key in seen_files or key in canonical_dirs:
                raise ExtCliError(400, "duplicate_archive_entry", "Archive contains duplicate or colliding paths")
            seen_files.add(key)
    if not seen_files:
        raise ExtCliError(400, "empty_archive", "Archive contains no files")
    if len(seen_files) > MAX_EXTRACT_FILES:
        raise ExtCliError(400, "too_many_files", "Archive exceeds file count limit")
    return strip


def _mkdir_in(parent_dir: Path, name: str, *, allow_existing: bool = True) -> Path:
    _reject_protected_dir(parent_dir)
    _reject_protected_dir(Path(parent_dir) / name)
    with Directory(parent_dir) as parent:
        child = parent.path / name
        _reject_protected_dir(parent.path)
        _reject_protected_dir(child)
        try:
            child.mkdir(mode=0o700) if os.name == "nt" else os.mkdir(name, 0o700, dir_fd=parent.fd)
        except FileExistsError:
            if not allow_existing:
                raise
        with Directory(child) as verified:
            _reject_protected_dir(verified.path)
            return verified.path


def _ensure_child_dir(parent_dir: Path, name: str) -> Path:
    if not _safe_name(name):
        raise ExtCliError(400, "unsafe_directory", "Disallowed directory name")
    _reject_protected_dir(parent_dir)
    _reject_protected_dir(Path(parent_dir) / name)
    try:
        return _mkdir_in(parent_dir, name)
    except (OSError, ValueError):
        raise ExtCliError(400, "unsafe_directory", "Directory is unsafe or cannot be created") from None


def _ensure_dir(path: str | os.PathLike) -> Path:
    raw = Path(path)
    if ".." in raw.parts or not raw.name:
        raise ExtCliError(400, "unsafe_directory", "Directory path must not contain traversal")
    _reject_protected_dir(raw)
    cur, missing = raw.absolute(), []
    while cur != cur.parent and not os.path.lexists(cur):
        missing.append(cur.name)
        cur = cur.parent
    if not is_plain_local(cur):
        raise ExtCliError(400, "unsafe_directory", "Base directory does not exist or is a link")
    for name in reversed(missing):
        if not plain_segment(name):
            raise ExtCliError(400, "unsafe_directory", "Disallowed directory name")
        cur = _mkdir_in(cur, name)
    with Directory(cur) as verified:
        _reject_protected_dir(verified.path)
        return verified.path


def _write_stream_excl(dest: Path, parts: list[str], source, remaining: int) -> int:
    cur = dest
    for seg in parts[:-1]:
        cur = _ensure_child_dir(cur, seg)
    name = parts[-1]
    if not _safe_name(name):
        raise ExtCliError(400, "unsafe_archive_entry", "Disallowed filename")
    with Directory(cur) as parent:
        _reject_protected_dir(parent.path)
        canon_name = os.path.basename(_canon_path(parent.path / name))
        if canon_name and not _safe_name(canon_name):
            raise ExtCliError(400, "unsafe_archive_entry", "Disallowed filename")
        try:
            fd = os.open(parent._entry(name), _EXCL_FLAGS, 0o600, dir_fd=parent.fd)
        except FileExistsError:
            raise ExtCliError(400, "duplicate_archive_entry", "Archive contains duplicate entry") from None
        try:
            with os.fdopen(fd, "wb") as out:
                while chunk := source.read(_CHUNK):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ExtCliError(400, "archive_too_large", "Extracted archive exceeds size limit")
                    out.write(chunk)
        except BaseException:
            with suppress(OSError):
                parent.unlink(name)
            raise
    return remaining


class _BoundedZipStream:
    """Strictly bounded STORED/DEFLATED reader straight from a ZIP member's raw payload."""

    def __init__(self, comp: memoryview, info: zipfile.ZipInfo, limit: int):
        self._comp = comp
        self._info = info
        self._limit = limit
        self._pos = 0
        self._written = 0
        self._crc = 0
        self._done = False
        self._decomp = zlib.decompressobj(-zlib.MAX_WBITS) if info.compress_type == zipfile.ZIP_DEFLATED else None

    def _finish(self) -> None:
        if self._written != self._info.file_size:
            raise ExtCliError(400, "invalid_archive", "ZIP entry size mismatch")
        if (self._crc & 0xFFFFFFFF) != self._info.CRC:
            raise ExtCliError(400, "invalid_archive", "ZIP entry CRC mismatch")
        self._done = True

    def read(self, size: int = _CHUNK) -> bytes:
        if self._done:
            return b""
        if size is None or size < 0:
            size = _CHUNK
        if size == 0:
            return b""
        if self._decomp is None:
            if self._pos >= len(self._comp):
                self._finish()
                return b""
            budget = min(size, len(self._comp) - self._pos, self._limit - self._written + 1)
            chunk = bytes(self._comp[self._pos:self._pos + budget])
            self._pos += len(chunk)
            self._written += len(chunk)
            if self._written > self._limit:
                raise ExtCliError(400, "archive_too_large", "Extracted archive exceeds size limit")
            if self._written > self._info.file_size:
                raise ExtCliError(400, "invalid_archive", "ZIP entry exceeds declared size")
            self._crc = zlib.crc32(chunk, self._crc)
            return chunk
        while True:
            if self._decomp.eof:
                if self._decomp.unused_data or self._decomp.unconsumed_tail or self._pos < len(self._comp):
                    raise ExtCliError(400, "invalid_archive", "Trailing data after compressed stream")
                self._finish()
                return b""
            # Always keep max_length >= 1 because zlib treats 0 as unlimited.
            budget = min(size, self._limit - self._written + 1, self._info.file_size - self._written + 1)
            prev_pos = self._pos
            prev_tail = len(self._decomp.unconsumed_tail)
            if prev_tail:
                out = self._decomp.decompress(self._decomp.unconsumed_tail, budget)
            elif self._pos < len(self._comp):
                raw = self._comp[self._pos:self._pos + _CHUNK]
                self._pos += len(raw)
                out = self._decomp.decompress(raw, budget)
            else:
                out = self._decomp.decompress(b"", budget)
            if out:
                self._written += len(out)
                if self._written > self._limit:
                    raise ExtCliError(400, "archive_too_large", "Extracted archive exceeds size limit")
                if self._written > self._info.file_size:
                    raise ExtCliError(400, "invalid_archive", "ZIP entry exceeds declared size")
                self._crc = zlib.crc32(out, self._crc)
                return out
            if (not self._decomp.eof and self._pos == prev_pos
                    and len(self._decomp.unconsumed_tail) >= prev_tail):
                raise ExtCliError(400, "invalid_archive", "Incomplete compressed stream")


def _find_zip64_extra(extra: memoryview) -> memoryview | None:
    pos, end, found = 0, len(extra), None
    while pos + 4 <= end:
        header_id, data_size = struct.unpack_from("<HH", extra, pos)
        pos += 4
        if pos + data_size > end:
            raise ExtCliError(400, "invalid_archive", "Corrupt ZIP extra field")
        if header_id == 0x0001:
            if found is not None:
                raise ExtCliError(400, "invalid_archive", "Duplicate ZIP64 extra field")
            found = extra[pos:pos + data_size]
        pos += data_size
    if pos != end:
        raise ExtCliError(400, "invalid_archive", "Corrupt ZIP extra field")
    return found


def _validate_zip_member(view: memoryview, info: zipfile.ZipInfo, entry_limit: int) -> tuple[int, int]:
    off = info.header_offset
    if off < 0 or off + 30 > entry_limit:
        raise ExtCliError(400, "invalid_archive", "Invalid ZIP local header offset")
    sig, _ver, lflags, lmethod, _mt, _md, lcrc, lcsize, lfsize, fn_len, ex_len = struct.unpack_from("<4sHHHHHIIIHH", view, off)
    if (sig != b"PK\x03\x04" or lmethod not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            or lmethod != info.compress_type or (lflags & 0x1)
            or (lflags & 0x8) != (info.flag_bits & 0x8)):
        raise ExtCliError(400, "invalid_archive", "Invalid ZIP local file header")
    extra_start = off + 30 + fn_len
    data_start = extra_start + ex_len
    if data_start > entry_limit or info.compress_size < 0 or info.file_size < 0:
        raise ExtCliError(400, "invalid_archive", "Invalid ZIP member bounds")
    fname = bytes(view[off + 30:extra_start]).decode("utf-8" if (lflags & 0x800) else "cp437")
    if fname != info.orig_filename:
        raise ExtCliError(400, "invalid_archive", "ZIP local header filename mismatch")
    local_z64 = _find_zip64_extra(view[extra_start:data_start])
    has_dd = bool(lflags & 0x8)
    data_end = data_start + info.compress_size
    if data_end > entry_limit:
        raise ExtCliError(400, "invalid_archive", "ZIP member extends past member boundary")
    if local_z64 is not None:
        if lfsize == 0xFFFFFFFF or lcsize == 0xFFFFFFFF:
            zpos = 0
            if lfsize == 0xFFFFFFFF:
                if zpos + 8 > len(local_z64):
                    raise ExtCliError(400, "invalid_archive", "Truncated ZIP64 extra field")
                lfsize, = struct.unpack_from("<Q", local_z64, zpos)
                zpos += 8
            if lcsize == 0xFFFFFFFF:
                if zpos + 8 > len(local_z64):
                    raise ExtCliError(400, "invalid_archive", "Truncated ZIP64 extra field")
                lcsize, = struct.unpack_from("<Q", local_z64, zpos)
                zpos += 8
            if zpos != len(local_z64):
                raise ExtCliError(400, "invalid_archive", "Invalid ZIP64 extra field length")
        else:
            if len(local_z64) != 16:
                raise ExtCliError(400, "invalid_archive", "Invalid ZIP64 extra field length")
            if struct.unpack_from("<QQ", local_z64) != ((0, 0) if has_dd else (lfsize, lcsize)):
                raise ExtCliError(400, "invalid_archive", "ZIP64 extra field mismatch")
    elif not has_dd and (lfsize == 0xFFFFFFFF or lcsize == 0xFFFFFFFF):
        raise ExtCliError(400, "invalid_archive", "Missing ZIP64 extra field")
    if has_dd:
        if lcrc != 0 or lcsize != 0 or lfsize != 0:
            raise ExtCliError(400, "invalid_archive", "ZIP local header mismatch")
        use_zip64 = (
            local_z64 is not None or _find_zip64_extra(memoryview(info.extra)) is not None
            or info.file_size >= 0xFFFFFFFF or info.compress_size >= 0xFFFFFFFF
        )
        dd_fmt = "<IQQ" if use_zip64 else "<III"
        dd_size = struct.calcsize(dd_fmt)
        expected = (info.CRC, info.compress_size, info.file_size)
        has_sig = data_end + 4 <= entry_limit and view[data_end:data_end + 4] == b"PK\x07\x08"
        record_end = None
        if has_sig and data_end + 4 + dd_size <= entry_limit:
            if struct.unpack_from(dd_fmt, view, data_end + 4) == expected:
                record_end = data_end + 4 + dd_size
        if record_end is None and (not has_sig or info.CRC == 0x08074B50) and data_end + dd_size <= entry_limit:
            if struct.unpack_from(dd_fmt, view, data_end) == expected:
                record_end = data_end + dd_size
        if record_end is None:
            raise ExtCliError(400, "invalid_archive", "Invalid or missing ZIP data descriptor")
    else:
        if lcsize != info.compress_size or lfsize != info.file_size or lcrc != info.CRC:
            raise ExtCliError(400, "invalid_archive", "ZIP local header mismatch")
    return data_start, data_end


def safe_extract(archive_bytes: bytes, filename: str, dest_dir: Path, *, ext_id: str | None = None) -> None:
    lower = filename.lower() if isinstance(filename, str) else ""
    if not lower.endswith((".zip", ".tar.gz", ".tgz")):
        raise ExtCliError(400, "unsupported_archive", "Expected a .zip, .tar.gz, or .tgz archive")
    dest = Path(dest_dir).absolute()
    if ".." in Path(dest_dir).parts or not is_plain_local(dest):
        raise ExtCliError(400, "unsafe_directory", "Destination must be an existing plain directory")
    _reject_protected_dir(dest, reject_containing=True)
    remaining, entries, cap = MAX_EXTRACT_BYTES, [], MAX_EXTRACT_FILES * 2
    try:
        if lower.endswith(".zip"):
            view = memoryview(archive_bytes)
            with zipfile.ZipFile(io.BytesIO(archive_bytes), "r") as zf:
                cd_offset = zf.start_dir
                if not 0 <= cd_offset <= len(view):
                    raise ExtCliError(400, "invalid_archive", "Invalid ZIP central directory offset")
                infos = zf.infolist()
                if len(infos) > cap:
                    raise ExtCliError(400, "too_many_files", "Archive exceeds file count limit")
                for info in infos:
                    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        raise ExtCliError(400, "invalid_archive", "Unsupported ZIP compression method")
                    mode = info.external_attr >> 16
                    if (info.flag_bits & 0x1) or (mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                        raise ExtCliError(400, "unsafe_archive_entry", "Archive contains encrypted or special entry")
                    is_dir = info.is_dir() or stat.S_ISDIR(mode)
                    if is_dir and (info.file_size != 0 or info.compress_size != 0):
                        raise ExtCliError(400, "unsafe_archive_entry", "Archive directory entry has unexpected payload")
                    if info.file_size < 0 or info.compress_size < 0 or (
                            info.compress_type == zipfile.ZIP_STORED and info.compress_size != info.file_size):
                        raise ExtCliError(400, "invalid_archive", "Invalid ZIP member size")
                    if info.orig_filename != info.filename:
                        raise ExtCliError(400, "unsafe_archive_entry", "Archive contains an unsafe path")
                    entries.append((_member_parts(info.filename, is_dir=is_dir), is_dir))
                strip = _plan_entries(entries, ext_id)
                ordered = sorted(range(len(infos)), key=lambda i: (infos[i].header_offset, i))
                member_bounds: list[tuple[int, int] | None] = [None] * len(infos)
                for pos, idx in enumerate(ordered):
                    info = infos[idx]
                    off = info.header_offset
                    if off < 0 or off >= cd_offset:
                        raise ExtCliError(400, "invalid_archive", "Invalid ZIP local header offset")
                    if pos + 1 < len(ordered):
                        entry_limit = min(infos[ordered[pos + 1]].header_offset, cd_offset)
                        if entry_limit == off:
                            raise ExtCliError(400, "invalid_archive", "Overlapping ZIP members")
                    else:
                        entry_limit = cd_offset
                    _, is_dir = entries[idx]
                    if is_dir and info.CRC != 0:
                        raise ExtCliError(400, "invalid_archive", "Invalid ZIP directory CRC")
                    member_bounds[idx] = _validate_zip_member(view, info, entry_limit)
                for info, (parts, is_dir), bounds in zip(infos, entries, member_bounds):
                    if not is_dir and (rel := parts[1:] if strip else parts):
                        if info.file_size > remaining:
                            raise ExtCliError(400, "archive_too_large", "Extracted archive exceeds size limit")
                        data_start, data_end = bounds
                        src = _BoundedZipStream(view[data_start:data_end], info, remaining)
                        remaining = _write_stream_excl(dest, rel, src, remaining)
            return
        tar_limit = MAX_EXTRACT_BYTES + (4 << 20)
        def open_tar():
            return tarfile.open(fileobj=_BoundedReader(gzip.GzipFile(fileobj=io.BytesIO(archive_bytes), mode="rb"), tar_limit), mode="r|")
        with open_tar() as tf:
            for m in tf:
                if len(entries) >= cap:
                    raise ExtCliError(400, "too_many_files", "Archive exceeds file count limit")
                if not (m.isreg() or m.isdir()) or m.issym() or m.islnk() or m.size < 0:
                    raise ExtCliError(400, "unsafe_archive_entry", "Archive contains unsupported member type")
                if m.isreg() and m.size > MAX_EXTRACT_BYTES:
                    raise ExtCliError(400, "archive_too_large", "Extracted archive exceeds size limit")
                entries.append((_member_parts(m.name, is_dir=m.isdir()), m.isdir()))
        strip = _plan_entries(entries, ext_id)
        with open_tar() as tf:
            for m, (parts, is_dir) in zip(tf, entries):
                if not is_dir and (rel := parts[1:] if strip else parts):
                    src = tf.extractfile(m)
                    if src is None:
                        raise ExtCliError(400, "invalid_archive", "Unable to read archive member")
                    with src:
                        remaining = _write_stream_excl(dest, rel, src, remaining)
    except ExtCliError:
        raise
    except (zipfile.BadZipFile, tarfile.TarError, gzip.BadGzipFile, zlib.error,
            EOFError, OSError, NotImplementedError, struct.error, UnicodeDecodeError):
        raise ExtCliError(400, "invalid_archive", "Invalid archive") from None


def _hub_endpoint(host, port):
    if not isinstance(host, str) or "%" in host or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid Hub endpoint")
    if host.startswith("[") and host.endswith("]") and ":" in host:
        host = host[1:-1]
    address = ipaddress.ip_address(DEFAULT_HOST if host == "localhost" else host)
    if not address.is_loopback:
        raise ValueError("Expected a loopback Hub")
    authority = f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"
    return str(address), authority


def _reload_after_change(data, host, port, token):
    # Only discover a complete endpoint when neither component was overridden.
    # The caller has validated the data directory and released the state lock.
    if host is None and port is None:
        with suppress(OSError, ValueError, KeyError, TypeError, RecursionError):
            with Directory(data) as directory:
                listen = directory.read_json("nodes.json", DEFAULT_MAX_JSON_BYTES)["hub"]["listen"]
            match = re.fullmatch(r"(localhost|[0-9.]{1,15}|\[[0-9a-fA-F:]{2,39}\]):([0-9]{1,5})", listen)
            if match:
                configured_port = int(match[2])
                host, _ = _hub_endpoint(match[1], configured_port)
                port = configured_port
    return _notify_hub_reload(DEFAULT_PORT if port is None else port, token,
                              hub_host=DEFAULT_HOST if host is None else host)


def _notify_hub_reload(hub_port: int = DEFAULT_PORT, hub_token: str | None = None, *,
                       hub_host: str = DEFAULT_HOST, timeout: float = 2.0) -> bool:
    conn = None
    try:
        host, authority = _hub_endpoint(hub_host, hub_port)
        token = checked(hub_token) if hub_token is not None else (
            checked(os.environ[ENV_TOKEN]) if ENV_TOKEN in os.environ else current()
        )
        conn = http.client.HTTPConnection(host, hub_port, timeout=timeout)
        verify_peer(conn, token, host=authority)
        conn.auto_open = 0  # Never reconnect with a token after the proof exchange.
        sock = conn.sock
        if sock is None or (fd := sock.fileno()) < 0:
            return False
        conn.request("POST", "/api/extensions/reload", body=b"{}", headers={
            "Host": authority, HEADER_TOKEN: token, "Content-Type": "application/json", "Content-Length": "2",
        })
        if conn.sock is not sock or sock.fileno() != fd:
            return False
        with conn.getresponse() as resp:
            resp.read(4096)
            return resp.status == 200
    except (OSError, ValueError, ConnectionError, http.client.HTTPException):
        return False
    finally:
        if conn is not None:
            conn.close()


def _posix_clear_dir_fd(root_fd: int) -> None:
    stack: list[tuple[int, list[str], str | None]] = [(root_fd, os.listdir(root_fd), None)]
    try:
        while stack:
            fd, names, own_name = stack[-1]
            if not names:
                stack.pop()
                if own_name is not None:
                    os.close(fd)
                    os.rmdir(own_name, dir_fd=stack[-1][0])
                continue
            entry = names.pop()
            st = os.lstat(entry, dir_fd=fd)
            if stat.S_ISDIR(st.st_mode):
                child_fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    child_names = os.listdir(child_fd)
                except BaseException:
                    os.close(child_fd)
                    raise
                stack.append((child_fd, child_names, entry))
            else:
                os.unlink(entry, dir_fd=fd)
    except BaseException:
        for fd, _, own_name in stack:
            if own_name is not None:
                with suppress(OSError):
                    os.close(fd)
        raise


def _safe_remove_dir(path: Path, *, expected_stat: os.stat_result | None = None) -> None:
    _reject_protected_dir(path.parent)
    _reject_protected_dir(path, reject_containing=True)
    try:
        with Directory(path.parent) as parent:
            parent.same_location()
            name = path.name
            _reject_protected_dir(parent.path)
            _reject_protected_dir(parent.path / name, reject_containing=True)
            if expected_stat is not None:
                try:
                    current = parent.file_stat(name)
                except FileNotFoundError:
                    return
                if not os.path.samestat(current, expected_stat):
                    _LOG.warning("Skipping rollback removal; directory identity changed: %s", name)
                    return
                child = parent.path / name
                if os.name == "nt":
                    from hyperade_drop.fs import _DELETE, _close, _win_delete, _win_open, _win_verify
                    try:
                        handle = _win_open(child, access=_DELETE, share=3)
                    except FileNotFoundError:
                        return
                    try:
                        _win_verify(handle, child, directory=True, expand=True)
                        if not os.path.samestat(parent.file_stat(name), expected_stat):
                            _LOG.warning("Skipping rollback removal; directory identity changed: %s", name)
                            return
                        _remove_contents(child)
                        _win_delete(handle)
                    finally:
                        _close(handle)
                    return
                # POSIX has no rmdir-by-fd; isolate in a private 0700 directory and clear strictly via dir_fd.
                import secrets as _secrets
                claim = "rb-" + _secrets.token_hex(12)
                os.mkdir(claim, 0o700, dir_fd=parent.fd)
                private = -1
                private_stat = None
                try:
                    private = os.open(claim, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent.fd)
                    private_stat = os.fstat(private)
                    if not stat.S_ISDIR(private_stat.st_mode) or os.listdir(private):
                        return
                    try:
                        os.rename(name, "dir", src_dir_fd=parent.fd, dst_dir_fd=private)
                    except FileNotFoundError:
                        return
                    try:
                        dir_fd = os.open("dir", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=private)
                    except OSError:
                        with suppress(OSError, ExtCliError):
                            _posix_rename_noreplace(private, "dir", parent.fd, name)
                        _LOG.warning("Skipping rollback removal; directory identity changed: %s", name)
                        return
                    try:
                        moved = os.fstat(dir_fd)
                        if not stat.S_ISDIR(moved.st_mode) or not os.path.samestat(moved, expected_stat):
                            with suppress(OSError, ExtCliError):
                                _posix_rename_noreplace(private, "dir", parent.fd, name)
                            _LOG.warning("Skipping rollback removal; directory identity changed: %s", name)
                            return
                        _posix_clear_dir_fd(dir_fd)
                    finally:
                        os.close(dir_fd)
                    os.rmdir("dir", dir_fd=private)
                finally:
                    with suppress(OSError):
                        if private_stat is not None and os.path.samestat(os.lstat(claim, dir_fd=parent.fd), private_stat):
                            os.rmdir(claim, dir_fd=parent.fd)
                    if private >= 0:
                        with suppress(OSError):
                            os.close(private)
                return
            _remove_contents(parent.path / name)
            os.rmdir(parent._entry(name), dir_fd=parent.fd)
    except (OSError, ValueError):
        pass


def _cleanup_temp_dir(path: Path | None, expected_stat: os.stat_result | None) -> None:
    if path is None:
        return
    if expected_stat is None:
        _LOG.warning("Skipping temporary directory cleanup; identity unavailable: %s", path.name)
        return
    with suppress(OSError, ExtCliError):
        _safe_remove_dir(path, expected_stat=expected_stat)


@contextmanager
def _lock_store(store: ExtensionStateStore):
    _reject_protected_dir(store.data)
    cm = store.lock()
    try:
        cm.__enter__()
    except TimeoutError:
        raise ExtCliError(503, "state_lock_timeout", "Timed out acquiring extension state lock") from None
    except OSError:
        raise ExtCliError(500, "state_write_failed", "Failed to lock extension state") from None
    exc_info = (None, None, None)
    try:
        yield
    except BaseException:
        exc_info = sys.exc_info()
        raise
    finally:
        cm.__exit__(*exc_info)


def _is_under_dir(path: Path, base: Path) -> bool:
    p, b = Path(path).absolute(), Path(base).absolute()
    with suppress(OSError, ValueError):
        if is_plain_local(b):
            b = _directory_path(b)
        if is_plain_local(p):
            p = _directory_path(p)
    return p.is_relative_to(b)


def _manifest_matches_id(folder: Path, ext_id: str) -> bool:
    try:
        with Directory(folder) as d, d.open_read("extension.json") as stream:
            raw = _read_bounded(stream, 64 << 10)
        if raw is None:
            return False
        return validate_extension_manifest(decode_json(raw, max_bytes=64 << 10))["id"] == ext_id
    except (OSError, ValueError, TypeError):
        return False


def _has_external_extension(ext_id: str, data: Path, *, external_dirs=None) -> bool:
    if callable(external_dirs):
        external_dirs = external_dirs()
    if external_dirs is None:
        cli = resolve_ext_dirs()
        try:
            gui = SetupStore(data).load()["ext_dirs"]
        except (OSError, ValueError):
            gui = ()
        candidates = merge_dirs(cli, gui)
    else:
        candidates = merge_dirs(external_dirs)
    managed = data / "extensions"
    for raw in candidates:
        if not str(raw).strip():
            continue
        folder = Path(raw)
        if ".." in folder.parts:
            continue
        folder = folder.absolute()
        if not folder.name or _is_under_dir(folder, managed) or not is_plain_local(folder):
            continue
        try:
            with Directory(folder) as parent, os.scandir(parent.scan_path) as it:
                names = sorted(e.name for e in it)
        except OSError:
            continue
        if "extension.json" in names:
            if _manifest_matches_id(folder, ext_id):
                return True
            continue
        for name in names:
            child = folder / name
            if _is_under_dir(child, managed) or not is_plain_local(child):
                continue
            if _manifest_matches_id(child, ext_id):
                return True
    return False


def _posix_rename_noreplace(src_fd: int, src_name: str, dst_fd: int, dst_name: str) -> None:
    unsupported = (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP))
    if sys.platform.startswith("linux"):
        sym, flag = "renameat2", 1
    elif sys.platform == "darwin":
        sym, flag = "renameatx_np", 0x4
    else:
        raise ExtCliError(500, "atomic_rename_unsupported", "Platform does not support atomic non-replacing directory rename")
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        raise ExtCliError(500, "atomic_rename_unsupported", "Platform does not support atomic non-replacing directory rename") from None
    fn = getattr(libc, sym, None)
    if fn is None:
        raise ExtCliError(500, "atomic_rename_unsupported", "Platform does not support atomic non-replacing directory rename")
    fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    fn.restype = ctypes.c_int
    ctypes.set_errno(0)
    if fn(src_fd, os.fsencode(src_name), dst_fd, os.fsencode(dst_name), flag) == 0:
        return
    err = ctypes.get_errno()
    if err in unsupported:
        raise ExtCliError(500, "atomic_rename_unsupported", "Platform does not support atomic non-replacing directory rename")
    raise OSError(err, os.strerror(err))


def _win_rename_dir(handle: int, dst: Path) -> None:
    from hyperade_drop.fs import _win_rename
    _win_rename(handle, dst)


def _rename_dir_noreplace(staged: Path, managed: Path, ext_id: str) -> tuple[Path, os.stat_result]:
    _reject_protected_dir(staged.parent)
    _reject_protected_dir(staged)
    _reject_protected_dir(managed)
    _reject_protected_dir(managed / ext_id, reject_containing=True)
    with Directory(staged.parent) as src_parent, Directory(managed) as dst_parent:
        src_parent.same_location()
        dst_parent.same_location()
        _reject_protected_dir(src_parent.path)
        _reject_protected_dir(dst_parent.path)
        _reject_protected_dir(dst_parent.path / ext_id, reject_containing=True)
        try:
            dst_parent.file_stat(ext_id)
        except FileNotFoundError:
            pass
        else:
            raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed")
        child = src_parent.path / staged.name
        try:
            if os.name == "nt":
                from hyperade_drop.fs import _DELETE, _close, _win_open, _win_verify
                try:
                    handle = _win_open(child, access=_DELETE, share=3)
                except OSError:
                    raise ExtCliError(400, "unsafe_directory", "Staged extension is not a plain directory") from None
                try:
                    try:
                        _win_verify(handle, child, directory=True, expand=True)
                        staged_stat = src_parent.file_stat(staged.name)
                    except OSError:
                        raise ExtCliError(400, "unsafe_directory", "Staged extension is not a plain directory") from None
                    _win_rename_dir(handle, dst_parent.path / ext_id)
                finally:
                    _close(handle)
            else:
                try:
                    staged_dir = Directory(child)
                except OSError:
                    raise ExtCliError(400, "unsafe_directory", "Staged extension is not a plain directory") from None
                with staged_dir:
                    try:
                        staged_stat = os.fstat(staged_dir.fd)
                        if not os.path.samestat(staged_stat, src_parent.file_stat(staged.name)):
                            raise ExtCliError(400, "unsafe_directory", "Staged extension is not a plain directory")
                    except OSError:
                        raise ExtCliError(400, "unsafe_directory", "Staged extension is not a plain directory") from None
                    _posix_rename_noreplace(src_parent.fd, staged.name, dst_parent.fd, ext_id)
        except (FileExistsError, IsADirectoryError, NotADirectoryError):
            raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed") from None
        except PermissionError as exc:
            try:
                dst_parent.file_stat(ext_id)
            except FileNotFoundError:
                raise exc from None
            raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed") from None
        except OSError as exc:
            if exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR, errno.ENOTDIR):
                raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed") from None
            raise
        dest = dst_parent.path / ext_id
        try:
            moved_stat = dst_parent.file_stat(ext_id)
        except OSError:
            with suppress(OSError, ValueError):
                _safe_remove_dir(dest, expected_stat=staged_stat)
            raise ExtCliError(500, "install_failed", "Failed to verify installed extension directory") from None
        if not os.path.samestat(moved_stat, staged_stat):
            _LOG.warning("Installed directory identity drifted during rename: %s", ext_id)
            raise ExtCliError(409, "unsafe_directory", "Staged extension changed during installation")
        return dest, staged_stat


def _save_untrusted(store: ExtensionStateStore, ext_id: str) -> None:
    with store.lock():
        state = store.load()
        state[ext_id] = {"enabled": False, "trusted_sha256": "", "warnings_accepted": False}
        raw = encode_json(state)
        if len(raw) > DEFAULT_MAX_JSON_BYTES:
            raise ValueError("Extension state too large")
        write_private(store.path, raw)


def _state_file_id(store: ExtensionStateStore) -> tuple[int, int, int, int]:
    with Directory(store.data) as parent:
        st = parent.file_stat(store.path.name)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _restore_state(store: ExtensionStateStore, had_file: bool, prev_state: dict) -> None:
    if not had_file:
        with suppress(FileNotFoundError), Directory(store.data) as parent:
            parent.unlink(store.path.name)
        return
    write_private(store.path, encode_json(prev_state))


def install_extension(ext_id: str, *, data_dir, release_tag: str | None = None,
                      expected_version: str | None = None, expected_sha256: str | None = None,
                      trust: bool = False, accept_warnings: bool = False,
                      registry_url: str | None = None, fetch=None, notify_hub: bool = True,
                      hub_port: int | None = None, hub_token: str | None = None, hub_host: str | None = None,
                      commit_lock=None, on_commit=None, external_dirs=None) -> dict:
    ext_id = _check_ext_id(ext_id)
    if type(trust) is not bool:
        raise ExtCliError(400, "invalid_request", "trust must be a boolean")
    if type(accept_warnings) is not bool:
        raise ExtCliError(400, "invalid_request", "accept_warnings must be a boolean")
    if release_tag is not None:
        _validate_version(release_tag)
    if expected_version is not None:
        _validate_version(expected_version)
    expected_sha = _validate_sha256(expected_sha256) if expected_sha256 is not None else None
    raw_data = Path(data_dir)
    _reject_protected_dir(raw_data)
    _reject_protected_dir(raw_data / "extensions")
    _reject_protected_dir(raw_data / "extensions" / ext_id, reject_containing=True)
    _reject_protected_dir(raw_data / "extensions-staging", reject_containing=True)
    data = _ensure_dir(data_dir)
    _reject_protected_dir(data / "extensions")
    _reject_protected_dir(data / "extensions" / ext_id, reject_containing=True)
    _reject_protected_dir(data / "extensions-staging", reject_containing=True)
    if os.path.lexists(data / "extensions" / ext_id) or _has_external_extension(ext_id, data, external_dirs=external_dirs):
        raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed")
    _, allowed = _resolve_registry(registry_url, release_tag)
    module = next(
        (m for m in fetch_catalog(registry_url, release_tag=release_tag, fetch=fetch)["modules"] if m["id"] == ext_id),
        None,
    )
    if module is None:
        raise ExtCliError(404, "not_found", f"Extension '{ext_id}' not found in catalog")
    if expected_version is not None and module["version"] != expected_version:
        raise ExtCliError(404, "version_not_found", f"Extension '{ext_id}' version '{expected_version}' not found")
    if expected_sha is not None and not hmac.compare_digest(module["sha256"].lower(), expected_sha):
        raise ExtCliError(409, "sha256_mismatch", "Catalog archive SHA-256 does not match expected digest")
    archive = _download(module["url"], MAX_ARCHIVE_BYTES, allowed_hosts=allowed, fetch=fetch)
    actual_sha = hashlib.sha256(archive).hexdigest()
    if not hmac.compare_digest(actual_sha, module["sha256"]):
        raise ExtCliError(409, "sha256_mismatch", "Archive SHA-256 does not match catalog")

    filename = urlsplit(module["url"]).path.rsplit("/", 1)[-1]
    store = ExtensionStateStore(data)
    def _rollback_installed(dest, dest_stat, had_file, prev_state, committed_fp, committed_state_stat):
        dir_matches = False
        with suppress(OSError), Directory(dest.parent) as parent:
            dir_matches = os.path.samestat(parent.file_stat(dest.name), dest_stat)
        if not dir_matches:
            _LOG.warning("Skipping rollback; directory identity changed: %s", ext_id)
            return
        evidence_ok = committed_fp is not None and committed_state_stat is not None
        if evidence_ok:
            state_matches = False
            with suppress(OSError, ValueError):
                state_matches = store.fingerprint() == committed_fp and _state_file_id(store) == committed_state_stat
            if not state_matches:
                _LOG.warning("Skipping rollback; extension state changed concurrently: %s", ext_id)
                return
        _reject_protected_dir(dest.parent)
        _reject_protected_dir(dest, reject_containing=True)
        _safe_remove_dir(dest, expected_stat=dest_stat)
        if not evidence_ok:
            _LOG.warning("Skipping state restore; commit evidence incomplete: %s", ext_id)
            return
        still_present = True
        with suppress(OSError), Directory(dest.parent) as parent:
            try:
                parent.file_stat(dest.name)
            except FileNotFoundError:
                still_present = False
        if not still_present:
            _restore_state(store, had_file, prev_state)
        else:
            _LOG.warning("Skipping state restore; rollback directory still present: %s", ext_id)

    stage_created, tmp_dir, tmp_stat = False, None, None
    try:
        with _lock_store(store):
            _reject_protected_dir(data / "extensions-staging", reject_containing=True)
            stage_root = _ensure_child_dir(data, "extensions-staging")
            _reject_protected_dir(stage_root, reject_containing=True)
            stage_created = True
            tmp_dir = Path(mkdtemp(prefix="ext-", dir=stage_root))
            tmp_stat = os.lstat(tmp_dir)
        tmp = tmp_dir
        _reject_protected_dir(tmp, reject_containing=True)
        staged = Path(tmp) / ext_id
        _reject_protected_dir(staged, reject_containing=True)
        staged.mkdir(mode=0o700)
        safe_extract(archive, filename, staged, ext_id=ext_id)
        scan = scan_extension(staged)
        if not scan["ok"]:
            raise ExtCliError(400, "scan_failed", "Extension failed static security scan", {"findings": scan["findings"]})
        if scan["manifest"]["id"] != ext_id:
            raise ExtCliError(400, "id_mismatch", "Archive manifest ID does not match requested extension")
        if scan["manifest"]["version"] != module["version"]:
            raise ExtCliError(400, "version_mismatch", "Archive manifest version does not match catalog")
        if expected_version is not None and scan["manifest"]["version"] != expected_version:
            raise ExtCliError(400, "version_mismatch", "Archive manifest version does not match expected version")
        has_warnings = any(f["severity"] == "warning" for f in scan["findings"])
        if trust and has_warnings and not accept_warnings:
            raise ExtCliError(
                409,
                "warnings_confirmation_required",
                "Extension has static scan warnings; omit --trust or pass --accept-warnings",
                {
                    "findings": scan["findings"],
                    "sha256": scan["sha256"],
                    "needs_trust_confirmation": True,
                    "needs_warning_confirmation": True,
                },
            )
        with (commit_lock or nullcontext)():
            with _lock_store(store):
                if _has_external_extension(ext_id, data, external_dirs=external_dirs):
                    raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed")
                _reject_protected_dir(data / "extensions")
                _reject_protected_dir(data / "extensions" / ext_id, reject_containing=True)
                managed = _ensure_child_dir(data, "extensions")
                _reject_protected_dir(managed)
                _reject_protected_dir(managed / ext_id, reject_containing=True)
                dest, dest_stat = _rename_dir_noreplace(staged, managed, ext_id)
                state_written, committed_fp, committed_state_stat = False, None, None
                try:
                    had_file = os.path.lexists(store.path)
                    prev_state = store.load()
                    if trust:
                        store.toggle(ext_id, dest, {
                            "enabled": True,
                            "confirm_trust_sha256": scan["sha256"],
                            "accept_warnings": accept_warnings,
                        })
                    else:
                        _save_untrusted(store, ext_id)
                    state_written = True
                    committed_fp = store.fingerprint()
                    committed_state_stat = _state_file_id(store)
                except (TrustRequired, ExtensionScanFailed):
                    with suppress(ExtCliError):
                        _safe_remove_dir(dest, expected_stat=dest_stat)
                    raise ExtCliError(409, "scan_failed", "Extension changed during installation") from None
                except WarningsConfirmationRequired as exc:
                    with suppress(ExtCliError):
                        _safe_remove_dir(dest, expected_stat=dest_stat)
                    raise ExtCliError(
                        409,
                        "warnings_confirmation_required",
                        "Extension has static scan warnings; omit --trust or pass --accept-warnings",
                        {
                            "findings": exc.findings,
                            "sha256": exc.sha256,
                            "needs_trust_confirmation": True,
                            "needs_warning_confirmation": True,
                        },
                    ) from None
                except BaseException as exc:
                    with suppress(Exception):
                        if state_written:
                            _rollback_installed(dest, dest_stat, had_file, prev_state,
                                                committed_fp, committed_state_stat)
                        else:
                            _safe_remove_dir(dest, expected_stat=dest_stat)
                    if isinstance(exc, (OSError, ValueError)):
                        raise ExtCliError(500, "state_write_failed", "Failed to save extension state") from None
                    raise
            if on_commit is not None:
                try:
                    on_commit()
                except BaseException as exc:
                    try:
                        with _lock_store(store):
                            _rollback_installed(dest, dest_stat, had_file, prev_state,
                                                committed_fp, committed_state_stat)
                    except Exception:
                        _LOG.warning("Failed to restore extension state after rollback: %s", ext_id, exc_info=True)
                    if isinstance(exc, Exception):
                        raise ExtCliError(500, "reload_failed", "Failed to reload extensions after installation") from None
                    raise
    finally:
        _cleanup_temp_dir(tmp_dir, tmp_stat)
        if stage_created:
            with suppress(OSError, ValueError, ExtCliError), store.lock():
                with Directory(data) as parent:
                    parent.same_location()
                    _reject_protected_dir(parent.path)
                    _reject_protected_dir(parent.path / "extensions-staging", reject_containing=True)
                    os.rmdir(parent._entry("extensions-staging"), dir_fd=parent.fd)
    return {
        "ok": True, "id": ext_id, "version": module["version"], "path": str(dest), "sha256": scan["sha256"],
        "archive_sha256": actual_sha, "enabled": trust, "trusted": trust,
        "reloaded": _reload_after_change(data, hub_host, hub_port, hub_token) if notify_hub else False,
        "findings": scan["findings"],
    }


def _template_files(ext_id: str, template: str) -> dict[str, str]:
    title = ext_id.replace("-", " ").replace("_", " ").title()[:80]
    url_field = lambda lbl: {"key": "endpoint", "label": lbl, "type": "url", "required": True}
    key_field = {"key": "api_key", "label": "API Key", "type": "secret"}
    schemas = {
        "rag": [url_field("Endpoint URL"), key_field, {"key": "top_k", "label": "Top K", "type": "number", "default": 5}],
        "feed": [url_field("Feed URL"), {"key": "refresh_sec", "label": "Refresh (s)", "type": "number", "default": 300}],
        "compute": [url_field("Compute URL"), key_field],
        "api": [url_field("API Base URL"), key_field],
    }
    slot = ({"kind": "fleet_compute_card", "id": ext_id, "label": title[:40]} if template == "compute"
            else {"kind": "nav_tab", "id": ext_id, "label": title[:40], "short_label": title[:16]})
    manifest = {
        "schema": 1, "id": ext_id, "name": title, "version": "0.1.0", "target": "hub",
        "description": f"{title} ({template} template extension)",
        "permissions_note": "Runs inside HyperADE Hub with explicit owner trust.",
        "backend": "backend.py", "ui": {"entry": "ui/index.js", "style": "ui/style.css", "slots": [slot]},
        "config_schema": schemas[template],
    }
    if template == "rag":
        manifest["context_provider"] = {
            "id": ext_id, "label": title[:60], "trigger": "@" + ext_id[:31],
            "description": f"Retrieve context from {title}"[:240], "endpoint": "context",
        }
    validate_extension_manifest(manifest)
    extra = {
        "rag": '    ctx.route("POST", "context", lambda _req: {"items": []})\n',
        "feed": '    ctx.route("GET", "items", lambda _req: {"items": []})\n',
        "compute": '    ctx.route("GET", "metrics", lambda _req: {"status": "idle", "nodes": []})\n',
        "api": '    ctx.route("GET", "ping", lambda _req: {"ok": True})\n',
    }[template]
    return {
        "extension.json": json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        "backend.py": (
            f'"""Backend routes for {ext_id}."""\n\n\ndef register_hub(ctx):\n'
            f'    ctx.route("GET", "status", lambda _req: {{"ok": True, "template": "{template}", '
            f'"configured": bool(ctx.get_config().get("endpoint"))}})\n{extra}'
        ),
        "ui/index.js": (
            "export function mount(_slot, container, api) {\n  let off = false;\n"
            f"  const card = document.createElement('section'); card.className = 'ext-card-{ext_id}';\n"
            f"  const h = document.createElement('h3'); h.textContent = {json.dumps(title)};\n"
            "  const p = document.createElement('p'); p.textContent = 'Loading status...';\n"
            "  card.append(h, p); container.replaceChildren(card);\n"
            "  Promise.resolve(api.fetchExt('status')).then((d) => {\n"
            "    if (!off) p.textContent = d && d.configured ? 'Configured' : 'Configure endpoint in extension settings.';\n"
            "  }).catch(() => { if (!off) p.textContent = 'Status unavailable.'; });\n"
            "  return () => { off = true; container.replaceChildren(); };\n}\n"
        ),
        "ui/style.css": (
            f".ext-card-{ext_id} {{ background: var(--card, var(--panel, var(--bg))); color: var(--ink); "
            "border: 1px solid var(--hair); border-radius: 10px; padding: 16px; display: grid; gap: 8px; }\n"
            f".ext-card-{ext_id} h3 {{ margin: 0; font-size: 15px; color: var(--accent); }}\n"
            f".ext-card-{ext_id} p {{ margin: 0; font-size: 13px; color: var(--muted); font-family: var(--mono); }}\n"
        ),
        "AGENT_SETUP.md": (
            f"# {title}\n\nTemplate: `{template}` | ID: `{ext_id}`\n\n"
            "- `extension.json`: Manifest, UI slot, and `config_schema`.\n"
            "- `backend.py`: Hub routes in `register_hub(ctx)`.\n"
            "- `ui/index.js` / `ui/style.css`: ESM `mount(slot, container, api)` with theme tokens.\n\n"
            f"Run `python scripts/hyperade.py ext check <dir>` then `ext enable {ext_id}`.\n"
        ),
    }


def init_extension(ext_id: str, template: str, target_dir) -> dict:
    ext_id = _check_ext_id(ext_id)
    if template not in TEMPLATES:
        raise ExtCliError(400, "invalid_template", f"Template must be one of: {', '.join(TEMPLATES)}")
    raw = Path(target_dir)
    if ".." in raw.parts or not _safe_name(raw.name):
        raise ExtCliError(400, "unsafe_directory", "Target directory name is not allowed")
    canon_name = os.path.basename(_canon_path(raw))
    if canon_name and not _safe_name(canon_name):
        raise ExtCliError(400, "unsafe_directory", "Target directory name is not allowed")
    _reject_protected_dir(raw, reject_containing=True)
    target = raw.absolute()
    _reject_protected_dir(target.parent)
    _reject_protected_dir(target, reject_containing=True)
    if not is_plain_local(target.parent):
        raise ExtCliError(400, "unsafe_directory", "Parent directory does not exist or is a link")
    if os.path.lexists(target):
        raise ExtCliError(409, "already_exists", f"Target directory already exists: {target.name}")
    files = _template_files(ext_id, template)
    try:
        created = _mkdir_in(target.parent, target.name, allow_existing=False)
    except FileExistsError:
        raise ExtCliError(409, "already_exists", f"Target directory already exists: {target.name}") from None
    except OSError:
        raise ExtCliError(400, "unsafe_directory", "Unable to create target directory") from None
    try:
        rem = MAX_EXTRACT_BYTES
        for rel, content in files.items():
            rem = _write_stream_excl(created, rel.split("/"), io.BytesIO(content.encode("utf-8")), rem)
    except BaseException:
        _safe_remove_dir(created)
        raise
    return {"ok": True, "id": ext_id, "template": template, "path": str(created), "files": list(files)}


def check_extension(ext_dir) -> dict:
    report = scan_extension(ext_dir, collect_python=True)
    py_sources = report.pop("_python_sources", {})
    bad = {
        f["path"] for f in report["findings"]
        if f["code"] in ("syntax_error", "invalid_utf8", "file_too_large", "scan_budget_exceeded")
    }
    py_rels = [r for r in report["files"] if r.casefold().endswith(".py") and r not in bad]
    if report["sha256"] and py_rels:
        max_findings = max(0, _ext_scanner.MAX_FINDINGS)
        max_missing = max(0, max_findings - len(report["findings"]))
        max_nodes = max(0, _ext_scanner.MAX_AST_NODES)
        max_stack = max(0, _ext_scanner.MAX_AST_STACK)

        def _cap_error(path: str, line: int | None, message: str) -> None:
            report["ok"] = False
            if any(f["code"] == "scan_budget_exceeded" and f["severity"] == "error" for f in report["findings"]):
                return
            entry = {"severity": "error", "code": "scan_budget_exceeded", "path": path, "line": line, "message": message}
            if len(report["findings"]) >= max_findings and report["findings"]:
                report["findings"][-1] = entry
            else:
                report["findings"].append(entry)

        def fail(msg: str) -> dict:
            entry = {"severity": "error", "code": "compile_failed", "path": "", "line": None, "message": msg}
            findings = report["findings"]
            if len(findings) >= max_findings and findings:
                idx = next((i for i in range(len(findings) - 1, -1, -1) if findings[i].get("severity") != "error"), None)
                if idx is None:
                    idx = next((i for i in range(len(findings) - 1, -1, -1) if findings[i].get("code") != "scan_budget_exceeded"), None)
                if idx is not None:
                    findings[idx] = entry
            else:
                findings.append(entry)
            report["ok"] = False
            return report

        meta_b = json.dumps({
            "files": report["files"], "max_missing": max_missing,
            "max_nodes": max_nodes, "max_stack": max_stack,
        }, ensure_ascii=False).encode("utf-8")
        if 4 + len(meta_b) > _MAX_COMPILE_BYTES:
            return fail("Extension file list exceeds compile check size limit")
        payload = bytearray(struct.pack("<I", len(meta_b)))
        payload.extend(meta_b)
        for rel in py_rels:
            data = py_sources.get(rel)
            if data is None or len(data) > _MAX_SOURCE:
                return fail("Python source missing or exceeds compile check limit")
            name_b = rel.encode("utf-8")
            if len(payload) + 8 + len(name_b) + len(data) > _MAX_COMPILE_BYTES:
                return fail("Python sources exceed total compile check size limit")
            payload.extend(struct.pack("<II", len(name_b), len(data)))
            payload.extend(name_b)
            payload.extend(data)
        code = (
            "import ast, importlib.util, json, struct, sys\n"
            "s = sys.stdin.buffer\n"
            "def rd(n):\n"
            " b = s.read(n)\n"
            " if len(b) != n: raise EOFError('truncated input')\n"
            " return b\n"
            "fl = struct.unpack('<I', rd(4))[0]\n"
            "meta = json.loads(rd(fl).decode('utf-8'))\n"
            "file_set = set(meta['files'])\n"
            "max_missing = int(meta['max_missing'])\n"
            "max_nodes = int(meta['max_nodes'])\n"
            "max_stack = int(meta['max_stack'])\n"
            "local_tops = set()\n"
            "for f in file_set:\n"
            " if f.endswith('.py'):\n"
            "  if '/' in f: local_tops.add(f.split('/', 1)[0])\n"
            "  elif f != '__init__.py': local_tops.add(f[:-3])\n"
            "spec_cache = {}\n"
            "def has_top(top):\n"
            " if top in local_tops: return True\n"
            " if top in spec_cache: return spec_cache[top]\n"
            " try:\n"
            "  ok = importlib.util.find_spec(top) is not None\n"
            " except (ValueError, ModuleNotFoundError):\n"
            "  ok = False\n"
            " spec_cache[top] = ok\n"
            " return ok\n"
            "CATCH = {'ImportError', 'ModuleNotFoundError', 'Exception', 'BaseException'}\n"
            "def is_tc(t):\n"
            " return (isinstance(t, ast.Name) and t.id == 'TYPE_CHECKING') or (isinstance(t, ast.Attribute) and t.attr == 'TYPE_CHECKING')\n"
            "try_t = (ast.Try, ast.TryStar) if hasattr(ast, 'TryStar') else (ast.Try,)\n"
            "missing, seen = [], set()\n"
            "truncated = budget_exceeded = False\n"
            "budget_path, budget_line, nodes = '', None, 0\n"
            "class _Stop(Exception): pass\n"
            "def step(nd, nm):\n"
            " global nodes, budget_exceeded, budget_path, budget_line\n"
            " nodes += 1\n"
            " if nodes > max_nodes:\n"
            "  budget_exceeded, budget_path, budget_line = True, nm, getattr(nd, 'lineno', None)\n"
            "  raise _Stop()\n"
            "def add_miss(nm, ln, mod):\n"
            " global truncated, budget_path, budget_line\n"
            " k = (nm, ln, mod)\n"
            " if k in seen: return\n"
            " if len(missing) >= max_missing:\n"
            "  truncated, budget_path, budget_line = True, nm, ln\n"
            "  raise _Stop()\n"
            " seen.add(k)\n"
            " missing.append({'path': nm, 'line': ln, 'module': mod})\n"
            "def push_many(st, seqs, nm, nd):\n"
            " global budget_exceeded, budget_path, budget_line\n"
            " start = len(st)\n"
            " for seq in seqs:\n"
            "  for ch in seq:\n"
            "   if len(st) >= max_stack:\n"
            "    budget_exceeded, budget_path, budget_line = True, nm, getattr(nd, 'lineno', None)\n"
            "    raise _Stop()\n"
            "   st.append(ch)\n"
            " lo, hi = start, len(st) - 1\n"
            " while lo < hi:\n"
            "  st[lo], st[hi] = st[hi], st[lo]\n"
            "  lo += 1; hi -= 1\n"
            "def catches_imp(hs, nm):\n"
            " for h in hs:\n"
            "  step(h, nm)\n"
            "  if h.type is None: return True\n"
            "  if isinstance(h.type, ast.Tuple):\n"
            "   step(h.type, nm)\n"
            "   elts = h.type.elts\n"
            "  else:\n"
            "   elts = (h.type,)\n"
            "  for e in elts:\n"
            "   step(e, nm)\n"
            "   if (isinstance(e, ast.Name) and e.id in CATCH) or (isinstance(e, ast.Attribute) and e.attr in CATCH): return True\n"
            " return False\n"
            "def try_seqs(nd, nm):\n"
            " for hd in nd.handlers:\n"
            "  step(hd, nm)\n"
            "  yield hd.body\n"
            " yield nd.orelse\n"
            " yield nd.finalbody\n"
            "while True:\n"
            " h = s.read(8)\n"
            " if not h: break\n"
            " if len(h) != 8: raise EOFError('truncated header')\n"
            " nl, dl = struct.unpack('<II', h)\n"
            " nm = rd(nl).decode('utf-8')\n"
            " tree = ast.parse(rd(dl), nm)\n"
            " compile(tree, nm, 'exec')\n"
            " dirs = nm.split('/')[:-1]\n"
            " nodes = 0\n"
            " st = []\n"
            " try:\n"
            "  step(tree, nm)\n"
            "  push_many(st, (tree.body,), nm, tree)\n"
            "  while st:\n"
            "   nd = st.pop()\n"
            "   step(nd, nm)\n"
            "   if isinstance(nd, ast.If) and is_tc(nd.test):\n"
            "    push_many(st, (nd.orelse,), nm, nd)\n"
            "    continue\n"
            "   if isinstance(nd, try_t) and catches_imp(nd.handlers, nm):\n"
            "    push_many(st, try_seqs(nd, nm), nm, nd)\n"
            "    continue\n"
            "   if isinstance(nd, ast.Import):\n"
            "    ln = getattr(nd, 'lineno', None)\n"
            "    for a in nd.names:\n"
            "     step(a, nm)\n"
            "     if not has_top(a.name.split('.', 1)[0]):\n"
            "      add_miss(nm, ln, a.name)\n"
            "   elif isinstance(nd, ast.ImportFrom):\n"
            "    ln = getattr(nd, 'lineno', None)\n"
            "    if nd.level > 0:\n"
            "     up = nd.level - 1\n"
            "     if up > len(dirs):\n"
            "      for a in nd.names: step(a, nm)\n"
            "      add_miss(nm, ln, '.' * nd.level + (nd.module or ''))\n"
            "     else:\n"
            "      base = dirs[:len(dirs) - up]\n"
            "      if nd.module:\n"
            "       for a in nd.names: step(a, nm)\n"
            "       tgt = base + nd.module.split('.')\n"
            "       p = '/'.join(tgt)\n"
            "       if p + '.py' not in file_set and p + '/__init__.py' not in file_set:\n"
            "        add_miss(nm, ln, '.' * nd.level + nd.module)\n"
            "      else:\n"
            "       for a in nd.names:\n"
            "        step(a, nm)\n"
            "        if a.name == '*':\n"
            "         if base and '/'.join(base) + '/__init__.py' not in file_set:\n"
            "          add_miss(nm, ln, '.' * nd.level + '*')\n"
            "        else:\n"
            "         tgt = base + [a.name]\n"
            "         p = '/'.join(tgt)\n"
            "         if p + '.py' not in file_set and p + '/__init__.py' not in file_set:\n"
            "          add_miss(nm, ln, '.' * nd.level + a.name)\n"
            "    else:\n"
            "     for a in nd.names: step(a, nm)\n"
            "     if nd.module and not has_top(nd.module.split('.', 1)[0]):\n"
            "      add_miss(nm, ln, nd.module)\n"
            "   else:\n"
            "    push_many(st, (ast.iter_child_nodes(nd),), nm, nd)\n"
            " except _Stop:\n"
            "  break\n"
            "sys.stdout.write(json.dumps({'missing': missing, 'truncated': truncated, 'budget_exceeded': budget_exceeded, 'budget_path': budget_path, 'budget_line': budget_line}))\n"
        )
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
        safe_cwd: Path | None = None
        safe_cwd_stat: os.stat_result | None = None
        try:
            # On first use gettempdir() probes environment candidates by writing a file.
            if tempfile.tempdir is None:
                for key in ("TMPDIR", "TEMP", "TMP"):
                    if candidate := os.environ.get(key):
                        _reject_protected_dir(candidate)
            temp_parent = tempfile.gettempdir()
            _reject_protected_dir(temp_parent)
            safe_cwd = Path(mkdtemp(prefix="hyperade-chk-", dir=temp_parent))
            safe_cwd_stat = os.lstat(safe_cwd)
            proc = subprocess.run(
                [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", code],
                input=bytes(payload), cwd=safe_cwd, capture_output=True,
                env=env, timeout=10, check=False,
            )
        except (subprocess.SubprocessError, OSError, ValueError, ExtCliError):
            return fail("Isolated AST compile check failed")
        finally:
            _cleanup_temp_dir(safe_cwd, safe_cwd_stat)
        if proc.returncode != 0:
            lines = [ln for ln in proc.stderr.decode("utf-8", errors="replace").splitlines() if ln.strip()]
            return fail(lines[-1][:240] if lines else "Isolated AST compile check failed")
        try:
            raw_out = proc.stdout.decode("utf-8").strip()
            parsed = json.loads(raw_out) if raw_out else {}
            if not isinstance(parsed, dict):
                raise ValueError("invalid output")
            missing = parsed.get("missing", [])
            truncated = parsed.get("truncated", False)
            budget_exceeded = parsed.get("budget_exceeded", False)
            budget_path = parsed.get("budget_path", "")
            budget_line = parsed.get("budget_line")
            if (not isinstance(missing, list) or type(truncated) is not bool
                    or type(budget_exceeded) is not bool or not isinstance(budget_path, str)
                    or (budget_line is not None and type(budget_line) is not int)):
                raise ValueError("invalid output")
        except (UnicodeDecodeError, ValueError):
            return fail("Isolated import check returned invalid output")
        seen_missing: set[tuple[str, int | None, str]] = set()
        overflow = False
        for item in missing:
            if (not isinstance(item, dict) or not isinstance(item.get("path"), str)
                    or not isinstance(item.get("module"), str)):
                return fail("Isolated import check returned invalid output")
            line = item.get("line") if type(item.get("line")) is int else None
            key = (item["path"], line, item["module"])
            if key not in seen_missing:
                if len(report["findings"]) >= max_findings:
                    overflow = True
                    break
                seen_missing.add(key)
                report["findings"].append({
                    "severity": "error", "code": "missing_import", "path": item["path"],
                    "line": line, "message": f"Module not available in isolated runtime: {item['module']}",
                })
                report["ok"] = False
        if truncated or budget_exceeded or overflow:
            msg = (
                "Isolated import check AST exceeded scanner budget"
                if budget_exceeded
                else f"Import check findings exceeded maximum limit ({max_findings})"
            )
            _cap_error(budget_path, budget_line, msg)
    return report


def list_extensions(data_dir, *, remote: bool = False, registry_url: str | None = None, fetch=None) -> dict:
    if remote:
        return fetch_catalog(registry_url, fetch=fetch)
    store = ExtensionStateStore(data_dir)
    try:
        state = store.load()
    except (OSError, ValueError):
        raise ExtCliError(500, "invalid_state", "Unable to read extension state") from None
    items = []
    if is_plain_local(store.managed):
        with Directory(store.managed) as parent, os.scandir(parent.scan_path) as it:
            names = sorted(e.name for e in it)
        for name in names:
            try:
                ext_id = validate_ext_id(name)
            except ValueError:
                continue
            child = store.managed / ext_id
            if not is_plain_local(child):
                continue
            try:
                with Directory(child) as folder, folder.open_read("extension.json") as stream:
                    raw = _read_bounded(stream, 64 << 10)
                if raw is None:
                    continue
                manifest = validate_extension_manifest(decode_json(raw, max_bytes=64 << 10))
            except (OSError, ValueError):
                continue
            try:
                sha = extension_tree_sha256(child)
            except (OSError, ValueError):
                sha = ""
            rec = state.get(ext_id, {})
            items.append({
                "id": ext_id, "name": manifest["name"], "version": manifest["version"], "target": manifest["target"],
                "enabled": bool(rec.get("enabled", False)), "trusted": bool(sha and sha == rec.get("trusted_sha256")),
                "sha256": sha, "path": str(child),
            })
    return {"extensions": items}


def enable_extension(ext_id: str, data_dir, *, accept_warnings: bool = False,
                     notify_hub: bool = True, hub_port: int | None = None, hub_token: str | None = None,
                     hub_host: str | None = None) -> dict:
    ext_id = _check_ext_id(ext_id)
    if type(accept_warnings) is not bool:
        raise ExtCliError(400, "invalid_request", "accept_warnings must be a boolean")
    if type(notify_hub) is not bool:
        raise ExtCliError(400, "invalid_request", "notify_hub must be a boolean")
    _reject_protected_dir(data_dir)
    store = ExtensionStateStore(data_dir)
    path = store.managed / ext_id
    _reject_protected_dir(store.managed)
    _reject_protected_dir(path)
    if not is_plain_local(store.data) or not is_plain_local(path):
        raise ExtCliError(404, "not_found", f"Managed extension '{ext_id}' not found")
    with _lock_store(store):
        if not is_plain_local(path):
            raise ExtCliError(404, "not_found", f"Managed extension '{ext_id}' not found")
        scan = scan_extension(path)
        if not scan["ok"]:
            raise ExtCliError(403, "extension_scan_failed", "Extension failed static security scan", {"findings": scan["findings"]})
        if scan["manifest"] is None or scan["manifest"]["id"] != ext_id:
            raise ExtCliError(400, "id_mismatch", "Extension manifest ID mismatch")
        try:
            store.toggle(ext_id, path, {
                "enabled": True,
                "confirm_trust_sha256": scan["sha256"],
                "accept_warnings": accept_warnings,
            })
        except ExtensionScanFailed as exc:
            raise ExtCliError(403, "extension_scan_failed", exc.message, {"findings": exc.findings}) from None
        except WarningsConfirmationRequired as exc:
            raise ExtCliError(
                409,
                "warnings_confirmation_required",
                "Extension has static scan warnings; pass --accept-warnings to enable",
                {"findings": exc.findings, "sha256": exc.sha256, "needs_warning_confirmation": True},
            ) from None
        except (TrustRequired, ValueError, OSError):
            raise ExtCliError(409, "enable_failed", "Unable to enable extension") from None
    reloaded = _reload_after_change(store.data, hub_host, hub_port, hub_token) if notify_hub else False
    return {"ok": True, "id": ext_id, "enabled": True, "trusted": True, "sha256": scan["sha256"], "reloaded": reloaded}


def disable_extension(ext_id: str, data_dir, *, notify_hub: bool = True,
                      hub_port: int | None = None, hub_token: str | None = None,
                      hub_host: str | None = None) -> dict:
    ext_id = _check_ext_id(ext_id)
    if type(notify_hub) is not bool:
        raise ExtCliError(400, "invalid_request", "notify_hub must be a boolean")
    _reject_protected_dir(data_dir)
    store = ExtensionStateStore(data_dir)
    path = store.managed / ext_id
    _reject_protected_dir(store.managed)
    _reject_protected_dir(path)
    if not is_plain_local(store.data):
        raise ExtCliError(404, "not_found", f"Managed extension '{ext_id}' not found")
    with _lock_store(store):
        try:
            state = store.load()
        except (OSError, ValueError):
            raise ExtCliError(500, "invalid_state", "Unable to read extension state") from None
        if not is_plain_local(path) and ext_id not in state:
            raise ExtCliError(404, "not_found", f"Managed extension '{ext_id}' not found")
        try:
            store.toggle(ext_id, path, {"enabled": False})
        except (ValueError, OSError):
            raise ExtCliError(409, "disable_failed", "Unable to disable extension") from None
    reloaded = _reload_after_change(store.data, hub_host, hub_port, hub_token) if notify_hub else False
    return {"ok": True, "id": ext_id, "enabled": False, "reloaded": reloaded}


def remove_extension(ext_id: str, data_dir, *, notify_hub: bool = True,
                     hub_port: int | None = None, hub_token: str | None = None,
                     hub_host: str | None = None) -> dict:
    ext_id = _check_ext_id(ext_id)
    if type(notify_hub) is not bool:
        raise ExtCliError(400, "invalid_request", "notify_hub must be a boolean")
    _reject_protected_dir(data_dir)
    store = ExtensionStateStore(data_dir)
    target = store.managed / ext_id
    _reject_protected_dir(store.managed)
    _reject_protected_dir(target, reject_containing=True)
    if not is_plain_local(store.data) or not os.path.lexists(target):
        raise ExtCliError(404, "not_found", f"Managed extension '{ext_id}' not found")
    revoked_persisted = False
    reloaded = False

    def _mark_revoked() -> None:
        nonlocal revoked_persisted
        revoked_persisted = True

    try:
        with _lock_store(store):
            _reject_protected_dir(store.managed)
            _reject_protected_dir(target, reject_containing=True)
            if not os.path.lexists(target):
                raise ExtCliError(404, "not_found", f"Managed extension '{ext_id}' not found")
            try:
                store.delete_extension(ext_id, reload=_mark_revoked)
            except AdapterError as exc:
                raise ExtCliError(exc.status, exc.code, exc.message) from None
    finally:
        if revoked_persisted and notify_hub:
            reloaded = _reload_after_change(store.data, hub_host, hub_port, hub_token)
    return {"ok": True, "id": ext_id, "removed": True, "reloaded": reloaded}


def _print_human(cmd: str, res: dict) -> None:
    if cmd == "list":
        rows = res.get("modules", res.get("extensions", []))
        print("\n".join(f"{r['id']}  {r['version']}  {r['name']}" +
                        (f" [{'enabled' if r['enabled'] else 'disabled'}]" if "enabled" in r else "")
                        for r in rows) or "No extensions found.")
    elif cmd == "check":
        print(f"check: {'ok' if res['ok'] else 'failed'} ({len(res['findings'])} finding(s))")
        for f in res["findings"]:
            loc = f"{f['path']}:{f['line']}" if f["line"] is not None else f["path"]
            print(f"  [{f['severity']}] {f['code']} {loc}: {f['message']}")
    elif cmd == "install":
        print(f"Installed {res['id']} {res['version']} -> {res['path']} (enabled={res['enabled']}, reloaded={res['reloaded']})")
    elif cmd == "init":
        print(f"Created {res['id']} ({res['template']}) -> {res['path']}")
    elif cmd == "enable":
        print(f"Enabled {res['id']} ({res['sha256'][:12]}) (reloaded={res['reloaded']})")
    elif cmd == "disable":
        print(f"Disabled {res['id']} (reloaded={res['reloaded']})")
    elif cmd == "remove":
        print(f"Removed {res['id']} (reloaded={res['reloaded']})")


def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    parser = argparse.ArgumentParser(prog="hyperade ext", description="Manage HyperADE extensions.")
    parser.add_argument("--data-dir", default=str(default_data_dir()))
    parser.add_argument("--json", action="store_true")
    for options in (parser, common):
        options.add_argument("--hub-host", default=argparse.SUPPRESS, help="Loopback Hub address for live reload")
        options.add_argument("--hub-port", type=int, default=argparse.SUPPRESS, help="Hub port for live reload")
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", parents=[common])
    p_list.add_argument("--remote", action="store_true")
    p_list.add_argument("--registry-url", default=None)
    p_ins = sub.add_parser("install", parents=[common])
    p_ins.add_argument("id")
    p_ins.add_argument("--version", default=None, metavar="TAG", help="Release tag (e.g. v1.0.0; default: latest)")
    p_ins.add_argument("--module-version", default=None, metavar="VER", help="Expected module version")
    p_ins.add_argument("--trust", action="store_true")
    p_ins.add_argument("--accept-warnings", action="store_true")
    p_ins.add_argument("--registry-url", default=None)
    p_init = sub.add_parser("init", parents=[common])
    p_init.add_argument("id")
    p_init.add_argument("--template", required=True, choices=TEMPLATES)
    p_init.add_argument("--dir", default=None)
    sub.add_parser("check", parents=[common]).add_argument("dir")
    p_en = sub.add_parser("enable", parents=[common])
    p_en.add_argument("id")
    p_en.add_argument("--accept-warnings", action="store_true")
    for name in ("disable", "remove"):
        sub.add_parser(name, parents=[common]).add_argument("id")
    args = parser.parse_args(argv)
    hub = {key: value for key, value in vars(args).items() if key in ("hub_host", "hub_port")}
    try:
        _hub_endpoint(hub.get("hub_host", DEFAULT_HOST), hub.get("hub_port", DEFAULT_PORT))
    except ValueError:
        parser.error("Expected a loopback --hub-host and --hub-port between 1 and 65535")
    try:
        def _run_init() -> dict:
            ext_id = _check_ext_id(args.id)
            raw_target = Path(args.dir) if args.dir else (Path.cwd() / ext_id)
            if ".." in raw_target.parts or not _safe_name(raw_target.name):
                raise ExtCliError(400, "unsafe_directory", "Target directory name is not allowed")
            _reject_protected_dir(raw_target)
            _reject_protected_dir(args.data_dir)
            target = raw_target.absolute()
            store = ExtensionStateStore(args.data_dir)
            managed = store.managed
            parent = target.parent
            with suppress(OSError, ValueError):
                if is_plain_local(managed):
                    managed = _directory_path(managed)
                if is_plain_local(parent):
                    parent = _directory_path(parent)
            same_parent = os.path.normcase(str(parent)) == os.path.normcase(str(managed))
            if not same_parent and _is_under_dir(parent, managed):
                raise ExtCliError(400, "invalid_target", "Managed extension directory must live directly under extensions/")
            if same_parent:
                _reject_protected_dir(store.managed)
                _reject_protected_dir(store.managed / ext_id, reject_containing=True)
                _reject_protected_dir(store.data / "extensions-staging", reject_containing=True)
                if target.name != ext_id:
                    raise ExtCliError(400, "invalid_target", "Managed extension directory name must match extension ID")
                if not is_plain_local(store.data) or not is_plain_local(target.parent):
                    raise ExtCliError(400, "unsafe_directory", "Parent directory does not exist or is a link")
                if os.path.lexists(target):
                    raise ExtCliError(409, "already_exists", f"Target directory already exists: {target.name}")
                with _lock_store(store):
                    if os.path.lexists(target):
                        raise ExtCliError(409, "already_exists", f"Target directory already exists: {target.name}")
                    try:
                        had_file = os.path.lexists(store.path)
                        prev_state = store.load()
                        _save_untrusted(store, ext_id)
                    except (OSError, ValueError):
                        raise ExtCliError(500, "state_write_failed", "Failed to save extension state") from None
                    stage_root: Path | None = None
                    tmp_dir: Path | None = None
                    tmp_stat: os.stat_result | None = None
                    try:
                        try:
                            stage_root = _ensure_child_dir(store.data, "extensions-staging")
                            _reject_protected_dir(stage_root, reject_containing=True)
                            tmp_dir = Path(mkdtemp(prefix="init-", dir=stage_root))
                            tmp_stat = os.lstat(tmp_dir)
                            _reject_protected_dir(tmp_dir, reject_containing=True)
                        except (OSError, ValueError):
                            raise ExtCliError(500, "staging_failed", "Failed to prepare staging directory") from None
                        staged = tmp_dir / ext_id
                        result = init_extension(ext_id, args.template, staged)
                        dest, _ = _rename_dir_noreplace(staged, store.managed, ext_id)
                        return dict(result, path=str(dest))
                    except BaseException as exc:
                        preexisting = isinstance(exc, ExtCliError) and exc.code in ("already_exists", "already_installed")
                        if preexisting or not os.path.lexists(target):
                            try:
                                _restore_state(store, had_file, prev_state)
                            except Exception:
                                _LOG.warning("Failed to restore extension state after init failure: %s", ext_id, exc_info=True)
                        raise
                    finally:
                        _cleanup_temp_dir(tmp_dir, tmp_stat)
                        if stage_root is not None:
                            with suppress(OSError, ExtCliError):
                                _reject_protected_dir(stage_root, reject_containing=True)
                                stage_root.rmdir()
            return init_extension(ext_id, args.template, target)

        dispatch = {
            "list": lambda: list_extensions(args.data_dir, remote=args.remote, registry_url=args.registry_url),
            "install": lambda: install_extension(
                args.id, data_dir=args.data_dir, release_tag=args.version,
                expected_version=args.module_version, trust=args.trust,
                accept_warnings=args.accept_warnings, registry_url=args.registry_url, **hub,
            ),
            "init": _run_init,
            "check": lambda: check_extension(args.dir),
            "enable": lambda: enable_extension(args.id, args.data_dir, accept_warnings=args.accept_warnings, **hub),
            "disable": lambda: disable_extension(args.id, args.data_dir, **hub),
            "remove": lambda: remove_extension(args.id, args.data_dir, **hub),
        }
        result = dispatch[args.command]()
    except ExtCliError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": exc.code, "message": exc.message,
                              **(exc.details if isinstance(exc.details, dict) else {})}, ensure_ascii=False))
        else:
            print(f"hyperade ext {args.command}: {exc.code}: {exc.message}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        _print_human(args.command, result)
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
