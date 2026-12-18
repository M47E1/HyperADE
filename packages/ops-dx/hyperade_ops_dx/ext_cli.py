"""HyperADE extension CLI, verified archive installer, scaffolder, and check runner."""

import argparse
import gzip
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import zipfile
import zlib
from contextlib import nullcontext, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox.policy import plain_segment
from hyperade_drop import is_plain_local
from hyperade_drop.fs import Directory
from hyperade_hub_gateway.extensions import (
    ExtensionStateStore, TrustRequired, _check_tree_names, _remove_contents, extension_tree_sha256,
)
from hyperade_hub_gateway.paths import default_data_dir
from hyperade_hub_gateway.updater import DOWNLOAD_HOSTS, RELEASES, Redirect, assert_url
from hyperade_loopback_auth import DEFAULT_HOST, ENV_TOKEN, HEADER_TOKEN, checked, current, verify_peer
from hyperade_loopback_auth.fs import write_private
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES, decode_json, encode_json
from hyperade_protocol.extensions import UI_SLOT_KINDS, validate_ext_id, validate_extension_manifest

from .ext_scanner import _read_bounded, scan_extension

MAX_CATALOG_BYTES, MAX_ARCHIVE_BYTES, MAX_EXTRACT_BYTES, MAX_EXTRACT_FILES = 1 << 20, 16 << 20, 32 << 20, 512
TEMPLATES = ("rag", "feed", "compute", "api")
ENV_REGISTRY_URL = "HYPERADE_EXT_REGISTRY_URL"
_CHUNK, _TIMEOUT = 64 << 10, 15
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_CATALOG_REQ = frozenset({"id", "name", "version", "url", "sha256"})
_CATALOG_OPT = frozenset({"description", "slots", "author"})
_EXCL_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)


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
        return validate_ext_id(value)
    except ValueError:
        raise ExtCliError(400, "invalid_ext_id", "Invalid extension ID") from None


def _validate_version(value: object) -> str:
    if not isinstance(value, str) or not _VERSION_RE.fullmatch(value) or ".." in value:
        raise ExtCliError(400, "invalid_version", "Invalid version tag")
    return value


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


def _resolve_registry(registry_url: str | None = None, version: str | None = None):
    raw = registry_url if registry_url is not None else (os.environ.get(ENV_REGISTRY_URL) or None)
    if version is not None:
        _validate_version(version)
    if raw is not None:
        _, netloc = _validate_https(raw)
        return raw, (DOWNLOAD_HOSTS if netloc in DOWNLOAD_HOSTS else frozenset({netloc}))
    suffix = f"/download/{quote(version, safe='')}/registry.json" if version is not None else "/latest/download/registry.json"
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
        with build_opener(ProxyHandler({}), Redirect(allowed_hosts, True)).open(req, timeout=_TIMEOUT) as resp:
            _validate_https(resp.geturl(), allowed_hosts)
            if resp.status != 200:
                raise ExtCliError(502, "download_failed", f"Unexpected HTTP status {resp.status}")
            while True:
                if monotonic() >= deadline:
                    raise TimeoutError()
                chunk = resp.read1(_CHUNK) if hasattr(resp, "read1") else resp.read(_CHUNK)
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


def fetch_catalog(registry_url: str | None = None, *, version: str | None = None, fetch=None) -> dict:
    url, allowed = _resolve_registry(registry_url, version)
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
    if not isinstance(raw, str) or not raw or raw.startswith("/") or "\\" in raw or ":" in raw or _CTRL_RE.search(raw):
        raise ExtCliError(400, "unsafe_archive_entry", "Archive contains an unsafe path")
    if is_dir and raw.endswith("/"):
        raw = raw[:-1]
    elif raw.endswith("/"):
        raise ExtCliError(400, "unsafe_archive_entry", "Archive file ends with separator")
    parts = raw.split("/")
    if not parts or any(p in ("", ".", "..") or not _safe_name(p) for p in parts):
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
    seen_files, seen_dirs = set(), set()
    for parts, is_dir in entries:
        rel = parts[1:] if strip else parts
        if not rel:
            continue
        key = tuple(p.casefold() for p in rel)
        if is_dir:
            if key in seen_files:
                raise ExtCliError(400, "duplicate_archive_entry", "Archive directory collides with file")
            seen_dirs.add(key)
        else:
            if key in seen_files or key in seen_dirs or any(key[:i] in seen_files for i in range(1, len(key))):
                raise ExtCliError(400, "duplicate_archive_entry", "Archive contains duplicate or colliding paths")
            seen_dirs.update(key[:i] for i in range(1, len(key)))
            seen_files.add(key)
    if not seen_files:
        raise ExtCliError(400, "empty_archive", "Archive contains no files")
    if len(seen_files) > MAX_EXTRACT_FILES:
        raise ExtCliError(400, "too_many_files", "Archive exceeds file count limit")
    return strip


