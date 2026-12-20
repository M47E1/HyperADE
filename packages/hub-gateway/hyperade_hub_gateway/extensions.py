"""Hub extension lifecycle and authenticated, confined UI assets."""

import ctypes
import errno
import gzip
import hmac
import ipaddress
import json
import logging
import os
import re
import stat
import time
import weakref
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from threading import Lock, RLock, local
from types import MappingProxyType
from urllib.parse import quote, urlsplit

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_adapter_base.blocks import redact
from hyperade_artifact_sandbox import SVG_CSP
from hyperade_artifact_sandbox._fs import _stamp
from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment
from hyperade_drop import DropError, is_plain_local
from hyperade_drop.fs import Directory
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_protocol import (
    DEFAULT_MAX_JSON_BYTES, MAX_CONTEXT_REQ_BYTES, MAX_CONTEXT_TEXT_BYTES,
    decode_json, encode_json, validate_ext_id, validate_extension_manifest, validate_node_id,
)
from hyperade_protocol._extension_runtime import ExtensionContext, ExtensionRegistry, resolve_ext_dirs
from hyperade_protocol.extensions import extension_subpath, validate_config_value
from hyperade_state_store import tasks as task_store

from .assets import TEXT_TYPES, THEME_TYPES, _gzip_ok, safe_read
from .remote import reply
from .setup import merge_dirs

_ASSET_TYPES = {ext: TEXT_TYPES[ext] for ext in (".js", ".mjs", ".css", ".json")}
_ASSET_TYPES.update(THEME_TYPES)
_ASSET_TYPES[".woff2"] = "font/woff2"
_ASSET_LIMIT = 4 << 20
_TRACKER_LIMIT = 16 << 10
EXTENSION_DELETE = re.compile(r"/api/extensions/([a-z0-9][a-z0-9_-]{0,31})")
_SETTINGS = re.compile(EXTENSION_DELETE.pattern + r"/(config|toggle|scan)")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_EMPTY_SNAPSHOT = MappingProxyType({})
_INVALID_SNAPSHOT = MappingProxyType({})  # Unlike missing state, never grants implicit CLI consent.
_DISABLED_RECORD = MappingProxyType({"enabled": False, "trusted_sha256": ""})
_GENERATION = "_generation"  # Manifest field keys must start with a letter.
_ORIGINS = "_origins"
_UNBOUND = "_unbound_secrets"
_SECRET_METADATA = {_GENERATION, _ORIGINS, _UNBOUND}
_ADDRESS_KEYS = {"url", "uri", "endpoint", "host", "origin", "server", "address", "backend"}
_DENY_TREE_NAMES = frozenset({"notify.json", "ssh-nodes.json", "auth.json", ".git" + "config"})


def _check_tree_names(names, *, allow_hidden=False):
    for name in names:
        folded = name.casefold()
        if (not plain_segment(name) or sensitive_segment(name) or folded in _DENY_TREE_NAMES
                or folded.startswith(".env") or (not allow_hidden and folded.startswith("."))):
            raise ValueError("Unsafe extension tree")


def _tree_entries(root, *, include_cache=False):
    """Yield plain children in postorder. Never descend through a directory alias."""
    with Directory(root) as parent:
        with os.scandir(parent.scan_path) as entries:
            names = [entry.name for entry in entries]
        _check_tree_names(names)
        if len({os.path.normcase(name) for name in names}) != len(names):
            raise ValueError("Ambiguous extension path")
        for name in names:
            path = root / name
            if is_plain_local(path):
                if include_cache or name != "__pycache__":
                    yield from _tree_entries(path, include_cache=include_cache)
                    yield parent, name, True
            elif not is_plain_local(path, file=True) or parent.file_stat(name).st_nlink != 1:
                raise OSError("Unsafe extension tree")
            elif include_cache or not name.endswith(".pyc"):
                yield parent, name, False


def _directory_path(path):
    # Compare expanded Windows names only after the no-follow walk (including 8.3 aliases).
    with Directory(path) as directory:
        return directory.path


def _finalize_tree_hash(fingerprints) -> str:
    tree = sha256()
    for name, (size, digest) in sorted(fingerprints.items()):
        tree.update(name.encode() + b"\0" + str(size).encode("ascii") + b"\0" + digest)
    return tree.hexdigest()


def _tree_hash(root, fingerprints):
    _check_tree_names(root.parts[1:-1], allow_hidden=True)
    _check_tree_names((root.name,))
    root = _directory_path(root)
    _check_tree_names(root.parts[1:-1], allow_hidden=True)  # Recheck expanded Windows short names before scanning.
    _check_tree_names((root.name,))
    for parent, name, directory in _tree_entries(root):
        if directory:
            continue
        digest = sha256()
        with parent.open_read(name) as stream:
            before = os.fstat(stream.fileno())
            while block := stream.read(128 << 10):
                digest.update(block)
            if stream.tell() != before.st_size or _stamp(before) != _stamp(os.fstat(stream.fileno())):
                raise OSError("Extension file changed during hashing")
        relative = (parent.path / name).relative_to(root).as_posix()
        fingerprints[relative] = before.st_size, digest.digest()
    return _finalize_tree_hash(fingerprints)


def extension_tree_sha256(ext_dir: Path) -> str:
    return _tree_hash(Path(ext_dir).absolute(), {})


def _private_object(raw, *, limit=DEFAULT_MAX_JSON_BYTES):
    try:
        value = decode_json(raw, max_bytes=limit)
    except RecursionError:
        raise ValueError("Invalid private extension file") from None
    if not isinstance(value, dict):
        raise ValueError("Invalid private extension file")
    return value


def _read_private_object(path):
    try:
        path.lstat()  # Missing state need not have a private parent yet.
        raw = read_private(path, max_bytes=DEFAULT_MAX_JSON_BYTES)
    except FileNotFoundError:
        return {}
    return _private_object(raw)


def _private_bytes(value):
    raw = encode_json(value)
    if len(raw) > DEFAULT_MAX_JSON_BYTES:
        raise ValueError("Extension settings too large")
    return raw


def _legacy_pair(normal, secrets):
    return _GENERATION not in normal and _GENERATION not in secrets and _ORIGINS not in secrets


def _secrets_match(manifest, normal, secrets, origins):
    if _UNBOUND in normal or _legacy_pair(normal, secrets):
        # Legacy saves could write only secrets.json. Today's defaults are not evidence of the old target.
        if not secrets or (_UNBOUND not in normal and origins.keys() <= normal.keys()):
            return True
        logging.getLogger(__name__).warning("Unbound legacy secrets for %s; re-entry required", manifest.get("id"))
        return False
    generation = normal.get(_GENERATION)
    if not isinstance(generation, str) or not generation or generation != secrets.get(_GENERATION):
        logging.getLogger(__name__).warning("Config generation mismatch for %s; ignoring secrets", manifest.get("id"))
        return False
    if secrets.keys() - _SECRET_METADATA and secrets.get(_ORIGINS) != origins:
        logging.getLogger(__name__).warning("Service origin mismatch for %s; ignoring secrets", manifest.get("id"))
        return False
    return True


def _service_field(field, value):
    if field["type"] == "url":
        return True
    if field["type"] == "string":
        # Address syntax signals intent, not validity. Bind malformed and non-HTTP targets
        # by exact value, but not display labels, plain modes or URLs embedded in prose.
        return field["key"].rsplit("_", 1)[-1] in _ADDRESS_KEYS and any(
            isinstance(v, str) and re.match(r"(?:[a-z][a-z0-9+.-]*:(?!\s)|//)", v.strip(), re.I)
            for v in (value, field.get("default")))
    if field["type"] != "select":
        return False
    # A selector declares a service only if it offers a usable URL.
    options = [opt if isinstance(opt, str) else opt["value"] for opt in field.get("options", ())]
    return any(_service_url(v) is not None for v in (value, field.get("default"), *options))


def _service_url(value):
    if not isinstance(value, str):
        return None
    address = "http:" + value if value.startswith("//") else value
    try:
        validate_config_value({"type": "url"}, address)
    except ValueError:
        return None
    return urlsplit(address)


def _service_origin(value):
    url = _service_url(value)
    if url is None:
        # Mixed selectors and malformed endpoints have no reliable origin. Require exact equality.
        return ["opaque", sha256(encode_json(value)).hexdigest()]
    host = url.hostname
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        pass  # DNS name.
    if value.startswith("//"):
        return ["//", host, url.port]  # No implied scheme or default port.
    return [url.scheme, host, url.port or (443 if url.scheme == "https" else 80)]


