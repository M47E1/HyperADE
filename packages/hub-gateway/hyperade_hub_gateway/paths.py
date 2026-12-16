"""User-local defaults for Hub launchers."""

import os
from pathlib import Path


def default_data_dir() -> Path:
    windows = os.name == "nt"
    setting, fallback = ("LOCALAPPDATA", "AppData/Local") if windows else ("XDG_STATE_HOME", ".local/state")
    base = Path(os.environ.get(setting, ""))
    return (base if base.is_absolute() else Path.home() / fallback) / ("HyperADE" if windows else "hyperade") / "hub-data"
