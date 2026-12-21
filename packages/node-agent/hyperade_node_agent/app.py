"""Shared node state and adapter operations, independent of HTTP."""

import logging
import os
import re
import stat
import tempfile
from collections import Counter, OrderedDict, deque
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from ipaddress import ip_network
from pathlib import Path, PurePosixPath, PureWindowsPath
from secrets import token_bytes, token_hex
from threading import TIMEOUT_MAX, Condition, Event, Lock, RLock, Thread
from time import monotonic
from urllib.parse import quote
from weakref import WeakValueDictionary

import hyperade_git_diff as git_diff
import hyperade_mesh_auth as mesh
import hyperade_protocol as wire
from hyperade_adapter_base import AdapterError, AgentAdapter, AgentEvent, IdempotencyLedger, normalize_turn_request, utc_now
from hyperade_adapter_base.protocol import ROOM_ADAPTERS
from hyperade_adapter_base.process import close_before
from hyperade_adapter_base.room_projection import compact_terminal
from hyperade_adapter_base.workspaces import workspace_request
from hyperade_artifact_sandbox import ArtifactStore
from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_drop import DropError, DropSessionStore, is_plain_local, recent_files
from hyperade_drop.outbox import Outbox
from hyperade_drop.protocol import clean_drop_name, plain_segment
from hyperade_loopback_auth.fs import ensure_state_dir, read_private, write_private
from hyperade_ops_dx import startup_path
from hyperade_ops_dx.handoff import read_drop_file, stage_drop_to_media

from . import __version__
from .agents import AgentManagement, _has_probe, read_agent_config
from .extensions import NodeExtensions
from .plugins import PluginRegistry
from .routes import dispatch, split_target
from .storage import create_workspace, resolve_media
from .terminal import TerminalManager, registered_workspace

MAX_MEDIA = 25 << 20
MAX_MEDIA_TOTAL, MAX_MEDIA_FILES = 128 << 20, 64
MAX_EVENT_FRAME = 512 << 10
MAX_THREAD_DETAIL = 3 << 20
_LOG = logging.getLogger(__name__)
_KEY_LOCK = Lock()


@dataclass(eq=False)
class _CheckpointTurn:
    adapter: AgentAdapter
    root: Path
    key: tuple | None
    turn_id: str | None = None
    base: str | None = None
    finishing: Future | None = None
    lock: Lock = field(default_factory=Lock)


def _checkpoint_id(key):
    return "\0".join(key)


def _check_approval(adapter, thread_id, request_id):
    from hyperade_adapter_codex.approvals import has_secret, require_reviewable

    # Consult the adapter, never the caller or a size-limited HTTP projection.
    if hasattr(type(adapter), "get_pending_approval"):
        return require_reviewable(adapter.get_pending_approval(thread_id, request_id))
    detail = adapter.get_thread(thread_id)
    if not isinstance(detail, dict) or detail.get("id", thread_id) != thread_id:
        raise AdapterError(404, "not_found", "Unknown approval thread")
    meta = {k: v for k, v in detail.items() if k != "messages"}
    bound_turn = bool(detail.get("turn_id") or detail.get("turnId")
                      or (type(detail.get("turn_seq")) is int and detail["turn_seq"] > 0))
    native_or_flag = (any(detail.get(k) for k in ("filtered", "truncated", "has_secret"))
                      or any(k in detail for k in ("questions", "method", "command", "tool_call", "options")))
    if "pending_approvals" not in detail and not bound_turn and not native_or_flag and not has_secret(meta):
        return  # Legacy adapters without a pending-list contract own the lookup.
    pending = detail.get("pending_approvals")
    if not isinstance(pending, list):
        raise AdapterError(403, "filtered_decision_blocked", "Missing approval details")
    matches = [p for p in pending if isinstance(p, dict)
               and (p.get("request_id") or p.get("approval_id")) == request_id]
    if not matches:
        raise AdapterError(404, "not_found", "No pending approval")
    require_reviewable(matches[0] if len(matches) == 1 else None)


def _git_file(root, name):
    policy = git_diff.policy
    if (policy.relative_path(name) != name or policy.is_sensitive_path(name)
            or any(map(sensitive_segment, name.split("/")))):
        raise ValueError("Unsafe Git file")
    return policy.target_info(root, name)


