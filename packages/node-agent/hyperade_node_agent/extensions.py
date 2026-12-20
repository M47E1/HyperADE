"""Opt-in node routes and asynchronously refreshed extension telemetry."""

import math
from os import lstat
from copy import deepcopy
from threading import TIMEOUT_MAX, Event, Lock, Thread

from hyperade_artifact_sandbox._fs import checked_read, normalize_path
from hyperade_drop import is_plain_local
from hyperade_drop.fs import Directory
from hyperade_protocol import ExtensionTelemetryOversized, decode_json, validate_ext_telemetry
from hyperade_protocol._extension_runtime import ExtensionContext, ExtensionRegistry, resolve_ext_dirs

_CONFIG_LIMIT = 64 << 10


def _read(path, limit):
    if not is_plain_local(path, file=True) or (info := lstat(path)).st_nlink != 1 or info.st_size > limit:
        raise OSError("Unsafe extension file")
    path = normalize_path(path)
    return checked_read(path, limit, expected=checked_read(path, limit))


class NodeExtensionContext(ExtensionContext):
    def __init__(self, ext_id, ext_dir, data_dir, app, extensions):
        super().__init__(ext_id, ext_dir, data_dir)
        self.node_id = app.node_id
        self._config_path = self.data_dir / "config.json"
        self._closed, self._extensions, self._collector = extensions.closed, extensions, None

    def get_config(self):
        # A fresh decode gives each caller its own nested values. Never look
        # in the plugin source tree, other extensions, or the node's config.
        try:
            config = decode_json(_read(self._config_path, _CONFIG_LIMIT), max_bytes=_CONFIG_LIMIT)
        except (OSError, ValueError, RecursionError):
            return {}
        return config if isinstance(config, dict) else {}

    def register_telemetry(self, collector, interval=5.0):
        self._check_registration()
        if (self._collector is not None or not callable(collector) or type(interval) not in (int, float)
                or not 0 < interval <= TIMEOUT_MAX or not math.isfinite(interval)):
            raise ValueError("Invalid telemetry registration")
        self._collector = collector, interval

    def _activate(self):
        super()._activate()
        if self._collector is not None:
            Thread(target=self._collect, name=f"extension-{self.ext_id}", daemon=True).start()

    def _collect(self):
        collector, interval = self._collector
        while not self._closed.is_set():
            try:
                value = validate_ext_telemetry(collector())
            except ExtensionTelemetryOversized:
                value = {"_error": "telemetry_oversized"}
            except (Exception, SystemExit):
                value = {"_error": "telemetry_failed"}
            if self._closed.is_set():
                return
            self._extensions.store(self.ext_id, value)
            if self._closed.wait(interval):
                return


class NodeExtensions(ExtensionRegistry):
    def __init__(self, app, paths, *, checked=None, should_load=None):
        super().__init__()
        self._latest, self._lock, self.closed = {}, Lock(), Event()
        groups = ((path,) for path in paths) if checked else (paths,) if paths else ()
        for group in groups:
            local, read = checked(group[0], _read) if checked else (is_plain_local, _read)
            self.load(group, "node", app.data_dir, is_plain_local=local, directory=Directory, read=read,
                      context=lambda *args: NodeExtensionContext(*args, app, self), should_load=should_load)

    def close(self):
        self.closed.set()
        super().close()

    def store(self, ext_id, value):
        with self._lock:
            self._latest[ext_id] = value

    def snapshot(self):
        with self._lock:
            values = self._latest.copy()
        return deepcopy(values)