def _service_origins(manifest, normal):
    # Bind by field, including defaults: swapping endpoints or upgrading a manifest can redirect a secret.
    origins = {}
    for field in manifest.get("config_schema", []):
        key = field["key"]
        value = normal.get(key, field.get("default"))
        if _service_field(field, value):
            origins[key] = _service_origin(value)
    return origins


def _config_revision(ext_id, manifest, normal, expected=None):
    # The normal document includes the paired generation, even for secret-only changes.
    # Include schema/defaults and legacy settings without reading or hashing credentials.
    snapshot = [ext_id, manifest.get("version"), manifest.get("config_schema", []), normal]
    revision = sha256(encode_json(snapshot)).hexdigest()
    if expected is not None and expected != revision:
        raise AdapterError(409, "config_changed", "Configuration changed. Reload and review before saving.")
    return revision


def _normal_patch(fields, previous, values, *, preflight=False):
    if not isinstance(values, dict) or values.keys() - fields.keys():
        raise ValueError("Unknown configuration key")
    normal, invalid = previous.copy(), {}
    for key, value in values.items():
        field = fields[key]
        if field["type"] == "secret":
            if preflight:
                raise ValueError("Preflight accepts only non-secret settings")
            continue
        try:
            normal[key] = validate_config_value(field, value)
        except ValueError:
            if not preflight or field["type"] != "url":
                raise
            invalid[key] = "invalid"
    return normal, invalid


def _remove_contents(root):
    for folder, name, directory in _tree_entries(root, include_cache=True):
        if directory:
            os.rmdir(folder.path / name if os.name == "nt" else name, dir_fd=folder.fd)
        else:
            with folder.open_read(name, delete=True) as stream:
                folder.delete_open(name, stream)


class _LockSlot:
    __slots__ = ("lock", "__weakref__")

    def __init__(self):
        self.lock = RLock()


_STATE_LOCKS_GUARD = Lock()
_STATE_LOCKS: weakref.WeakValueDictionary[str, _LockSlot] = weakref.WeakValueDictionary()
_STATE_LOCK_DEPTH = local()


def _ensure_lock_dir(path: Path) -> None:
    if is_plain_local(path):
        return
    if ".." in path.parts or not path.name:
        raise OSError("Unsafe extension state directory")
    cur, missing = path.absolute(), []
    while cur != cur.parent and not os.path.lexists(cur):
        missing.append(cur.name)
        cur = cur.parent
    if not is_plain_local(cur):
        raise OSError("Unsafe extension state directory")
    for name in reversed(missing):
        if not plain_segment(name):
            raise OSError("Unsafe extension state directory")
        with Directory(cur) as parent:
            child = parent.path / name
            try:
                child.mkdir(mode=0o700) if os.name == "nt" else os.mkdir(name, 0o700, dir_fd=parent.fd)
            except FileExistsError:
                pass
            with Directory(child) as verified:
                cur = verified.path


def _open_state_lock(parent: Directory, name: str) -> int:
    if os.name == "nt":
        import msvcrt
        from hyperade_loopback_auth import _windows as win
        with win._security() as security:
            handle = win._open(
                parent._entry(name),
                win._READ | win._WRITE,
                3,  # FILE_SHARE_READ | FILE_SHARE_WRITE (disallow rename/delete while open)
                4,  # OPEN_ALWAYS
                win._REPARSE,
                ctypes.byref(security),
            )
            try:
                win._inspect(handle)
                win._check_private(handle, security)
                return msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
            except BaseException:
                win._close(handle)
                raise
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent.fd)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077
                or not os.path.samestat(info, parent.file_stat(name))):
            raise PermissionError("Unsafe extension state lock file")
        parent.same_location()
        return fd
    except BaseException:
        os.close(fd)
        raise


def _acquire_fd_lock(fd: int, deadline: float) -> None:
    delay = 0.01
    retry = (errno.EACCES, errno.EDEADLK, errno.EAGAIN) if os.name == "nt" else (
        errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR
    )
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if exc.errno not in retry:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out acquiring extension state lock") from None
            time.sleep(min(delay, remaining))
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out acquiring extension state lock") from None
            delay = min(delay * 1.5, 0.05)


def _release_fd_lock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


