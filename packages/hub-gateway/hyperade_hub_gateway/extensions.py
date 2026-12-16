"""Hub extension lifecycle and authenticated, confined UI assets."""

import gzip
import re
from pathlib import Path
from urllib.parse import quote

from hyperade_artifact_sandbox import SVG_CSP
from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment
from hyperade_drop import DropError, is_plain_local
from hyperade_drop.fs import Directory
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES, encode_json, validate_ext_id, validate_node_id
from hyperade_protocol._extension_runtime import ExtensionContext, ExtensionRegistry, resolve_ext_dirs
from hyperade_protocol.extensions import extension_subpath

from .assets import TEXT_TYPES, THEME_TYPES, _gzip_ok, safe_read
from .remote import reply

_ASSET_TYPES = {ext: TEXT_TYPES[ext] for ext in (".js", ".mjs", ".css", ".json")}
_ASSET_TYPES.update(THEME_TYPES)
_ASSET_TYPES[".woff2"] = "font/woff2"
_ASSET_LIMIT = 4 << 20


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


class HubExtensionContext(ExtensionContext):
    def __init__(self, ext_id, ext_dir, data_dir, hub):
        super().__init__(ext_id, ext_dir, data_dir)
        self._hub = hub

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
        node, target = self._hub.route_node(method, f"/api/nodes/{node_id}/ext/{ext_id}/{path}", "")
        return reply({"error": "not_found"}, 404) if node is None else node.request(method, target, headers, body)


class HubExtensions(ExtensionRegistry):
    def __init__(self, hub, paths, *, checked=None):
        super().__init__()
        self._ui_reads = {}
        groups = ((path,) for path in paths) if checked else (paths,) if paths else ()
        for group in groups:
            local, read = checked(group[0], _read) if checked else (is_plain_local, _read)
            self.load(group, "hub", hub.data, is_plain_local=local, directory=Directory, read=read,
                      context=lambda *args: HubExtensionContext(*args, hub),
                      ui=lambda root, manifest: _ui(root, manifest, read))
            for eid in self._contexts.keys() - self._ui_reads.keys():
                self._ui_reads[eid] = read
        self._ui_roots = {row["id"]: self._contexts[row["id"]].ext_dir
                          for row in self._rows if row["status"] == "active" and "ui" in row}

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


def _trusted_acl(path):
    """GUI-selected code must not be writable by other unprivileged users."""
    import os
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
