"""Build deterministic HyperADE extension module archives and registry.json."""

import argparse
from contextlib import suppress
import gzip
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import sys
import tarfile
from urllib.parse import quote, urlsplit

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _bootstrap_paths() -> None:
    packages = _REPO_ROOT / "packages"
    existing = set(sys.path)
    additions = [
        str(path)
        for base in (packages, packages / "adapters")
        if base.is_dir()
        for path in sorted(base.iterdir())
        if path.is_dir() and str(path) not in existing
    ]
    if additions:
        sys.path[:0] = additions


_bootstrap_paths()

from hyperade_artifact_sandbox.policy import AGENT_DIRS, AGENT_PRIVATE, plain_segment, sensitive_segment  # noqa: E402
from hyperade_drop.fs import Directory, is_plain_local  # noqa: E402
from hyperade_hub_gateway.updater import RELEASES  # noqa: E402
from hyperade_protocol.extensions import validate_extension_manifest  # noqa: E402
from hyperade_protocol.validation import decode_json  # noqa: E402

_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_MAX_MANIFEST_BYTES = 64 << 10
_MAX_MODULE_FILES = 512
_MAX_MODULE_DIRS = 512
_MAX_MODULE_DEPTH = 16
_MAX_MODULE_BYTES = 16 << 20
_DENY_NAMES = frozenset({"notify.json", "peers.json", "workspaces.json"})
_SENSITIVE_TARGET_NAMES = _DENY_NAMES | {"extensions.state.json", ".git" + "config"}
_PROTECTED_SEGMENTS = AGENT_PRIVATE | {".git", ".ssh", ".gnupg", ".hyperade-private"}
_TEXT_SUFFIXES = frozenset({".py", ".json", ".js", ".mjs", ".css", ".md", ".txt", ".svg"})
_TAG_RE = re.compile(r"[A-Za-z0-9._+-]{1,128}", re.ASCII)
_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", re.ASCII)
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


def _is_valid_host(host: str, netloc: str) -> bool:
    if not host or "%" in host:
        return False
    if "[" in netloc or "]" in netloc:
        if not netloc.startswith("[") or ":" not in host:
            return False
        end = netloc.find("]")
        tail = netloc[end + 1:]
        if end <= 1 or (tail and (not tail.startswith(":") or not tail[1:].isdigit())):
            return False
        try:
            ipaddress.IPv6Address(host)
            return True
        except ValueError:
            return False
    if ":" in netloc:
        if netloc.count(":") != 1:
            return False
        _, raw_port = netloc.split(":", 1)
        if not raw_port or not raw_port.isascii() or not raw_port.isdigit():
            return False
    if ":" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    candidate = host[:-1] if host.endswith(".") else host
    if not candidate or len(candidate) > 253 or candidate.endswith("."):
        return False
    return all(_HOST_LABEL_RE.fullmatch(label) is not None for label in candidate.split("."))


def _no_parent_parts(raw: str | os.PathLike[str], label: str) -> Path:
    path = Path(raw)
    if ".." in path.parts:
        raise ValueError(f"{label} must not contain '..': {raw}")
    return path.absolute()


def _is_link_or_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE)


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
        import ctypes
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


def _canon_path(raw: str | os.PathLike[str]) -> str:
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


def _norm_logical(raw: str | os.PathLike[str]) -> str:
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
        for dot in AGENT_DIRS:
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


def _reject_protected_path(raw: str | os.PathLike[str], label: str) -> None:
    def _check_segments(path: Path) -> None:
        if any(part.rstrip(" .").casefold() in _PROTECTED_SEGMENTS for part in path.parts):
            raise ValueError(f"{label} must not target a protected path")

    _check_segments(Path(raw).absolute())
    roots = _protected_agent_dirs()

    def _check(candidate: str | os.PathLike[str]) -> None:
        for resolved in (_norm_logical(candidate), _canon_path(candidate)):
            _check_segments(Path(resolved))
            for root in roots:
                if resolved == root or resolved.startswith(root + os.sep):
                    raise ValueError(f"{label} must not target a protected agent directory")

    _check(raw)
    abs_path = Path(os.path.abspath(os.fspath(raw)))
    for anc in (*abs_path.parents, abs_path):
        try:
            info = anc.lstat()
        except OSError:
            continue
        if _is_link_or_reparse(info):
            _check(anc)