class ExtensionStateStore:
    """Owner-only state. Never merge a secret into the public file, even after schema changes."""

    def __init__(self, data_dir):
        self.data = Path(data_dir).absolute()
        self.path = self.data / "extensions.state.json"
        self.lock_path = self.data / "extensions.state.lock"
        self.managed = self.data / "extensions"
        self._lock = RLock()

    @contextmanager
    def lock(self, timeout: float = 30.0):
        """Serialize extension state read-modify-write across threads and processes (re-entrant per thread)."""
        deadline = time.monotonic() + timeout
        _ensure_lock_dir(self.data)
        with Directory(self.data) as parent:
            key = os.path.normcase(str(parent.path / self.lock_path.name))
        with _STATE_LOCKS_GUARD:
            slot = _STATE_LOCKS.get(key)
            if slot is None:
                slot = _STATE_LOCKS[key] = _LockSlot()
        if not slot.lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError("Timed out acquiring extension state lock")
        try:
            held = getattr(_STATE_LOCK_DEPTH, "counts", None)
            if held is None:
                held = _STATE_LOCK_DEPTH.counts = {}
            if held.get(key, 0):
                held[key] += 1
                try:
                    yield
                finally:
                    held[key] -= 1
                    if not held[key]:
                        del held[key]
                return
            delay = 0.01
            while True:
                with Directory(self.data) as parent:
                    fd = _open_state_lock(parent, self.lock_path.name)
                    try:
                        _acquire_fd_lock(fd, deadline)
                        if os.name != "nt":
                            try:
                                info = os.fstat(fd)
                                cur = parent.file_stat(self.lock_path.name)
                                parent.same_location()
                            except OSError:
                                info = cur = None
                            if (info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                                    or not os.path.samestat(info, cur)):
                                _release_fd_lock(fd)
                                os.close(fd)
                                fd = -1
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    raise TimeoutError("Timed out acquiring extension state lock") from None
                                time.sleep(min(delay, remaining))
                                if time.monotonic() >= deadline:
                                    raise TimeoutError("Timed out acquiring extension state lock") from None
                                delay = min(delay * 1.5, 0.05)
                                continue
                    except BaseException:
                        if fd >= 0:
                            os.close(fd)
                        raise
                    held[key] = 1
                    try:
                        yield
                    finally:
                        del held[key]
                        _release_fd_lock(fd)
                        os.close(fd)
                    return
        finally:
            slot.lock.release()

    @staticmethod
    def _validate_state(state, *, isolate=False):
        for ext_id, entry in state.items():
            validate_ext_id(ext_id)
            if (not isinstance(entry, dict)
                    or not {"enabled", "trusted_sha256"} <= entry.keys()
                    or entry.keys() - {"enabled", "trusted_sha256", "warnings_accepted", "privileged_grants"}
                    or type(entry["enabled"]) is not bool
                    or not isinstance(entry["trusted_sha256"], str)
                    or not re.fullmatch(r"(?:[0-9a-f]{64})?", entry["trusted_sha256"])
                    or ("privileged_grants" in entry and (
                        not isinstance(entry["privileged_grants"], str)
                        or not _SHA256_RE.fullmatch(entry["privileged_grants"])))
                    or ("warnings_accepted" in entry and type(entry["warnings_accepted"]) is not bool)):
                if not isolate:
                    raise ValueError("Invalid extension state")
                # Never turn damaged consent into a missing (implicitly trusted) record.
                state[ext_id] = _DISABLED_RECORD

    def _read_raw_state(self, *, isolate=False):
        try:
            self.path.lstat()  # Missing state need not have a private parent yet.
            raw = read_private(self.path, max_bytes=DEFAULT_MAX_JSON_BYTES)
        except FileNotFoundError:
            return None, {}
        value = _private_object(raw)
        self._validate_state(value, isolate=isolate)
        return raw, value

    def load(self):
        return self._read_raw_state()[1]

    def read_snapshot(self):
        try:
            raw, state = self._read_raw_state(isolate=True)
        except ValueError:
            logging.getLogger(__name__).warning("Invalid extensions.state.json; all extensions disabled until repaired")
            return _INVALID_SNAPSHOT, self.fingerprint()
        if any(v is _DISABLED_RECORD for v in state.values()):
            logging.getLogger(__name__).warning("Invalid extensions.state.json entries; implicit consent disabled")
        frozen = MappingProxyType({k: _DISABLED_RECORD if v is _DISABLED_RECORD else MappingProxyType(v)
                                   for k, v in state.items()})
        return frozen, ("missing" if raw is None else sha256(raw).hexdigest())

    def fingerprint(self):
        try:
            self.path.lstat()
            try:
                raw = read_private(self.path, max_bytes=DEFAULT_MAX_JSON_BYTES)
            except ValueError:
                # An oversized state still needs a stable drift check for the disabled snapshot.
                info = self.path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or getattr(info, "st_file_attributes", 0) & 0x400):
                    raise PermissionError("Unsafe extension state file") from None
                return f"invalid:{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
        except FileNotFoundError:
            return "missing"
        return sha256(raw).hexdigest()

    def toggle(self, ext_id, path, body):
        if (not isinstance(body, dict)
                or body.keys() - {"enabled", "confirm_trust_sha256", "accept_warnings"}
                or type(body.get("enabled")) is not bool
                or ("accept_warnings" in body and type(body["accept_warnings"]) is not bool)):
            raise ValueError("Invalid extension toggle")
        supplied = "confirm_trust_sha256" in body
        confirmation = body.get("confirm_trust_sha256")
        if confirmation is not None and (not isinstance(confirmation, str)
                                         or not re.fullmatch(r"[0-9a-f]{64}", confirmation)):
            raise ValueError("Invalid extension hash")
        accept_warnings = body.get("accept_warnings", False)
        with self.lock():
            state = self.load()
            previous = state.get(validate_ext_id(ext_id), {})
            trusted = previous.get("trusted_sha256", "")
            prev_warnings_accepted = bool(previous.get("warnings_accepted", False))
            warnings_accepted = prev_warnings_accepted
            if body["enabled"]:
                report = _scan_dir_report_locked(path, ext_id)
                if report is None:
                    raise TrustRequired("", previous.get("enabled", False))
                current = report["sha256"]
                drifted = previous.get("enabled", False) and current != trusted
                if not report["ok"]:
                    raise ExtensionScanFailed(report["findings"], refresh=drifted)
                expected = confirmation if supplied else trusted
                if expected is None or not hmac.compare_digest(expected, current):
                    raise TrustRequired(current, drifted)
                verdict, _, warnings_accepted = evaluate_extension_policy(
                    ext_id, path, previous, accept_warnings=accept_warnings, expected_sha=current, report=report,
                )
                if verdict == "warnings_required":
                    raise WarningsConfirmationRequired(current, report["findings"], refresh=drifted)
                if verdict == "scan_failed":
                    raise ExtensionScanFailed(report["findings"], refresh=drifted)
                if verdict != "ok":
                    raise TrustRequired("", drifted)
                trusted = current
            elif supplied:
                try:
                    current = extension_tree_sha256(path)
                except (OSError, ValueError):
                    current = ""
                if not current or confirmation is None or not hmac.compare_digest(confirmation, current):
                    raise TrustRequired(current, previous.get("enabled", False) and current != trusted)
            state[ext_id] = {
                "enabled": body["enabled"],
                "trusted_sha256": trusted,
                "warnings_accepted": warnings_accepted,
            }
            # state[ext_id]["privileged_grants"] is a separate owner-pinned
            # directory SHA-256. A toggle cannot create it or move it to new bytes.
            if previous.get("privileged_grants") == trusted == previous.get("trusted_sha256"):
                state[ext_id]["privileged_grants"] = trusted
            write_private(self.path, _private_bytes(state))

    def delete_extension(self, ext_id, *, reload=None):
        from hyperade_ops_dx.ext_cli import ExtCliError, _reject_protected_dir

        ext_id = validate_ext_id(ext_id)
        root = self.managed / ext_id
        try:
            _reject_protected_dir(self.data)
            _reject_protected_dir(self.managed)
            _reject_protected_dir(root, reject_containing=True)
        except ExtCliError as exc:
            raise AdapterError(403, "forbidden", exc.message) from None
        revoked = False
        try:
            with self.lock(), Directory(self.managed) as parent:
                with Directory(root) as child:
                    _reject_protected_dir(parent.path)
                    _reject_protected_dir(child.path, reject_containing=True)
                    manifest = validate_extension_manifest(decode_json(_read(root / "extension.json", 64 << 10)))
                    if child.path != parent.path / ext_id or manifest["id"] != ext_id:
                        raise ValueError("Not a managed extension")
                    # Preflight the entire tree (including caches) before removing any entry.
                    for _ in _tree_entries(root, include_cache=True):
                        pass
                    state = self.load()
                    # Reinstalling, or finding an external namesake, must not inherit consent.
                    state[ext_id] = {"enabled": False, "trusted_sha256": "", "warnings_accepted": False}
                    write_private(self.path, _private_bytes(state))
                    revoked = True
                    child.same_location()
                    _remove_contents(root)
                os.rmdir(root if os.name == "nt" else ext_id, dir_fd=parent.fd)
        except ExtCliError as exc:
            raise AdapterError(403, "forbidden", exc.message) from None
        except (OSError, ValueError):
            raise AdapterError(403, "forbidden", "Only plain managed extensions can be removed") from None
        finally:
            if revoked and reload is not None:
                reload()

    def _config_paths(self, ext_id):
        root = self.data / "ext-data" / validate_ext_id(ext_id)
        return root / "config.json", root / "secrets.json"

    @staticmethod
    def _merged(manifest, normal, secrets):
        if not _secrets_match(manifest, normal, secrets, _service_origins(manifest, normal)):
            secrets = {}
        values = {}
        for field in manifest.get("config_schema", []):
            key = field["key"]
            source = secrets if field["type"] == "secret" else normal
            if key in source:
                try:
                    values[key] = validate_config_value(field, source[key])
                except ValueError:
                    if manifest.get("id") != "model-gateway" or key != "timeout_s" or "default" not in field:
                        raise
                    values[key] = field["default"]
            elif "default" in field:
                values[key] = field["default"]
        return values

    def get_config(self, ext_id, manifest):
        with self._lock:
            return self._merged(manifest, *map(_read_private_object, self._config_paths(ext_id)))

    def public_config(self, ext_id, manifest):
        with self._lock:
            normal, secrets = map(_read_private_object, self._config_paths(ext_id))
            values = self._merged(manifest, normal, secrets)
        schema = deepcopy(manifest.get("config_schema", []))
        for field in schema:
            if field["type"] == "secret":
                key = field["key"]
                values[key] = {"configured": bool(values.get(key))}
        return {"values": values, "schema": schema, "revision": _config_revision(ext_id, manifest, normal)}

    def preflight_config(self, ext_id, manifest, values, *, revision=None):
        """Compare the actual save overlay without reading secrets or returning service addresses."""
        fields = {f["key"]: f for f in manifest.get("config_schema", [])}
        with self._lock:
            previous = _read_private_object(self._config_paths(ext_id)[0])
        if revision is not None:
            _config_revision(ext_id, manifest, previous, revision)
        normal, invalid = _normal_patch(fields, previous, values, preflight=True)
        origins = _service_origins(manifest, normal)
        result = {"origin_changed": not invalid and origins != _service_origins(manifest, previous),
                  "origin_status": {key: origin[0] for key, origin in origins.items()} | invalid}
        if revision is not None:
            result["revision"] = revision
        return result

    def save_config(self, ext_id, manifest, values, *, revision=None):
        fields = {f["key"]: f for f in manifest.get("config_schema", [])}
        with self.lock(), self._lock:
            config_path, secret_path = self._config_paths(ext_id)
            old_normal = _read_private_object(config_path)
            if revision is not None:
                _config_revision(ext_id, manifest, old_normal, revision)
            old_secrets = _read_private_object(secret_path)
            normal, _ = _normal_patch(fields, old_normal, values)
            previous_origins = _service_origins(manifest, old_normal)
            matched = _secrets_match(manifest, old_normal, old_secrets, previous_origins)
            # Discard stale credentials before applying explicit replacements, in either key order.
            origins = _service_origins(manifest, normal)
            secrets = old_secrets.copy() if matched and previous_origins == origins else {}
            legacy_unbound = not matched and (_UNBOUND in old_normal or _legacy_pair(old_normal, old_secrets))
            isolated = old_secrets if legacy_unbound else old_secrets.get(_UNBOUND, {})
            if not isinstance(isolated, dict):
                raise ValueError("Invalid private extension file")
            unbound = {key: value for key, value in isolated.items() if key not in _SECRET_METADATA}
            secrets.pop(_UNBOUND, None)
            for key, value in values.items():
                field = fields[key]
                if field["type"] != "secret" or value == "":
                    continue
                unbound.pop(key, None)
                if value is None:
                    secrets.pop(key, None)
                else:
                    secrets[key] = validate_config_value(field, value)
            if legacy_unbound and unbound and not secrets:
                # Keep untouched credentials isolated even if the URL was pinned in this save.
                normal[_UNBOUND] = True
                if unbound == old_secrets:
                    self._merged(manifest, normal, {})
                    write_private(config_path, _private_bytes(normal))
                    return self.public_config(ext_id, manifest)
                secrets = unbound
            else:
                normal.pop(_UNBOUND, None)
                if unbound:
                    # Never put unreplaced legacy keys beside newly bound credentials.
                    secrets[_UNBOUND] = unbound
                if secrets.keys() - _SECRET_METADATA:
                    secrets[_ORIGINS] = origins
                else:
                    secrets.pop(_ORIGINS, None)
                if matched and _GENERATION in old_normal and normal == old_normal and secrets == old_secrets:
                    return self.public_config(ext_id, manifest)
            # Validate both documents before either atomic replacement.
            normal[_GENERATION] = secrets[_GENERATION] = token_hex(16)
            self._merged(manifest, normal, secrets)
            config_raw, secret_raw = _private_bytes(normal), _private_bytes(secrets)
            previous = _private_bytes(old_normal)
            write_private(config_path, config_raw)
            try:
                write_private(secret_path, secret_raw)
            except (OSError, ValueError):
                write_private(config_path, previous)
                raise
            return self.public_config(ext_id, manifest)


