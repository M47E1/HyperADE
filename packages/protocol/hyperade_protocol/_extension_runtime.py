"""Shared stdlib extension lifecycle. Services supply their pinned filesystem helpers."""

import importlib.util
import inspect
import logging
import os
import re
import sys
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

from .extensions import extension_subpath, validate_ext_id, validate_extension_manifest
from .validation import decode_json, encode_json

_LOG = logging.getLogger(__name__)
_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_FRAMING = {"connection", "content-length", "transfer-encoding", "trailer", "upgrade",
            "keep-alive", "proxy-connection", "te", "x-hyperade-auth-failed"}
_FAILURES = (Exception, SystemExit)
_LISTING_FIELDS = ("id", "name", "version", "target", "description", "author",
                   "permissions_note", "config_schema", "context_provider")


def resolve_ext_dirs(cli_dirs=None, env=None) -> tuple[Path, ...]:
    env = os.environ if env is None else env
    return tuple(Path(raw) for raw in (
        *env.get("HYPERADE_EXT_DIRS", "").split(os.pathsep), *(cli_dirs or ())
    ) if str(raw).strip())


class ExtensionHeaders(Mapping[str, str]):
    """Immutable header snapshot with lowercase iteration and case-insensitive lookup."""

    __slots__ = ("_values",)

    def __init__(self, headers):
        values = {}
        for key, value in headers.items():
            # Match HTTPMessage's first-value lookup; transport checks still
            # reject duplicate headers wherever they previously did.
            values.setdefault(key.lower(), value)
        self._values = MappingProxyType(values)

    def __getitem__(self, key):
        if not isinstance(key, str):
            raise KeyError(key)
        return self._values[key.lower()]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


@dataclass(frozen=True)
class ExtensionRequest:
    method: str
    subpath: str
    query: dict
    headers: Mapping[str, str]
    body: bytes
    direct_loopback_owner: bool = False

    def __post_init__(self):
        object.__setattr__(self, "headers", ExtensionHeaders(self.headers if self.headers is not None else {}))
        object.__setattr__(self, "direct_loopback_owner", self.direct_loopback_owner is True)


class ExtensionContext:
    def __init__(self, ext_id, ext_dir, data_dir):
        self.ext_id, self.ext_dir, self.data_dir = ext_id, ext_dir, data_dir
        self._routes, self._wildcards, self._callbacks = {}, {}, []
        self._registering = True

    def get_config(self) -> dict:
        return {}

    def _check_registration(self):
        if not self._registering:
            raise ValueError("Registration has ended")

    def route(self, method, subpath, handler):
        self._check_registration()
        if method not in ("GET", "POST"):
            raise ValueError("Invalid extension method")
        wild = isinstance(subpath, str) and subpath.endswith("/*")
        path = extension_subpath(subpath[:-2] if wild else subpath)
        routes = self._wildcards if wild else self._routes
        key = (method, path)
        if key in routes:
            raise ValueError("Duplicate extension route")
        signature = inspect.signature(handler)
        try:
            signature.bind(None)
        except TypeError:
            signature.bind(None, None, None, None, None)
            routes[key] = lambda req: handler(req.method, req.subpath, req.query, req.headers, req.body)
        else:
            routes[key] = handler

    def on_close(self, fn):
        self._check_registration()
        if not callable(fn):
            raise ValueError("Expected a close callback")
        self._callbacks.append(fn)

    def _activate(self):
        self._registering = False

    def _close(self):
        self._registering = False
        callbacks, self._callbacks = self._callbacks, []
        for fn in reversed(callbacks):
            try:
                fn()
            except _FAILURES:
                _LOG.warning("Extension close failed: %s", self.ext_id)

    def _dispatch(self, req):
        handler = self._routes.get((req.method, req.subpath))
        if handler is None:
            prefix = req.subpath
            while "/" in prefix and handler is None:
                prefix = prefix.rsplit("/", 1)[0]
                handler = self._wildcards.get((req.method, prefix))
        if handler is None:
            return _json(404, {"error": "not_found"})
        try:
            return _response(handler(req))
        except _FAILURES:
            _LOG.warning("Extension request failed: %s", self.ext_id)
            return _json(500, {"error": "extension_error"})


def _json(status, value):
    return status, {"Content-Type": "application/json", "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff"}, encode_json(value)


def _response(result):
    status = 200
    if isinstance(result, tuple):
        status = result[0]
        if type(status) is not int or not 200 <= status <= 599:
            raise ValueError("Invalid extension response status")
        if len(result) == 3:
            _, headers, body = result
            if not isinstance(headers, dict) or not isinstance(body, bytes):
                raise ValueError("Invalid extension response")
            seen = set()
            for key, value in headers.items():
                if (not isinstance(key, str) or not _HEADER.fullmatch(key) or key.lower() in seen | _FRAMING
                        or not isinstance(value, str) or re.search(r"[^\x20-\x7e\xa0-\xff]", value)):
                    raise ValueError("Invalid extension response header")
                seen.add(key.lower())
            return status, dict(headers), b"" if status in (204, 205, 304) else body
        _, result = result
    if not isinstance(result, (dict, list)):
        raise ValueError("Expected a JSON object or array")
    return (status, {}, b"") if status in (204, 205, 304) else _json(status, result)