def _reject_sensitive_filename(name: str, label: str) -> None:
    folded = name.rstrip(" .").casefold()
    if (
        sensitive_segment(folded)
        or folded in _SENSITIVE_TARGET_NAMES
        or ".db" in folded
        or folded.startswith(("id_rsa", "id_ed25519"))
    ):
        raise ValueError(f"{label} must not target a sensitive filename: {name!r}")


def _reject_sensitive_path(path: Path, label: str) -> None:
    if path.name:
        _reject_sensitive_filename(path.name, label)
    canon_name = os.path.basename(_canon_path(path))
    if canon_name and canon_name.casefold() != path.name.casefold():
        _reject_sensitive_filename(canon_name, label)


def _validate_base_url(base_url: str | None, tag: str | None) -> str:
    if base_url is not None and tag is not None:
        raise ValueError("Specify either --base-url or --tag, not both")
    if tag is not None:
        if not isinstance(tag, str) or ".." in tag or tag in (".", "..") or not _TAG_RE.fullmatch(tag):
            raise ValueError("Invalid release tag")
        url = f"{RELEASES}/download/{quote(tag, safe='.-_')}"
    elif base_url is not None:
        if not isinstance(base_url, str) or not base_url or not base_url.strip():
            raise ValueError("Base URL must be a non-empty HTTPS URL")
        if any(ord(ch) <= 32 or ord(ch) >= 127 or ch == "\\" for ch in base_url):
            raise ValueError("Base URL contains invalid or whitespace characters")
        if "?" in base_url or "#" in base_url:
            raise ValueError("Base URL must not contain a query string or fragment")
        url = base_url.rstrip("/")
    else:
        url = f"{RELEASES}/latest/download"
    if not url or any(ord(ch) <= 32 or ord(ch) >= 127 or ch == "\\" for ch in url):
        raise ValueError("Base URL contains invalid characters")
    if "?" in url or "#" in url:
        raise ValueError("Base URL must not contain a query string or fragment")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError("Base URL is malformed or has an invalid port") from None
    if parts.scheme != "https" or not url.startswith("https://"):
        raise ValueError("Base URL must use the lowercase https scheme")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ValueError("Base URL must not contain embedded credentials")
    if not parts.hostname or port == 0 or not _is_valid_host(parts.hostname, parts.netloc):
        raise ValueError("Base URL must include a valid host and non-zero port")
    if parts.query or parts.fragment:
        raise ValueError("Base URL must not contain a query string or fragment")
    if any(seg in (".", "..") for seg in parts.path.split("/")):
        raise ValueError("Base URL path must not contain '.' or '..' segments")
    return url


def _check_entry_name(name: str, rel: str) -> None:
    folded = name.casefold()
    if (
        not plain_segment(name)
        or name.startswith(".")
        or sensitive_segment(name)
        or folded in _DENY_NAMES
        or folded.startswith(".env")
        or folded == "__pycache__"
        or folded.endswith((".pyc", ".pyo", ".part"))
    ):
        raise ValueError(f"Disallowed module entry: {rel}")


def _read_bounded(stream, limit: int, expected_name: str) -> bytes:
    buf = bytearray()
    while True:
        chunk = stream.read(min(65536, limit + 1 - len(buf)))
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if len(buf) > limit:
            raise ValueError(f"Module exceeds maximum total size ({_MAX_MODULE_BYTES} bytes): {expected_name}")


