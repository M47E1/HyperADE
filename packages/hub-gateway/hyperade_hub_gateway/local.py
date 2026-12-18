"""Embed NodeApp without opening a second HTTP listener."""

from importlib import import_module
import os
from pathlib import Path
import subprocess
import sys

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.discovery import cli_fallbacks, find_cli
from hyperade_drop import is_plain_local
from hyperade_drop.protocol import validate_chunk_headers
from hyperade_protocol import decode_json

from .remote import CursorReset, reply

_EDITORS = {
    "vscode": ("code", "Microsoft VS Code", "Visual Studio Code.app/Contents/Resources/app/bin/code"),
    "cursor": ("cursor", "Cursor", "Cursor.app/Contents/Resources/app/bin/cursor"),
    "antigravity": ("antigravity", "Antigravity", "Antigravity.app/Contents/MacOS/Antigravity"),
}
OPEN_TARGETS = (*_EDITORS, "terminal", "explorer")


def _spawn_external(argv, *, cwd=None, creationflags=0):
    # Never pass Hub credentials (including HYPERADE_LOOPBACK_TOKEN) to a workspace.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("HYPERADE_")}
    if sys.platform != "win32":
        return subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True)
    flags = creationflags | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(argv, cwd=cwd, env=env, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
    except PermissionError:
        # An enclosing job can forbid breakaway even when the desktop shell allows it.
        return subprocess.Popen(argv, cwd=cwd, env=env, creationflags=flags)


def launch_workspace(target, path):
    """Launch a registered directory without passing it through a command interpreter."""
    windows = sys.platform == "win32"
    if target in _EDITORS:
        name, folder, mac_binary = _EDITORS[target]
        if windows:
            # The PATH entry normally contains a .cmd script, not the editor binary.
            fallbacks = [Path(root) / subdir / folder / (name.capitalize() + ".exe")
                         for key, subdir in (("LOCALAPPDATA", "Programs"), ("ProgramFiles", ""))
                         if (root := os.environ.get(key))]
        else:
            fallbacks = cli_fallbacks(name)
            if sys.platform == "darwin":
                fallbacks.append(Path("/Applications") / mac_binary)
        exe = find_cli(name, windows_suffixes=(".exe",), fallback_paths=fallbacks)
        if not exe:
            raise FileNotFoundError(name)
        _spawn_external([exe, str(path)])
    elif target == "explorer":
        explorer = "open" if sys.platform == "darwin" else "xdg-open"
        if windows:
            explorer = os.path.join(os.environ["SystemRoot"], "explorer.exe")
        _spawn_external([explorer, str(path)])
    elif target == "terminal":
        if windows:
            if wt := find_cli("wt", windows_suffixes=(".exe",)):
                _spawn_external([wt, "-d", "."], cwd=path)
            else:
                cmd = os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe")
                _spawn_external([cmd, "/d"], cwd=path, creationflags=subprocess.CREATE_NEW_CONSOLE)
        elif sys.platform == "darwin":
            _spawn_external(["open", "-a", "Terminal", str(path)])
        else:
            terminal = find_cli("x-terminal-emulator") or find_cli("gnome-terminal") or find_cli("xterm")
            if not terminal:
                raise FileNotFoundError("terminal")
            _spawn_external([terminal], cwd=path)


def object_body(body):
    value = decode_json(body)
    if not isinstance(value, dict):
        raise AdapterError(400, "invalid_request", "Expected a JSON object")
    return value


def chunk_args(headers):
    return validate_chunk_headers(headers.get("X-HyperADE-Drop-Session"), headers.get("X-HyperADE-Drop-Offset"),
                                  headers.get("Content-Length"), headers.get("Content-Type"), None)


class EmbeddedNode:
    def __init__(self, app):
        self.app, self.node_id, self.name = app, app.node_id, app.name
        self.request, self.close = app.request, app.close

    @property
    def adapters(self):
        return self.app.health()["adapters"]

    @property
    def extensions(self):
        return self.app.health().get("extensions", {})

    def workspace_path(self, workspace_id):
        # IDs are adapter-scoped. Never guess when the same ID names different roots.
        paths = {Path(row["path"]) for adapter in self.adapters for row in self.app.list_workspaces(adapter)
                 if row.get("id") == workspace_id and row.get("path")}
        if len(paths) == 1:
            path = paths.pop()
            if path.is_absolute() and is_plain_local(path):
                return path
        return None

    def events(self, since, *, heartbeats=False):
        try:
            for event in self.app.stream_events(since_seq=since):
                if event is not None:
                    yield event.to_dict()
                elif heartbeats:
                    yield {"type": "heartbeat"}
        except AdapterError as exc:
            if exc.code != "event_cursor_out_of_window":
                raise
            raise CursorReset() from exc


class UnavailableNode:
    node_id, name, adapters, drop_enabled = "local", "Local node", {}, False

    def request(self, *_):
        return reply({"error": "node_agent_unavailable"}, 503)

    def close(self):
        pass


def create_local_node(data, *, adapters=None, ext_dirs=None, custom_acp=()):
    try:
        package = import_module("hyperade_node_agent")
    except ModuleNotFoundError as exc:
        if exc.name != "hyperade_node_agent":
            raise
        return UnavailableNode()
    custom = (os.environ.get("HYPERADE_NODE_NAME") or "").strip()
    name = custom if 1 <= len(custom) <= 48 and custom.isprintable() else "Local node"
    # Embedded startup is synchronous; the standalone listener discovers in the background.
    app = package.NodeApp(name=name, data_dir=data / "local-node", drop_dir=data / "drop", outbox_dir=data / "outbox",
                          allowed_roots=(data / "artifacts",), adapters={} if adapters is None else adapters,
                          ext_dirs=ext_dirs, embedded=True, custom_acp=custom_acp)
    if adapters is None:
        app.discover_adapters(skip_agy_permissions=os.environ.get("HYPERADE_AGY_SKIP_PERMISSIONS") == "1")
    return EmbeddedNode(app)