class ExtensionRegistry:
    def __init__(self):
        self._rows, self._contexts, self._modules = [], {}, {}

    def listing(self):
        return deepcopy(self._rows)

    def dispatch(self, ext_id, method, subpath, query, headers, body, *, direct_loopback_owner=False):
        ctx = self._contexts.get(validate_ext_id(ext_id))
        req = ExtensionRequest(method, extension_subpath(subpath), query, headers, body or b"",
                               direct_loopback_owner=direct_loopback_owner is True)
        return ctx._dispatch(req) if ctx is not None else _json(404, {"error": "not_found"})

    def close(self):
        for ctx in self._contexts.values():
            ctx._close()
        for module in self._modules.values():
            sys.modules.pop(module, None)
        self._contexts.clear()
        self._modules.clear()

    def load(self, paths, role, data_root, *, is_plain_local, directory, read, context, ui=None, should_load=None):
        for configured in paths:
            try:
                path = Path(configured)
            except (TypeError, ValueError):
                self._error(_fallback(Path()), "unsafe_directory")
                continue
            try:
                if ".." in path.parts:
                    raise OSError("Unsafe extension directory")
                path = path.absolute()  # Unlike resolve(), never follow a configured link.
                if not is_plain_local(path):
                    raise OSError("Unsafe extension directory")
                with directory(path) as root, os.scandir(root.scan_path) as entries:
                    names = sorted(entry.name for entry in entries)
                if "extension.json" in names:
                    self._load_one(path, role, data_root, directory, read, context, ui, should_load)
                    continue
                for name in names:
                    child = path / name
                    if not is_plain_local(child):
                        continue
                    try:
                        with directory(child) as sub, os.scandir(sub.scan_path) as entries:
                            present = any(entry.name == "extension.json" for entry in entries)
                    except OSError:
                        self._error(_fallback(child), "unsafe_directory")
                        continue
                    if present:
                        self._load_one(child, role, data_root, directory, read, context, ui, should_load)
            except (ValueError, OSError):
                self._error(_fallback(path), "unsafe_directory")

    def _load_one(self, path, role, data_root, directory, read, context, ui, should_load):
        row, ctx, modname = _fallback(path), None, None
        error = "invalid_manifest"
        try:
            manifest = validate_extension_manifest(decode_json(read(path / "extension.json", 64 << 10)))
            row = {k: deepcopy(manifest[k]) for k in _LISTING_FIELDS if k in manifest}
            ext_id = row["id"]
            runs_backend = row["target"] in (role, "both")
            if not runs_backend and not (ui and "ui" in manifest):
                return
            if ext_id in self._contexts:
                self._error(row, "duplicate_id")
                return
            if should_load is not None:
                error = "trust_check_failed"
                allowed, metadata = should_load(ext_id, path, manifest)
                row.update(deepcopy(metadata))
                if not allowed:
                    row.setdefault("status", "disabled")
                    self._rows.append(row)
                    return
            if ui and "ui" in manifest:
                error = "unsafe_ui_asset"
                row["ui"] = ui(path, manifest)
            error = "unsafe_data_dir"
            data_dir = _data_dir(directory, data_root, ext_id)
            ctx = context(ext_id, path, data_dir)
            if runs_backend and "backend" in manifest:
                error = "backend_import_failed"
                backend = path / manifest["backend"]
                source = read(backend, 4 << 20)
                modname = "_hyperade_ext_" + uuid4().hex
                spec = importlib.util.spec_from_file_location(modname, backend)
                module = importlib.util.module_from_spec(spec)
                sys.modules[modname] = module
                # Execute the exact checked bytes. SourceFileLoader.exec_module
                # would reopen the path and might use unchecked cached bytecode.
                exec(compile(source, str(backend), "exec"), module.__dict__)
                error = "backend_register_failed"
                register = getattr(module, "register_" + role, None)
                if register is not None:
                    register(ctx)
            ctx._activate()
        except _FAILURES:
            if ctx is not None:
                ctx._close()
            if modname is not None:
                sys.modules.pop(modname, None)
            self._error({k: v for k, v in row.items() if k != "ui"}, error)
            return
        self._contexts[ext_id] = ctx
        if modname is not None:
            self._modules[ext_id] = modname
        self._rows.append(dict(row, status="active"))

    def _error(self, row, code):
        self._rows.append(dict(row, status="error", error=code))
        _LOG.warning("Extension load failed: %s (%s)", row["id"], code)


def _fallback(path):
    try:
        ext_id = validate_ext_id(path.name)
    except ValueError:
        ext_id = "invalid-extension"
    return {"id": ext_id, "name": ext_id, "version": "", "target": "both"}


def _data_dir(directory, path, ext_id):
    for name in ("ext", ext_id):
        with directory(path) as parent:
            child = parent.path / name
            try:
                if os.name == "nt":
                    child.mkdir(mode=0o700)
                else:
                    os.mkdir(name, mode=0o700, dir_fd=parent.scan_path)
            except FileExistsError:
                pass
            with directory(child) as checked:
                path = checked.path
    return path