def _collect_module_tree(mod_dir: Path, expected_name: str, license_bytes: bytes) -> tuple[list[str], dict[str, bytes]]:
    dirs: list[str] = []
    files = {"LICENSE": license_bytes}
    total_bytes = len(license_bytes)

    def walk(current: Path, dir_name: str, prefix: str, depth: int) -> None:
        nonlocal total_bytes
        if depth > _MAX_MODULE_DEPTH:
            raise ValueError(f"Module directory depth exceeds limit ({_MAX_MODULE_DEPTH}): {prefix}")
        if not is_plain_local(current):
            raise ValueError(f"Unsafe module directory: {current}")
        with Directory(current) as folder:
            if folder.path.name != dir_name:
                raise ValueError(f"Directory alias or case mismatch: {current}")
            with os.scandir(folder.scan_path) as it:
                names = sorted(entry.name for entry in it)
            seen = {} if prefix else {"license": "LICENSE"}
            for name in names:
                rel = f"{prefix}/{name}" if prefix else name
                _check_entry_name(name, rel)
                folded = name.casefold()
                if folded in seen:
                    prev = f"{prefix}/{seen[folded]}" if prefix else seen[folded]
                    raise ValueError(f"Case-folded filename collision: {prev} vs {rel}")
                seen[folded] = name
            for name in names:
                rel = f"{prefix}/{name}" if prefix else name
                info = folder.file_stat(name)
                if _is_link_or_reparse(info):
                    raise ValueError(f"Symlink or reparse point rejected: {rel}")
                child = folder.path / name
                if stat.S_ISDIR(info.st_mode):
                    if len(dirs) >= _MAX_MODULE_DIRS:
                        raise ValueError(f"Module exceeds maximum directory count ({_MAX_MODULE_DIRS}): {expected_name}")
                    dirs.append(rel)
                    walk(child, name, rel, depth + 1)
                elif stat.S_ISREG(info.st_mode):
                    if len(files) >= _MAX_MODULE_FILES:
                        raise ValueError(f"Module exceeds maximum file count ({_MAX_MODULE_FILES}): {expected_name}")
                    if info.st_nlink != 1 or not is_plain_local(child, file=True):
                        raise ValueError(f"Hardlink or non-plain file rejected: {rel}")
                    remaining = _MAX_MODULE_BYTES - total_bytes
                    if info.st_size > remaining:
                        raise ValueError(f"Module exceeds maximum total size ({_MAX_MODULE_BYTES} bytes): {expected_name}")
                    with folder.open_read(name) as stream:
                        data = _read_bounded(stream, remaining, expected_name)
                    total_bytes += len(data)
                    files[rel] = data
                else:
                    raise ValueError(f"Unsupported file type rejected: {rel}")

    walk(mod_dir, expected_name, "", 0)
    return dirs, files


