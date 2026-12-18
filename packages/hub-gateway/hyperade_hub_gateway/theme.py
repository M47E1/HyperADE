"""Validated, atomic preferences for the custom theme directory."""

import os
import re
import secrets
import stat
from copy import deepcopy
from pathlib import Path
from threading import Lock

from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment
from hyperade_drop import DropError
from hyperade_drop.fs import Directory
from hyperade_protocol import ADAPTER_IDS, decode_json, encode_json, validate_adapter_id, validate_node_id

from .assets import THEME_LIMIT, THEME_TYPES, safe_read, upload_theme

THEME_PREFIX = "/theme-custom/"
PRESETS = ("dark", "light", "geek")
_LEGACY = {"obsidian": "dark", "slate": "geek", "daylight": "light"}
DEFAULT_THEME = {"preset": "dark", "locale": "auto", "start_tab": "auto",
                 "sprite_enabled": True, "sprite_model": "codex",
                 "sprite_mood": "idle", "wallpaper_url": None,
                 "wallpapers": dict.fromkeys(PRESETS), "node_icons": {}, "agent_descriptions": {}}
_CONFIG, _CONFIG_LIMIT = "config.json", 64 << 10
_WALLPAPER_SCHEMA = "_wallpaper_schema"
THEME_TOTAL, THEME_FILES = 64 << 20, 64
_DESCRIPTION_LIMIT = 64


def _asset_url(value):
    if not isinstance(value, str) or not value.startswith(THEME_PREFIX):
        return False
    name = value[len(THEME_PREFIX):]
    return (0 < len(name) <= 160 and name.isascii()
            and plain_segment(name) and not sensitive_segment(name)
            and all(c.isalnum() or c in "._-" for c in name) and Path(name).suffix.lower() in THEME_TYPES)


def _normalize(patch):
    if not isinstance(patch, dict) or patch.keys() - DEFAULT_THEME.keys() - {"minimal_ui"}:
        raise ValueError("Unknown theme preferences")
    patch = dict(patch)
    if isinstance(patch.get("preset"), str):
        preset = patch["preset"]
        patch["preset"] = _LEGACY.get(preset, preset)
    for key, choices in (("preset", PRESETS), ("locale", ("auto", "en", "zh-CN")),
                         ("start_tab", ("auto", "topology", "commander")),
                         ("sprite_model", ADAPTER_IDS), ("sprite_mood", ("idle", "focus", "happy"))):
        if key in patch and patch[key] not in choices:
            raise ValueError("Invalid theme choice")
    for key in ("sprite_enabled", "minimal_ui"):
        if key in patch and type(patch[key]) is not bool:
            raise ValueError(f"Expected {key} boolean")
    wallpaper = patch.get("wallpaper_url")
    if wallpaper is not None and not _asset_url(wallpaper):
        raise ValueError("Expected a custom wallpaper URL")
    wallpapers = patch.get("wallpapers", {})
    if (not isinstance(wallpapers, dict) or wallpapers.keys() - set(PRESETS)
            or any(url is not None and not _asset_url(url) for url in wallpapers.values())):
        raise ValueError("Expected custom wallpapers by preset")
    icons = patch.get("node_icons", {})
    if not isinstance(icons, dict) or len(icons) > 128:
        raise ValueError("Expected a node icon map")
    for node, url in icons.items():
        validate_node_id(node)
        if not _asset_url(url):
            raise ValueError("Expected a custom node icon URL")
    descriptions = patch.get("agent_descriptions", {})
    if not isinstance(descriptions, dict) or len(descriptions) > _DESCRIPTION_LIMIT:
        raise ValueError("Expected up to 64 agent descriptions")
    for key, value in descriptions.items():
        if not isinstance(key, str):
            raise ValueError("Invalid agent description key")
        node, sep, adapter = key.rpartition(":")
        if sep:
            validate_node_id(node)
        validate_adapter_id(adapter)
        if not isinstance(value, str) or len(value) > 60 or (value and not value.isprintable()):
            raise ValueError("Expected a printable single-line agent description (max 60 characters)")
    return patch