class TrustRequired(AdapterError):
    def __init__(self, current, refresh):
        super().__init__(409, "trust_confirmation_required", "Confirm the current extension hash")
        self.sha256, self.refresh = current, refresh


class WarningsConfirmationRequired(AdapterError):
    def __init__(self, current, findings, *, refresh=False):
        super().__init__(409, "warnings_confirmation_required", "Confirm static scan warnings before enabling")
        self.sha256, self.findings, self.refresh = current, list(findings), refresh


class ExtensionScanFailed(AdapterError):
    def __init__(self, findings, *, refresh=False):
        super().__init__(403, "extension_scan_failed", "Extension failed static security scan")
        self.findings, self.refresh = list(findings), refresh


def _normalized_ext_dir(path: Path) -> str:
    resolved = _directory_path(path) if is_plain_local(path) else Path(os.path.realpath(path))
    return os.path.normcase(os.path.normpath(str(resolved)))


def trust_check(ext_id, path, manifest, state_store, *, explicit=False, fingerprints=None, state_snapshot=None):
    """An unrecorded CLI opt-in is not a persisted grant. Managed paths always need a pin."""
    if validate_ext_id(ext_id) != manifest["id"]:
        raise ValueError("Mismatched extension ID")
    state = state_store.load() if state_snapshot is None else state_snapshot
    record = state.get(ext_id)
    root = state_store.managed
    if is_plain_local(root):
        root, path = _directory_path(root), _directory_path(path)
    managed = path.is_relative_to(root)
    if managed and path != root / ext_id:
        raise ValueError("Expected a managed extension in its own ID directory")
    try:
        current = _tree_hash(path, fingerprints if fingerprints is not None else {})
    except (ValueError, OSError):
        current = ""
    # Implicit CLI loading requires a valid non-empty directory SHA-256.
    implicit = not managed and record is None and explicit and bool(current)
    pinned = record["trusted_sha256"] if record else ""
    trusted = bool(current and current == pinned)
    enabled = record["enabled"] if record else implicit
    allowed = implicit or (enabled and trusted)
    meta = dict(enabled=enabled, trusted=trusted, managed=managed, sha256=current, needs_trust_confirmation=not trusted)
    if not allowed:
        unhashable_implicit = not managed and record is None and explicit and not current
        meta["status"] = "untrusted" if (pinned and not trusted) or unhashable_implicit else "disabled"
    return allowed, meta


def _read(path, limit):
    if not is_plain_local(path, file=True):
        raise OSError("Unsafe extension file")
    return safe_read(path, limit)


def _asset(root, relative, read=_read):
    parts = extension_subpath(relative).split("/")
    if (len(parts) < 2 or parts[0] != "ui" or any(
            p.startswith(".") or not plain_segment(p) or sensitive_segment(p) for p in parts)):
        raise ValueError("Unsafe extension asset")
    file = root.joinpath(*parts)
    mime = _ASSET_TYPES.get(file.suffix.lower())
    if mime is None:
        raise ValueError("Unsupported extension asset")
    return mime, read(file, _ASSET_LIMIT)


def _ui(root, manifest, read=_read):
    ui = dict(manifest["ui"])
    for key in ("entry", "style"):
        if key in ui:
            _asset(root, ui[key], read)
            ui[key] = f"/api/ext-assets/{manifest['id']}/{quote(ui[key], safe='/')}"
    return ui


def node_extension_headers(headers):
    """Pass application headers, not browser credentials or transport framing."""
    return {key: val for key, val in headers.items()
            if key.lower() in ("accept", "content-type")
            or (key.lower().startswith("x-") and not key.lower().startswith("x-hyperade-"))}


def _valid_context_request(body):
    try:
        value = decode_json(body, max_bytes=MAX_CONTEXT_REQ_BYTES)
    except (TypeError, ValueError):
        return False
    if not isinstance(value, dict):
        return False
    count = value.pop("max_items", 1)
    return (type(count) is int and 1 <= count <= 100
            and {"query"} <= value.keys() <= {"query", "workspace_id"}
            and all(isinstance(text, str) and text.strip() for text in value.values()))


def validate_context_response(status, headers, body) -> tuple[int, dict, bytes]:
    """Budget decoded UTF-8 text, not JSON delimiters or escape sequences."""
    try:
        value = decode_json(body)
        if (not 200 <= status < 300 or not isinstance(value, dict) or value.keys() != {"items"}
                or not isinstance(value["items"], list)):
            raise ValueError
        raw_bytes = clean_bytes = 0
        for item in value["items"]:
            if not isinstance(item, dict) or item.keys() != {"title", "source", "snippet"}:
                raise ValueError
            for key, text in item.items():
                if not isinstance(text, str):
                    raise ValueError
                raw_bytes += len(text.encode())
                if raw_bytes > MAX_CONTEXT_TEXT_BYTES:
                    raise ValueError
                item[key] = redact(text)
                clean_bytes += len(item[key].encode())
                if clean_bytes > MAX_CONTEXT_TEXT_BYTES:
                    raise ValueError
        # Only the validated JSON projection crosses the provider boundary.
        return reply(value, status)
    except (TypeError, ValueError):
        return reply({"error": "invalid_context_response"}, 502)


