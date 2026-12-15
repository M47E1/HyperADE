"""Shared node state and adapter operations, independent of HTTP."""

import logging
import os
import stat
import tempfile
from collections import deque
from copy import deepcopy
from dataclasses import asdict, replace
from ipaddress import ip_network
from pathlib import Path
from secrets import token_bytes
from threading import TIMEOUT_MAX, Condition, Event, Lock, Thread
from time import monotonic

import hyperade_mesh_auth as mesh
import hyperade_protocol as wire
from hyperade_adapter_base import AdapterError, normalize_turn_request
from hyperade_artifact_sandbox import ArtifactStore
from hyperade_drop import DropError, DropSessionStore, is_plain_local, recent_files
from hyperade_drop.protocol import clean_drop_name, plain_segment

from .plugins import PluginRegistry

MAX_MEDIA = 25 << 20
_LOG = logging.getLogger(__name__)

def _default_data(node_id):
    setting, suffix = (("LOCALAPPDATA", "AppData/Local") if os.name == "nt" else ("XDG_STATE_HOME", ".local/state"))
    base = Path(os.environ.get(setting, ""))
    return (base if base.is_absolute() else Path.home() / suffix) / "hyperade" / "nodes" / node_id

def _private(path):
    return os.name == "nt" or ((info := path.stat()).st_uid == os.geteuid()
                              and not info.st_mode & 0o077)

def _read_state(path, limit):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not is_plain_local(path, file=True) or not _private(path):
        raise PermissionError("Unsafe node state file")
    with path.open("rb") as stream:
        return stream.read(limit + 1)

def _write_state(path, data, *, create=False):
    fd, staged = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            os.link(staged, path)
        else:
            os.replace(staged, path)
    finally:
        Path(staged).unlink(missing_ok=True)

class NodeEventBus:
    """Merge adapter events into a process-local, bounded replay window."""

    def __init__(self, node_id):
        self.node_id = node_id
        self._condition = Condition()
        self._events = deque(maxlen=2048)
        self._closed = False
        self._seq = 0

    def publish(self, adapter_id, event):
        if event.type == "heartbeat":
            return
        with self._condition:
            if not self._closed:
                self._events.append(replace(event, seq=self._seq + 1, node_id=self.node_id,
                                            adapter_id=adapter_id, payload=deepcopy(event.payload)))
                self._seq += 1
                self._condition.notify_all()

    def stream(self, since_seq=0, heartbeat_seconds=15.0, stop_event=None):
        if type(since_seq) is not int or since_seq < 0 or not 0 < heartbeat_seconds <= TIMEOUT_MAX:
            raise ValueError("Invalid event cursor or heartbeat interval")

        def stopped():
            return self._closed or (stop_event is not None and stop_event.is_set())

        while True:
            deadline = monotonic() + heartbeat_seconds
            with self._condition:
                while not stopped() and self._seq <= since_seq:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        break
                    self._condition.wait(remaining if stop_event is None else min(0.1, remaining))
                if stopped():
                    return
                unseen = self._seq - since_seq
                event = self._events[max(0, len(self._events) - unseen)] if unseen > 0 else None
            if event is not None:
                since_seq = event.seq
            yield deepcopy(event)

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()