def _pack_module(ext_id: str, dirs: list[str], files: dict[str, bytes]) -> bytes:
    entries: list[tuple[str, bytes | None]] = [
        *((f"{ext_id}/{rel}", None) for rel in dirs),
        *((f"{ext_id}/{rel}", raw) for rel, raw in files.items()),
    ]
    entries.sort(key=lambda item: item[0])
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0, compresslevel=9) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT, encoding="utf-8") as archive:
            for arcname, raw in entries:
                info = tarfile.TarInfo(arcname)
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.pax_headers = {}
                if raw is None:
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    info.size = 0
                    archive.addfile(info)
                else:
                    suffix = PurePosixPath(arcname).suffix.lower()
                    payload = raw.replace(b"\r\n", b"\n") if suffix in _TEXT_SUFFIXES else raw
                    info.type = tarfile.REGTYPE
                    info.mode = 0o644
                    info.size = len(payload)
                    archive.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _discover_module_dirs(modules_dir: Path) -> tuple[Path, list[tuple[str, Path]]]:
    if not is_plain_local(modules_dir):
        raise ValueError(f"Missing or unsafe modules directory: {modules_dir}")
    discovered: list[tuple[str, Path]] = []
    with Directory(modules_dir) as root:
        canonical_root = root.path
        with os.scandir(root.scan_path) as it:
            names = sorted(entry.name for entry in it)
        for name in names:
            try:
                info = root.file_stat(name)
            except OSError as exc:
                raise ValueError(f"Unreadable entry in modules directory: {name}") from exc
            if _is_link_or_reparse(info):
                raise ValueError(f"Symlink or reparse point rejected in modules directory: {name}")
            if not stat.S_ISDIR(info.st_mode):
                continue
            if name.startswith(".") or not plain_segment(name) or sensitive_segment(name):
                raise ValueError(f"Disallowed top-level directory in modules directory: {name}")
            child = canonical_root / name
            if not is_plain_local(child):
                raise ValueError(f"Unsafe top-level module directory: {name}")
            try:
                with Directory(child) as sub:
                    if sub.path != child or sub.path.name != name:
                        raise ValueError(f"Directory alias or case mismatch in modules directory: {name}")
                    with os.scandir(sub.scan_path) as sub_it:
                        has_manifest = any(entry.name == "extension.json" for entry in sub_it)
            except OSError as exc:
                raise ValueError(f"Unreadable module directory: {name}") from exc
            if has_manifest:
                discovered.append((name, child))
    return canonical_root, discovered


def _validate_module(name: str, files: dict[str, bytes]) -> tuple[dict, str]:
    raw_manifest = files.get("extension.json")
    if raw_manifest is None:
        raise ValueError(f"Missing extension.json in {name}")
    manifest = validate_extension_manifest(decode_json(raw_manifest, max_bytes=_MAX_MANIFEST_BYTES))
    if manifest["id"] != name:
        raise ValueError(f"Module directory {name!r} does not match manifest id {manifest['id']!r}")
    version = manifest["version"]
    if ".." in version or not _VERSION_RE.fullmatch(version) or not plain_segment(version):
        raise ValueError(f"Invalid module version for {name}: {version!r}")
    if "backend" in manifest and manifest["backend"] not in files:
        raise ValueError(f"Missing declared backend {manifest['backend']!r} in {name}")
    if "ui" in manifest:
        ui = manifest["ui"]
        if ui["entry"] not in files:
            raise ValueError(f"Missing declared UI entry {ui['entry']!r} in {name}")
        if "style" in ui and ui["style"] not in files:
            raise ValueError(f"Missing declared UI style {ui['style']!r} in {name}")
    archive_name = f"hyperade-mod-{manifest['id']}-{version}.tar.gz"
    if not plain_segment(archive_name):
        raise ValueError(f"Invalid archive filename: {archive_name!r}")
    return manifest, archive_name


def _expand_existing_prefix(path: Path) -> tuple[Path, tuple[str, ...]]:
    _reject_protected_path(path, "output directory")
    chain = (*reversed(path.parents), path)
    missing_from = None
    for idx, part in enumerate(chain):
        try:
            info = part.lstat()
        except FileNotFoundError:
            missing_from = idx
            break
        if _is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Unsafe output directory component: {part}")
    if missing_from == 0:
        raise ValueError(f"Missing output directory root: {path}")
    existing = path if missing_from is None else chain[missing_from - 1]
    if not is_plain_local(existing):
        raise ValueError(f"Unsafe output directory: {existing}")
    with Directory(existing) as folder:
        base = folder.path
    tail = () if missing_from is None else tuple(part.name for part in chain[missing_from:])
    for seg in tail:
        if not plain_segment(seg):
            raise ValueError(f"Invalid output directory segment: {seg!r}")
    _reject_protected_path(base.joinpath(*tail), "output directory")
    return base, tail


