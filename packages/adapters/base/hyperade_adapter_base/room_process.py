"""Turn-owned CLI state. Only a bounded native transcript can cross a restart."""

from collections import OrderedDict
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
from subprocess import TimeoutExpired
import sys
from tempfile import mkdtemp
from threading import Lock

from .protocol import AdapterError, ROOM_TOKEN
from .room_projection import RoomRedactor
from .transcript import clean, entries

_LOG = logging.getLogger(__name__)
_TOOL_SECONDS = 160  # room_wait (150s) plus the Hub's transport margin.
_ENV = {"PATH", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "SYSTEMROOT", "WINDIR", "COMSPEC",
        "PATHEXT", "TEMP", "TMP", "LANG", "LC_ALL", "XDG_STATE_HOME", "XDG_CONFIG_HOME"}
_ENTRY = (
    "import json,os,runpy,sys;"
    "os.environ.pop('HYPERADE_ROOM_TOKEN',None);"
    "os.chdir(sys.argv.pop(1));sys.path[:0]=json.loads(sys.argv.pop(1));"
    "runpy.run_module('hyperade_mcp_server',run_name='__main__')"
)


def _server(launch, home):
    # Source/portable checkout, installed package or Lite adapters.zip beside the Hub.
    base = Path(__file__).absolute().parents[1]
    if base.name == "adapters.zip":
        base = base.parent
    if base.name == "base" and base.parent.name == "adapters":
        roots = [base.parents[1] / p for p in ("mcp-server", "loopback-auth", "protocol", "artifact-sandbox", "drop-v2")]
    else:
        roots = [base]
    if not (roots[0] / "hyperade_mcp_server" / "__main__.py").is_file():
        raise AdapterError(503, "room_mcp_unavailable", "Room MCP package unavailable")
    return dict(command=sys.executable, args=["-I", "-S", "-B", "-c", _ENTRY, str(home),
                                             json.dumps(list(map(str, roots))), *launch.mcp_args()])


