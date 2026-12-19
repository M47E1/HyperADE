"""User-local defaults for Hub launchers."""

import json
import os
from pathlib import Path

from hyperade_loopback_auth import proof
from hyperade_protocol._extension_runtime import resolve_ext_dirs

INSTANCE_LOCK = ".hub.lock"


def startup_id(token, data, config, registry, ext_dirs, web_dist, demo):
    """Compare startup settings over loopback without publishing local paths or the registry."""
    def normalized(path):
        return os.path.normcase(os.path.abspath(path))

    extensions = dict.fromkeys(normalized(path) for path in resolve_ext_dirs(ext_dirs))
    settings = [normalized(data), normalized(config), registry, list(extensions),
                normalized(web_dist) if web_dist else None, demo]
    return proof(token, json.dumps(settings, sort_keys=True), prefix="hyperade-startup:")


def default_data_dir() -> Path:
    windows = os.name == "nt"
    setting, fallback = ("LOCALAPPDATA", "AppData/Local") if windows else ("XDG_STATE_HOME", ".local/state")
    base = Path(os.environ.get(setting, ""))
    return (base if base.is_absolute() else Path.home() / fallback) / ("HyperADE" if windows else "hyperade") / "hub-data"
