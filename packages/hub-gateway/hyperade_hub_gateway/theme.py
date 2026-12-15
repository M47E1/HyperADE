"""Validated, atomic preferences for the custom theme directory."""

import os
import re
import secrets
import stat
from copy import deepcopy
from pathlib import Path
from threading import Lock

from hyperade_drop import DropError
from hyperade_drop.fs import Directory
from hyperade_protocol import ADAPTER_IDS, decode_json, encode_json, validate_node_id

from .assets import THEME_LIMIT, THEME_TYPES, safe_read, upload_theme

THEME_PREFIX = "/theme-custom/"
DEFAULT_THEME = {"preset": "obsidian", "sprite_enabled": False, "sprite_model": "codex",
                 "sprite_mood": "idle", "wallpaper_url": None, "node_icons": {}}
_CONFIG, _CONFIG_LIMIT = "config.json", 64 << 10
THEME_TOTAL, THEME_FILES = 64 << 20, 64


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
    data = encode_json(theme)
    if len(data) > _CONFIG_LIMIT:
        raise ValueError("Theme preferences exceed size limit")
    with Directory(root) as directory:
        windows = os.name == "nt"
        base = directory.path if windows else Path()
        opts = {} if windows else {"dir_fd": directory.scan_path}
        replace_opts = {} if windows else {"src_dir_fd": directory.scan_path, "dst_dir_fd": directory.scan_path}
        temp = base / (".theme-" + secrets.token_hex(12))
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600, **opts)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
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
        self._theme, self._files = None, []

    def _read(self):
        try:
            saved = decode_json(safe_read(self.root / _CONFIG, _CONFIG_LIMIT), max_bytes=_CONFIG_LIMIT)
        except FileNotFoundError:
            saved = {}
        _validate(saved)
        return dict(DEFAULT_THEME, node_icons={}) | saved

    def _inventory(self, incoming=None):
        count, size, files = 0, incoming or 0, []
        with Directory(self.root) as directory, os.scandir(directory.scan_path) as entries:
            for entry in entries:
                if entry.name == _CONFIG:
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    continue
                count, size = count + 1, size + info.st_size
                if re.fullmatch(r"theme-[a-zA-Z0-9_-]+-[0-9a-f]{24}\.[a-z]+", entry.name):
                    files.append(THEME_PREFIX + entry.name)
                if incoming is not None and (count >= THEME_FILES or size > THEME_TOTAL):
                    raise DropError(413, "Theme storage quota exceeded")
        return sorted(files)

    def _load(self):
        if self._theme is None:
            self._theme, self._files = self._read(), self._inventory()

    def _snapshot(self):
        return deepcopy(dict(self._theme, files=self._files))

    def preferences(self, patch=None):
        with self.lock:
            self._load()
            if patch is not None:
                _validate(patch)
                theme = self._theme | deepcopy(patch)
                _save(self.root, theme)
                self._theme = theme
            return self._snapshot()

    def upload(self, name, mime, data, kind, node):
        if kind not in (None, "wallpaper", "node_icon") or (node is not None and kind != "node_icon"):
            raise ValueError("Invalid theme upload kind")
        if kind == "node_icon":
            validate_node_id(node)
        if len(data) > THEME_LIMIT:
            raise DropError(413, "Theme image exceeds size limit")
        with self.lock:
            self._load()
            theme = self._theme
            if kind == "node_icon" and node not in theme["node_icons"] and len(theme["node_icons"]) >= 128:
                raise ValueError("Too many node icons")
            files = self._inventory(len(data))
            filename = upload_theme(self.root, name, mime, data)
            url = THEME_PREFIX + filename
            self._files = sorted([*files, url])
            if kind is not None:
                patch = ({"wallpaper_url": url} if kind == "wallpaper" else
                         {"node_icons": theme["node_icons"] | {node: url}})
                theme = theme | patch
                _save(self.root, theme)
                self._theme = theme
            return {"ok": True, "url": url, "filename": filename, "theme": self._snapshot()}