def _ensure_plain_dir(path: Path) -> Path:
    base, tail = _expand_existing_prefix(path)
    current = base
    for seg in tail:
        current = current / seg
        current.mkdir(mode=0o755, exist_ok=True)
    if not is_plain_local(current):
        raise ValueError(f"Unsafe output directory: {current}")
    with Directory(current) as folder:
        _reject_protected_path(folder.path, "output directory")
        return folder.path


def _atomic_write(path: Path, data: bytes) -> None:
    if not plain_segment(path.name):
        raise ValueError(f"Invalid output filename: {path.name!r}")
    _reject_protected_path(path, "output path")
    _reject_sensitive_path(path, "output filename")
    parent = _ensure_plain_dir(path.parent)
    with Directory(parent) as folder:
        parent_stat = os.fstat(folder.fd) if folder.fd is not None else os.lstat(folder.scan_path)
        folder.same_location()
        target = folder.path / path.name
        _reject_protected_path(target, "output path")
        _reject_sensitive_path(target, "output filename")
        try:
            existing = folder.file_stat(path.name)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if _is_link_or_reparse(existing) or not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1:
                raise ValueError(f"Refusing to overwrite non-plain output file: {target}")
            if os.name == "nt":
                from hyperade_drop.fs import _close, _win_open, _win_verify
                handle = _win_open(target, share=3)
                try:
                    _, actual = _win_verify(handle, target, single=True, expand=True)
                    _reject_sensitive_filename(actual.name, "output filename")
                finally:
                    _close(handle)
        tmp_name = f".{path.name}.{secrets.token_hex(8)}.tmp"
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        created = False
        try:
            fd = os.open(folder._entry(tmp_name), flags, 0o644, dir_fd=folder.fd)
            created = True
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            folder.same_location()
            cur_stat = os.fstat(folder.fd) if folder.fd is not None else os.lstat(folder.scan_path)
            if (cur_stat.st_dev, cur_stat.st_ino) != (parent_stat.st_dev, parent_stat.st_ino):
                raise ValueError(f"Output directory identity changed during write: {folder.path}")
            os.replace(folder._entry(tmp_name), folder._entry(path.name),
                       src_dir_fd=folder.fd, dst_dir_fd=folder.fd)
        except BaseException:
            if created:
                with suppress(OSError):
                    folder.unlink(tmp_name)
            raise


