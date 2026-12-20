"""User-local defaults for Hub launchers."""

import ipaddress
import json
import os
from pathlib import Path
import re

from hyperade_drop.fs import Directory
from hyperade_loopback_auth import default_token_path, proof
from hyperade_loopback_auth.fs import private_directory
from hyperade_ops_dx import startup_path
from hyperade_protocol import decode_json, validate_nodes_registry
from hyperade_protocol._extension_runtime import resolve_ext_dirs

INSTANCE_LOCK = ".hub.lock"
STARTUP_HEADER = "X-HyperADE-Startup"
DEFAULT_WEB = Path(__file__).with_name("demo-web")


def _check_wsl_state(path):
    if not (os.environ.get("WSL_DISTRO_NAME") or re.match(r"^/mnt/[a-zA-Z](?:/|$)", str(path))):
        return
    try:
        with private_directory(path):
            pass
    except FileNotFoundError:
        pass  # Startup preflight must not create anything.
    except PermissionError as exc:
        if "0700" not in str(exc):
            raise
        raise PermissionError("WSL state must be owned by this user with mode 0700. Move the state "
                              "directory to a native Linux filesystem, not a Windows drive (DrvFs).") from None


def startup_paths(data_dir, config, ext_dirs, web_dist, *, shared_token=False):
    data = startup_path(data_dir)
    config = startup_path(config or data / "nodes.json", registry=True)
    extensions = tuple(startup_path(path, extension_root=True) for path in resolve_ext_dirs(ext_dirs))
    web = startup_path(web_dist or DEFAULT_WEB)
    state = startup_path(default_token_path().parent) if shared_token else None
    if os.name == "posix":
        state = state or default_token_path().parent
        if shared_token or state in data.parents:
            _check_wsl_state(state)
        _check_wsl_state(data)
    return data, config, extensions, web


def read_registry(config, *, with_presence=False):
    """Report absence from the anchored read itself, never a separate path check."""
    try:
        with Directory(config.parent) as parent:
            startup_path(parent.path)  # Windows may have expanded a short directory name.
            with parent.open_read(config.name) as stream:
                registry = decode_json(stream.read((1 << 20) + 1))
        present = True
    except FileNotFoundError:
        present = False
        registry = {"schema": 1, "hub": {"ingress_mode": "tailscale-direct"}, "nodes": []}
    except OSError:
        raise PermissionError("Cannot safely read Hub configuration. Check --config.") from None
    registry = validate_nodes_registry(registry)
    return (registry, present) if with_presence else registry


def startup_id(token, data, config, registry, ext_dirs, web_dist, demo, mode_epoch, address, loopback_only):
    """Compare startup settings over loopback without publishing local paths or the registry."""
    def normalized(path):
        return os.path.normcase(os.path.abspath(path))

    extensions = dict.fromkeys(normalized(path) for path in ext_dirs)
    settings = [normalized(data), normalized(config), registry, list(extensions),
                normalized(web_dist), demo, mode_epoch, str(ipaddress.ip_address(address[0])),
                address[1], loopback_only]
    return proof(token, json.dumps(settings, sort_keys=True), prefix="hyperade-startup:")


def default_data_dir() -> Path:
    windows = os.name == "nt"
    setting, fallback = ("LOCALAPPDATA", "AppData/Local") if windows else ("XDG_STATE_HOME", ".local/state")
    # Never turn an empty, whitespace-only or relative XDG value into a CWD-based path.
    base = Path(os.environ.get(setting, ""))
    if not base.is_absolute():
        base = Path.home() / fallback
    return base / ("HyperADE" if windows else "hyperade") / "hub-data"
