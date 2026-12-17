"""Shared node state and adapter operations, independent of HTTP."""

import logging
import os
import re
import stat
import tempfile
from collections import deque
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from ipaddress import ip_network
from pathlib import Path
from secrets import token_bytes
from threading import TIMEOUT_MAX, Condition, Event, Lock, RLock, Thread
from time import monotonic
from urllib.parse import quote
from weakref import WeakValueDictionary

import hyperade_git_diff as git_diff
import hyperade_mesh_auth as mesh
import hyperade_protocol as wire
from hyperade_adapter_base import AdapterError, AgentEvent, IdempotencyLedger, normalize_turn_request
from hyperade_adapter_base.workspaces import workspace_request
from hyperade_artifact_sandbox import ArtifactStore
from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_drop import DropError, DropSessionStore, is_plain_local, recent_files
from hyperade_drop.outbox import Outbox
from hyperade_drop.protocol import clean_drop_name, plain_segment
from hyperade_loopback_auth.fs import read_private, write_private
from hyperade_ops_dx.handoff import read_drop_file, stage_drop_to_media

from . import __version__
from .agents import AgentManagement, _has_probe, read_agent_config
from .extensions import NodeExtensions
from .plugins import PluginRegistry
from .routes import checkpoint_backend, dispatch, split_target, worktree_backend
from .storage import create_workspace, resolve_media

MAX_MEDIA = 25 << 20
MAX_MEDIA_TOTAL, MAX_MEDIA_FILES = 128 << 20, 64
MAX_EVENT_FRAME = 512 << 10
MAX_THREAD_DETAIL = 3 << 20
MAX_CHECKPOINT_EVENTS = 128
_LOG = logging.getLogger(__name__)
_KEY_LOCK = Lock()


def _bounded_detail(detail):
    if len(wire.encode_json(detail)) <= MAX_THREAD_DETAIL:
        return detail
    messages = detail.get("messages", [])
    result = dict(detail, messages=[], truncated=True)
    remaining = MAX_THREAD_DETAIL - len(wire.encode_json(result))
    if remaining < 0:
        # A large non-message field (e.g. pending approvals) must not bypass the cap.
        for key in sorted(result.keys() - {"id", "turn_seq", "messages", "truncated"},
                          key=lambda k: len(wire.encode_json(result[k])), reverse=True):
            del result[key]
            remaining = MAX_THREAD_DETAIL - len(wire.encode_json(result))
            if remaining >= 0:
                break
    recent = []
    for row in reversed(messages):
        size = len(wire.encode_json(row)) + bool(recent)
        if size > remaining:
            if not recent and isinstance(row, dict) and isinstance(text := row.get("text"), str):
                # Even one oversized newest message can retain its tail.
                low, high = 0, min(len(text), remaining)
                while low < high:
                    mid = (low + high + 1) // 2
                    if len(wire.encode_json(dict(row, text=text[-mid:]))) <= remaining:
                        low = mid
                    else:
                        high = mid - 1
                if low:
                    recent.append(dict(row, text=text[-low:]))
            break
        recent.append(row)
        remaining -= size
    result["messages"] = recent[::-1]
    return result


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

def _write_state(path, data):
    fd, staged = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
    finally:
        Path(staged).unlink(missing_ok=True)

def _node_seed(path, expected):
    with _KEY_LOCK:
        try:
            raw = read_private(path)
        except FileNotFoundError:
            seed = token_bytes(32)
        except ValueError:
            # Preserve the existing POSIX identity when upgrading a private binary seed.
            if os.name == "nt" or len(seed := _read_state(path, 32)) != 32:
                raise
        else:
            if not re.fullmatch(rb"[0-9a-fA-F]{64}", raw):
                raise ValueError("Invalid node identity file")
            return bytes.fromhex(raw.decode("ascii"))
        if expected is not None and expected != mesh.public_key_from_seed(seed, backend="pure-python"):
            raise ValueError("Node public key does not match the seed")
        write_private(path, seed.hex().encode("ascii"))
        return seed

class NodeEventBus:
    """Merge adapter events into a process-local, bounded replay window."""

    def __init__(self, node_id):
        self.node_id = node_id
        self._condition = Condition()
        self._events = deque(maxlen=2048)
        self._bytes = 0
        self._closed = False
        self._seq = 0

    def publish(self, adapter_id, event):
        if event.type == "heartbeat":
            return
        value = event.to_dict()
        value.pop("seq")
        try:
            data = wire.encode_json(dict(value, node_id=self.node_id, adapter_id=adapter_id))[1:]
        except (ValueError, TypeError):
            _LOG.warning("Ignoring an unserializable event for %s", adapter_id)
            return
        if len(data) >= MAX_EVENT_FRAME:
            return
        with self._condition:
            seq = self._seq + 1
            prefix = b'id: %d\ndata: {"seq":%d,' % (seq, seq)
            size = len(prefix) + len(data) + 2
            if self._closed or size > MAX_EVENT_FRAME:
                return
            while len(self._events) == self._events.maxlen or self._bytes + size > 16 << 20:
                self._bytes -= self._events.popleft()[2]
            self._events.append((prefix, data, size))
            self._seq, self._bytes = seq, self._bytes + size
            self._condition.notify_all()

    def stream(self, since_seq=0, heartbeat_seconds=15.0, stop_event=None):
        return (AgentEvent(**wire.decode_json(frame.partition(b"\ndata: ")[2])) if frame else None
                for frame in self.frames(since_seq, heartbeat_seconds, stop_event))

    def frames(self, since_seq, heartbeat_seconds, stop_event=None, *, stop_when=None):
        if not 0 < heartbeat_seconds <= TIMEOUT_MAX:
            raise ValueError("Invalid heartbeat interval")
        with self._condition:
            if since_seq is None:
                since_seq = self._seq
            if type(since_seq) is not int or not self._seq - len(self._events) <= since_seq <= self._seq:
                raise AdapterError(409, "event_cursor_out_of_window", "Event cursor is outside the replay window")
        return self._stream(since_seq, heartbeat_seconds, stop_event, stop_when)

    def _stream(self, since_seq, heartbeat_seconds, stop_event, stop_when):
        def stopped():
            return (self._closed or (stop_event is not None and stop_event.is_set())
                    or (stop_when is not None and stop_when()))

        while True:
            deadline = monotonic() + heartbeat_seconds
            with self._condition:
                while not stopped() and self._seq <= since_seq:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        break
                    self._condition.wait(remaining if stop_event is None else min(0.1, remaining))
                unseen = self._seq - since_seq
                if stopped() or unseen > len(self._events):
                    return
                event = self._events[-unseen] if unseen else None
            if event is None:
                yield None
            else:
                since_seq += 1
                yield event[0] + event[1] + b"\n\n"

    def wake(self):
        with self._condition:
            self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()

