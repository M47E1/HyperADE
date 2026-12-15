"""Hub extension lifecycle and authenticated, confined UI assets."""

import gzip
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


def _asset(root, relative):
    parts = extension_subpath(relative).split("/")
    if (len(parts) < 2 or parts[0] != "ui" or any(
            p.startswith(".") or not plain_segment(p) or sensitive_segment(p) for p in parts)):
        raise ValueError("Unsafe extension asset")
    file = root.joinpath(*parts)
    mime = _ASSET_TYPES.get(file.suffix.lower())
    if mime is None:
        raise ValueError("Unsupported extension asset")
    return mime, _read(file, _ASSET_LIMIT)


def _ui(root, manifest):
    ui = dict(manifest["ui"])
    for key in ("entry", "style"):
        if key in ui:
            _asset(root, ui[key])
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
    def __init__(self, hub, paths):
        super().__init__()
        if paths:
            self.load(paths, "hub", hub.data, is_plain_local=is_plain_local, directory=Directory, read=_read,
                      context=lambda *args: HubExtensionContext(*args, hub), ui=_ui)
        self._ui_roots = {row["id"]: self._contexts[row["id"]].ext_dir
                          for row in self._rows if row["status"] == "active" and "ui" in row}

    def asset(self, ext_id, relative, accept_encoding=""):
        root = self._ui_roots.get(validate_ext_id(ext_id))
        if root is not None:
            try:
                mime, data = _asset(root, relative)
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