def _bounded_detail(detail):
    if len(wire.encode_json(detail)) <= MAX_THREAD_DETAIL:
        return detail
    messages = detail.get("messages", [])
    result = dict(detail, messages=[], truncated=True)
    remaining = MAX_THREAD_DETAIL - len(wire.encode_json(result))
    if remaining < 0:
        # A large non-message field (e.g. pending approvals) must not bypass the cap.
        for key in sorted(result.keys() - {"id", "turn_seq", "node_instance_id", "messages", "truncated"},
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
        # Reserve the SSE sequence prefix as well; losing a terminal can strand a live capability.
        if len(data) >= MAX_EVENT_FRAME - 64 and event.type in ("turn.completed", "turn.failed", "turn.stopped"):
            value["payload"] = compact_terminal(value["payload"])
            data = wire.encode_json(dict(value, node_id=self.node_id, adapter_id=adapter_id))[1:]
        with self._condition:
            seq = self._seq + 1
            prefix = b'id: %d\ndata: {"seq":%d,' % (seq, seq)
            size = len(prefix) + len(data) + 2
            if self._closed or size > MAX_EVENT_FRAME:
                return
            while len(self._events) == self._events.maxlen or self._bytes + size > 16 << 20:
                self._bytes -= self._events.popleft()[2]
            self._events.append((prefix, data, size, event.type))
            self._seq, self._bytes = seq, self._bytes + size
            self._condition.notify_all()

    def stream(self, since_seq=0, heartbeat_seconds=15.0, stop_event=None):
        return (AgentEvent(**wire.decode_json(frame.partition(b"\ndata: ")[2])) if frame else None
                for frame in self.frames(since_seq, heartbeat_seconds, stop_event))

    def frames(self, since_seq, heartbeat_seconds, stop_event=None, *, stop_when=None, event_types=None):
        if not 0 < heartbeat_seconds <= TIMEOUT_MAX:
            raise ValueError("Invalid heartbeat interval")
        with self._condition:
            if since_seq is None:
                since_seq = self._seq
            if type(since_seq) is not int or not self._seq - len(self._events) <= since_seq <= self._seq:
                raise AdapterError(409, "event_cursor_out_of_window", "Event cursor is outside the replay window")
        return self._stream(since_seq, heartbeat_seconds, stop_event, stop_when, event_types)

    def _stream(self, since_seq, heartbeat_seconds, stop_event, stop_when, event_types):
        def stopped():
            return (self._closed or (stop_event is not None and stop_event.is_set())
                    or (stop_when is not None and stop_when()))

        deadline = monotonic() + heartbeat_seconds
        while True:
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
            if event is not None:
                since_seq += 1
                if event_types is not None and event[3] not in event_types:
                    if monotonic() < deadline:
                        continue
                    event = None
            yield event[0] + event[1] + b"\n\n" if event else None
            deadline = monotonic() + heartbeat_seconds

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
                 custom_acp=(), embedded=False, auto_probe=True, outbox_dir=None, ephemeral_peer=None):
        self.node_id = wire.validate_node_id(node_id)
        self.instance_id = token_hex(8)
        self.name, self.icon, self.drop_enabled = name, icon, bool(drop_enabled)
        self.allowed_cidrs = tuple(str(ip_network(cidr)) for cidr in allowed_cidrs)
        self.data_dir = startup_path(data_dir if data_dir is not None else _default_data(node_id))
        self.drop_dir = startup_path(drop_dir if drop_dir is not None else self.data_dir / "drop")
        if outbox_dir:
            startup_path(outbox_dir)
        if allowed_roots is None:
            allowed_roots = (self.data_dir / "artifacts",)
        allowed_roots = (allowed_roots,) if isinstance(allowed_roots, (str, os.PathLike)) else tuple(allowed_roots)
        ext_dirs = tuple(ext_dirs or ())
        for root in allowed_roots:
            startup_path(root)
        for root in ext_dirs:
            startup_path(root, extension_root=True)
        self._media = self.data_dir / "media"
        for directory in (self.data_dir, self._media):
            ensure_state_dir(directory)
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
        self._embedded = embedded
        self.mesh_node_id = "host-" + derived.hex()[:24] if embedded else node_id
        self._pairing = mesh.PairingCodeManager(
            self.mesh_node_id, name, self.public_key, extra_lan_cidrs=mesh.node_pairing_cidrs(self.allowed_cidrs))
        self._peer_path = self.data_dir / "peers.json"
        try:
            self._peers = wire.decode_json(_read_state(self._peer_path, wire.DEFAULT_MAX_JSON_BYTES))
        except FileNotFoundError:
            self._peers = {}
        self._keys = {wire.validate_node_id(k): mesh.parse_public_key(v["public_key"]) for k, v in self._peers.items()}
        self._ephemeral_peers = {}
        if ephemeral_peer is not None:
            # Same signer ID as Gateway._self(pairing=True); never serialize this grant in _peers.
            peer_id = "hub-" + ephemeral_peer.hex()[:24]
            if peer_id in self._keys or ephemeral_peer in self._keys.values():
                raise ValueError("Conflicting ephemeral peer")
            self._ephemeral_peers[peer_id] = self._keys[peer_id] = ephemeral_peer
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
        self.artifacts, self.events = ArtifactStore(allowed_roots, node_id=node_id), NodeEventBus(self.mesh_node_id)
        self.mesh_artifacts = (ArtifactStore(allowed_roots, node_id=self.mesh_node_id)
                               if embedded else self.artifacts)
        self._adapters, self._health, self._lock, self._closing, self._closed = {}, {}, Lock(), Event(), Event()
        self._discovery_lock = RLock()
        self._agent_config = self.data_dir / "agent-config.json"
        self._adapter_paths, self._custom_acp, self._custom_acp_conflicts = read_agent_config(
            self._agent_config, custom_acp)
        self._auto_probe, self._skip_agy_permissions = auto_probe, False
        self._probe_locks = WeakValueDictionary()
        self._probe_generation, self._probe_thread = 0, None
        self._managed_custom, self._retired = {}, set()
        self.terminals = TerminalManager(self._terminal_workspace, env_for=self._terminal_env)
        self._turn_lock, self._turns, self._busy = Lock(), {}, set()
        self._room_threads = set()
        self._receipts, self._pending = {}, {}
        self._checkpoint_lock = Lock()
        self._checkpoint_turns, self._checkpoint_writes = set(), set()
        self._unbound_starts = 0
        self._handoff_origins = OrderedDict()
        self._outbox = self._drops = self._checkpoint_worker = self.extensions = None
        try:
            if self.drop_enabled and not self.drop_dir.exists():
                parent = next((p for p in self.drop_dir.parents if p.exists() or p.is_symlink()), None)
                if not all(map(plain_segment, self.drop_dir.parts[1:])) or not is_plain_local(parent):
                    raise DropError(400, "Unsafe receive directory")
                self.drop_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._outbox = (Outbox(outbox_dir or self.data_dir / "outbox", self.drop_dir,
                                   sensitive_segment=sensitive_segment) if self.drop_enabled else None)
            self._drops = DropSessionStore(self.drop_dir, node_id=node_id) if self.drop_enabled else None
            self.plugins = plugins if plugins is not None else PluginRegistry()
            self._checkpoint_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="checkpoint")
            if adapters is not None:
                for aid, adapter in adapters.items():
                    self._attach(aid, adapter)
            if ext_dirs and not embedded:
                self.extensions = NodeExtensions(self, ext_dirs)
            if adapters is None:
                Thread(target=self.discover_adapters, daemon=True).start()
            if self._drops is not None:
                Thread(target=self._reap, daemon=True).start()
        except BaseException:
            with suppress(BaseException):
                self.close()
            raise

    def _is_closing(self):
        closing = getattr(self, "_closing", None)
        return self._closed.is_set() or (closing is not None and closing.is_set())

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
            if self._is_closing():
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
        if not self._is_closing():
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
            paths = getattr(self, "_adapter_paths", {}).copy()
        rows = diagnostics(adapters, self._custom_acp if custom_acp is None else custom_acp, metadata, adapter_paths=paths)
        for row in rows:
            if row["id"] in retired:
                row.pop("reason_code", None)
                row.pop("reason_text", None)
                row.update(status="error", hint="此 ID 仍为旧会话保留；请另用一个 ID 或稍后重启。")
        return rows

    def rescan_adapters(self, *, custom_acp=None, skip_agy_permissions=None, run_probes=True):
        with self._discovery_lock:
            if self._is_closing():
                return []
            custom_acp = self._custom_acp if custom_acp is None else custom_acp
            skip_agy_permissions = self._skip_agy_permissions if skip_agy_permissions is None else skip_agy_permissions
            with self._lock:
                existing = tuple(self._adapters.items())
            self._discover_adapters(skip_agy_permissions, custom_acp)
            for aid, adapter in existing:
                with self._lock:
                    if aid in self._retired or self._is_closing():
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
            if self._is_closing():
                return []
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
            support = getattr(adapter, "policy_support", None)
            if not isinstance(support, dict):
                support = health.get("policy_support")
            if isinstance(support, dict):
                metadata["policy_support"] = dict(support)
                if support.get("workspace_auto") in ("enforced", "prompt_only"):
                    metadata["verifies_workspace_auto"] = True
            if _has_probe(adapter):
                metadata["probe_status"] = "unverified" if metadata["online"] else "not_installed"
            if health.get("steer_mode") in ("native", "restart"):
                metadata["steer_mode"] = health["steer_mode"]
            with self._workspace_lock:
                for path in self._workspaces.get(aid, ()):
                    if is_plain_local(Path(path)):
                        adapter.register_workspace(Path(path), is_plain_local)
                with self._lock:
                    if not self._is_closing() and aid not in self._adapters:
                        self._adapters[aid], self._health[aid] = adapter, metadata
                        Thread(target=self._relay, args=(aid, adapter), daemon=True).start()
                        return
        except BaseException:
            with suppress(BaseException):
                adapter.close()
            raise
        adapter.close()

    def _relay(self, aid, adapter):
        try:
            for event in adapter.stream_events(since_seq=0):
                if self._is_closing():
                    break
                if event.type in ("turn.completed", "turn.failed", "turn.stopped") and event.thread_id:
                    key = self._turn_key(adapter, event.thread_id)
                    with self._checkpoint_lock:
                        self.events.publish(aid, event)
                        for run in self._checkpoint_turns:
                            if run.adapter is adapter and run.key in (None, key) and not self._is_closing():
                                with suppress(RuntimeError):
                                    run.finishing = self._checkpoint_worker.submit(self._finish_checkpoint, run, event)
                else:
                    self.events.publish(aid, event)
        except Exception:  # noqa: BLE001 - Isolate adapter stream failures.
            _LOG.warning("Adapter event stream failed for %s", aid)
        finally:
            with self._lock:
                self._health[aid]["online"] = False
            with self._checkpoint_lock:
                for run in self._checkpoint_turns:
                    if run.adapter is adapter and not self._is_closing():
                        with suppress(RuntimeError):
                            run.finishing = self._checkpoint_worker.submit(self._finish_checkpoint, run)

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
        if (aid in self._ephemeral_peers or key in self._ephemeral_peers.values()
                or self._keys.get(aid, key) != key or any(k == key and n != aid for n, k in self._keys.items())):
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

    def accept_handshake_v2(self, payload):
        with self._peer_lock:
            reply, _ = self._acceptor.accept(mesh.ClientHelloV2(**payload))
            return asdict(reply)

    def revoke_peer(self, peer_id: str, *, session_id=None, notify=True) -> dict:
        peer_id = wire.validate_node_id(peer_id)
        with self._mesh_lock:
            with self._peer_lock:
                if session_id is not None:
                    session = self._sessions.get(session_id)
                    if session is None or session.peer_id != peer_id:
                        raise AdapterError(403, "forbidden", "Only the authenticated peer may revoke itself")
                if peer_id not in self._ephemeral_peers and peer_id in self._peers:
                    updated = {key: peer for key, peer in self._peers.items() if key != peer_id}
                    _write_state(self._peer_path, wire.encode_json(updated))
                    self._peers = updated
                self._keys.pop(peer_id, None)  # Includes in-memory SSH grants.
                count = self._sessions.revoke_peer(peer_id)
            self.events.wake()
            with self._lock:
                if origins := getattr(self, "_handoff_origins", None):
                    for hid in [k for k, entry in origins.items() if entry[1] == peer_id]:
                        del origins[hid]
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
            return {**self.public_health(), "icon": self.icon, "instance_id": self.instance_id,
                    "public_key": self.public_key, "drop_enabled": self.drop_enabled, "adapters": deepcopy({aid: row for aid, row in self._health.items() if aid not in self._retired}),
                    "extensions": extensions,
                    "capabilities": {"compute": False, "agents": bool(self._health),
                                     "drop": self.drop_enabled, "telemetry": True}}

    def status(self):
        return self.health()

    @staticmethod
    def _canonical_root(root):
        return os.path.normcase(os.path.realpath(os.fspath(root)))

    def _prune_handoff_origins(self, now):
        for hid in [k for k, entry in self._handoff_origins.items() if entry[4] <= now]:
            del self._handoff_origins[hid]

    def record_handoff_origin(self, handoff_id, root, caller_id, repo_ref, patch_sha256):
        if not isinstance(handoff_id, str) or not handoff_id or not isinstance(caller_id, str) or not caller_id:
            return
        canon = self._canonical_root(root)
        now = monotonic()
        with self._lock:
            if self._closing.is_set() or self._closed.is_set():
                return
            self._prune_handoff_origins(now)
            self._handoff_origins[handoff_id] = (canon, caller_id, deepcopy(repo_ref), patch_sha256, now + 3600.0)
            self._handoff_origins.move_to_end(handoff_id)
            while len(self._handoff_origins) > 256:
                self._handoff_origins.popitem(last=False)

    def verify_handoff_origin(self, handoff_id, root, caller_id, repo_ref, patch_sha256):
        if not isinstance(handoff_id, str) or not handoff_id or not isinstance(caller_id, str) or not caller_id:
            return False
        canon = self._canonical_root(root)
        now = monotonic()
        with self._lock:
            self._prune_handoff_origins(now)
            entry = self._handoff_origins.get(handoff_id)
            return entry is not None and entry[:4] == (canon, caller_id, repo_ref, patch_sha256)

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
        rows = [dict(row) for row in self._adapter(adapter_id).list_workspaces()]
        groups = {}
        for row in rows:
            # Opaque IDs are not filesystem roots for Git operations.
            if not row.get("path") and (os.path.isabs(row["id"]) or PureWindowsPath(row["id"]).is_absolute()):
                row["path"] = row["id"]
            if row.get("name"):
                groups.setdefault(row["name"].casefold(), []).append(row)
        for group in groups.values():
            if len(group) < 2:
                continue
            paths = [PurePosixPath((row.get("path") or row["id"]).replace("\\", "/")) for row in group]
            parents = Counter(path.parent for path in paths)
            labels = [(path.parent if parents[path.parent] == 1 else path).parts for path in paths]
            counts = Counter(parts[i:] for parts in labels for i in range(len(parts)))
            for row, parts in zip(group, labels):
                suffix = next((parts[i:] for i in reversed(range(len(parts))) if counts[parts[i:]] == 1), ())
                row["name"] += " · " + (str(PurePosixPath(*suffix)) if suffix else row["id"])
        return rows

    def workspace_files(self, adapter_id, workspace_id, q="", limit=40):
        from .workspace_files import suggest_files

        _, root = self._git_workspace(adapter_id, workspace_id)
        return suggest_files(root, q, limit)

    def _terminal_workspace(self, workspace_id):
        with self._lock:
            if self._is_closing():
                raise AdapterError(503, "closing", "Node is closing")
            adapters = [a for aid, a in self._adapters.items() if aid not in self._retired]
        return registered_workspace(adapters, workspace_id)

    def _terminal_env(self, path):
        try:
            from hyperade_git_ops import worktree_runtime_env
        except ImportError:
            return ()
        return worktree_runtime_env(path, self.data_dir)

    def _git_workspace(self, adapter_id, workspace_id, *, use_default=False, by_path=False):
        if not workspace_id and not use_default:
            raise AdapterError(400, "invalid_request", "Expected workspace_id")
        for row in self.list_workspaces(adapter_id):
            if isinstance(row.get("path"), str) and row["path"]:
                path = Path(row["path"])
                if by_path:
                    if path != Path(workspace_id):
                        continue
                elif not (use_default or row.get("id") == workspace_id
                          or adapter_id == "codex" and isinstance(workspace_id, str) and path == Path(workspace_id)):
                    continue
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
        if result.get("is_git_repo"):
            try:
                from hyperade_git_ops import GitOpError, merge_status
            except ImportError:
                pass
            else:
                # A read-only node need not meet the stricter write-side policy.
                with suppress(GitOpError, OSError):
                    result.update(merge_status(path))
        return dict(result, workspace_id=workspace_id, workspace_name=row["name"])

    def git_diff(self, adapter_id, workspace_id, rel_path, scope, include_untracked):
        if scope not in ("all", "staged", "unstaged") or include_untracked not in ("0", "1"):
            raise AdapterError(400, "invalid_request", "Invalid Git diff options")
        _, path = self._git_workspace(adapter_id, workspace_id)
        policy = git_diff.policy
        redacted = dict(diff="", redacted=True, additions=0, deletions=0, binary=False, truncated=False)

        def sensitive(name):
            return policy.is_sensitive_path(name) or any(map(sensitive_segment, name.replace("\\", "/").split("/")))

        try:
            selected = policy.relative_path(rel_path) if rel_path else None
            if selected is not None and sensitive(selected):
                policy.target_info(path, selected)
                git = git_diff.reader._Git(policy.workspace_path(path), 3.0)
                entry = dict(path=selected, orig_path=None, untracked=False, **redacted)
                return dict(workspace_id=workspace_id, scope=scope, files=[entry], **redacted,
                            git_available=git.available, is_git_repo=git.prepare())
            # Only the reader can prove a public former child is now hidden by a file rename.
            result = git_diff.workspace_diff(path, rel_path=selected, scope=scope,
                                             include_untracked=include_untracked == "1", max_bytes=262144)
        except git_diff.GitReadError:
            raise AdapterError(500, "git_read_failed", "Git read failed") from None
        except ValueError:
            raise AdapterError(400, "invalid_request", "Invalid Git diff path") from None
        files = result.get("files") or ()
        masked = False
        for row in files:
            if any(name and sensitive(name) for name in (row.get("path"), row.get("orig_path"))):
                row.update(redacted)
                masked = True
        if masked:
            result.update(redacted=True, diff="".join(row.get("diff", "") for row in files),
                          binary=any(row.get("binary") for row in files),
                          **{k: sum(row.get(k, 0) for row in files) for k in ("additions", "deletions")})
        return dict(result, workspace_id=workspace_id)

    def git_action(self, adapter_id, workspace_id, action, **options):
        import hyperade_git_ops as ops

        self._require_configured(adapter_id)
        if action == "pr/status":
            if workspace_id is not None:
                _, root = self._git_workspace(adapter_id, workspace_id)
                return ops.pr_status(root)
            return ops.pr_status(*(r["path"] for r in self.list_workspaces(adapter_id) if r.get("path")))
        _, root = self._git_workspace(adapter_id, workspace_id)
        if action in ("merge", "merge/abort"):
            main, task, branch = ops.merge_target(root, self.data_dir, options.get("source_branch"),
                                                   abort=action == "merge/abort")
            with self._exclusive_workspaces((root, main, task)):
                if action == "merge/abort":
                    return ops.abort_merge(main, branch)
                return ops.merge(main, branch, target_branch=options["target_branch"], check=_git_file)
        with self._exclusive_workspace(root):
            if action == "push":
                return ops.push(root, **options)
            if action == "pr":
                return ops.create_pr(root, **options)
            operation = {"stage": ops.stage, "unstage": ops.unstage, "discard": ops.discard,
                         "discard/undo": ops.undo_discard, "commit": ops.commit}[action]
            return operation(root, check=_git_file, **options)

    def _workspace_state(self, adapter_id, path=None, *, removed=()):
        if removed:
            updated = {aid: [p for p in paths if not any(Path(p).is_relative_to(root) for root in removed)]
                       for aid, paths in self._workspaces.items()}
        else:
            paths = [*self._workspaces.get(adapter_id, ()), str(path)]
            updated = self._workspaces | {adapter_id: list(dict.fromkeys(paths))}
        data = wire.encode_json(updated)
        if len(data) > wire.DEFAULT_MAX_JSON_BYTES:
            raise AdapterError(409, "workspace_registry_full", "Workspace registry is full")
        return updated, data

    def worktrees(self, adapter_id, workspace_id, action, **options):
        import hyperade_git_ops as ops

        _, root = self._git_workspace(adapter_id, workspace_id)
        if action == "list":
            return ops.list_worktrees(root, self.data_dir)
        self._require_configured(adapter_id)
        adapter = self._adapter(adapter_id)
        with self._workspace_lock:
            if action == "create":
                register = getattr(adapter, "register_workspace", None)
                if register is None:
                    raise AdapterError(400, "unsupported", "Adapter cannot register worktrees")
                path = ops.worktree_path(root, self.data_dir, options.get("task_id"))
                updated, data = self._workspace_state(adapter_id, path)
                options["task_id"] = path.name
                result = ops.create_worktree(root, self.data_dir, expected_path=path, **options)
            elif action in ("delete", "prune"):
                if action == "delete":
                    path = ops.worktree_path(root, self.data_dir, options["task_id"])
                    with self._exclusive_workspace(path):
                        result = ops.delete_worktree(root, self.data_dir, **options)
                    removed = [path]
                else:
                    # Reserve the repository's worktree directory, including nested turn leases.
                    with self._exclusive_workspace(ops.worktree_path(root, self.data_dir).parent):
                        result = ops.prune_merged_worktrees(root, self.data_dir, **options)
                    removed = [Path(r["path"]) for r in result["pruned"] + result["skipped"] if r.get("ok")]
                    if not removed:
                        return result
                updated, data = self._workspace_state(adapter_id, removed=removed)
                for path in removed:
                    for attached in self._adapters.values():
                        if unregister := getattr(attached, "unregister_workspace", None):
                            unregister(path)
            else:
                raise ValueError("Unknown worktree action")
            _write_state(self._workspace_path, data)
            self._workspaces = updated
            if action == "create":
                workspace = register(path, is_plain_local)
                result.update(workspace=workspace, workspace_id=workspace["id"])
            return result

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
            updated, data = self._workspace_state(adapter_id, path)
            initialized = create_workspace(parent, name, git_init)
            _write_state(self._workspace_path, data)
            self._workspaces = updated
            return dict(register(path, is_plain_local), git_initialized=initialized)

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
        inst = getattr(self, "instance_id", None)
        return _bounded_detail(dict(detail, turn_seq=seq, **({"node_instance_id": inst} if inst else {})))

    @staticmethod
    def _turn_key(adapter, tid):
        if tid is not None:
            resolve = getattr(adapter, "thread_key", None)
            return adapter.id, resolve(tid) if resolve else tid

    def _binding_path(self, key):
        return self.data_dir / ("checkpoint-" + sha256(_checkpoint_id(key).encode()).hexdigest() + ".json")

    def _thread_workspace(self, adapter, tid, thread):
        if workspace := thread.get("workspace_id"):
            return self._git_workspace(adapter.id, workspace)
        # Native history (notably ACP) can omit cwd after a restart. A binding
        # identifies a path, never grants access to a deregistered workspace.
        try:
            saved = wire.decode_json(_read_state(self._binding_path(self._turn_key(adapter, tid)), 32768))
        except FileNotFoundError:
            return None
        return self._git_workspace(adapter.id, saved, by_path=True)

    def _claim_workspaces(self, roots, turn=None, *, prepare=False):
        def overlaps(path):
            return any(root.is_relative_to(path) or path.is_relative_to(root) for root in roots)

        busy = AdapterError(409, "thread_busy", "Workspace has an active turn")
        writing = turn is None or prepare
        roots = set(roots) - {None}
        while True:
            with self._checkpoint_lock:
                # A primary checkout can contain the node's entire worktree directory.
                roots = {root for root in roots if roots.isdisjoint(root.parents)}
                if (writing and self._unbound_starts) or any(map(overlaps, self._checkpoint_writes)):
                    raise busy
                for active in self._checkpoint_turns:
                    if overlaps(active.root) or turn and turn.key and turn.key == active.key:
                        break
                else:
                    if turn:
                        self._checkpoint_turns.add(turn)
                    if writing:
                        self._checkpoint_writes.update(roots)
                    return roots
                pending = active.finishing
                check = not pending or pending.done()
                if check:
                    # An overflowing adapter queue can lose the terminal event.
                    # Never probe a half-dispatched turn or an ACP restart.
                    if not active.key or active.lock.locked():
                        raise busy
                    pending = active.finishing = self._checkpoint_worker.submit(self._finish_checkpoint, active)
            pending.result()
            with self._checkpoint_lock:
                if check and active in self._checkpoint_turns and active.finishing is pending:
                    raise busy

    @contextmanager
    def _exclusive_workspaces(self, roots):
        held = self._claim_workspaces(roots)
        try:
            yield
        finally:
            with self._checkpoint_lock:
                self._checkpoint_writes.difference_update(held)

    def _exclusive_workspace(self, root):
        return self._exclusive_workspaces((root,))

    def checkpoints(self, aid, tid, action, seq=None):
        import hyperade_git_ops as ops

        adapter = self._adapter(aid)
        workspace = self._thread_workspace(adapter, tid, adapter.get_thread(tid))
        if not workspace:
            raise AdapterError(400, "invalid_request", "Expected workspace_id")
        _, root = workspace
        key = _checkpoint_id(self._turn_key(adapter, tid))
        if action == "list":
            return ops.list_checkpoints(root, key)
        if action == "diff":
            return ops.checkpoint_diff(root, key, seq, reader=git_diff.reader)
        if action != "restore":
            raise ValueError("Unknown checkpoint action")
        self._require_configured(aid)

        def restore():
            with self._exclusive_workspace(root):
                thread = adapter.get_thread(tid)
                actual = self._thread_workspace(adapter, tid, thread)
                if thread.get("running") or not actual or actual[1] != root:
                    raise AdapterError(409, "thread_busy", "Workspace has an active turn")
                return ops.restore_checkpoint(root, key, seq)

        return self._write_turn(adapter, tid, None, restore)

    def _auto_workspace(self, adapter, req):
        """Resolve the exact registered checkout, never an implicit default or a sibling."""
        wid = req.workspace_id
        try:
            import hyperade_git_ops as ops
        except ModuleNotFoundError:
            return None
        try:
            if req.thread_id:
                thread = adapter.get_thread(req.thread_id)
                if not isinstance(thread, dict) or thread.get("id") != req.thread_id:
                    return None
                bound = self._thread_workspace(adapter, req.thread_id, thread)
                if bound is None:
                    return None
                row, root = bound
                if wid is not None and self._git_workspace(adapter.id, wid)[1] != root:
                    return None
            else:
                row, root = self._git_workspace(adapter.id, wid)
            if (root.parent.parent == self.data_dir / "worktrees" and is_plain_local(root) and root.resolve() == root
                    and any(t["is_hyperade"] and Path(t["path"]) == root for t in ops.list_worktrees(root, self.data_dir))):
                return row, root
        except (AdapterError, ops.GitOpError, OSError, ValueError, TypeError, KeyError, RuntimeError):
            return None

    def _start_checkpoint(self, adapter, req, prepare_workspace=None, *, workspace=None):
        try:
            import hyperade_git_ops as ops
        except ModuleNotFoundError:
            if prepare_workspace:
                raise AdapterError(503, "git_ops_unavailable", "Git operations are unavailable") from None
            return adapter.start_turn(req)

        try:
            if workspace:
                req = replace(req, workspace_id=workspace[0]["id"])
            elif req.workspace_id:
                workspace = self._git_workspace(adapter.id, req.workspace_id)
            elif req.thread_id:
                thread = adapter.get_thread(req.thread_id)
                workspace = self._thread_workspace(adapter, req.thread_id, thread)
                if workspace and not thread.get("workspace_id"):
                    req = replace(req, workspace_id=workspace[0]["id"])
            if not workspace and adapter.id != "codex":
                workspace = self._git_workspace(adapter.id, None, use_default=True)
        except (AdapterError, OSError, ValueError):
            workspace = None
        if not workspace:
            if prepare_workspace:
                raise AdapterError(404, "not_found", "Workspace not found")
            if adapter.id != "codex":
                return adapter.start_turn(req)
            # Codex chooses the cwd. Exclude writes until the actual binding is
            # visible, without holding the shared lock across adapter calls.
            with self._checkpoint_lock:
                if self._checkpoint_writes:
                    raise AdapterError(409, "thread_busy", "A workspace write is in progress")
                self._unbound_starts += 1
            try:
                result = adapter.start_turn(req)
                if not (tid := result.get("thread_id")):
                    return result
                try:
                    thread = adapter.get_thread(tid)
                    if thread.get("running") and thread.get("workspace_id"):
                        _, root = self._git_workspace(adapter.id, thread["workspace_id"])
                        run = _CheckpointTurn(adapter, root, self._turn_key(adapter, tid), result.get("turn_id"))
                        with self._checkpoint_lock:
                            self._checkpoint_turns.add(run)
                except (AdapterError, OSError, ValueError):
                    pass
                return result
            finally:
                with self._checkpoint_lock:
                    self._unbound_starts -= 1

        _, root = workspace
        run = _CheckpointTurn(adapter, root, self._turn_key(adapter, req.thread_id))
        with run.lock:
            # Reserve both leases so early terminal events still see the turn.
            self._claim_workspaces((root,), run, prepare=bool(prepare_workspace))
            try:
                with prepare_workspace(root) if prepare_workspace else nullcontext():
                    if env := ops.worktree_runtime_env(root, self.data_dir):
                        req = replace(req, worktree_env=env)
                    if (root / ".git").exists():
                        try:
                            run.base = ops.snapshot_tree(root)
                        except (ops.GitOpError, OSError, ValueError):
                            _LOG.warning("Before checkpoint unavailable for %s", adapter.id)
                    result = adapter.start_turn(req)
                    if prepare_workspace and (not result.get("thread_id") or result.get("accepted") is False):
                        raise AdapterError(409, "turn_rejected", "Target adapter rejected the handoff")
                    run.turn_id = result.get("turn_id")
                    run.key = self._turn_key(adapter, result.get("thread_id", req.thread_id))
            except BaseException:
                with self._checkpoint_lock:
                    self._checkpoint_turns.remove(run)
                raise
            finally:
                if prepare_workspace:
                    # Downgrade only after preparation (including rollback) exits.
                    with self._checkpoint_lock:
                        self._checkpoint_writes.remove(root)
            if not run.key or result.get("accepted") is False:
                with self._checkpoint_lock:
                    self._checkpoint_turns.remove(run)
            elif run.base:
                # Only bind the pre-dispatch tree once the adapter accepts the turn.
                try:
                    ops.create_checkpoint(root, _checkpoint_id(run.key), tree=run.base)
                    _write_state(self._binding_path(run.key), wire.encode_json(str(root)))
                except (ops.GitOpError, OSError, ValueError):
                    _LOG.warning("Could not bind checkpoint for %s", adapter.id)
            return result

    def _finish_checkpoint(self, run, event=None):
        import hyperade_git_ops as ops

        # A terminal can precede the start receipt or arrive mid ACP restart.
        while not run.lock.acquire(timeout=0.05):
            if self._is_closing():
                return
        try:
            if self._is_closing():
                return
            with self._checkpoint_lock:
                if run not in self._checkpoint_turns:
                    return
            adapter = run.adapter
            tid = event.thread_id if event else run.key[1]
            terminal = event.payload.get("turn_id") if event else None
            if run.key != self._turn_key(adapter, tid) or terminal and run.turn_id and run.turn_id != terminal:
                return
            keep_active = False
            try:
                if not terminal:
                    keep_active = adapter.get_thread(tid).get("running") is not False
                if keep_active or not run.base or self._is_closing():
                    return
                row = ops.create_checkpoint(run.root, _checkpoint_id(run.key), "after", base_tree=run.base)
                if row:
                    self.events.publish(adapter.id, AgentEvent(0, utc_now(), self.node_id, adapter.id,
                                        "turn.checkpoint", dict(row, turn_id=run.turn_id), tid))
            except AdapterError as exc:
                keep_active = event is None and exc.status != 404 and self._health[adapter.id]["online"]
            except (ops.GitOpError, OSError, ValueError):
                _LOG.warning("After checkpoint unavailable for %s", adapter.id)
            finally:
                if not keep_active:
                    with self._checkpoint_lock:
                        self._checkpoint_turns.remove(run)
        finally:
            run.lock.release()

    def _write_turn(self, adapter, tid, expected, write, *, request_id=None, start=False, room=False, steer=False,
                    policy="default"):
        replay = (adapter.id, request_id) if request_id is not None else None
        with self._turn_lock:
            ledger = self._receipts.get(adapter.id)
            cached = ledger.get(request_id) if replay is not None and ledger is not None else None
            pending = self._pending.get(replay)
            if (prior := cached or pending) and prior[0] != policy:
                raise AdapterError(409, "request_policy_conflict", "Request ID already bound to another execution policy")
            if cached:
                return dict(cached[1])
            key = self._turn_key(adapter, tid)
            if pending is None:
                if key in self._busy:
                    raise AdapterError(409, "thread_busy", "Another thread write is in progress")
                if expected is not None and expected != self._turns.get(key, 0):
                    raise AdapterError(409, "stale_turn_seq", "Thread sequence has changed")
                if key is not None:
                    self._busy.add(key)
                if replay is not None:
                    self._pending[replay] = policy, Future()
        if pending is not None:
            return dict(pending[1].result())
        try:
            result = write()
            with self._turn_lock:
                target = result.get("thread_id", tid) if isinstance(result, dict) else tid
                canonical = self._turn_key(adapter, target) or key
                # A Room steer stays inside the original lease, including a Claude process replacement.
                seq = max(self._turns.get(key, 0), self._turns.get(canonical, 0))
                if not (steer and key in self._room_threads and canonical == key):
                    seq += 1
                    self._room_threads.discard(key)
                    if canonical is not None:
                        self._room_threads.discard(canonical)
                        if room:
                            self._room_threads.add(canonical)
                if canonical is not None:
                    self._turns[canonical] = seq
                if start:
                    result = dict(result, turn_seq=seq, node_instance_id=self.instance_id)
                    if replay is not None:
                        if ledger is None:
                            ledger = self._receipts.setdefault(adapter.id, IdempotencyLedger())
                        ledger.put(request_id, (policy, result))
                        self._pending.pop(replay)[1].set_result(result)
                elif isinstance(result, dict) and result.get("mode") == "restart":
                    result = dict(result, turn_seq=seq, node_instance_id=self.instance_id)
                self._busy.discard(key)
                return result
        except BaseException as exc:
            with self._turn_lock:
                self._busy.discard(key)
                if replay is not None:
                    self._pending.pop(replay)[1].set_exception(exc)
            raise

    def start_turn(self, adapter_id, payload, *, prepare_workspace=None, room_mcp=None, allow_full_access: bool = False):
        self._require_configured(adapter_id)
        adapter = self._adapter(adapter_id)
        expected = None
        if isinstance(payload, Mapping) and "expected_turn_seq" in payload:
            payload = dict(payload)
            expected = wire.validate_turn_seq(payload.pop("expected_turn_seq"))
        req = normalize_turn_request(payload, room_mcp=room_mcp)
        if req.execution_policy == "full_access" and not (self._embedded and allow_full_access is True):
            raise AdapterError(403, "owner_loopback_required", "Direct local desktop owner required")
        explicit = req.execution_policy != "default" or isinstance(payload, Mapping) and "execution_policy" in payload
        if explicit:
            support = self.adapter_metadata(adapter_id).get("policy_support")
            level = support.get(req.execution_policy) if isinstance(support, dict) else None
            if req.execution_policy != "default" and level not in ("enforced", "prompt_only"):
                raise AdapterError(400, "unsupported_policy", "Adapter does not support requested execution policy")
        if req.room_mcp and (adapter_id not in ROOM_ADAPTERS or prepare_workspace):
            raise AdapterError(403, "forbidden", "Room launch requires a local Room adapter")
        if req.attachments:
            raise AdapterError(400, "invalid_request", "Use media_ids instead of client attachments")

        def write():
            turn = req
            workspace = None
            if req.execution_policy == "workspace_auto":
                workspace = self._auto_workspace(adapter, req)
                if not workspace:
                    raise AdapterError(400, "worktree_required_for_auto", "A managed worktree is required")
            if req.media_ids:
                with self._media_lock:
                    attachments = tuple(resolve_media(self._media, key) for key in req.media_ids)
                turn = replace(req, attachments=attachments)
            result = self._start_checkpoint(adapter, turn, prepare_workspace, workspace=workspace)
            if explicit:
                return dict(result, execution_policy=req.execution_policy,
                            policy_enforcement="enforced" if level == "enforced" else "prompt_only")
            return result

        return self._write_turn(adapter, req.thread_id, expected, write, request_id=req.request_id,
                                start=True, room=req.room_mcp is not None, policy=req.execution_policy)

    def steer_or_stop(self, adapter_id, thread_id, action, text="", *, expected_turn_seq=None):
        if action == "steer":
            self._require_configured(adapter_id)
        adapter = self._adapter(adapter_id)
        if expected_turn_seq is not None:
            expected_turn_seq = wire.validate_turn_seq(expected_turn_seq)

        @contextmanager
        def checkpoint(lock):
            # A stop must not queue behind a checkpoint probing the very adapter
            # being stopped. Report contention before dispatch, with the lease intact.
            if not lock.acquire(blocking=action != "stop"):
                raise AdapterError(409, "thread_busy", "Checkpoint in progress")
            try:
                yield
            finally:
                lock.release()

        def write():
            key = self._turn_key(adapter, thread_id)
            with checkpoint(self._checkpoint_lock):
                run = next((r for r in self._checkpoint_turns if r.key == key), None)
            with checkpoint(run.lock) if run else nullcontext():
                if self._is_closing():
                    raise AdapterError(503, "node_closing", "Node is shutting down")
                result = adapter.steer_or_stop(thread_id, action, text)
                if run and result and result.get("mode") == "restart":
                    run.turn_id = result["turn_id"]
                return result

        return self._write_turn(adapter, thread_id, expected_turn_seq, write, steer=action == "steer")

    def answer_approval(self, adapter_id, thread_id, request_id, decision):
        adapter = self._adapter(adapter_id)
        if decision not in ("decline", "cancel"):
            _check_approval(adapter, thread_id, request_id)
        return adapter.answer_approval(thread_id, request_id, decision)

    def stream_events(self, since_seq=0, heartbeat_seconds=15.0, stop_event=None):
        return self.events.stream(since_seq, heartbeat_seconds, stop_event)

    def request(self, method, target, headers, body, *, allow_drop_share=False, room_mcp=None, allow_full_access=False):
        """Dispatch a trusted in-process request without HTTP transport authentication."""
        return dispatch(self, method, *split_target(target), headers, body, cached_health=True,
                        allow_drop_share=allow_drop_share, room_mcp=room_mcp, allow_full_access=allow_full_access)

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

    @property
    def outbox(self):
        if self._outbox is None:
            raise DropError(403, "Drop is disabled")
        return self._outbox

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
        self.close_until(None)

    def close_until(self, deadline):
        if closing := getattr(self, "_closing", None):
            closing.set()
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            if (origins := getattr(self, "_handoff_origins", None)) is not None:
                origins.clear()
            adapters = tuple(self._adapters.values())
            worker = self._probe_thread
        self.events.close()
        if terminals := getattr(self, "terminals", None):
            terminals.close()
        if self.extensions is not None:
            self.extensions.close()
        if self._drops is not None:
            self._drops.close()
        for adapter in adapters:
            try:
                close_before(adapter, deadline)
            except Exception:  # noqa: BLE001 - Always close the remaining adapters.
                _LOG.warning("Adapter shutdown failed for %s", adapter.id)
        if worker is not None:
            worker.join(timeout=4 if deadline is None else max(0.0, min(4, deadline - monotonic())))
        if worker_pool := getattr(self, "_checkpoint_worker", None):
            worker_pool.shutdown(wait=False, cancel_futures=True)