class NodeApp(AgentManagement):
    def __init__(self, node_id="local", name="Local node", icon="chip", data_dir=None, drop_dir=None,
                 allowed_roots=None, adapters=None, private_seed=None, public_key=None,
                 allowed_cidrs=wire.DEFAULT_ALLOWED_CIDRS, drop_enabled=True, plugins=None, ext_dirs=None,
                 custom_acp=(), embedded=False, auto_probe=True):
        self.node_id = wire.validate_node_id(node_id)
        self.name, self.icon, self.drop_enabled = name, icon, bool(drop_enabled)
        self.allowed_cidrs = tuple(str(ip_network(cidr)) for cidr in allowed_cidrs)
        self.data_dir = Path(data_dir if data_dir is not None else _default_data(node_id)).absolute()
        self._media = self.data_dir / "media"
        for directory in (self.data_dir, self._media):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not is_plain_local(directory) or not _private(directory):
                raise PermissionError("Node state directory must be private and local")

        expected = mesh.parse_public_key(public_key) if isinstance(public_key, str) else public_key
        if private_seed is None:
            private_seed = _node_seed(self.data_dir / "node.key", expected)
        derived = mesh.public_key_from_seed(private_seed, backend="pure-python")
        if expected is not None and expected != derived:
            raise ValueError("Node public key does not match the seed")
        self.public_key = mesh.format_public_key(derived)
        # Keep the in-Hub local ID stable, but advertise a distinct, persistent mesh identity.
        self.mesh_node_id = "host-" + derived.hex()[:24] if embedded else node_id
        self._pairing = mesh.PairingCodeManager(
            self.mesh_node_id, name, self.public_key, extra_lan_cidrs=mesh.node_pairing_cidrs(self.allowed_cidrs))
        self._peer_path = self.data_dir / "peers.json"
        try:
            self._peers = wire.decode_json(_read_state(self._peer_path, wire.DEFAULT_MAX_JSON_BYTES))
        except FileNotFoundError:
            self._peers = {}
        self._keys = {wire.validate_node_id(k): mesh.parse_public_key(v["public_key"]) for k, v in self._peers.items()}
        self._peer_lock = Lock()
        self._mesh_lock = RLock()
        self._on_mutual_pair = self._on_peer_revoked = None
        self._on_pair_confirmed = None
        self._pending_pair = self._pair_receipt = None
        self._media_lock = Lock()
        self._workspace_lock = Lock()
        self._workspace_path = self.data_dir / "workspaces.json"
        try:
            self._workspaces = wire.decode_json(_read_state(self._workspace_path, wire.DEFAULT_MAX_JSON_BYTES))
        except FileNotFoundError:
            self._workspaces = {}
        self._sessions = sessions = mesh.SessionStore()
        self._acceptor = mesh.SessionAcceptor(self.mesh_node_id, private_seed, self._keys.get, sessions)
        self.mac_verifier, self.mesh_verifier = mesh.SessionMacVerifier(sessions), mesh.MeshVerifier(self._keys.get)
        if allowed_roots is None:
            allowed_roots = (self.data_dir / "artifacts",)
        allowed_roots = (allowed_roots,) if isinstance(allowed_roots, (str, os.PathLike)) else tuple(allowed_roots)
        self.artifacts, self.events = ArtifactStore(allowed_roots, node_id=node_id), NodeEventBus(self.mesh_node_id)
        self.mesh_artifacts = (ArtifactStore(allowed_roots, node_id=self.mesh_node_id)
                               if embedded else self.artifacts)
        self.drop_dir = Path(drop_dir if drop_dir is not None else self.data_dir / "drop").absolute()
        if self.drop_enabled and not self.drop_dir.exists():
            parent = next((p for p in self.drop_dir.parents if p.exists() or p.is_symlink()), None)
            if not all(map(plain_segment, self.drop_dir.parts[1:])) or not is_plain_local(parent):
                raise DropError(400, "Unsafe receive directory")
            self.drop_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._drops = DropSessionStore(self.drop_dir, node_id=node_id) if self.drop_enabled else None
        self.outbox = Outbox(self.data_dir / "outbox", self.drop_dir, sensitive_segment=sensitive_segment)
        self.plugins = plugins if plugins is not None else PluginRegistry()
        self._adapters, self._health, self._lock, self._closed = {}, {}, Lock(), Event()
        self._discovery_lock = RLock()
        self._agent_config = self.data_dir / "agent-config.json"
        self._adapter_paths, self._custom_acp = read_agent_config(self._agent_config, custom_acp)
        self._auto_probe, self._skip_agy_permissions = auto_probe, False
        self._probe_locks = WeakValueDictionary()
        self._probe_generation, self._probe_thread = 0, None
        self._managed_custom, self._retired = {}, set()
        self._turn_lock, self._turns, self._busy = Lock(), {}, set()
        self._receipts, self._pending = {}, {}
        self._checkpoint_lock, self._checkpoint_gates, self._checkpoint_runs = Lock(), WeakValueDictionary(), {}
        self._checkpoint_ready = Condition(self._checkpoint_lock)
        self._checkpoint_queue, self._checkpoint_worker = deque(), None
        self._checkpoint_pending_starts, self._checkpoint_overloaded = 0, False
        self.extensions = None
        if adapters is None:
            Thread(target=self.discover_adapters, daemon=True).start()
        else:
            try:
                for aid, adapter in adapters.items():
                    self._attach(aid, adapter)
            except BaseException:
                self.close()
                raise
        if self._drops is not None:
            Thread(target=self._reap, daemon=True).start()
        if ext_dirs:
            self.extensions = NodeExtensions(self, ext_dirs)

    def discover_adapters(self, *, skip_agy_permissions=False, custom_acp=None):
        """Register defaults once; subsequent rescans never replace an attached adapter."""
        with self._discovery_lock:
            self._skip_agy_permissions = skip_agy_permissions
            self._discover_adapters(skip_agy_permissions, self._custom_acp if custom_acp is None else custom_acp)
            if self._auto_probe:
                self._schedule_probes()
            self._agents_changed()

    def _discover_adapters(self, skip_agy_permissions, custom_acp):
        from importlib import import_module
        from .discovery import _PROFILES, acp_presets, optional_adapters

        defaults = {"codex": "CodexAdapter", "agy-acp": "AgyAcpAdapter", "claude-code": "ClaudeCodeAdapter"}
        factories = {aid: None for aid in defaults} | self.plugins.adapter_factories()
        with self._lock:
            occupied = set(self._adapters)
        custom = {aid: row for aid, row in acp_presets(custom_acp).items() if aid not in _PROFILES}
        for aid, factory in factories.items():
            if aid in occupied:
                continue
            if self._closed.is_set():
                break
            try:
                options = {}
                if factory is None:
                    factory = getattr(import_module("hyperade_adapter_" + aid.replace("-", "_")), defaults[aid])
                    if aid == "agy-acp" and skip_agy_permissions:
                        options["skip_permissions"] = True
                    if (override := self._adapter_paths.get(aid)) is not None:
                        options["cli_path" if aid == "claude-code" else "exe"] = override
                self._attach(aid, factory(node_id=self.node_id, **options))
            except Exception:  # noqa: BLE001 - Optional adapters fail independently.
                _LOG.warning("Adapter discovery failed for %s", aid)
        if not self._closed.is_set():
            for aid, adapter in optional_adapters(self.node_id, self.data_dir, occupied | factories.keys(),
                                                  custom_acp=custom_acp, adapter_paths=self._adapter_paths):
                try:
                    self._attach(aid, adapter)
                    if aid in custom:
                        self._managed_custom[aid] = self._custom_key(custom[aid])
                except Exception:
                    _LOG.warning("Adapter discovery failed for %s", aid)
        with self._lock:
            self._retired = {aid for aid, key in self._managed_custom.items()
                             if aid not in custom or self._custom_key(custom[aid]) != key}

    @staticmethod
    def _custom_key(row):
        return row["display_name"], row["command"], tuple(row["args"])

    def diagnose_adapters(self, *, custom_acp=None):
        from .discovery import diagnostics

        with self._discovery_lock, self._lock:
            retired = self._retired.copy()
            adapters = {aid: a for aid, a in self._adapters.items() if aid not in retired}
            metadata = deepcopy(self._health)
        rows = diagnostics(adapters, self._custom_acp if custom_acp is None else custom_acp, metadata)
        for row in rows:
            if row["id"] in retired:
                row.update(status="error", hint="此 ID 仍为旧会话保留；请另用一个 ID 或稍后重启。")
        return rows

    def rescan_adapters(self, *, custom_acp=None, skip_agy_permissions=None, run_probes=True):
        with self._discovery_lock:
            custom_acp = self._custom_acp if custom_acp is None else custom_acp
            skip_agy_permissions = self._skip_agy_permissions if skip_agy_permissions is None else skip_agy_permissions
            with self._lock:
                existing = tuple(self._adapters.items())
            self._discover_adapters(skip_agy_permissions, custom_acp)
            for aid, adapter in existing:
                with self._lock:
                    if aid in self._retired or self._closed.is_set():
                        continue
                try:
                    if reset_login := getattr(adapter, "reset_login_status", None):
                        reset_login()
                    health = adapter.health()
                    if not health.get("online") and hasattr(adapter, "refresh_executable"):
                        adapter.refresh_executable()
                        health = adapter.health()
                    with self._lock:
                        self._health[aid]["online"] = bool(health.get("online"))
                except Exception:
                    _LOG.warning("Adapter health refresh failed for %s", aid)
            if run_probes:
                self._schedule_probes(clear_status=True)
            self._agents_changed()
            return self.diagnose_adapters(custom_acp=custom_acp)

    def _attach(self, aid, adapter):
        try:
            if wire.validate_adapter_id(aid) != adapter.id:
                raise ValueError("Adapter ID does not match registry key")
            health = adapter.health()
            metadata = {"id": aid, "display_name": adapter.display_name,
                        "online": bool(health["online"]), "capabilities": dict(adapter.capabilities)}
            if _has_probe(adapter):
                metadata["probe_status"] = "unverified" if metadata["online"] else "not_installed"
            if health.get("steer_mode") in ("native", "restart"):
                metadata["steer_mode"] = health["steer_mode"]
            for path in self._workspaces.get(aid, ()):
                if is_plain_local(Path(path)):
                    adapter.register_workspace(Path(path), self._workspace_verifier(aid))
            with self._lock:
                if not self._closed.is_set() and aid not in self._adapters:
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
                if event.type == "turn.started":
                    self._queue_checkpoint_event(adapter, event)
                self.events.publish(aid, event)
                if event.type in ("turn.completed", "turn.failed"):
                    self._queue_checkpoint_event(adapter, event)
        except Exception:  # noqa: BLE001 - Isolate adapter stream failures.
            _LOG.warning("Adapter event stream failed for %s", aid)
        finally:
            with self._lock:
                self._health[aid]["online"] = False

    def _reap(self):
        while not self._closed.wait(60):
            self._drops.reap()

    def issue_pairing_code(self):
        with self._mesh_lock:
            self._pending_pair = self._pair_receipt = None
            return self._pairing.issue()

    def active_pairing_code(self):
        return self._pairing.active()

    def cancel_pairing_code(self):
        with self._mesh_lock:
            self._pending_pair = self._pair_receipt = None
            self._pairing.cancel()

    def pairing_observation(self):
        with self._mesh_lock:
            code = self._pairing.active()
            pending = self._pending_pair
            return code, pending[0] if pending and monotonic() < pending[2] and not self._pair_receipt else None, (
                self._pair_receipt.copy() if self._pair_receipt else None)

    def set_mesh_callbacks(self, *, on_mutual_pair=None, on_peer_revoked=None, on_pair_confirmed=None, transaction_lock=None):
        # Wired by the owner before it starts its HTTP listener. The owner lock
        # serializes both registries, but callbacks never hold the peer lock.
        self._on_mutual_pair, self._on_peer_revoked = on_mutual_pair, on_peer_revoked
        self._on_pair_confirmed = on_pair_confirmed
        if transaction_lock is not None:
            self._mesh_lock = transaction_lock

    def _pairing_networks(self):
        return (*mesh.TAILNET_CIDRS, *mesh.node_pairing_cidrs(self.allowed_cidrs), "127.0.0.0/8", "::1/128")

    def _peer_update(self, peer):
        aid, key = peer["id"], mesh.parse_public_key(peer["public_key"])
        if self._keys.get(aid, key) != key or any(k == key and n != aid for n, k in self._keys.items()):
            raise AdapterError(409, "peer_key_conflict", "Peer identity conflicts with a registered key")
        updated = self._peers | {aid: peer}
        raw = wire.encode_json(updated)
        if len(raw) > wire.DEFAULT_MAX_JSON_BYTES:
            raise AdapterError(409, "peer_registry_full", "Peer registry is full")
        return updated, raw, key

    def _distinct_peer(self, peer, networks):
        peer = mesh.validate_pairing_peer(peer, networks)
        wire.validate_node_id(peer["id"])
        if peer["id"] == self.mesh_node_id or peer["public_key"] == self.public_key:
            raise ValueError("Peer must be distinct from the local node")
        return peer

    def register_peer(self, peer):
        with self._mesh_lock, self._peer_lock:
            peer = self._distinct_peer(peer, self._pairing_networks())
            aid = peer["id"]
            if self._peers.get(aid, {}).get("public_key") == peer["public_key"]:
                return False
            updated, raw, key = self._peer_update(peer)
            _write_state(self._peer_path, raw)
            self._peers, self._keys[aid] = updated, key
            return True

    def redeem_pairing_code(self, code, peer, *, mutual_node=None):
        with self._mesh_lock:
            challenge = self._pairing.active()
            result = self._pairing.redeem(code, peer)
            if not result["paired"]:
                return result
            remote = result["peer"]
            callback = self._on_mutual_pair if mutual_node is not None else None
            if callback is not None:
                try:
                    mutual_node = self._distinct_peer(mutual_node, (remote["tailscale_ip"],))
                    if mutual_node["id"] == remote["id"] or mutual_node["public_key"] == remote["public_key"]:
                        raise ValueError("Node and hub signing identities must be distinct")
                except ValueError:
                    return {"paired": False, "error": "invalid_mutual_node"}
            with self._peer_lock:
                try:
                    updated, raw, key = self._peer_update(remote)
                except AdapterError as exc:
                    return {"paired": False, "error": exc.code}
                _write_state(self._peer_path, raw)
                if callback is None:
                    self._peers, self._keys[remote["id"]] = updated, key
            if callback is not None:
                try:
                    reverse = callback(mutual_node, remote_hub_peer=remote)
                except Exception:
                    # No new key becomes usable before the reverse registry commits.
                    _write_state(self._peer_path, wire.encode_json(self._peers))
                    raise
                with self._peer_lock:
                    self._peers, self._keys[remote["id"]] = updated, key
                if reverse is not None:
                    assert challenge is not None
                    self._pending_pair = (challenge.challenge_id, remote["id"], monotonic() + 120,
                                          mutual_node["id"], mutual_node["name"])
                    return dict(result, mutual=True, reverse_peer=reverse, confirmation_id=challenge.challenge_id)
            return dict(result, mutual=False) if mutual_node is not None else result

    def confirm_pairing(self, peer_id, challenge_id):
        with self._mesh_lock:
            pending = self._pending_pair
            if not pending or pending[:2] != (challenge_id, peer_id) or monotonic() >= pending[2]:
                raise AdapterError(409, "pairing_confirmation_expired", "No matching pending pairing")
            with self._peer_lock:
                if peer_id not in self._peers:
                    raise AdapterError(409, "pairing_confirmation_expired", "Pairing was revoked")
            if self._pair_receipt is None:
                self._pair_receipt = {"challenge_id": challenge_id, "node_id": pending[3], "name": pending[4]}
                if self._on_pair_confirmed is not None:
                    self._on_pair_confirmed(self._pair_receipt.copy())
            return {"confirmed": True}

    def accept_handshake(self, payload):
        with self._peer_lock:
            reply, _ = self._acceptor.accept(mesh.ClientHello(**payload))
            return asdict(reply)

    def revoke_peer(self, peer_id: str, *, session_id=None, notify=True) -> dict:
        peer_id = wire.validate_node_id(peer_id)
        with self._mesh_lock:
            with self._peer_lock:
                if session_id is not None:
                    session = self._sessions.get(session_id)
                    if session is None or session.peer_id != peer_id:
                        raise AdapterError(403, "forbidden", "Only the authenticated peer may revoke itself")
                if peer_id in self._peers:
                    updated = {key: peer for key, peer in self._peers.items() if key != peer_id}
                    _write_state(self._peer_path, wire.encode_json(updated))
                    self._peers = updated
                    self._keys.pop(peer_id, None)
                count = self._sessions.revoke_peer(peer_id)
            self.events.wake()
            if self._pending_pair and self._pending_pair[1] == peer_id:
                self._pending_pair = self._pair_receipt = None
            if notify and self._on_peer_revoked is not None:
                self._on_peer_revoked(peer_id)
        return {"revoked": True, "peer_id": peer_id, "revoked_sessions": count}

    def public_health(self):
        """Discovery only. Never read adapter state or telemetry on this path."""
        return {"ok": True, "node_id": self.node_id, "name": self.name,
                "protocol_version": 1, "version": __version__}

    def health(self):
        """Full snapshot for trusted in-process callers and session-authenticated /status."""
        registry = self.extensions
        extensions = registry.snapshot() if registry is not None else {}
        with self._lock:
            return {**self.public_health(), "icon": self.icon,
                    "public_key": self.public_key, "drop_enabled": self.drop_enabled, "adapters": deepcopy({aid: row for aid, row in self._health.items() if aid not in self._retired}),
                    "extensions": extensions,
                    "capabilities": {"compute": False, "agents": bool(self._health),
                                     "drop": self.drop_enabled, "telemetry": True}}

    def _adapter(self, aid):
        with self._lock:
            if self._closed.is_set():
                raise AdapterError(503, "closing", "Node is closing")
            if aid not in self._adapters:
                raise AdapterError(404, "not_found", "Unknown adapter")
            return self._adapters[aid]

    def _require_configured(self, adapter_id):
        with self._lock:
            if adapter_id in self._retired:
                raise AdapterError(409, "adapter_retired", "Adapter is no longer configured")

    def agent_health(self, adapter_id):
        return self._adapter(adapter_id).health()

    def adapter_metadata(self, adapter_id):
        with self._lock:
            if adapter_id not in self._health:
                raise AdapterError(404, "not_found", "Unknown adapter")
            return deepcopy(self._health[adapter_id])

    def list_workspaces(self, adapter_id):
        return self._adapter(adapter_id).list_workspaces()

    def _git_workspace(self, adapter_id, workspace_id):
        if not workspace_id:
            raise AdapterError(400, "invalid_request", "Expected workspace_id")
        for row in self.list_workspaces(adapter_id):
            if row.get("id") == workspace_id and isinstance(row.get("path"), str) and row["path"]:
                path = Path(row["path"])
                if is_plain_local(path):
                    return row, path
                break
        raise AdapterError(404, "not_found", "Workspace not found")

    def git_summary(self, adapter_id, workspace_id):
        row, path = self._git_workspace(adapter_id, workspace_id)
        try:
            result = git_diff.workspace_summary(path)
        except git_diff.GitReadError:
            raise AdapterError(500, "git_read_failed", "Git read failed") from None
        except ValueError:
            raise AdapterError(404, "not_found", "Workspace not found") from None
        return dict(result, workspace_id=workspace_id, workspace_name=row["name"])

    def git_diff(self, adapter_id, workspace_id, rel_path, scope, include_untracked):
        if scope not in ("all", "staged", "unstaged") or include_untracked not in ("0", "1"):
            raise AdapterError(400, "invalid_request", "Invalid Git diff options")
        _, path = self._git_workspace(adapter_id, workspace_id)
        try:
            result = git_diff.workspace_diff(path, rel_path=rel_path or None, scope=scope,
                                             include_untracked=include_untracked == "1", max_bytes=262144)
        except git_diff.GitReadError:
            raise AdapterError(500, "git_read_failed", "Git read failed") from None
        except ValueError:
            raise AdapterError(400, "invalid_request", "Invalid Git diff path") from None
        return dict(result, workspace_id=workspace_id)

    def git_action(self, backend, aid, workspace_id, action, function, options):
        _, root = self._git_workspace(aid, workspace_id)
        if action == "pr/status":
            return function(root)
        self._require_configured(aid)
        with ExitStack() as gates:
            gates.enter_context(self._checkpoint_workspace(root))
            self._require_idle_workspaces(root)
            # Merge (and its abort) can modify the primary worktree, not just
            # the selected task worktree. Lock/check both with no blocking.
            if action in ("merge", "merge/abort"):
                main = backend.main_worktree(root)
                if os.path.normcase(main) != os.path.normcase(root):
                    gates.enter_context(self._checkpoint_workspace(main))
                    self._require_idle_workspaces(root, main)
            if action == "discard" and (tid := options.get("thread_id")) is not None:
                if not isinstance(tid, str) or not tid.strip() or len(tid) > 4096:
                    raise AdapterError(400, "invalid_request", "Invalid thread ID")
                adapter = self._adapter(aid)
                if adapter.get_thread(tid).get("workspace_id") != workspace_id:
                    raise AdapterError(409, "conflict", "Thread belongs to another workspace")
                options["thread_id"] = self._turn_key(adapter, tid)[1]
            return function(root, **options)

    def create_workspace(self, adapter_id, payload):
        self._require_configured(adapter_id)
        name, parent_id, git_init = workspace_request(payload)
        adapter = self._adapter(adapter_id)
        register = getattr(adapter, "register_workspace", None)
        if register is None:
            raise AdapterError(400, "unsupported", "Adapter does not support workspace creation")
        with self._workspace_lock:
            roots = (Path(row["path"]) for row in adapter.list_workspaces()
                     if (parent_id is None or parent_id == row["id"]) and isinstance(row.get("path"), str))
            parent = next((path for path in roots if is_plain_local(path)), None)
            if parent is None:
                raise AdapterError(400, "invalid_request", "No valid workspace parent")
            path = parent / name
            paths = self._workspaces.get(adapter_id, [])
            updated = self._workspaces | {adapter_id: list(dict.fromkeys([*paths, str(path)]))}
            data = wire.encode_json(updated)
            if len(data) > wire.DEFAULT_MAX_JSON_BYTES:
                raise AdapterError(409, "workspace_registry_full", "Workspace registry is full")
            initialized = create_workspace(parent, name, git_init)
            _write_state(self._workspace_path, data)
            self._workspaces = updated
            return dict(register(path, is_plain_local), git_initialized=initialized)

    def _workspace_verifier(self, adapter_id):
        # Adapters expose registration, not unregister. Revocation is checked even
        # if a removed directory is later recreated at the same path by another app.
        def verify(path):
            return str(path) in self._workspaces.get(adapter_id, ()) and is_plain_local(path)
        return verify

    def _worktree_registry(self, updated):
        data = wire.encode_json(updated)
        if len(data) > wire.DEFAULT_MAX_JSON_BYTES:
            raise AdapterError(409, "workspace_registry_full", "Workspace registry is full")
        return data

    def list_worktrees(self, adapter_id, workspace_id):
        git_ops = worktree_backend()
        with self._workspace_lock:
            _, path = self._git_workspace(adapter_id, workspace_id)
            registered = {os.path.normcase(row["path"]): row["id"] for row in self.list_workspaces(adapter_id)
                          if isinstance(row.get("path"), str) and "id" in row}
            rows = git_ops.Worktrees(path, self.data_dir).list()
            for row in rows:
                if (identity := registered.get(os.path.normcase(row["path"]))) is not None:
                    row["workspace_id"] = identity
            if len(wire.encode_json({"worktrees": rows})) > wire.DEFAULT_MAX_JSON_BYTES:
                raise AdapterError(409, "git_output_limit", "Worktree list exceeds the response limit")
            return {"worktrees": rows}

    def create_worktree(self, adapter_id, payload):
        git_ops = worktree_backend()
        self._require_configured(adapter_id)
        register = getattr(self._adapter(adapter_id), "register_workspace", None)
        if not callable(register):
            raise AdapterError(400, "unsupported", "Adapter does not support workspace registration")
        with self._workspace_lock:
            _, path = self._git_workspace(adapter_id, payload["workspace_id"])
            updated = self._workspaces.copy()

            def prepare(dest):
                updated[adapter_id] = list(dict.fromkeys([*updated.get(adapter_id, ()), str(dest)]))
                self._worktree_registry(updated)

            result = git_ops.Worktrees(path, self.data_dir).create(
                payload.get("task_id"), payload.get("base_ref", "HEAD"),
                allow_env_include=payload.get("allow_env_include", False), prepare=prepare,
            )
            _write_state(self._workspace_path, self._worktree_registry(updated))
            self._workspaces = updated
            workspace = register(Path(result["path"]), self._workspace_verifier(adapter_id))
            return dict(result, workspace_id=workspace["id"])

    def delete_worktree(self, adapter_id, workspace_id, name, *, force, delete_branch):
        git_ops = worktree_backend()
        self._require_configured(adapter_id)
        with self._workspace_lock:
            _, path = self._git_workspace(adapter_id, workspace_id)
            result = git_ops.Worktrees(path, self.data_dir).delete(name, force=force, delete_branch=delete_branch)
            key = os.path.normcase(result["path"])
            updated = {aid: [p for p in paths if os.path.normcase(p) != key] for aid, paths in self._workspaces.items()}
            if updated != self._workspaces:
                self._workspaces = updated
                _write_state(self._workspace_path, self._worktree_registry(updated))
            return result

    def list_models(self, adapter_id):
        adapter = self._adapter(adapter_id)
        if not adapter.capabilities.get("models"):
            raise AdapterError(400, "unsupported", "Adapter does not support model discovery")
        return adapter.list_models()

    def list_threads(self, adapter_id, *, cursor=None, limit=40):
        if adapter_id == "claude-code" and isinstance(cursor, str):
            cursor = int(cursor)
        return self._adapter(adapter_id).list_threads(cursor=cursor, limit=limit)
    def get_thread(self, adapter_id, thread_id, *, remote=False):
        adapter = self._adapter(adapter_id)
        # Capture the sequence before the read; a concurrent write must not bless older content.
        with self._turn_lock:
            seq = self._turns.get(self._turn_key(adapter, thread_id), 0)
        thread = adapter.get_thread(thread_id)
        detail = (self.mesh_artifacts if remote else self.artifacts).project_thread(thread)
        return _bounded_detail(dict(detail, turn_seq=seq))

    @staticmethod
    def _turn_key(adapter, tid):
        if tid is not None:
            resolve = getattr(adapter, "thread_key", None)
            return adapter.id, resolve(tid) if resolve else tid

    def _checkpoint_gate(self, key):
        with self._checkpoint_lock:
            return self._checkpoint_gates.setdefault(key, RLock())

    def _workspace_gate(self, root):
        return self._checkpoint_gate(("workspace", os.path.normcase(root)))

    @contextmanager
    def _checkpoint_workspace(self, root, *, timeout=0):
        gate = self._workspace_gate(root)
        if not gate.acquire(timeout=timeout):
            raise AdapterError(409, "thread_busy", "Another workspace operation is in progress")
        try:
            yield
        finally:
            gate.release()

    def _checkpoint_root(self, adapter, tid, workspace=None):
        try:
            if workspace is None and tid is not None:
                workspace = adapter.get_thread(tid).get("workspace_id")
            return self._git_workspace(adapter.id, workspace)[1] if workspace else None
        except (AdapterError, OSError, ValueError, AttributeError, KeyError, TypeError):
            return None

    def _require_idle_workspaces(self, *roots):
        keys = {os.path.normcase(root) for root in roots}
        with self._checkpoint_lock:
            if (self._checkpoint_overloaded or self._checkpoint_pending_starts
                    or any(os.path.normcase(run[1]) in keys for run in self._checkpoint_runs.values())):
                raise AdapterError(409, "thread_busy", "A workspace turn is active or could not be ruled out")

    def _checkpoint_register(self, adapter, tid, turn, root, backend=None, before=None):
        key = (*self._turn_key(adapter, tid), turn)
        with self._checkpoint_lock:
            self._checkpoint_runs.setdefault(key, (backend, root, before))

    def checkpoints(self, backend, aid, tid, operation, seq):
        adapter = self._adapter(aid)
        detail = adapter.get_thread(tid)
        workspace = detail.get("workspace_id")
        if not workspace and operation == "list":
            return {"checkpoints": []}
        _, root = self._git_workspace(aid, workspace)
        tid = self._turn_key(adapter, tid)[1]
        if operation == "list":
            return {"checkpoints": backend.list_checkpoints(root, tid)}
        if operation == "diff":
            return backend.checkpoint_diff(root, tid, seq, render=git_diff.checkpoint_tree_diff)
        self._require_configured(aid)
        with self._checkpoint_workspace(root):
            self._require_idle_workspaces(root)
            current = adapter.get_thread(tid)
            if current.get("running"):
                raise AdapterError(409, "thread_busy", "Cannot restore while a workspace turn is running")
            if workspace != current.get("workspace_id"):
                raise AdapterError(409, "conflict", "Thread workspace changed")
            return backend.restore_checkpoint(root, tid, seq)

    def _checkpoint_start(self, adapter, req):
        # A new thread without an explicit workspace may get an adapter-specific
        # default. Only use an inferred candidate if the receipt confirms it.
        try:
            workspace = req.workspace_id
            if workspace is None and req.thread_id is None:
                candidates = adapter.list_workspaces()
                workspace = candidates[0]["id"] if len(candidates) == 1 else None
            root = self._checkpoint_root(adapter, req.thread_id, workspace)
        except (AdapterError, OSError, ValueError, AttributeError, KeyError, TypeError):
            root = None
        if root is None:
            with self._checkpoint_gate(("adapter", adapter.id)):
                result = adapter.start_turn(req)
                tid, turn = result.get("thread_id"), result.get("turn_id")
                if (all(isinstance(v, str) and v.strip() for v in (tid, turn))
                        and (root := self._checkpoint_root(adapter, tid)) is not None):
                    self._checkpoint_register(adapter, tid, turn, root)
                return result
        with self._checkpoint_gate(("adapter", adapter.id)), self._checkpoint_workspace(root, timeout=4):
            backend, before = None, None
            try:
                backend = checkpoint_backend()
            except AdapterError:
                pass
            if backend is not None:
                try:
                    before = backend.snapshot_tree(root, timeout=4)
                except (backend.GitOpError, OSError):
                    pass
            result = adapter.start_turn(req)
            tid, turn = result.get("thread_id"), result.get("turn_id")
            if not all(isinstance(v, str) and v.strip() for v in (tid, turn)):
                return result
            if req.thread_id is None and req.workspace_id is None:
                try:
                    confirmed = adapter.get_thread(tid).get("workspace_id")
                    if confirmed != workspace:
                        if (actual := self._checkpoint_root(adapter, tid, confirmed)) is not None:
                            self._checkpoint_register(adapter, tid, turn, actual)
                        return result
                except (AdapterError, OSError, ValueError, AttributeError, KeyError, TypeError):
                    return result
            key = (*self._turn_key(adapter, tid), turn)
            if before is not None:
                try:
                    backend.create_checkpoint(root, key[1], turn, "before", before_tree=before, timeout=3)
                except (backend.GitOpError, OSError):
                    before = None
            self._checkpoint_register(adapter, tid, turn, root, backend, before)
            return result

    def _checkpoint_steer(self, adapter, tid, text):
        root = self._checkpoint_root(adapter, tid)
        if root is None:
            return adapter.steer_or_stop(tid, "steer", text)
        # ACP can finish the old run and start a new one in this same call.
        # Keep restore excluded throughout that handoff, even if SSE is delayed.
        with self._checkpoint_gate(("adapter", adapter.id)), self._checkpoint_workspace(root, timeout=4):
            result = adapter.steer_or_stop(tid, "steer", text)
            turn = result.get("turn_id") if isinstance(result, dict) else None
            if isinstance(turn, str) and turn.strip():
                self._checkpoint_register(adapter, tid, turn, root)
            return result

    def _queue_checkpoint_event(self, adapter, event):
        turn, tid = event.payload.get("turn_id"), event.thread_id
        if not isinstance(turn, str) or not isinstance(tid, str) or not turn.strip() or not tid.strip():
            return
        with self._checkpoint_ready:
            if self._closed.is_set():
                return
            if len(self._checkpoint_queue) >= MAX_CHECKPOINT_EVENTS:
                # Dropping lifecycle state cannot make a restore safe. Fail closed
                # for restore until restart rather than blocking SSE or growing RAM.
                self._checkpoint_overloaded = True
                return
            started = event.type == "turn.started"
            self._checkpoint_pending_starts += started
            self._checkpoint_queue.append((adapter, tid, turn, started))
            if self._checkpoint_worker is None:
                self._checkpoint_worker = Thread(target=self._checkpoint_work, daemon=True)
                self._checkpoint_worker.start()
            self._checkpoint_ready.notify()

    def _checkpoint_work(self):
        while True:
            with self._checkpoint_ready:
                self._checkpoint_ready.wait_for(lambda: self._closed.is_set() or self._checkpoint_queue)
                if self._closed.is_set():
                    return
                adapter, tid, turn, started = self._checkpoint_queue.popleft()
            try:
                self._checkpoint_lifecycle(adapter, tid, turn, started)
            except Exception:  # noqa: BLE001 - Optional checkpoints must not stop lifecycle processing.
                _LOG.warning("Checkpoint lifecycle failed for %s", adapter.id)
            finally:
                if started:
                    with self._checkpoint_lock:
                        self._checkpoint_pending_starts -= 1

    def _checkpoint_acquire(self, gate):
        while not self._closed.is_set():
            if gate.acquire(timeout=0.1):
                return True
        return False

    def _checkpoint_lifecycle(self, adapter, tid, turn, started):
        # A terminal event can precede the start receipt. The worker (never
        # the relay) waits for receipt registration and processes events FIFO.
        gate = self._checkpoint_gate(("adapter", adapter.id))
        if not self._checkpoint_acquire(gate):
            return
        try:
            key = (*self._turn_key(adapter, tid), turn)
            with self._checkpoint_lock:
                run = self._checkpoint_runs.get(key)
            if started and run is None and (root := self._checkpoint_root(adapter, tid)) is not None:
                with self._checkpoint_lock:
                    self._checkpoint_runs[key] = (None, root, None)
        finally:
            gate.release()
        if started or run is None:
            return
        backend, root, before = run
        workspace_gate = self._workspace_gate(root)
        if not self._checkpoint_acquire(workspace_gate):
            return
        try:
            with self._checkpoint_lock:
                self._checkpoint_runs.pop(key, None)
                superseded = any(other[:2] == key[:2] for other in self._checkpoint_runs)
            if before is None or superseded or self._closed.is_set():
                return
            try:
                row = backend.create_checkpoint(root, key[1], turn, "after", before_tree=before, timeout=5)
            except (backend.GitOpError, OSError):
                return
            if row and not self._closed.is_set():
                value = AgentEvent(0, row["ts"], self.mesh_node_id, adapter.id, "turn.checkpoint",
                                   {"turn_id": turn, "checkpoint_seq": row["seq"]}, tid)
                wire.validate_agent_event(value.to_dict())
                self.events.publish(adapter.id, value)
        finally:
            workspace_gate.release()

    def _write_turn(self, adapter, tid, expected, write, *, request_id=None, start=False):
        replay = (adapter.id, request_id) if request_id is not None else None
        with self._turn_lock:
            ledger = self._receipts.get(adapter.id)
            if replay is not None and ledger is not None and (cached := ledger.get(request_id)) is not None:
                return dict(cached)
            key = self._turn_key(adapter, tid)
            pending = self._pending.get(replay)
            if pending is None:
                if key in self._busy:
                    raise AdapterError(409, "thread_busy", "Another thread write is in progress")
                if expected is not None and expected != self._turns.get(key, 0):
                    raise AdapterError(409, "stale_turn_seq", "Thread sequence has changed")
                if key is not None:
                    self._busy.add(key)
                if replay is not None:
                    self._pending[replay] = Future()
        if pending is not None:
            return dict(pending.result())
        try:
            result = write()
            with self._turn_lock:
                target = result.get("thread_id", tid) if isinstance(result, dict) else tid
                canonical = self._turn_key(adapter, target) or key
                seq = max(self._turns.get(key, 0), self._turns.get(canonical, 0)) + 1
                if canonical is not None:
                    self._turns[canonical] = seq
                if start:
                    result = dict(result, turn_seq=seq)
                    if replay is not None:
                        if ledger is None:
                            ledger = self._receipts.setdefault(adapter.id, IdempotencyLedger())
                        ledger.put(request_id, result)
                        self._pending.pop(replay).set_result(result)
                self._busy.discard(key)
                return result
        except BaseException as exc:
            with self._turn_lock:
                self._busy.discard(key)
                if replay is not None:
                    self._pending.pop(replay).set_exception(exc)
            raise

    def start_turn(self, adapter_id, payload):
        self._require_configured(adapter_id)
        adapter = self._adapter(adapter_id)
        expected = None
        if isinstance(payload, Mapping) and "expected_turn_seq" in payload:
            payload = dict(payload)
            expected = wire.validate_turn_seq(payload.pop("expected_turn_seq"))
        req = normalize_turn_request(payload)
        if req.attachments:
            raise AdapterError(400, "invalid_request", "Use media_ids instead of client attachments")

        def write():
            if not req.media_ids:
                return self._checkpoint_start(adapter, req)
            with self._media_lock:
                attachments = tuple(resolve_media(self._media, key) for key in req.media_ids)
            return self._checkpoint_start(adapter, replace(req, attachments=attachments))

        return self._write_turn(adapter, req.thread_id, expected, write, request_id=req.request_id, start=True)

    def steer_or_stop(self, adapter_id, thread_id, action, text="", *, expected_turn_seq=None):
        if action == "steer":
            self._require_configured(adapter_id)
        adapter = self._adapter(adapter_id)
        if expected_turn_seq is not None:
            expected_turn_seq = wire.validate_turn_seq(expected_turn_seq)
        write = (lambda: self._checkpoint_steer(adapter, thread_id, text)) if action == "steer" else (
            lambda: adapter.steer_or_stop(thread_id, action, text))
        return self._write_turn(adapter, thread_id, expected_turn_seq, write)

    def answer_approval(self, adapter_id, thread_id, request_id, decision):
        return self._adapter(adapter_id).answer_approval(thread_id, request_id, decision)

    def stream_events(self, since_seq=0, heartbeat_seconds=15.0, stop_event=None):
        return self.events.stream(since_seq, heartbeat_seconds, stop_event)

    def request(self, method, target, headers, body, *, trusted_git_remote=False):
        """Dispatch a trusted in-process request without HTTP transport authentication."""
        return dispatch(self, method, *split_target(target), headers, body, cached_health=True,
                        trusted_git_remote=trusted_git_remote)

    def _check_media_quota(self, incoming):
        if not is_plain_local(self._media):
            raise PermissionError("Unsafe media vault")
        count, size = 0, incoming

        def scan(entries, *, uploads=False):
            nonlocal count, size
            for entry in entries:
                info = os.lstat(entry.path)
                if getattr(info, "st_file_attributes", 0) & 0x400:
                    raise PermissionError("Unsafe media entry")
                if stat.S_ISDIR(info.st_mode) and uploads:
                    with os.scandir(entry.path) as children:
                        scan(children)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    count, size = count + 1, size + info.st_size
                    if count >= MAX_MEDIA_FILES or size > MAX_MEDIA_TOTAL:
                        raise DropError(413, "Media vault quota exceeded")
                else:
                    raise PermissionError("Unsafe media entry")

        with os.scandir(self._media) as entries:
            scan(entries, uploads=True)

    def save_media(self, filename, raw_bytes):
        if not isinstance(raw_bytes, bytes) or len(raw_bytes) > MAX_MEDIA:
            raise DropError(413, "Media exceeds size limit")
        name = clean_drop_name(filename)
        with self._media_lock:
            self._check_media_quota(len(raw_bytes))
            directory = Path(tempfile.mkdtemp(prefix="upload-", dir=self._media))
            path = directory / name
            try:
                with path.open("xb") as stream:
                    stream.write(raw_bytes)
            except BaseException:
                path.unlink(missing_ok=True)
                directory.rmdir()
                raise
        return {"media_id": directory.name, "name": name, "size": len(raw_bytes)}

    def read_artifact(self, kind, cap_id, *, remote=False):
        return (self.mesh_artifacts if remote else self.artifacts).read(kind, cap_id)

    def _drop_store(self):
        if self._drops is None:
            raise DropError(403, "Drop is disabled")
        return self._drops

    def drop_init(self, payload):
        return self._drop_store().init(payload)
    def drop_chunk(self, session_id, offset, size, source):
        return self._drop_store().chunk(session_id, offset, size, source)
    def drop_status(self, session_id):
        return self._drop_store().status(session_id)
    def drop_finish(self, session_id):
        return self._drop_store().finish(session_id)
    def drop_cancel(self, session_id):
        return self._drop_store().cancel(session_id)
    def drop_recent(self):
        files, truncated = recent_files(self._drop_store().directory)
        return {"files": files, "truncated": truncated}

    def drop_handoff(self, filename, *, read=False):
        directory = self._drop_store().directory
        try:
            if not read:
                return stage_drop_to_media(directory, filename, self, max_bytes=MAX_MEDIA)
            name, raw, mime = read_drop_file(directory, filename, max_bytes=MAX_MEDIA)
        except FileNotFoundError:
            raise AdapterError(404, "not_found", "Drop file not found") from None
        except ValueError as exc:
            if "max_bytes" in str(exc):
                raise DropError(413, "Drop file exceeds media size limit") from None
            raise DropError(400, "Invalid drop filename") from None
        except PermissionError:
            raise DropError(403, "Unsafe drop file") from None
        return 200, {"Content-Type": "application/octet-stream", "Cache-Control": "no-store",
                     "X-Content-Type-Options": "nosniff", "X-HyperADE-Media-Name": quote(name, safe=""),
                     "X-HyperADE-Media-Mime": mime}, raw

    def close(self):
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            adapters = tuple(self._adapters.values())
            worker = self._probe_thread
        checkpoint_worker = None
        ready = getattr(self, "_checkpoint_ready", None)
        if ready is not None:
            with ready:
                self._checkpoint_queue.clear()
                ready.notify_all()
                checkpoint_worker = getattr(self, "_checkpoint_worker", None)
        self.events.close()
        if self.extensions is not None:
            self.extensions.close()
        if self._drops is not None:
            self._drops.close()
        for adapter in adapters:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001 - Always close the remaining adapters.
                _LOG.warning("Adapter shutdown failed for %s", adapter.id)
        if worker is not None:
            worker.join(timeout=4)
        if checkpoint_worker is not None:
            checkpoint_worker.join(timeout=6)
