"""Validated, atomic preferences for the custom theme directory."""

import os
import secrets
from email import policy
from email.parser import BytesParser
from pathlib import Path
from threading import Lock

from hyperade_drop import DropError
from hyperade_drop.fs import Directory
from hyperade_protocol import ADAPTER_IDS, decode_json, encode_json, validate_node_id

from .assets import THEME_LIMIT, THEME_TYPES, safe_read, themes, upload_theme

THEME_PREFIX = "/theme-custom/"
DEFAULT_THEME = {"preset": "obsidian", "sprite_enabled": False, "sprite_model": "codex",
                 "sprite_mood": "idle", "wallpaper_url": None, "node_icons": {}}
_CONFIG, _CONFIG_LIMIT = "config.json", 64 << 10


def _asset_url(value):
    if not isinstance(value, str) or not value.startswith(THEME_PREFIX):
        return False
    name = value[len(THEME_PREFIX):]
    return (0 < len(name) <= 160 and name.isascii()
            and all(c.isalnum() or c in "._-" for c in name) and Path(name).suffix.lower() in THEME_TYPES)


def _validate(patch):
    if not isinstance(patch, dict) or patch.keys() - DEFAULT_THEME.keys():
        raise ValueError("Unknown theme preferences")
    for key, choices in (("preset", ("obsidian", "slate", "daylight")), ("sprite_model", ADAPTER_IDS),
                         ("sprite_mood", ("idle", "focus", "happy"))):
        if key in patch and patch[key] not in choices:
            raise ValueError("Invalid theme choice")
    if "sprite_enabled" in patch and type(patch["sprite_enabled"]) is not bool:
        raise ValueError("Expected sprite_enabled boolean")
    wallpaper = patch.get("wallpaper_url")
    if wallpaper is not None and not _asset_url(wallpaper):
        raise ValueError("Expected a custom wallpaper URL")
    icons = patch.get("node_icons", {})
    if not isinstance(icons, dict) or len(icons) > 128:
        raise ValueError("Expected a node icon map")
    for node, url in icons.items():
        validate_node_id(node)
        if not _asset_url(url):
            raise ValueError("Expected a custom node icon URL")


def _save(root, theme):
    with Directory(root) as directory:
        windows = os.name == "nt"
        base = directory.path if windows else Path()
        opts = {} if windows else {"dir_fd": directory.scan_path}
        replace_opts = {} if windows else {"src_dir_fd": directory.scan_path, "dst_dir_fd": directory.scan_path}
        temp = base / (".theme-" + secrets.token_hex(12))
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600, **opts)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encode_json(theme))
                stream.flush()
                os.fsync(stream.fileno())
            directory.same_location()
            os.replace(temp, base / _CONFIG, **replace_opts)
        finally:
            try:
                os.unlink(temp, **opts)
            except FileNotFoundError:
                pass


class ThemeStore:
    def __init__(self, root):
        self.root, self.lock = root, Lock()

    def _read(self):
        try:
            saved = decode_json(safe_read(self.root / _CONFIG, _CONFIG_LIMIT), max_bytes=_CONFIG_LIMIT)
        except FileNotFoundError:
            saved = {}
        _validate(saved)
        return dict(DEFAULT_THEME, node_icons={}) | saved

    def _with_files(self, theme):
        return dict(theme, files=themes(self.root))

    def preferences(self, patch=None):
        with self.lock:
            theme = self._read()
            if patch is not None:
                _validate(patch)
                theme |= patch
                _save(self.root, theme)
            return self._with_files(theme)

    def upload(self, name, mime, data, kind, node):
        if kind not in (None, "wallpaper", "node_icon") or (node is not None and kind != "node_icon"):
            raise ValueError("Invalid theme upload kind")
        if kind == "node_icon":
            validate_node_id(node)
        if len(data) > THEME_LIMIT:
            raise DropError(413, "Theme image exceeds size limit")
        with self.lock:
            theme = self._read()
            if kind == "node_icon" and node not in theme["node_icons"] and len(theme["node_icons"]) >= 128:
                raise ValueError("Too many node icons")
            filename = upload_theme(self.root, name, mime, data)
            url = THEME_PREFIX + filename
            if kind is not None:
                patch = ({"wallpaper_url": url} if kind == "wallpaper" else
                         {"node_icons": theme["node_icons"] | {node: url}})
                theme |= patch
                _save(self.root, theme)
            return {"ok": True, "url": url, "filename": filename, "theme": self._with_files(theme)}


def multipart_theme(content_type, body):
    """Accept the web client's flat FormData in addition to the raw upload."""
    if not content_type.isascii() or "\n" in content_type or "\r" in content_type:
        raise ValueError("Invalid multipart content type")
    message = BytesParser(policy=policy.default).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    fields = {}
    if not message.is_multipart() or message.defects:
        raise ValueError("Invalid multipart upload")
    for part in message.iter_parts():
        key = part.get_param("name", header="Content-Disposition")
        if (key not in ("file", "kind", "node_id") or key in fields or part.get_content_disposition() != "form-data"
                or part.is_multipart() or part.defects or part.get("Content-Transfer-Encoding") is not None):
            raise ValueError("Invalid multipart field")
        fields[key] = part
    if "file" not in fields:
        raise ValueError("Missing theme image")
    image = fields["file"]
    kind, node = (fields[key].get_payload(decode=True).decode("utf-8") if key in fields else None
                  for key in ("kind", "node_id"))
    return image.get_filename() or "", image.get_content_type(), image.get_payload(decode=True), kind, node