def _mkdir_in(parent_dir: Path, name: str, *, allow_existing: bool = True) -> Path:
    with Directory(parent_dir) as parent:
        child = parent.path / name
        try:
            child.mkdir(mode=0o700) if os.name == "nt" else os.mkdir(name, 0o700, dir_fd=parent.fd)
        except FileExistsError:
            if not allow_existing:
                raise
        with Directory(child) as verified:
            return verified.path


def _ensure_child_dir(parent_dir: Path, name: str) -> Path:
    if not _safe_name(name):
        raise ExtCliError(400, "unsafe_directory", "Disallowed directory name")
    try:
        return _mkdir_in(parent_dir, name)
    except (OSError, ValueError):
        raise ExtCliError(400, "unsafe_directory", "Directory is unsafe or cannot be created") from None


def _ensure_dir(path: str | os.PathLike) -> Path:
    raw = Path(path)
    if ".." in raw.parts or not raw.name:
        raise ExtCliError(400, "unsafe_directory", "Directory path must not contain traversal")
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
        return verified.path


def _write_stream_excl(dest: Path, parts: list[str], source, remaining: int) -> int:
    cur = dest
    for seg in parts[:-1]:
        cur = _ensure_child_dir(cur, seg)
    name = parts[-1]
    with Directory(cur) as parent:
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


