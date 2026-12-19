"""User-local defaults for Hub launchers."""

import ipaddress
import json
import os
from pathlib import Path

from hyperade_drop.fs import Directory
from hyperade_loopback_auth import default_token_path, proof
from hyperade_ops_dx import startup_path
from hyperade_protocol import decode_json, validate_nodes_registry
from hyperade_protocol._extension_runtime import resolve_ext_dirs

INSTANCE_LOCK = ".hub.lock"
STARTUP_HEADER = "X-HyperADE-Startup"
DEFAULT_WEB = Path(__file__).with_name("demo-web")


def startup_paths(data_dir, config, ext_dirs, web_dist, *, shared_token=False):
    data = startup_path(data_dir)
    config = startup_path(config or data / "nodes.json", registry=True)
    extensions = tuple(startup_path(path, extension_root=True) for path in resolve_ext_dirs(ext_dirs))
    if shared_token:
        startup_path(default_token_path().parent)
    return data, config, extensions, startup_path(web_dist or DEFAULT_WEB)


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
    base = Path(os.environ.get(setting, ""))
    return (base if base.is_absolute() else Path.home() / fallback) / ("HyperADE" if windows else "hyperade") / "hub-data"