def _write(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb") as f:
        f.write(data)


def _home(launch, cwd):
    parent = Path(launch.token_file).parent
    if ".hyperade-private" not in parent.parts:
        # Standalone adapters do not have a Hub data directory.
        parent = (Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" else Path.home())
    work = Path(cwd).resolve()
    if (not parent.is_absolute() or ".." in parent.parts or parent.is_relative_to(work)
            or ROOM_TOKEN.search(str(parent))
            or any(part.casefold() in {"." + agent for agent in ("claude", "codex")} for part in parent.parts)
            or not all(clean(p.lstat(), stat.S_ISDIR) for p in (*reversed(parent.parents), parent))):
        raise ValueError("Invalid Room state directory")
    return Path(mkdtemp(dir=parent, prefix="hyperade-room-"))


def _transcript(home, tid):
    """Do not traverse arbitrary CLI state, links, or other sessions."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", tid):
        return
    for folder, parts, name in (
        ("projects", (r"[-.\w]+",), re.escape(tid) + r"\.jsonl"),
        ("sessions", (r"\d{4}", r"\d\d", r"\d\d"), r"rollout-[-T0-9]+-" + re.escape(tid) + r"\.jsonl"),
    ):
        dirs = [home / folder]
        for pattern in parts:
            dirs = [Path(e.path) for d in dirs for e in entries(d, 32)
                    if re.fullmatch(pattern, e.name) and not e.name.startswith(".")][:32]
        for d in dirs:
            for e in entries(d, 64):
                if not re.fullmatch(name, e.name):
                    continue
                # Windows DirEntry.stat omits identity and link count; compare the real lstat to the open file.
                info = Path(e.path).lstat()
                if clean(info, stat.S_ISREG) and info.st_nlink == 1 and info.st_size <= 8 << 20:
                    with open(e.path, "rb") as src:
                        if os.path.samestat(info, os.fstat(src.fileno())):
                            return Path(e.path).relative_to(home), src.read(8 << 20)


def _tool_reply(row):
    message = row.get("message")
    content = (message if isinstance(message, dict) else row).get("content")
    return isinstance(content, list) and bool(content) and all(
        isinstance(part, dict) and part.get("type") == "tool_result" for part in content)


def _safe_transcript(data, guard):
    """JSON syntax is not a content boundary. Rewrite only records with changed text."""
    lines = data.decode("utf-8").splitlines(keepends=True)
    rows, channels = {}, {}
    turn = 0

    def collect(obj, sender=None):
        nonlocal turn
        if isinstance(obj, list):
            for part in obj:
                collect(part, sender)
            return
        if not isinstance(obj, dict):
            return
        kind = obj.get("type")
        # Establish the sender and turn before visiting nested message blocks.
        # Claude wraps tool returns in user messages within the same turn.
        if kind == "tool_result":
            sender = kind
        elif sender is None:
            role = obj.get("role")
            if kind in ("user_message", "userMessage", "user") or role == "user":
                sender = "user"
                if not _tool_reply(obj):
                    turn += 1
            elif isinstance(role, str):
                sender = role
            elif kind == "assistant":
                sender = kind
        for field in ("text", "thinking", "summary", "content", "message"):
            value = obj.get(field)
            if not isinstance(value, (str, list)):
                continue
            key = kind if isinstance(kind, str) else field
            groups = channels.setdefault((sender, key, field == "message"), {})
            channel = groups.setdefault(turn, [])
            if isinstance(value, str):
                channel.append((obj, field))
            else:
                channel.extend((value, i) for i, part in enumerate(value) if isinstance(part, str))
        for child in obj.values():
            if isinstance(child, (dict, list)):
                collect(child, sender)

    for index, line in enumerate(lines):
        if line.lstrip().startswith(("{", "[")):
            rows[index] = json.loads(line)
            collect(rows[index])
        else:
            lines[index] = guard.final_text(line)
    for index, row in guard.transcript(rows, channels.values()).items():
        if row != rows[index]:
            lines[index] = json.dumps(row, separators=(",", ":")) + "\n"
    return "".join(lines).encode()


class RoomProcess:
    def __init__(self, launch, home, previous=()):
        self.launch, self.home = launch, home
        self.guard = RoomRedactor(launch, home, *previous)
        self.env = {k: v for k, v in os.environ.items() if k.upper() in _ENV and not ROOM_TOKEN.search(v)}
        self.child = None
        self.identity = home.lstat()

    def configure(self, adapter):
        server = _server(self.launch, self.home)
        if adapter == "claude-code":
            self.env.update(CLAUDE_CONFIG_DIR=str(self.home), MCP_TOOL_TIMEOUT=str(1000 * _TOOL_SECONDS))
            config = self.home / "room.json"
            _write(config, json.dumps({"mcpServers": {"hyperade-room": server}}).encode())
            return ["--strict-mcp-config", "--mcp-config", str(config)]
        self.env.update(CODEX_HOME=str(self.home))
        # A fresh private config avoids TOML on the command line and batch quoting.
        server.update(cwd=str(self.home), required=True, tool_timeout_sec=_TOOL_SECONDS)
        settings = [f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in server.items()]
        _write(self.home / "config.toml", ("[mcp_servers.hyperade-room]\n" + "\n".join(settings) + "\n").encode())
        return ["--strict-config"]


class RoomHomes:
    def __init__(self):
        self._lock = Lock()
        self._saved, self._retry = OrderedDict(), set()
        self._closed = False

    def prepare(self, launch, cwd, tid=None):
        home = None
        try:
            home = _home(launch, cwd)
            with self._lock:
                saved = self._saved.get(tid)
            if saved and saved[0]:
                name, data, _ = saved
                (home / name).parent.mkdir(mode=0o700, parents=True)
                _write(home / name, data)
            return RoomProcess(launch, home, saved[2] if saved else ())
        except (OSError, ValueError, RuntimeError):
            if home is not None:
                shutil.rmtree(home, ignore_errors=True)
            raise AdapterError(503, "room_mcp_unavailable", "Cannot prepare private Room state") from None

    def release(self, room, tid=None):
        if room is None:
            return
        with self._lock:
            # A missing or unreadable new transcript must not roll the session back.
            if tid:
                self._saved.pop(tid, None)
            try:
                if room.child is not None and room.child.wait(timeout=0) is None:
                    raise OSError("Room process has not exited")
                if not os.path.samestat(room.identity, room.home.lstat()):
                    raise OSError("Private Room directory changed")
                if tid and not self._closed:
                    self._remember(room, tid)
                shutil.rmtree(room.home)
                self._retry.discard(room)
            except (OSError, TimeoutExpired):
                # Never harvest/delete a home still in use or log a private path.
                self._retry.add(room)
                _LOG.warning("Private Room state cleanup deferred")

    def _remember(self, room, tid):
        try:
            name, data = _transcript(room.home, tid) or (None, b"")
            safe = _safe_transcript(data, room.guard)
        except (ValueError, OSError, RecursionError):
            _LOG.warning("Room transcript unavailable")
            name, safe = None, b""
        # Keep only the handoff's exact aliases (including standalone paths).
        # Rotated Hub names are covered by the namespace, not a per-turn log.
        self._saved[tid] = name, safe, (room.launch.token_file, room.launch.hub_token_file, room.home)
        self._saved.move_to_end(tid)
        while sum(len(v[1]) for v in self._saved.values()) > 32 << 20 or len(self._saved) > 64:
            self._saved.popitem(last=False)

    def close(self):
        with self._lock:
            self._closed = True
            self._saved.clear()
            pending = list(self._retry)
        for room in pending:
            self.release(room)