class _LoadPolicy:
    """One discovery pass shared by the two registries, never exposed as listing data."""

    def __init__(self, store, cli, gui, *, snapshot=None, implicit_digests=None, implicit_sealed=False):
        self.store = store
        self.catalog = {}
        self._cli = {Path(p).absolute() for p in cli}
        self._check = checked_setup_extensions(set(gui) - set(cli))
        self._manifests, self._pins, self._scan_cache = {}, {}, {}
        self.granted_capabilities: dict[str, tuple[str, ...]] = {}
        self._snapshot = snapshot
        self._implicit_ok = snapshot is not _INVALID_SNAPSHOT and not any(
            entry is _DISABLED_RECORD for entry in (snapshot or {}).values())
        self._implicit_digests: dict[tuple[str, str], str] = dict(implicit_digests) if implicit_digests else {}
        self._implicit_sealed = bool(implicit_sealed)

    def seal_implicit(self):
        self._implicit_sealed = True

    def checked(self, root, read):
        local, read = self._check(root, read)
        # Bind consent to the discovery pass, not to a module's parent directory.
        explicit = Path(root).absolute() in self._cli

        def verified(file, limit):
            raw = read(file, limit)
            if file.name == "extension.json":
                self._manifests[file.parent] = explicit, (len(raw), sha256(raw).digest())
            # Bind executed bytes and subsequent UI reads to the approved tree,
            # even if a file is replaced after the decision but before the read.
            for parent in file.parents:
                pins = self._pins.get(os.path.normcase(parent))
                if pins is not None:
                    key = os.path.normcase(file.relative_to(parent))
                    if pins.get(key) != (len(raw), sha256(raw).digest()):
                        raise OSError("Extension changed after confirmation")
                    break
            return raw
        return local, verified

    def should_load(self, ext_id, path, manifest):
        if ext_id in self.catalog and self.catalog[ext_id][0] != path:
            return False, {"status": "error", "error": "duplicate_id"}
        explicit, fingerprint = self._manifests[path]
        # An ACL-checked GUI directory with a declaration only has no executable surface.
        declaration_only = not ({"backend", "ui"} & manifest.keys())
        fingerprints = {}
        snapshot = self._snapshot
        record = snapshot.get(ext_id) if snapshot is not None else None
        allow_implicit = self._implicit_ok and (explicit or declaration_only)
        allowed, meta = trust_check(
            ext_id, path, manifest, self.store,
            explicit=allow_implicit,
            fingerprints=fingerprints,
            state_snapshot=snapshot,
        )
        norm_key = (ext_id, _normalized_ext_dir(path))
        if record is not None:
            self._implicit_digests.pop(norm_key, None)
            if allowed:
                current = meta["sha256"]
                cache_key = (ext_id, current)
                cached = self._scan_cache.get(cache_key)
                if cached is None:
                    verdict, report, _ = evaluate_extension_policy(
                        ext_id, path, record, accept_warnings=False, expected_sha=current,
                    )
                    cached = (verdict, report)
                    self._scan_cache[cache_key] = cached
                else:
                    verdict, report = cached
                if verdict != "ok":
                    allowed = False
                    meta["trusted"] = False
                    meta["needs_trust_confirmation"] = True
                    meta["status"] = "untrusted"
                    if verdict == "scan_failed":
                        meta["error"] = "extension_scan_failed"
                        if report is not None:
                            meta["findings"] = report["findings"]
                    elif verdict == "warnings_required":
                        meta["needs_warning_confirmation"] = True
                        if report is not None:
                            meta["findings"] = report["findings"]
        elif allow_implicit and not declaration_only and not meta["managed"]:
            current = meta["sha256"]
            recorded = self._implicit_digests.get(norm_key)
            if not current:
                allowed = False
                meta["enabled"] = False
                meta["status"] = "untrusted"
            elif not self._implicit_sealed:
                if recorded is not None:
                    if not hmac.compare_digest(recorded, current):
                        allowed = False
                        meta["enabled"] = False
                        meta["status"] = "untrusted"
                else:
                    self._implicit_digests[norm_key] = current
            elif not (recorded is not None and hmac.compare_digest(recorded, current)):
                allowed = False
                meta["enabled"] = False
                meta["status"] = "untrusted" if recorded is not None else "disabled"
        if allowed and (meta["trusted"] or (explicit and not declaration_only and not meta["managed"] and meta["sha256"])):
            if fingerprint != fingerprints.get("extension.json"):
                raise OSError("Manifest changed during discovery")
            self._pins[os.path.normcase(path)] = {os.path.normcase(k): v for k, v in fingerprints.items()}
            self._bind_capabilities(ext_id, manifest, meta["sha256"], record)
        self.catalog[ext_id] = path, manifest
        return allowed, meta

    def _bind_capabilities(self, ext_id, manifest, digest, record):
        # Same verified tree as the executable pins, never the ordinary trust
        # confirmation. Keep the verdict on the host, not on the plugin context.
        self.granted_capabilities.pop(ext_id, None)
        if ext_id in _HUB_GRANTS:
            self.granted_capabilities[ext_id] = ()
        note = manifest.get("permissions_note", "")
        approved = record.get("privileged_grants") if record else None
        for owner, grants in _HUB_GRANTS.items():
            if note.startswith("[" + " ".join(grants) + "] "):
                authorized = (ext_id == owner and manifest["target"] == "hub" and digest
                              and (digest in _OFFICIAL_DIR_SHA256[owner] or digest == approved))
                self.granted_capabilities[ext_id] = grants if authorized else ()
                break

    def lookup(self, ext_id):
        try:
            return self.catalog[validate_ext_id(ext_id)]
        except KeyError:
            raise AdapterError(404, "not_found", "Unknown extension") from None

    def config(self, ext_id, values):
        _, manifest = self.lookup(ext_id)
        if values is None:
            return self.store.public_config(ext_id, manifest)
        # Leading underscores are forbidden in manifest keys, so existing flat patches stay unambiguous.
        revision = None
        if isinstance(values, dict) and "_revision" in values:
            values = values.copy()
            revision = values.pop("_revision")
            if not isinstance(revision, str) or not _SHA256_RE.fullmatch(revision):
                raise ValueError("Invalid config revision")
        if isinstance(values, dict) and values.keys() == {"_preflight"}:
            return self.store.preflight_config(ext_id, manifest, values["_preflight"], revision=revision)
        return self.store.save_config(ext_id, manifest, values, revision=revision)

    def toggle(self, ext_id, payload, reload):
        path, _ = self.lookup(ext_id)
        try:
            self.store.toggle(ext_id, path, payload)
        except (TrustRequired, WarningsConfirmationRequired, ExtensionScanFailed) as exc:
            # If a live pin drifted, revoke both old routes even on a stale confirmation.
            if exc.refresh:
                reload()
            raise
        self._implicit_digests = {k: v for k, v in self._implicit_digests.items() if k[0] != ext_id}
        reload()

    def delete(self, ext_id, reload):
        path, _ = self.lookup(ext_id)
        if path != self.store.managed / ext_id:
            raise AdapterError(403, "forbidden", "Cannot remove external extensions")
        self.store.delete_extension(ext_id, reload=reload)


# Raw extension_tree_sha256 pins, not registry.json's compressed archive hashes.
# Per module: source tree, then extracted release tree with LICENSE. Review both at release.
_OFFICIAL_DIR_SHA256 = MappingProxyType({
    "quota-panel": frozenset({
        "9400cc66423115981e2223e354a1879e212ce4553576a7c38f2db1172407b784",
        "a042f8aaade565e7da7c5b4a78ce3c4a65ca8b2d20d04f9d2a75eed81af26e7f",
    }),
    "bot-bridge": frozenset({
        "5b56c05e16a7893256c9720549164362c27d4841b41472a39e1c9a9444d2153d",
        "97e5a4e5b66c7f754f44a27f72ed8cd9f4771a9ab09e1e329c7cc2cc394e80c8",
    }),
})
_HUB_GRANTS = {
    "quota-panel": ("usage.read",),
    "bot-bridge": ("status.read", "inbox.read", "inbox.resolve", "webhook.inbound"),
}