def safe_extract(archive_bytes: bytes, filename: str, dest_dir: Path, *, ext_id: str | None = None) -> None:
    lower = filename.lower() if isinstance(filename, str) else ""
    if not lower.endswith((".zip", ".tar.gz", ".tgz")):
        raise ExtCliError(400, "unsupported_archive", "Expected a .zip, .tar.gz, or .tgz archive")
    dest = Path(dest_dir).absolute()
    if ".." in Path(dest_dir).parts or not is_plain_local(dest):
        raise ExtCliError(400, "unsafe_directory", "Destination must be an existing plain directory")
    remaining, entries, cap = MAX_EXTRACT_BYTES, [], MAX_EXTRACT_FILES * 2
    try:
        if lower.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(archive_bytes), "r") as zf:
                infos = zf.infolist()
                if len(infos) > cap:
                    raise ExtCliError(400, "too_many_files", "Archive exceeds file count limit")
                for info in infos:
                    mode = info.external_attr >> 16
                    if (info.flag_bits & 0x1) or (mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                        raise ExtCliError(400, "unsafe_archive_entry", "Archive contains encrypted or special entry")
                    is_dir = info.is_dir() or stat.S_ISDIR(mode)
                    if is_dir and info.file_size != 0:
                        raise ExtCliError(400, "unsafe_archive_entry", "Archive directory entry has unexpected payload")
                    if info.orig_filename != info.filename:
                        raise ExtCliError(400, "unsafe_archive_entry", "Archive contains an unsafe path")
                    entries.append((_member_parts(info.filename, is_dir=is_dir), is_dir))
                strip = _plan_entries(entries, ext_id)
                for info, (parts, is_dir) in zip(infos, entries):
                    if not is_dir and (rel := parts[1:] if strip else parts):
                        with zf.open(info, "r") as src:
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
    except (zipfile.BadZipFile, tarfile.TarError, gzip.BadGzipFile, zlib.error, EOFError, OSError):
        raise ExtCliError(400, "invalid_archive", "Invalid archive") from None


def _notify_hub_reload(hub_port: int = 18089, hub_token: str | None = None, *, timeout: float = 2.0) -> bool:
    if type(hub_port) is not int or not 1 <= hub_port <= 65535:
        return False
    conn = None
    try:
        token = checked(hub_token) if hub_token is not None else (
            checked(os.environ[ENV_TOKEN]) if ENV_TOKEN in os.environ else current()
        )
        authority = f"{DEFAULT_HOST}:{hub_port}"
        conn = http.client.HTTPConnection(DEFAULT_HOST, hub_port, timeout=timeout)
        verify_peer(conn, token, host=authority)
        sock, fd = conn.sock, conn.sock.fileno()
        conn.request("POST", "/api/extensions/reload", body=b"{}", headers={
            "Host": authority, HEADER_TOKEN: token, "Content-Type": "application/json", "Content-Length": "2",
        })
        if conn.sock is not sock or fd < 0 or sock.fileno() != fd:
            return False
        with conn.getresponse() as resp:
            resp.read(4096)
            return resp.status == 200
    except (OSError, ValueError, ConnectionError, http.client.HTTPException):
        return False
    finally:
        if conn is not None:
            conn.close()


def _safe_remove_dir(path: Path) -> None:
    with suppress(OSError, ValueError):
        _remove_contents(path)
        os.rmdir(path)


def _save_untrusted(store: ExtensionStateStore, ext_id: str) -> None:
    state = store.load()
    state[ext_id] = {"enabled": False, "trusted_sha256": ""}
    raw = encode_json(state)
    if len(raw) > DEFAULT_MAX_JSON_BYTES:
        raise ValueError("Extension state too large")
    write_private(store.path, raw)


def install_extension(ext_id: str, *, data_dir, version: str | None = None, trust: bool = False,
                      registry_url: str | None = None, fetch=None, notify_hub: bool = True,
                      hub_port: int = 18089, hub_token: str | None = None,
                      commit_lock=None, on_commit=None) -> dict:
    ext_id = _check_ext_id(ext_id)
    if type(trust) is not bool:
        raise ExtCliError(400, "invalid_request", "trust must be a boolean")
    if version is not None:
        _validate_version(version)
    data = _ensure_dir(data_dir)
    if os.path.lexists(data / "extensions" / ext_id):
        raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed")
    _, allowed = _resolve_registry(registry_url, version)
    module = next((m for m in fetch_catalog(registry_url, version=version, fetch=fetch)["modules"] if m["id"] == ext_id), None)
    if module is None:
        raise ExtCliError(404, "not_found", f"Extension '{ext_id}' not found in catalog")
    if version is not None and module["version"] != version:
        raise ExtCliError(404, "version_not_found", f"Extension '{ext_id}' version '{version}' not found")
    archive = _download(module["url"], MAX_ARCHIVE_BYTES, allowed_hosts=allowed, fetch=fetch)
    actual_sha = hashlib.sha256(archive).hexdigest()
    if not hmac.compare_digest(actual_sha, module["sha256"]):
        raise ExtCliError(409, "sha256_mismatch", "Archive SHA-256 does not match catalog")

    filename = urlsplit(module["url"]).path.rsplit("/", 1)[-1]
    stage_root = _ensure_child_dir(data, "extensions-staging")
    try:
        with TemporaryDirectory(prefix="ext-", dir=stage_root) as tmp:
            staged = Path(tmp) / ext_id
            staged.mkdir(mode=0o700)
            safe_extract(archive, filename, staged, ext_id=ext_id)
            scan = scan_extension(staged)
            if not scan["ok"]:
                raise ExtCliError(400, "scan_failed", "Extension failed static security scan", {"findings": scan["findings"]})
            if scan["manifest"]["id"] != ext_id:
                raise ExtCliError(400, "id_mismatch", "Archive manifest ID does not match requested extension")
            with (commit_lock or nullcontext)():
                managed = _ensure_child_dir(data, "extensions")
                dest = managed / ext_id
                with Directory(managed) as parent:
                    try:
                        parent.file_stat(ext_id)
                    except FileNotFoundError:
                        pass
                    else:
                        raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed")
                if not is_plain_local(staged):
                    raise ExtCliError(400, "unsafe_directory", "Staged extension is not a plain directory")
                try:
                    os.rename(staged, dest)
                except (FileExistsError, IsADirectoryError):
                    raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed") from None
                except PermissionError:
                    if os.path.lexists(dest):
                        raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed") from None
                    raise
                store = ExtensionStateStore(data)
                try:
                    if trust:
                        store.toggle(ext_id, dest, {"enabled": True, "confirm_trust_sha256": scan["sha256"]})
                    else:
                        _save_untrusted(store, ext_id)
                except TrustRequired:
                    _safe_remove_dir(dest)
                    raise ExtCliError(409, "scan_failed", "Extension changed during installation") from None
                except (OSError, ValueError):
                    _safe_remove_dir(dest)
                    raise ExtCliError(500, "state_write_failed", "Failed to save extension state") from None
                except BaseException:
                    _safe_remove_dir(dest)
                    raise
                if on_commit is not None:
                    on_commit()
    finally:
        with suppress(OSError):
            stage_root.rmdir()
    return {
        "ok": True, "id": ext_id, "version": module["version"], "path": str(dest), "sha256": scan["sha256"],
        "archive_sha256": actual_sha, "enabled": trust, "trusted": trust,
        "reloaded": _notify_hub_reload(hub_port, hub_token) if notify_hub else False, "findings": scan["findings"],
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
    target = raw.absolute()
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
    report = scan_extension(ext_dir)
    bad = {f["path"] for f in report["findings"] if f["code"] in ("syntax_error", "invalid_utf8", "file_too_large")}
    py_rels = [r for r in report["files"] if r.casefold().endswith(".py") and r not in bad]
    if report["sha256"] and py_rels:
        def fail(msg: str) -> dict:
            report["findings"].append({"severity": "error", "code": "compile_failed", "path": "", "line": None, "message": msg})
            report["ok"] = False
            return report
        try:
            with Directory(Path(ext_dir).absolute()) as root:
                py_paths = [str(root.path / r) for r in py_rels]
        except OSError:
            return fail("Extension directory changed before compile check")
        code = "import ast, pathlib, sys; [compile(ast.parse(pathlib.Path(p).read_bytes(), p), p, 'exec') for p in sys.argv[1:]]"
        env = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PYTHONUTF8": "1",
               **{k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}}
        try:
            proc = subprocess.run([sys.executable, "-B", "-S", "-X", "utf8", "-c", code, *py_paths],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", env=env, timeout=10, check=False)
        except (subprocess.SubprocessError, OSError):
            return fail("Isolated AST compile check failed")
        if proc.returncode != 0:
            lines = [ln for ln in proc.stderr.splitlines() if ln.strip()]
            return fail(lines[-1][:240] if lines else "Isolated AST compile check failed")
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


def enable_extension(ext_id: str, data_dir) -> dict:
    ext_id, store = _check_ext_id(ext_id), ExtensionStateStore(data_dir)
    path = store.managed / ext_id
    if not is_plain_local(path):
        raise ExtCliError(404, "not_found", f"Managed extension '{ext_id}' not found")
    scan = scan_extension(path)
    if not scan["ok"]:
        raise ExtCliError(400, "scan_failed", "Extension failed static security scan", {"findings": scan["findings"]})
    if scan["manifest"]["id"] != ext_id:
        raise ExtCliError(400, "id_mismatch", "Extension manifest ID mismatch")
    try:
        store.toggle(ext_id, path, {"enabled": True, "confirm_trust_sha256": scan["sha256"]})
    except (TrustRequired, ValueError, OSError):
        raise ExtCliError(409, "enable_failed", "Unable to enable extension") from None
    return {"ok": True, "id": ext_id, "enabled": True, "trusted": True, "sha256": scan["sha256"]}


def disable_extension(ext_id: str, data_dir) -> dict:
    ext_id, store = _check_ext_id(ext_id), ExtensionStateStore(data_dir)
    path = store.managed / ext_id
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
    return {"ok": True, "id": ext_id, "enabled": False}


def remove_extension(ext_id: str, data_dir) -> dict:
    ext_id, store = _check_ext_id(ext_id), ExtensionStateStore(data_dir)
    if not os.path.lexists(store.managed / ext_id):
        raise ExtCliError(404, "not_found", f"Managed extension '{ext_id}' not found")
    try:
        store.delete_extension(ext_id)
    except AdapterError as exc:
        raise ExtCliError(exc.status, exc.code, exc.message) from None
    return {"ok": True, "id": ext_id, "removed": True}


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
        print(f"Enabled {res['id']} ({res['sha256'][:12]})")
    elif cmd == "disable":
        print(f"Disabled {res['id']}")
    elif cmd == "remove":
        print(f"Removed {res['id']}")


def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    parser = argparse.ArgumentParser(prog="hyperade ext", description="Manage HyperADE extensions.")
    parser.add_argument("--data-dir", default=str(default_data_dir()))
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", parents=[common])
    p_list.add_argument("--remote", action="store_true")
    p_list.add_argument("--registry-url", default=None)
    p_ins = sub.add_parser("install", parents=[common])
    p_ins.add_argument("id")
    p_ins.add_argument("--version", default=None)
    p_ins.add_argument("--trust", action="store_true")
    p_ins.add_argument("--registry-url", default=None)
    p_init = sub.add_parser("init", parents=[common])
    p_init.add_argument("id")
    p_init.add_argument("--template", required=True, choices=TEMPLATES)
    p_init.add_argument("--dir", default=None)
    sub.add_parser("check", parents=[common]).add_argument("dir")
    for name in ("enable", "disable", "remove"):
        sub.add_parser(name, parents=[common]).add_argument("id")
    args = parser.parse_args(argv)
    try:
        dispatch = {
            "list": lambda: list_extensions(args.data_dir, remote=args.remote, registry_url=args.registry_url),
            "install": lambda: install_extension(args.id, data_dir=args.data_dir, version=args.version,
                                                 trust=args.trust, registry_url=args.registry_url),
            "init": lambda: init_extension(args.id, args.template, args.dir or (Path.cwd() / args.id)),
            "check": lambda: check_extension(args.dir),
            "enable": lambda: enable_extension(args.id, args.data_dir),
            "disable": lambda: disable_extension(args.id, args.data_dir),
            "remove": lambda: remove_extension(args.id, args.data_dir),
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
