"""Bounded private settings, separate from the mesh registry."""

import os
from pathlib import Path

from hyperade_drop.protocol import plain_segment
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_protocol import decode_json, encode_json
from hyperade_protocol.acp import partition_stored_acp, validate_custom_acp
from hyperade_qr import build_public_https_url

SETUP_LIMIT = 64 << 10
CLOUDFLARE_DEFAULTS = dict(enabled=False, hostname="", port=18091, issuer="", aud="", owner_email="")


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


def validate_cloudflare(value):
    config = CLOUDFLARE_DEFAULTS | _fields(value, CLOUDFLARE_DEFAULTS.keys())
    if type(config["enabled"]) is not bool or type(config["port"]) is not int or not 1024 <= config["port"] <= 65535:
        raise ValueError("Invalid Cloudflare listener settings")
    hostname, issuer = config["hostname"], config["issuer"]
    if hostname != "":
        build_public_https_url(hostname)
    if issuer != "":
        if not isinstance(issuer, str) or not issuer.startswith("https://"):
            raise ValueError("Expected an HTTPS Access issuer")
        build_public_https_url(issuer[8:])
    for key, limit in (("aud", 512), ("owner_email", 320)):
        item = config[key]
        if not isinstance(item, str) or len(item) > limit or item and not item.isprintable():
            raise ValueError("Invalid Access settings")
    return config


def validate_setup(value):
    _fields(value, {"custom_acp", "ext_dirs", "host_node", "mobile_tailscale", "cloudflare_tunnel", "crypto_python"})
    host = _fields(value.get("host_node", {}), {"enabled", "port"})
    mobile = _fields(value.get("mobile_tailscale", {}), {"enabled"})
    port = host.get("port", 18090)
    if (type(port) is not int or not 1024 <= port <= 65535
            or any(type(item.get("enabled", False)) is not bool for item in (host, mobile))):
        raise ValueError("Invalid setup listener settings")
    paths = value.get("ext_dirs", [])
    if not isinstance(paths, list) or len(paths) > 32:
        raise ValueError("Invalid extension directory list")
    settings = {"custom_acp": validate_custom_acp(value.get("custom_acp", [])),
                "ext_dirs": list(merge_dirs(map(ext_path, paths))),
                "host_node": {"enabled": host.get("enabled", False), "port": port},
                "mobile_tailscale": {"enabled": mobile.get("enabled", False)},
                "cloudflare_tunnel": validate_cloudflare(value.get("cloudflare_tunnel", {}))}
    if "crypto_python" in value:
        path = value["crypto_python"]
        if not isinstance(path, str) or not path.strip() or len(path) > 4096 or not path.isprintable():
            raise ValueError("Invalid crypto_python")
        settings["crypto_python"] = path
    return settings


class SetupStore:
    def __init__(self, data):
        self.path = data / ".hyperade-private" / "setup.json"
        self.legacy_path = data / "setup.json"
        self.custom_acp_conflicts = []

    def _read(self):
        try:
            with private_directory(self.path.parent, create=False):
                raw = read_private(self.path, max_bytes=SETUP_LIMIT)
        except FileNotFoundError:
            # Don't ask the private-file reader to validate the mode of an
            # existing public data directory when there is no legacy file.
            try:
                self.legacy_path.lstat()
            except FileNotFoundError:
                return {}
            raw = read_private(self.legacy_path, max_bytes=SETUP_LIMIT)
        value = decode_json(raw, max_bytes=SETUP_LIMIT)
        if not isinstance(value, dict):
            raise ValueError("Invalid setup fields")
        return value

    def load(self):
        value = self._read()
        value["custom_acp"], conflicts = partition_stored_acp(
            value.get("custom_acp", []), value.pop("custom_acp_conflicts", []))
        value = validate_setup(value)
        self.custom_acp_conflicts = conflicts
        return value

    def save(self, value, *, keep_conflicts=(), clear_crypto_python=False):
        # Ordinary setup forms omit the CLI-only interpreter. Only a switch to the managed venv clears it.
        if not clear_crypto_python and isinstance(value, dict) and "crypto_python" not in value:
            stored = self._read()
            if "crypto_python" in stored:
                value = dict(value, crypto_python=stored["crypto_python"])
        value = validate_setup(value)
        if clear_crypto_python:
            value.pop("crypto_python", None)
        conflicts = [row for row in self.custom_acp_conflicts if row in keep_conflicts]
        raw = encode_json(dict(value, custom_acp_conflicts=conflicts) if conflicts else value)
        if len(raw) > SETUP_LIMIT:
            raise ValueError("Setup exceeds size limit")
        with private_directory(self.path.parent, create=True):
            write_private(self.path, raw)
        self.custom_acp_conflicts = conflicts
        return value