def _save(root, theme):
    data = encode_json(theme | {_WALLPAPER_SCHEMA: 1})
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
        self._theme, self._files, self._manual = None, [], {}

    def _read(self):
        try:
            saved = decode_json(safe_read(self.root / _CONFIG, _CONFIG_LIMIT), max_bytes=_CONFIG_LIMIT)
        except FileNotFoundError:
            saved = {}
        versioned = isinstance(saved, dict) and _WALLPAPER_SCHEMA in saved
        if versioned:
            version = saved.pop(_WALLPAPER_SCHEMA)
            if type(version) is not int or version != 1:
                raise ValueError("Unknown wallpaper schema")
        saved = _normalize(saved)
        if not versioned:
            # Earlier saves wrote default nulls even if no wallpaper choice
            # had been made. Preserve their original manual fallback behavior.
            if saved.get("wallpaper_url") is None:
                saved.pop("wallpaper_url", None)
            saved["wallpapers"] = {p: url for p, url in saved.get("wallpapers", {}).items() if url is not None}
        defaults = deepcopy(DEFAULT_THEME)
        defaults.pop("wallpaper_url")
        defaults["wallpapers"] = {}
        return self._merge(defaults, saved)

    @staticmethod
    def _merge(theme, patch):
        descriptions = {key: value for key, value in
                        (theme["agent_descriptions"] | patch.get("agent_descriptions", {})).items() if value}
        if len(descriptions) > _DESCRIPTION_LIMIT:
            raise ValueError("Too many agent descriptions (max 64)")
        return dict(theme | deepcopy(patch), wallpapers=theme["wallpapers"] | patch.get("wallpapers", {}),
                    agent_descriptions=descriptions)

    def _inventory(self, incoming=None):
        count, size, files, manual = 0, incoming or 0, [], {}
        with Directory(self.root) as directory, os.scandir(directory.scan_path) as entries:
            for entry in entries:
                if entry.name == _CONFIG:
                    continue
                # On Windows DirEntry.stat() reports st_nlink as zero.
                try:
                    info = directory.file_stat(entry.name)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    continue
                count, size = count + 1, size + info.st_size
                if incoming is not None and (count >= THEME_FILES or size > THEME_TOTAL):
                    raise DropError(413, "Theme storage quota exceeded")
                url = THEME_PREFIX + entry.name
                if info.st_nlink != 1 or info.st_size > THEME_LIMIT or not _asset_url(url):
                    continue
                stem = Path(entry.name).stem
                if re.fullmatch(r"theme-[a-zA-Z0-9_-]+-[0-9a-f]{24}\.[a-z]+", entry.name):
                    files.append(url)
                elif stem in ("wallpaper", *(f"wallpaper-{p}" for p in PRESETS)) or re.fullmatch(
                        r"node-[a-z0-9][a-z0-9_-]{0,31}", stem):
                    files.append(url)
                    # Deterministically choose one if several formats use the same stem.
                    manual[stem] = min(url, manual.get(stem, url))
        return sorted(files), manual

    def _load(self):
        if self._theme is None:
            theme = self._read()
            self._files, self._manual = self._inventory()
            self._theme = theme

    def _snapshot(self):
        theme = self._theme
        return deepcopy(dict(
            theme, files=self._files,
            # Missing keys auto-discover; present keys (including None) override.
            wallpaper_url=theme.get("wallpaper_url", self._manual.get("wallpaper")),
            wallpapers={p: theme["wallpapers"].get(p, self._manual.get(f"wallpaper-{p}")) for p in PRESETS},
            node_icons={stem[5:]: url for stem, url in self._manual.items() if stem.startswith("node-")}
            | theme["node_icons"],
        ))

    def preferences(self, patch=None):
        with self.lock:
            self._load()
            if patch is not None:
                theme = self._merge(self._theme, _normalize(patch))
                _save(self.root, theme)
                self._theme = theme
            return self._snapshot()

    def upload(self, name, mime, data, kind, node, preset=None):
        if (kind not in (None, "wallpaper", "node_icon", *(f"wallpaper_{p}" for p in PRESETS))
                or (node is not None and kind != "node_icon")
                or (preset is not None and (kind != "wallpaper" or preset not in PRESETS))):
            raise ValueError("Invalid theme upload kind")
        if kind and kind.startswith("wallpaper_"):
            preset = kind.removeprefix("wallpaper_")
        if kind == "node_icon":
            validate_node_id(node)
        if len(data) > THEME_LIMIT:
            raise DropError(413, "Theme image exceeds size limit")
        with self.lock:
            self._load()
            theme = self._theme
            if kind == "node_icon" and node not in theme["node_icons"] and len(theme["node_icons"]) >= 128:
                raise ValueError("Too many node icons")
            files, manual = self._inventory(len(data))
            filename = upload_theme(self.root, name, mime, data)
            url = THEME_PREFIX + filename
            self._files, self._manual = sorted([*files, url]), manual
            if kind is not None:
                if kind == "node_icon":
                    patch = {"node_icons": theme["node_icons"] | {node: url}}
                elif preset is None:
                    patch = {"wallpaper_url": url}
                else:
                    patch = {"wallpapers": {preset: url}}
                theme = self._merge(theme, patch)
                _save(self.root, theme)
                self._theme = theme
            return {"ok": True, "url": url, "filename": filename, "theme": self._snapshot()}