def build_modules(
    modules_dir: str | os.PathLike[str] = "modules",
    out_dir: str | os.PathLike[str] = "dist/modules",
    registry_out: str | os.PathLike[str] = "dist/modules/registry.json",
    *,
    base_url: str | None = None,
    tag: str | None = None,
    check: bool = False,
) -> dict:
    """Validate and deterministically pack modules; returns the registry object."""
    resolved_base = _validate_base_url(base_url, tag)
    src_dir = _no_parent_parts(modules_dir, "modules_dir")
    canonical_src, discovered = _discover_module_dirs(src_dir)
    # Include the repository license under each module's single archive root.
    with Directory(_REPO_ROOT) as root, root.open_read("LICENSE") as stream:
        license_bytes = _read_bounded(stream, _MAX_MODULE_BYTES, "LICENSE").replace(b"\r\n", b"\n")
    if not license_bytes.strip():
        raise ValueError("Empty repository LICENSE")

    seen_ids: set[str] = set()
    seen_archives: dict[str, str] = {}
    artifacts: list[tuple[str, bytes]] = []
    entries: list[dict] = []

    for name, mod_dir in discovered:
        dirs, files = _collect_module_tree(mod_dir, name, license_bytes)
        manifest, archive_name = _validate_module(name, files)
        ext_id = manifest["id"]
        if ext_id in seen_ids:
            raise ValueError(f"Duplicate module id: {ext_id}")
        seen_ids.add(ext_id)
        folded_archive = archive_name.casefold()
        prev_id = seen_archives.get(folded_archive)
        if prev_id is not None:
            raise ValueError(f"Archive filename collision between {prev_id!r} and {ext_id!r}: {archive_name}")
        seen_archives[folded_archive] = ext_id
        payload = _pack_module(ext_id, dirs, files)
        if check and _pack_module(ext_id, dirs, files) != payload:
            raise ValueError(f"Non-deterministic archive output for module: {ext_id}")
        digest = hashlib.sha256(payload).hexdigest()
        entry: dict = {
            "id": ext_id,
            "name": manifest["name"],
            "version": manifest["version"],
            "url": f"{resolved_base}/{archive_name}",
            "sha256": digest,
        }
        if manifest.get("description"):
            entry["description"] = manifest["description"]
        if manifest.get("author"):
            entry["author"] = manifest["author"]
        if "ui" in manifest:
            slots = list(dict.fromkeys(slot["kind"] for slot in manifest["ui"]["slots"]))
            if slots:
                entry["slots"] = slots
        artifacts.append((archive_name, payload))
        entries.append(entry)

    registry = {"schema": 1, "modules": entries}
    registry_bytes = (json.dumps(registry, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")

    if not check:
        dest_raw = _no_parent_parts(out_dir, "out_dir")
        reg_path_raw = _no_parent_parts(registry_out, "registry_out")
        if not plain_segment(reg_path_raw.name):
            raise ValueError(f"Invalid output filename: {reg_path_raw.name!r}")
        _reject_protected_path(dest_raw, "out_dir")
        _reject_sensitive_path(dest_raw, "out_dir")
        _reject_protected_path(reg_path_raw, "registry_out")
        _reject_sensitive_path(reg_path_raw, "registry_out")
        archive_names = set(seen_archives)

        def _check_targets(dest: Path, reg_parent: Path) -> Path:
            reg = reg_parent / reg_path_raw.name
            if dest == canonical_src or dest.is_relative_to(canonical_src) or canonical_src.is_relative_to(dest):
                raise ValueError("out_dir must not overlap modules_dir")
            if reg == canonical_src or (reg.is_relative_to(canonical_src) and reg_parent != canonical_src):
                raise ValueError("registry_out must not be written inside a module subdirectory")
            if reg_parent == dest and reg.name.casefold() in archive_names:
                raise ValueError("registry_out collides with a generated module archive")
            return reg

        dest_base, dest_tail = _expand_existing_prefix(dest_raw)
        reg_base, reg_tail = _expand_existing_prefix(reg_path_raw.parent)
        _check_targets(dest_base.joinpath(*dest_tail), reg_base.joinpath(*reg_tail))

        dest_dir = _ensure_plain_dir(dest_raw)
        reg_parent = _ensure_plain_dir(reg_path_raw.parent)
        reg_path = _check_targets(dest_dir, reg_parent)
        _reject_sensitive_path(dest_dir, "out_dir")
        _reject_sensitive_path(reg_path, "registry_out")
        for archive_name, payload in artifacts:
            _atomic_write(dest_dir / archive_name, payload)
        _atomic_write(reg_path, registry_bytes)

    return registry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--modules-dir", default="modules", help="Directory containing module subdirectories")
    parser.add_argument("--out-dir", default="dist/modules", help="Output directory for .tar.gz archives")
    parser.add_argument("--registry-out", default="dist/modules/registry.json", help="Output path for registry.json")
    parser.add_argument("--base-url", default=None, help="HTTPS base URL where archives are hosted")
    parser.add_argument("--tag", default=None, help="Release tag used to derive GitHub release download URL")
    parser.add_argument("--check", action="store_true", help="Validate and verify determinism without writing")
    args = parser.parse_args(argv)
    try:
        registry = build_modules(
            args.modules_dir,
            args.out_dir,
            args.registry_out,
            base_url=args.base_url,
            tag=args.tag,
            check=args.check,
        )
    except (OSError, ValueError) as exc:
        print(f"build_modules: {exc}", file=sys.stderr)
        return 2
    mode = "Checked" if args.check else "Built"
    print(f"{mode} {len(registry['modules'])} module(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