class HubExtensionContext(ExtensionContext):
    def __init__(self, ext_id, ext_dir, data_dir, hub, policy):
        super().__init__(ext_id, ext_dir, data_dir)
        self._hub = hub
        self._store, self._manifest = policy.store, policy.lookup(ext_id)[1]

    def _require(self, grant):
        self._hub.require_live_extensions()
        registry = self._hub.extensions
        if (registry._contexts.get(self.ext_id) is not self
                or grant not in registry.policy.granted_capabilities.get(self.ext_id, ())):
            raise PermissionError("Extension capability unavailable")

    def usage_turns(self):
        """Latest confirmed task outcomes plus retained earlier rounds, never lifetime counts or prompts."""
        self._require("usage.read")
        since = time.time() - 7 * 86400
        with self._hub.store.transaction() as db:
            turns = [dict(row) for row in db.execute(
                """SELECT node_id, adapter_id, finished_at, duration_ms, state FROM tasks
                   WHERE revoked=0 AND terminal_inferred=0 AND finished_at>=? AND state IN ('DONE','ABORTED')""",
                (since,))]
            # task_runs is overwritten on each new turn. The receipt cursor
            # separates earlier lifecycle events from the latest projection.
            history = db.execute(
                """SELECT t.id, e.node_id, e.adapter_id, e.type, e.ts, e.payload_json
                   FROM events e JOIN tasks t USING(node_id,adapter_id,thread_id,node_generation)
                   JOIN task_runs r ON r.task_id=t.id
                   WHERE t.revoked=0 AND t.turn_count>1 AND e.seq<=r.started_seq AND e.ts>=?
                   AND e.type IN ('turn.started','turn.completed','turn.failed','turn.stopped')
                   ORDER BY e.seq""", (since,))
            starts = {}
            for task, node, adapter, kind, ts, raw in history:
                payload = json.loads(raw).get("payload") or {}
                turn_id = payload.get("turn_id") or payload.get("turnId")
                if not isinstance(turn_id, str) or not turn_id:
                    continue  # Do not guess which start an anonymous terminal belongs to.
                key = task, turn_id
                if kind == "turn.started":
                    starts[key] = ts
                elif (start := starts.pop(key, None)) is not None:
                    failed = payload.get("status") in ("failed", "cancelled", "canceled", "interrupted", "aborted", "stopped")
                    turns.append(dict(node_id=node, adapter_id=adapter, finished_at=ts,
                                      duration_ms=round((ts - start) * 1000) if ts >= start else None,
                                      state="DONE" if kind == "turn.completed" and not failed else "ABORTED"))
        return turns

    def status_counts(self, *, limit: int = 200):
        """Count recent, visible tasks; node counts still cover the entire mesh."""
        self._require("status.read")
        with task_store.recent_window(limit) as bounded:
            try:
                result = self._hub.list_tasks({"limit": str(bounded)})
            except (ValueError, AdapterError) as exc:
                # Older Hubs reject unknown filters. Keep their visibility checks
                # and the same SQL cap, rather than reading the store directly.
                if isinstance(exc, AdapterError) and exc.status != 400:
                    raise
                result = self._hub.list_tasks({})
        tasks = result["tasks"][:bounded]
        nodes = self._hub.state()["nodes"]
        return {"tasks": len(tasks), "running": sum(t["state"] == "RUNNING" for t in tasks),
                "nodes": len(nodes), "online": sum(n.get("online") is True for n in nodes)}

    def list_inbox(self):
        self._require("inbox.read")
        result = self._hub.list_inbox({"status": "pending", "limit": "20"})
        return {"pending_count": result["pending_count"], "items": [
            {"filtered": True} if row["filtered"] else
            {key: row[key] for key in ("id", "source", "kind")} for row in result["items"]]}

    def resolve_decision(self, item_id, decision, *, reason=""):
        self._require("inbox.resolve")
        if decision not in ("accept", "decline") or (decision == "accept" and reason):
            raise ValueError("Only one-shot decisions are permitted")
        # Never claim an approval for which the only offered grant is persistent.
        # Filtered and already-claimed rows go straight to the authoritative resolver.
        if decision == "accept":
            with self._hub.store.transaction() as db:
                row = db.execute("SELECT options_json FROM decision_items WHERE id=? AND status='pending' AND filtered=0",
                                 (item_id,)).fetchone()
            if row:
                kinds = [o.get("kind") for o in json.loads(row[0]) if isinstance(o, dict)]
                if "allow_once" not in kinds and any(k in ("allow_always", "allow_forever", "always") for k in kinds):
                    return 403, {"error": "permanent_approval_forbidden"}
        status, _, raw = self._hub.resolve_decision(item_id, decision, reason=reason)
        data = decode_json(raw)
        if status != 200:
            return status, {"error": data["error"] if data.get("error") in (
                "not_found", "filtered_decision_blocked", "permanent_approval_forbidden", "needs_reconcile",
                "approval_in_progress",
            ) else "decision_failed"}
        return status, {k: data[k] for k in ("ok", "status", "already_settled")}

    def get_config(self) -> dict:
        return self._store.get_config(self._manifest["id"], self._manifest)

    _OWNED_PRIVATE_FILES = frozenset({("model-gateway", "channels.json")})

    def _private_file(self, name: str, *, create: bool):
        lowered = name.casefold() if isinstance(name, str) else ""
        owned = (self._manifest["id"], lowered) in self._OWNED_PRIVATE_FILES
        if not plain_segment(name) or (sensitive_segment(name) and not owned) or lowered == "config.json":
            raise ValueError("Invalid private storage filename")
        root = self._store._config_paths(self._manifest["id"])[0].parent / "data"
        if create:
            _ensure_lock_dir(root.parent.parent)
            with private_directory(root.parent, create=True):
                pass
        return root, root / name

    def read_private(self, name: str, *, max_bytes: int = DEFAULT_MAX_JSON_BYTES) -> bytes:
        if type(max_bytes) is not int or max_bytes < 0:
            raise ValueError("Invalid private file size limit")
        root, path = self._private_file(name, create=False)
        with private_directory(root, create=False):
            return read_private(path, max_bytes=min(max_bytes, DEFAULT_MAX_JSON_BYTES))

    def write_private(self, name: str, data: bytes) -> None:
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("Expected bytes")
        if len(data) > DEFAULT_MAX_JSON_BYTES:
            raise ValueError("Private file exceeds size limit")
        root, path = self._private_file(name, create=True)
        with private_directory(root, create=True):
            write_private(path, bytes(data))

    def request_node_ext(self, node_id, ext_id, method, subpath, body=None, headers=None):
        node_id, ext_id = validate_node_id(node_id), validate_ext_id(ext_id)
        path = quote(extension_subpath(subpath), safe="/")
        if method not in ("GET", "POST") or (method == "GET" and body is not None):
            raise ValueError("Invalid node extension request")
        headers = node_extension_headers(headers or {})
        if isinstance(body, (dict, list)):
            body = encode_json(body)
            if not any(key.lower() == "content-type" for key in headers):
                headers["Content-Type"] = "application/json"
        if body is not None and not isinstance(body, bytes):
            raise ValueError("Invalid node extension body")
        if body and len(body) > DEFAULT_MAX_JSON_BYTES:
            raise DropError(413, "Body exceeds size limit")
        scope = self._hub.write_scope(allow_demo=False) if method == "POST" else nullcontext()
        with scope:
            node, target = self._hub.route_node(method, f"/api/nodes/{node_id}/ext/{ext_id}/{path}", "")
            return reply({"error": "not_found"}, 404) if node is None else node.request(method, target, headers, body)


def _migrate_legacy_private(legacy_dir: Path, private_dir: Path, filename: str) -> None:
    if legacy_dir == private_dir:
        return
    dest = private_dir / filename
    try:
        dest.lstat()
        return
    except FileNotFoundError:
        pass
    legacy = legacy_dir / filename
    try:
        legacy.lstat()
    except FileNotFoundError:
        return
    try:
        with private_directory(legacy_dir, create=False):
            raw = read_private(legacy, max_bytes=_TRACKER_LIMIT)
        _private_object(raw, limit=_TRACKER_LIMIT)
        write_private(dest, raw)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Legacy {filename} requires manual migration to private storage") from exc


class HubExtensions(ExtensionRegistry):
    def __init__(self, hub, paths, *, policy):
        super().__init__()
        self.policy = policy
        self._ui_reads = {}

        def context(ext_id, root, data_dir):
            ctx = HubExtensionContext(ext_id, root, data_dir, hub, policy)
            if policy.granted_capabilities.get(ext_id) or ext_id == "issue-tracker":
                # List-valued settings cannot use v1's scalar config_schema.
                private = policy.store._config_paths(ext_id)[0].parent
                _ensure_lock_dir(private.parent)
                with private_directory(private, create=True):
                    if ext_id == "issue-tracker" and data_dir is not None:
                        _migrate_legacy_private(Path(data_dir), private, "tracker.json")
                    ctx.data_dir = private
            return ctx

        for path in paths:
            local, read = policy.checked(path, _read)
            self.load((path,), "hub", hub.data, is_plain_local=local, directory=Directory, read=read,
                      context=context, should_load=policy.should_load,
                      ui=lambda root, manifest: _ui(root, manifest, read))
            for eid in self._contexts.keys() - self._ui_reads.keys():
                self._ui_reads[eid] = read
        self._ui_roots = {row["id"]: self._contexts[row["id"]].ext_dir
                          for row in self._rows if row["status"] == "active" and "ui" in row}
        self._providers = {row["id"]: row["context_provider"]["endpoint"] for row in self._rows
                           if row["status"] == "active" and "context_provider" in row}

    def _context_route(self, ext_id, relative):
        return ext_id in self._providers and relative in ("context", self._providers[ext_id])

    def accepts_bot_inbound(self):
        ctx = self._contexts.get("bot-bridge")
        return (ctx is not None and "webhook.inbound" in self.policy.granted_capabilities.get("bot-bridge", ())
                and ("POST", "inbound") in ctx._routes)

    def request_limit(self, ext_id, relative):
        if (ext_id, relative) == ("bot-bridge", "inbound"):
            return 32 << 10
        return MAX_CONTEXT_REQ_BYTES if self._context_route(ext_id, relative) else DEFAULT_MAX_JSON_BYTES

    def dispatch(self, ext_id, method, subpath, query, headers, body, *, direct_loopback_owner=False):
        # An ungranted privileged declaration must not reach a handler, even
        # with a Hub cookie. Ordinary modules have no entry in this map.
        if self.policy.granted_capabilities.get(ext_id) == ():
            return reply({"error": "forbidden"}, 403)
        if (ext_id, method, subpath) == ("bot-bridge", "POST", "inbound"):
            direct_loopback_owner = False
            if not self.accepts_bot_inbound():
                return reply({"error": "forbidden"}, 403)
            # Reject duplicates before ExtensionHeaders folds them; forward no Hub credentials.
            signed = {}
            for name, value in (headers or {}).items():
                name = name.lower()
                if name in ("x-telegram-bot-api-secret-token", "x-lark-request-timestamp",
                            "x-lark-request-nonce", "x-lark-signature"):
                    if name in signed:
                        return reply({"error": "forbidden"}, 403)
                    signed[name] = value
            headers = signed
        provider = method == "POST" and self._context_route(ext_id, subpath)
        if provider and body and len(body) > MAX_CONTEXT_REQ_BYTES:
            return reply({"error": "payload_too_large"}, 413)
        if provider and not _valid_context_request(body):
            return reply({"error": "invalid_request"}, 400)
        result = super().dispatch(ext_id, method, subpath, query, headers, body,
                                  direct_loopback_owner=direct_loopback_owner is True)
        return validate_context_response(*result) if provider else result

    def close(self):
        self._ui_roots.clear()
        super().close()

    def asset(self, ext_id, relative, accept_encoding=""):
        root = self._ui_roots.get(validate_ext_id(ext_id))
        if root is not None:
            try:
                mime, data = _asset(root, relative, self._ui_reads[ext_id])
            except (ValueError, OSError):
                pass
            else:
                headers = {"Content-Type": mime, "X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"}
                if mime == "image/svg+xml":
                    headers["Content-Security-Policy"] = SVG_CSP
                if Path(relative).suffix.lower() in TEXT_TYPES:
                    headers["Vary"] = "Accept-Encoding"
                    if _gzip_ok(accept_encoding):
                        data = gzip.compress(data, compresslevel=6, mtime=0)
                        headers["Content-Encoding"] = "gzip"
                return 200, headers, data
        return reply({"error": "not_found"}, 404)


