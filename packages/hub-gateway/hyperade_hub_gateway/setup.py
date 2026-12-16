"""Bounded private settings, separate from the mesh registry."""

import os
from pathlib import Path

from hyperade_drop.protocol import plain_segment
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_protocol import decode_json, encode_json
from hyperade_protocol.acp import validate_custom_acp

SETUP_LIMIT = 64 << 10


def ext_path(raw):
    if not isinstance(raw, str) or not 1 <= len(raw) <= 4096 or not raw.isprintable():
        raise ValueError("Invalid extension path")
    path = Path(raw)
    ordinary_anchor = (len(path.anchor) == 3 and path.anchor[0].isascii() and path.anchor[0].isalpha()
                       and path.anchor[1:] == ":\\") if os.name == "nt" else path.anchor == "/"
    if not path.is_absolute() or not ordinary_anchor or not all(map(plain_segment, path.parts[1:])):
        raise ValueError("Expected an absolute local directory")
    return str(path)


def merge_dirs(*groups):
    return tuple({os.path.normcase(str(Path(path))): str(Path(path))
                  for group in groups for path in group}.values())


def _fields(value, names):
    if not isinstance(value, dict) or value.keys() - names:
        raise ValueError("Invalid setup fields")
    return value


def validate_setup(value):
    _fields(value, {"custom_acp", "ext_dirs", "host_node", "mobile_tailscale"})
    host = _fields(value.get("host_node", {}), {"enabled", "port"})
    mobile = _fields(value.get("mobile_tailscale", {}), {"enabled"})
    port = host.get("port", 18090)
    if (type(port) is not int or not 1024 <= port <= 65535
            or any(type(item.get("enabled", False)) is not bool for item in (host, mobile))):
        raise ValueError("Invalid setup listener settings")
    paths = value.get("ext_dirs", [])
    if not isinstance(paths, list) or len(paths) > 32:
        raise ValueError("Invalid extension directory list")
    return {"custom_acp": validate_custom_acp(value.get("custom_acp", [])),
            "ext_dirs": list(merge_dirs(map(ext_path, paths))),
            "host_node": {"enabled": host.get("enabled", False), "port": port},
            "mobile_tailscale": {"enabled": mobile.get("enabled", False)}}


class SetupStore:
    def __init__(self, data):
        self.path = data / ".hyperade-private" / "setup.json"
        self.legacy_path = data / "setup.json"

    def load(self):
        try:
            with private_directory(self.path.parent):
                raw = read_private(self.path, max_bytes=SETUP_LIMIT)
        except FileNotFoundError:
            # Don't ask the private-file reader to validate the mode of an
            # existing public data directory when there is no legacy file.
            try:
                self.legacy_path.lstat()
            except FileNotFoundError:
                return validate_setup({})
            raw = read_private(self.legacy_path, max_bytes=SETUP_LIMIT)
        return validate_setup(decode_json(raw, max_bytes=SETUP_LIMIT))

    def save(self, value):
        value = validate_setup(value)
        raw = encode_json(value)
        if len(raw) > SETUP_LIMIT:
            raise ValueError("Setup exceeds size limit")
        with private_directory(self.path.parent, create=True):
            write_private(self.path, raw)
        return value