class NodeApp:
    def __init__(self, node_id="local", name="Local node", icon="chip", data_dir=None, drop_dir=None,
                 allowed_roots=(), adapters=None, private_seed=None, public_key=None,
                 allowed_cidrs=wire.DEFAULT_ALLOWED_CIDRS, drop_enabled=True, plugins=None):
        self.node_id = wire.validate_node_id(node_id)
        self.name, self.icon, self.drop_enabled = name, icon, bool(drop_enabled)
        self.allowed_cidrs = tuple(str(ip_network(cidr)) for cidr in allowed_cidrs)
        self.data_dir = Path(data_dir if data_dir is not None else _default_data(node_id)).absolute()
        self._media = self.data_dir / "media"
        for directory in (self.data_dir, self._media):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not is_plain_local(directory) or not _private(directory):
                raise PermissionError("Node state directory must be private and local")

        key_path = self.data_dir / "node.key"
        new_key = False
        if private_seed is None:
            try:
                private_seed = token_bytes(32) if os.name == "nt" else _read_state(key_path, 32)
            except FileNotFoundError:
                private_seed, new_key = token_bytes(32), True
        derived = mesh.public_key_from_seed(private_seed, backend="pure-python")
        expected = mesh.parse_public_key(public_key) if isinstance(public_key, str) else public_key
        if expected is not None and expected != derived:
            raise ValueError("Node public key does not match the seed")
        self.public_key = mesh.format_public_key(derived)
        self._pairing = mesh.PairingCodeManager(node_id, name, self.public_key)
        if new_key:
            _write_state(key_path, private_seed, create=True)
        self._peer_path = self.data_dir / "peers.json"
        try:
            self._peers = wire.decode_json(_read_state(self._peer_path, wire.DEFAULT_MAX_JSON_BYTES))
        except FileNotFoundError:
            self._peers = {}
        self._keys = {wire.validate_node_id(k): mesh.parse_public_key(v["public_key"]) for k, v in self._peers.items()}
        self._peer_lock = Lock()
        sessions = mesh.SessionStore()
        self._acceptor = mesh.SessionAcceptor(node_id, private_seed, self._keys.get, sessions)
        self.mac_verifier, self.mesh_verifier = mesh.SessionMacVerifier(sessions), mesh.MeshVerifier(self._keys.get)
        self.artifacts, self.events = ArtifactStore(allowed_roots, node_id=node_id), NodeEventBus(node_id)
        self.drop_dir = Path(drop_dir if drop_dir is not None else Path.home() / "Downloads").absolute()
        if self.drop_enabled and not self.drop_dir.exists():
            parent = next((p for p in self.drop_dir.parents if p.exists() or p.is_symlink()), None)
            if not all(map(plain_segment, self.drop_dir.parts[1:])) or not is_plain_local(parent):
                raise DropError(400, "Unsafe receive directory")
            self.drop_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._drops = DropSessionStore(self.drop_dir, node_id=node_id) if self.drop_enabled else None
        self.plugins = plugins if plugins is not None else PluginRegistry()
        self._adapters, self._health, self._lock, self._closed = {}, {}, Lock(), Event()
        if adapters is None:
            Thread(target=self._discover, daemon=True).start()
        else:
            try:
                for aid, adapter in adapters.items():
                    self._attach(aid, adapter)
            except BaseException:
                self.close()
                raise
        if self._drops is not None:
            Thread(target=self._reap, daemon=True).start()

    def _discover(self):
        from importlib import import_module

        defaults = {"codex": "CodexAdapter", "agy-acp": "AgyAcpAdapter", "claude-code": "ClaudeCodeAdapter"}
        factories = {aid: None for aid in defaults} | self.plugins.adapter_factories()
        for aid, factory in factories.items():
            if self._closed.is_set():
                break
            try:
                if factory is None:
                    factory = getattr(import_module("hyperade_adapter_" + aid.replace("-", "_")), defaults[aid])
                self._attach(aid, factory(node_id=self.node_id))
            except Exception:  # noqa: BLE001 - Optional adapters fail independently.
                _LOG.warning("Adapter discovery failed for %s", aid)

    def _attach(self, aid, adapter):
        try:
            if aid != adapter.id:
                raise ValueError("Adapter ID does not match registry key")
            metadata = {"id": aid, "display_name": adapter.display_name,
                        "online": bool(adapter.health()["online"]), "capabilities": dict(adapter.capabilities)}
            with self._lock:
                if not self._closed.is_set():
                    self._adapters[aid], self._health[aid] = adapter, metadata
                    Thread(target=self._relay, args=(aid, adapter), daemon=True).start()
                    return
        except BaseException:
            adapter.close()
            raise
        adapter.close()

    def _relay(self, aid, adapter):
        try:
            for event in adapter.stream_events(since_seq=0):
                if self._closed.is_set():
                    break
                self.events.publish(aid, event)
        except Exception:  # noqa: BLE001 - Isolate adapter stream failures.
            _LOG.warning("Adapter event stream failed for %s", aid)
        finally:
            with self._lock:
                self._health[aid]["online"] = False

    def _reap(self):
        while not self._closed.wait(60):
            self._drops.reap()

    def issue_pairing_code(self):
        return self._pairing.issue()

    def redeem_pairing_code(self, code, peer):
        with self._peer_lock:
            result = self._pairing.redeem(code, peer)
            if result["paired"]:
                remote = result["peer"]
                aid, key = remote["id"], mesh.parse_public_key(remote["public_key"])
                if self._keys.get(aid, key) != key or any(k == key and n != aid for n, k in self._keys.items()):
                    return {"paired": False, "error": "peer_key_conflict"}
                updated = self._peers | {aid: remote}
                raw = wire.encode_json(updated)
                if len(raw) > wire.DEFAULT_MAX_JSON_BYTES:
                    return {"paired": False, "error": "peer_registry_full"}
                _write_state(self._peer_path, raw)
                self._peers, self._keys[aid] = updated, key
            return result

    def accept_handshake(self, payload):
        reply, _ = self._acceptor.accept(mesh.ClientHello(**payload))
        return asdict(reply)

    def health(self):
        with self._lock:
            return {"ok": True, "node_id": self.node_id, "name": self.name, "icon": self.icon,
                    "public_key": self.public_key, "drop_enabled": self.drop_enabled, "adapters": deepcopy(self._health)}

    def _adapter(self, aid):
        with self._lock:
            if self._closed.is_set():
                raise AdapterError(503, "closing", "Node is closing")
            if aid not in self._adapters:
                raise AdapterError(404, "not_found", "Unknown adapter")
            return self._adapters[aid]

    def agent_health(self, adapter_id):
        return self._adapter(adapter_id).health()

    def list_workspaces(self, adapter_id):
        return self._adapter(adapter_id).list_workspaces()
    def list_threads(self, adapter_id, *, cursor=None, limit=40):
        return self._adapter(adapter_id).list_threads(cursor=cursor, limit=limit)
    def get_thread(self, adapter_id, thread_id):
        return self.artifacts.project_thread(self._adapter(adapter_id).get_thread(thread_id))

    def start_turn(self, adapter_id, payload):
        return self._adapter(adapter_id).start_turn(normalize_turn_request(payload))
    def steer_or_stop(self, adapter_id, thread_id, action, text=""):
        return self._adapter(adapter_id).steer_or_stop(thread_id, action, text)
    def answer_approval(self, adapter_id, thread_id, request_id, decision):
        return self._adapter(adapter_id).answer_approval(thread_id, request_id, decision)

    def stream_events(self, since_seq=0, heartbeat_seconds=15.0, stop_event=None):
        return self.events.stream(since_seq, heartbeat_seconds, stop_event)

    def save_media(self, filename, raw_bytes):
        if not isinstance(raw_bytes, bytes) or len(raw_bytes) > MAX_MEDIA:
            raise DropError(413, "Media exceeds size limit")
        name = clean_drop_name(filename)
        directory = Path(tempfile.mkdtemp(prefix="upload-", dir=self._media))
        with (directory / name).open("xb") as stream:
            stream.write(raw_bytes)
        return {"media_id": directory.name, "name": name, "size": len(raw_bytes)}

    def read_artifact(self, kind, cap_id):
        return self.artifacts.read(kind, cap_id)

    def _drop_store(self):
        if self._drops is None:
            raise DropError(403, "Drop is disabled")
        return self._drops

    def drop_init(self, payload):
        return self._drop_store().init(payload)
    def drop_chunk(self, session_id, offset, size, source):
        return self._drop_store().chunk(session_id, offset, size, source)
    def drop_finish(self, session_id):
        return self._drop_store().finish(session_id)
    def drop_cancel(self, session_id):
        return self._drop_store().cancel(session_id)
    def drop_recent(self):
        files, truncated = recent_files(self._drop_store().directory)
        return {"files": files, "truncated": truncated}

    def close(self):
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            adapters = tuple(self._adapters.values())
        self.events.close()
        if self._drops is not None:
            self._drops.reap(closing=True)
        for adapter in adapters:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001 - Always close the remaining adapters.
                _LOG.warning("Adapter shutdown failed for %s", adapter.id)