def _collection_paths(store, cli, gui):
    paths = tuple(map(Path, merge_dirs(cli, gui)))
    if not is_plain_local(store.managed):
        return paths
    # A managed module explicitly named on the command line is discovered once,
    # under the managed collection rather than as a second, implicit opt-in.
    managed = _directory_path(store.managed)
    external = []
    for path in paths:
        absolute = path.absolute()
        if not is_plain_local(absolute) or not _directory_path(absolute).is_relative_to(managed):
            external.append(path)
    return (*external, store.managed)


def _close_pair(hub_reg, node_reg):
    try:
        if hub_reg is not None:
            hub_reg.close()
    finally:
        if node_reg is not None:
            node_reg.close()


def reload_registries(hub, app):
    """Build replacement registries from one locked state snapshot, swap atomically, then close old ones."""
    old = getattr(hub, "extensions", None)
    store = old.policy.store if old is not None else ExtensionStateStore(hub.data)
    base_implicit = dict(old.policy._implicit_digests) if old is not None else {}
    base_sealed = old.policy._implicit_sealed if old is not None else False
    attempt_sealed = False
    cli = merge_dirs(resolve_ext_dirs(hub._ext_dirs)) if not hub.demo_mode else ()
    gui = hub._setup["ext_dirs"] if not hub.demo_mode else ()
    paths = _collection_paths(store, cli, gui) if not hub.demo_mode else ()
    manage_node = app is not None and (bool(paths) or getattr(hub, "_managed_node_ext", False))
    old_node = app.extensions if manage_node else None
    use_lock = not hub.demo_mode and bool(paths)
    for _ in range(4):
        if use_lock:
            try:
                with store.lock():
                    snapshot, fp = store.read_snapshot()
            except TimeoutError:
                raise AdapterError(503, "state_lock_timeout", "Extension state is busy") from None
        else:
            snapshot, fp = _EMPTY_SNAPSHOT, None
        policy = _LoadPolicy(
            store, cli, gui, snapshot=snapshot,
            implicit_digests=dict(base_implicit), implicit_sealed=base_sealed or attempt_sealed,
        )
        new_node = None
        new_hub = None
        published = False
        try:
            if manage_node and paths:
                from hyperade_node_agent.extensions import NodeExtensions
                new_node = NodeExtensions(app, paths, checked=policy.checked, should_load=policy.should_load)
            new_hub = HubExtensions(hub, paths, policy=policy)
            # Carry forward attempt-0 implicit pins across any drift retry so modified content cannot be re-claimed.
            if not base_sealed and not attempt_sealed and not hub.demo_mode:
                base_implicit = dict(policy._implicit_digests)
                attempt_sealed = True
            if use_lock:
                try:
                    with store.lock():
                        same = store.fingerprint() == fp
                        if same:
                            if not hub.demo_mode:
                                policy.seal_implicit()
                            if manage_node:
                                hub._managed_node_ext = bool(paths)
                                app.extensions = new_node
                            hub.extensions = new_hub
                            published = True
                except TimeoutError:
                    raise AdapterError(503, "state_lock_timeout", "Extension state is busy") from None
                if not same:
                    continue
            else:
                if not hub.demo_mode:
                    policy.seal_implicit()
                if manage_node:
                    hub._managed_node_ext = bool(paths)
                    app.extensions = new_node
                hub.extensions = new_hub
                published = True
            break
        finally:
            if not published:
                _close_pair(new_hub, new_node)
    else:
        raise AdapterError(503, "state_lock_timeout", "Extension state changed during reload")
    _close_pair(old, old_node)
    if old is not None and not hub.demo_mode:
        publish_extension_update(hub)


def publish_extension_update(hub):
    with hub.lock:
        reason = getattr(hub._write_local, "extension_reason", None) or "reload"
        hub._write_local.extension_reason = None
        # A restarted Hub can replay earlier versions from its persistent event log.
        hub._extension_version = max(hub._extension_version, hub.log.cursor()) + 1
        hub._publish({"type": "extensions.updated", "node_id": "hub", "adapter_id": "system",
                      "ts": utc_now(), "payload": {"reason": reason, "version": hub._extension_version}}, demo=False)


def extension_listing(hub):
    with hub._setup_lock:
        if hub.demo_mode:
            return []
        state = hub._extension_state()
        known = {row["id"] for row in state["hub"]}
        return state["hub"] + [row for row in state["node"] if row["target"] == "node" and row["id"] not in known]


def _safe_rel_path(value, *, allow_empty=False):
    if not isinstance(value, str):
        return None
    if not value:
        return "" if allow_empty else None
    if value.startswith("/") or "\\" in value or ":" in value or any(p in ("", ".", "..") for p in value.split("/")):
        return None
    return value


def _scan_dir_report_locked(path, ext_id):
    from hyperade_ops_dx.ext_scanner import scan_extension

    if not is_plain_local(path):
        return None
    result = scan_extension(path)
    digest = result.get("sha256")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        return None
    try:
        current = extension_tree_sha256(path)
    except (OSError, ValueError):
        return None
    if not current or not hmac.compare_digest(digest, current):
        return None
    manifest = result.get("manifest")
    if manifest is not None and manifest.get("id") != ext_id:
        return None
    files = []
    for entry in result.get("files", ()):
        rel = _safe_rel_path(entry)
        if rel is None:
            return None
        files.append(rel)
    findings = []
    for item in result.get("findings", ()):
        if (not isinstance(item, dict) or not isinstance(item.get("severity"), str)
                or not isinstance(item.get("code"), str)):
            return None
        rel = _safe_rel_path(item.get("path", ""), allow_empty=True)
        if rel is None:
            return None
        line = item.get("line")
        findings.append({
            "severity": item["severity"],
            "code": item["code"],
            "path": rel,
            "line": line if type(line) is int and line >= 0 else None,
            "message": str(item.get("message", "")),
        })
    meta = manifest if manifest is not None else {}
    ok = bool(result.get("ok")) and manifest is not None and not any(f["severity"] == "error" for f in findings)
    return {
        "id": ext_id,
        "name": str(meta.get("name") or ext_id) if manifest is not None else ext_id,
        "version": str(meta.get("version", "")) if manifest is not None else "",
        "sha256": digest,
        "permissions_note": str(meta.get("permissions_note", "")),
        "files": files,
        "findings": findings,
        "ok": ok,
    }


def evaluate_extension_policy(ext_id, path, record, *, accept_warnings=False, expected_sha=None, report=None):
    """Evaluate static scan verdict and SHA-bound warning acceptance without mutating state."""
    if report is None:
        report = _scan_dir_report_locked(path, ext_id)
    if report is None:
        return "unsafe", None, False
    current = report["sha256"]
    if expected_sha is not None and not (current and hmac.compare_digest(expected_sha, current)):
        return "unsafe", report, False
    if not report["ok"]:
        return "scan_failed", report, False
    has_warnings = any(f["severity"] == "warning" for f in report["findings"])
    if not has_warnings:
        return "ok", report, False
    trusted = record.get("trusted_sha256", "") if record else ""
    prev_accepted = bool(record.get("warnings_accepted", False)) if record else False
    already = bool(current and trusted and hmac.compare_digest(trusted, current) and prev_accepted)
    if accept_warnings or already:
        return "ok", report, True
    return "warnings_required", report, False


def _scan_extension_report(policy, ext_id):
    path, _ = policy.lookup(ext_id)
    try:
        with policy.store.lock():
            return _scan_dir_report_locked(path, ext_id)
    except TimeoutError:
        raise AdapterError(503, "state_lock_timeout", "Extension state is busy") from None


def _ext_cli_error(exc):
    body = {"error": exc.code, "message": exc.message}
    if isinstance(exc.details, dict):
        for key in ("findings", "sha256", "needs_trust_confirmation", "needs_warning_confirmation"):
            if key in exc.details:
                body[key] = exc.details[key]
    return reply(body, exc.status)


def manage_extension(hub, method, path, payload):
    if path in ("/api/extensions/catalog", "/api/extensions/install", "/api/extensions/scaffold"):
        from urllib.error import URLError
        from hyperade_ops_dx.ext_cli import TEMPLATES, ExtCliError, _check_ext_id, fetch_catalog

        try:
            if path == "/api/extensions/catalog":
                if method != "GET":
                    return reply({"error": "method_not_allowed"}, 405)
                with hub._extension_access():
                    pass
                return reply(fetch_catalog())
            if method != "POST":
                return reply({"error": "method_not_allowed"}, 405)
            if path == "/api/extensions/install":
                allowed_keys = {"id", "release_tag", "expected_version", "sha256", "trust", "accept_warnings"}
                if (not isinstance(payload, dict) or "id" not in payload
                        or payload.keys() - allowed_keys
                        or not isinstance(payload["id"], str) or not payload["id"]):
                    raise ValueError("Invalid install payload")
                for key in ("release_tag", "expected_version", "sha256"):
                    if key in payload and (not isinstance(payload[key], str) or not payload[key].strip()):
                        raise ValueError("Invalid install payload")
                for key in ("trust", "accept_warnings"):
                    if key in payload and type(payload[key]) is not bool:
                        raise ValueError("Invalid install payload")
                if "sha256" in payload and not _SHA256_RE.fullmatch(payload["sha256"].lower()):
                    raise ValueError("Invalid install payload")
                ext_id = _check_ext_id(payload["id"])
                return reply(hub.install_extension(
                    ext_id,
                    release_tag=payload.get("release_tag"),
                    expected_version=payload.get("expected_version"),
                    expected_sha256=payload.get("sha256"),
                    trust=payload.get("trust", False),
                    accept_warnings=payload.get("accept_warnings", False),
                ))
            if (not isinstance(payload, dict) or payload.keys() != {"id", "template"}
                    or not isinstance(payload["id"], str) or payload["template"] not in TEMPLATES):
                raise ValueError("Invalid scaffold payload")
            ext_id = _check_ext_id(payload["id"])
            return reply(hub.scaffold_extension(ext_id, payload["template"]))
        except ExtCliError as exc:
            return _ext_cli_error(exc)
        except (URLError, TimeoutError):
            return reply({"error": "catalog_unavailable", "message": "Extension catalog unavailable"}, 502)
    if path == "/api/extensions/reload":
        if method != "POST":
            return reply({"error": "method_not_allowed"}, 405)
        if payload:
            raise ValueError("Unexpected reload payload")
        return reply(hub.reload_extensions())
    if method == "DELETE" and (match := EXTENSION_DELETE.fullmatch(path)):
        return reply(hub.delete_extension(match[1]))
    match = _SETTINGS.fullmatch(path)
    if not match:
        return reply({"error": "not_found"}, 404)
    ext_id, action = match.groups()
    if action == "scan" and method == "GET":
        with hub._extension_access() as policy:
            report = _scan_extension_report(policy, ext_id)
        if report is None:
            return reply({"error": "unsafe_extension_tree"}, 403)
        return reply(report)
    if action == "config" and method in ("GET", "POST"):
        if payload is not None and payload.keys() == {"values"} and isinstance(payload["values"], dict):
            payload = payload["values"]
        return reply(hub.extension_config(ext_id, payload))
    if action == "toggle" and method == "POST":
        try:
            return reply(hub.toggle_extension(ext_id, payload))
        except TrustRequired as exc:
            if not exc.sha256:
                return reply({"error": "unsafe_extension_tree"}, 403)
            return reply({"error": exc.code, "needs_trust_confirmation": True, "sha256": exc.sha256}, exc.status)
        except WarningsConfirmationRequired as exc:
            return reply({
                "error": exc.code,
                "needs_trust_confirmation": True,
                "needs_warning_confirmation": True,
                "sha256": exc.sha256,
                "findings": exc.findings,
            }, exc.status)
        except ExtensionScanFailed as exc:
            return reply({"error": exc.code, "findings": exc.findings}, exc.status)
    return reply({"error": "method_not_allowed"}, 405)


def _trusted_acl(path):
    """GUI-selected code must not be writable by other unprivileged users."""
    if os.name != "nt":
        info = path.stat()
        return info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022
    import ctypes as c
    from hyperade_loopback_auth import _windows as win

    handle = win._open(path, 0x20000, 3, win._OPEN, win._REPARSE | win._BACKUP)  # READ_CONTROL
    try:
        descriptor = c.c_void_p()
        status = win._get_security(handle, 1, 5, None, None, None, None, c.byref(descriptor))
        if status:
            raise c.WinError(status)
        try:
            sddl = win._descriptor_text(descriptor)
        finally:
            win._free(descriptor)
    finally:
        win._close(handle)
    return _trusted_sddl(sddl, win._user_sid())


def _trusted_sddl(sddl, user_sid):
    owner, marker, dacl = sddl.partition("D:")
    trusted = {user_sid, "SY", "BA", "LA", "S-1-5-18", "S-1-5-32-544"}
    if not marker or not owner.startswith("O:") or owner[2:] not in trusted or "NO_ACCESS_CONTROL" in dacl:
        return False
    # Owner Rights follows the object's owner; trust it only after checking that owner.
    trusted_aces = trusted | {"OW", "S-1-3-4"}
    # Allow read/execute for other identities, but not write, delete, or ACL/owner changes.
    allowed = 0x80000000 | 0x20000000 | 0x001200A9
    aces = re.findall(r"\(([^()]*)\)", dacl)
    if dacl.count("(") != len(aces) or dacl.count(")") != len(aces):
        return False
    for ace in aces:
        fields = ace.split(";")
        if len(fields) != 6:
            return False
        kind, _, rights, _, _, sid = fields
        if sid in trusted_aces or kind in ("D", "OD"):
            continue
        if kind != "A" or not (
            (rights.startswith("0x") and not int(rights, 16) & ~allowed)
            or re.fullmatch(r"(?:GR|GX|FR|FX|RC|LC|LO|RP)*", rights)
        ):
            return False
    return True


def trusted_ext_path(path, *, file=False):
    try:
        return is_plain_local(path, file=file) and _trusted_acl(Path(path))
    except (OSError, ValueError):
        return False


def checked_setup_extensions(gui_dirs):
    def check(path, read):
        if str(path) not in gui_dirs:
            return is_plain_local, read

        root = Path(path)

        def checked_chain(candidate, *, file=False):
            candidate = Path(candidate)
            try:
                pieces = candidate.relative_to(root).parts
            except ValueError:
                return False
            return (trusted_ext_path(candidate, file=file) and all(
                _trusted_acl(root.joinpath(*pieces[:i])) for i in range(len(pieces))
            ))

        def guarded_path(candidate):
            try:
                return checked_chain(candidate)
            except (ValueError, OSError):
                return False

        def trusted_read(file, limit):
            with Directory(Path(file).parent):
                if not checked_chain(file, file=True):
                    raise PermissionError("Unsafe extension ACL")
                return read(file, limit)
        return guarded_path, trusted_read
    return check
