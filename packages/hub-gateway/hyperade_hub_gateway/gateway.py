"""Registry, dispatch, and one replayable event sequence across node sources."""

import http.client
import ipaddress
import logging
import os
import re
import secrets
import socket
import sqlite3
import tempfile
from collections import OrderedDict, deque
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
from itertools import islice
from pathlib import Path
from threading import Condition, Event, Lock, RLock, Thread, get_ident, local
from time import monotonic, time
from urllib.parse import quote, unquote, urlencode

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_adapter_base.blocks import redact
from hyperade_adapter_base.protocol import ROOM_ADAPTERS, reject_room_fields
from hyperade_adapter_base.probe import stop_probe_on
from hyperade_adapter_base.process import close_before
from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment
from hyperade_loopback_auth import current
from hyperade_loopback_auth.fs import ensure_state_dir, instance_lock, write_private
from hyperade_mesh_auth import (
    aead,
    format_public_key,
    generate_keypair,
    is_allowed_ip,
    public_key_from_seed,
)
from hyperade_ops_dx.handoff import plan_cross_node_handoff
from hyperade_ops_dx.launcher import web_cache_error
from hyperade_ops_dx.second_look import run_second_look
from hyperade_ops_dx.task_handoff import project_handoff_provenance
from hyperade_ops_dx.usage_ledger import classify_quota_failure, summarize_thread_usage
from hyperade_protocol import (
    ADAPTER_IDS,
    DEFAULT_ALLOWED_CIDRS,
    HEARTBEAT_INTERVAL,
    decode_json,
    encode_json,
    validate_adapter_id,
    validate_ext_id,
    validate_node_id,
    validate_nodes_registry,
)
from hyperade_protocol.constants import OUTBOX_DELETE_PATH, WORKTREE_DELETE_PATH
from hyperade_protocol.extensions import extension_query, extension_subpath
from hyperade_protocol.listeners import stop_listener, tailnet_ipv4
from hyperade_qr import build_mobile_connect_url, mobile_connect_qr
from hyperade_state_store import StateStore, events, inbox, rooms, search, summary, tasks
from hyperade_state_store.artifacts import strip_artifacts
from hyperade_state_store.db import add_clip, delete_clip, list_clips

from . import inbox_service
from .access import AccessVerifier
from .approvals import ExternalApprovalStore
from .auth_tiers import check_turn_execution_policy, policy_enforcement, turn_adapter_meta
from .assets import AssetCache
from .automations import Automations
from .demo import DemoNode
from .ephemeral import EphemeralManager, EphemeralNode
from .onboarding import SetupOnboarding
from .local import EmbeddedNode, UnavailableNode, create_local_node, object_body
from .notify import NotifyStore
from .paths import INSTANCE_LOCK, read_registry, startup_paths
from .remote import (JSON, JSON_LIMIT, MEDIA_LIMIT, PREFIX, CursorReset, RemoteNode, adapter_allowlist,
                     check_pairing_transport, drop_media_name, pair_remote_node, reply, snapshot_capabilities,
                     snapshot_compute, valid_media_mime, validate_reverse_peer)
from .room_broker import RoomBroker
from .room_runner import RoomRunner
from .ssh_nodes import SshNodeManager
from .stt import ComposerStore
from .tailscale import TAILNET, discover_peers
from .theme import ThemeStore
from .updater import UpdateManager

logger = logging.getLogger(__name__)


class MissingHubIdentity(ValueError):
    """A registry with remote peers needs the original signing identity."""


class HubDatabaseTooNew(ValueError):
    """StateStore refused a schema from a newer Hub."""


_NODE = r"/api/nodes/([a-z0-9][a-z0-9_-]{0,31})"
_ROUTE = re.compile(
    _NODE + r"(/(?:agents/[^/]+/"
    r"(?:health|probe|workspaces|worktrees(?:/prune)?|models|threads(?:/[^/]+(?:/(?:steer|stop|approve))?)?|turns|git/(?:summary|diff))|"
    r"agents/(?:setup|rescan|path|custom-acp)|"
    r"artifacts/(?:img|html|file)/[a-z0-9_-]+|media|drop/(?:init|chunk|finish|cancel|recent|status)|"
    r"drop/(?:outbox(?:/share)?|download/[a-f0-9]{32})|"
    r"ext/[^/]+/[^?]+))"
)
WORKTREE_DELETE = re.compile(_NODE + f"({WORKTREE_DELETE_PATH})")
TERMINAL_ROUTE = re.compile(_NODE + r"/terminals(?:/([^/]+)(?:/(stream|input|resize))?)?")
TERMINAL_HEADERS = {"Content-Type": "text/event-stream", "Cache-Control": "no-store",
                    "Connection": "close", "X-Accel-Buffering": "no"}
OUTBOX_DELETE = re.compile(_NODE + f"({OUTBOX_DELETE_PATH})")
OUTBOX_NOTIFY = re.compile(_NODE + r"/drop/outbox/([0-9a-f]{32})/notify")
THREAD_EXPORT = re.compile(_NODE + r"/agents/[^/]+/threads/[^/]+/export")
THREAD_SECOND_LOOK = re.compile(_NODE + r"/agents/([^/]+)/threads/([^/]+)/second-look")
FILES_ROUTE = re.compile(_NODE + r"(/agents/[a-z0-9][a-z0-9_-]{0,31}/files)")
CHECKPOINT_ROUTE = re.compile(
    _NODE + r"(/agents/[a-z0-9][a-z0-9_-]{0,31}/threads/[^/]+/"
    r"checkpoints(?:/[1-9][0-9]{0,9}/(?:diff|restore))?)"
)
GIT_ACTION_ROUTE = re.compile(
    _NODE + r"(/agents/[a-z0-9][a-z0-9_-]{0,31}/git/"
    r"(?:stage|unstage|discard(?:/undo)?|commit|merge(?:/abort)?|push|pr(?:/status)?))"
)
AGENT_MANAGEMENT = re.compile(r"/agents/(?:setup|rescan|path|custom-acp|[a-z0-9][a-z0-9_-]{0,31}/probe)")


def _failure_error(payload):
    turn = payload.get("turn")
    nested = turn.get("error") if isinstance(turn, dict) else None
    codes, messages = [], []
    for error in (payload, payload.get("error") or payload.get("last_error"), nested):
        if isinstance(error, str):
            messages.append(error)
        if not isinstance(error, dict):
            continue
        info = error.get("codexErrorInfo")
        if isinstance(info, dict):
            # Codex may tag a status with its error variant, e.g. httpConnectionFailed.
            for detail in (info, *info.values()):
                if isinstance(detail, dict) and type(detail.get("httpStatusCode")) in (int, str):
                    codes.append(detail["httpStatusCode"])
        for field in ("code", "error_code", "status", "httpStatusCode", "codexErrorInfo"):
            value = error.get(field)
            if type(value) in (int, str):
                codes.append(re.sub(r"(?<=[a-z])(?=[A-Z])", "_", value) if isinstance(value, str) else value)
        for field in ("message", "additionalDetails"):
            if isinstance(error.get(field), str):
                messages.append(error[field])
    # A generic outer failure code must not mask an explicit provider status.
    code = next((c for c in codes if classify_quota_failure(c, None).is_quota_error), codes[0] if codes else None)
    return code, "\n".join(messages) or None


def _drop_enabled(node):
    if isinstance(node, DemoNode):
        return True
    if isinstance(node, RemoteNode):
        return node.drop_enabled
    if isinstance(node, EmbeddedNode):
        return bool(node.app.drop_enabled)
    return bool(getattr(node, "drop_enabled", False))


def classify_transport(ip):
    """Label a literal address; this does not authorize direct pairing."""
    address = ipaddress.ip_address(ip)
    if address.is_loopback:
        return "loopback"
    return "tailscale" if is_allowed_ip(str(address), TAILNET) else "lan"


def _lan_source_ip(ip, port):
    family = socket.AF_INET6 if ipaddress.ip_address(ip).version == 6 else socket.AF_INET
    # UDP connect selects the outgoing interface without sending any data.
    with socket.socket(family, socket.SOCK_DGRAM) as route:
        route.connect((ip, port))
        return route.getsockname()[0]


def _handshake_error(code):
    # A transport exception can include addresses, credentials or peer-supplied text.
    if code in ("optional_crypto_required", "encryption_required", "peer_key_conflict", "node_id_already_registered"):
        return code
    return "handshake_failed"


def _handshake_fields(available, *, online=False, error=None, transport=None):
    if online:
        error = None
    elif transport == "lan" and not available:
        error = "optional_crypto_required"
    elif error:
        error = _handshake_error(error)
    return {"crypto_available": available, "handshake_error": error,
            "handshake_status": "connected" if online else "failed" if error else "saved"}


def _node_state(row, *, transport, rtt_ms, configured=None, reported=None, compute=None):
    kind = row.get("kind", "host")
    caps = {"compute": compute is not None, "agents": bool(row["adapters"]), "drop": row["drop_enabled"],
            "telemetry": False}
    caps.update(snapshot_capabilities(configured))
    caps.update(snapshot_capabilities(reported))
    caps["drop"] = row["drop_enabled"]
    if kind == "host":
        caps["telemetry"] = True
    row.update(kind=kind, transport=transport, capabilities=caps, rtt_ms=rtt_ms)
    if compute is not None:
        row["compute"] = compute
    return row


class EventLog:
    def __init__(self, store=None, *, generation_of=None, unowned_search_ids=()):
        self.seq, self.floor, self.rows, self.ready = 0, 0, deque(maxlen=512), Condition()
        self.bytes = 0
        self.approving = []
        self._projections = deque()
        self._generation_of = generation_of
        self._unowned_search_ids = unowned_search_ids
        self._purge_seq = 0
        self.store = store
        if store is not None:
            with store.transaction() as db:
                events.prune(db)
                self.seq = events.cursor(db)

    def cursor(self) -> int:
        with self.ready:
            return self.seq

    @contextmanager
    def command(self, approval):
        with self.ready:
            since = self.seq
            if approval:
                self.approving.append(approval)
        try:
            yield since
        finally:
            if approval:
                with self.ready:
                    self.approving.remove(approval)

    @staticmethod
    def _prefix(seq):
        return b'id: %d\ndata: {"seq":%d,' % (seq, seq)

    def project(self, change=None, *, node_id=None, node_generation=None):
        """Retry confirmed receipts in order, before any later SSE frame can overtake them."""
        with self.ready:
            if change is not None:
                self._projections.append((change, node_id, node_generation))
            while self._projections:
                fn, pid, pgen = self._projections[0]
                if (pid is not None and pgen is not None and self._generation_of is not None
                        and self._generation_of(pid) != pgen):
                    self._projections.popleft()
                    continue
                with self.store.transaction() as db:
                    prompt = fn(db)
                self._projections.popleft()
                if prompt and pid not in self._unowned_search_ids:
                    search.update(self.store, search.index_event, *prompt)

    def purge_node(self, node_id):
        """Scrub a removed node's entries in the hot buffer without breaking monotonic seq indices."""
        if not node_id:
            return
        with self.ready:
            updated = deque(maxlen=self.rows.maxlen)
            total = 0
            for row in self.rows:
                if row[5] == node_id and row[1] is not None:
                    updated.append((row[0], None, b"", 0, True, ""))
                else:
                    updated.append(row)
                    total += row[3]
            self.rows = updated
            self.bytes = total
            self._purge_seq += 1

    def purge_projections(self, node_id, node_generation=None):
        with self.ready:
            self._projections = deque(
                entry for entry in self._projections
                if not (entry[1] == node_id and (node_generation is None or entry[2] == node_generation))
            )

    def add(self, event, *, floor=None, local_only=False, outbox=None, change=None, node_generation=None):
        raw = encode_json({key: value for key, value in event.items() if key != "seq"})
        with self.ready:
            if floor is not None and floor != self.floor:
                return
            seq = self.seq + 1
            size = len(self._prefix(seq)) + len(raw) + 1
            if size > 2 << 20:
                return
            if self.store is not None:
                if self._projections:
                    self.project()
                with self.store.transaction() as db:
                    if change and change(db) is False:
                        return False
                    extra = {"node_generation": node_generation} if node_generation is not None else {}
                    seq = events.append(db, event, local_only=local_only, outbox=outbox, raw=raw.decode(),
                                        approving=self.approving, **extra)
                    if seq is None:
                        return
                    if not local_only:
                        try:
                            rooms.observe_logged_event(db, event, seq)
                        except (sqlite3.Error, ValueError):
                            if not db.in_transaction:
                                raise  # Never publish a sequence SQLite rolled back.
                            logger.warning("Could not project Room stream snapshot")
            while len(self.rows) == self.rows.maxlen or self.bytes + size > 16 << 20:
                self.bytes -= self.rows.popleft()[3]
            self.seq = seq
            self.rows.append((seq, self._prefix(seq), raw[1:], size, local_only, event.get("node_id") or ""))
            self.bytes += size
            self.ready.notify_all()
            if (self.store and not local_only and event.get("thread_id")
                    and event.get("node_id") not in self._unowned_search_ids):
                search.update(self.store, search.index_event, event, seq)
            return True

    def read(self, since, stop, *, deadline=None, clock=time, allow_local=False):
        with self.ready:
            first = self.rows[0][0] - 1 if self.rows else self.floor
            if self.store is not None:
                with self.store.transaction() as db:
                    first = max(self.floor, events.floor(db))
            since = self.seq if since is None else since
            if not first <= since <= self.seq:
                raise CursorReset()
            return self._stream(since, stop, self.floor, deadline, clock, allow_local)

    def reset(self, store=None, *, change=None):
        with self.ready:
            self.project()
            seq = self.seq + 1
            live = self.store or store
            if live is not None:
                with live.transaction() as db:
                    if change is not None:
                        change(db)  # Publish neither the cancellations nor the new cursor on rollback.
                    seq = events.reset(db, seq)
            self.store = store
            self.floor = self.seq = seq
            self.rows.clear()
            self.bytes = 0
            self.ready.notify_all()

    def _stream(self, since, stop, floor, deadline, clock, allow_local):
        def stopped():
            return stop.is_set() or (deadline is not None and clock() >= deadline)

        while not stopped():
            with self.ready:
                wait = HEARTBEAT_INTERVAL if deadline is None else min(HEARTBEAT_INTERVAL, deadline - clock())
                self.ready.wait_for(lambda: since < self.seq or stopped(), wait)
                if stopped() or self.floor != floor:
                    return
                purge_seq = self._purge_seq
                offset = len(self.rows) - (self.seq - since)
                if offset < 0:
                    if self.store is None:
                        return
                    with self.store.transaction() as db:
                        batch = events.replay(db, since)
                    if not batch or batch[0]["seq"] > since + 1:
                        return
                    expected = since + 1
                    rows = []
                    for row in batch:
                        if row["seq"] != expected:
                            break
                        expected += 1
                        if row["type"] == events.PURGED_TYPE:
                            rows.append((row["seq"], None, b"", 0, True, ""))
                        else:
                            rows.append((row["seq"], self._prefix(row["seq"]), row["payload_json"].encode()[1:],
                                         0, row["local_only"], ""))
                    if not rows:
                        return
                else:
                    rows = tuple(islice(self.rows, offset, offset + 32))
            if not rows and not stopped():
                yield b"event: heartbeat\ndata: " + encode_json(
                    {"type": "heartbeat", "seq": 0, "ts": utc_now(), "node_id": "hub",
                     "adapter_id": "codex", "payload": {}}) + b"\n\n"
            # Yield outside ready: a stalled /api/events writer must never stall a publisher.
            for seq, prefix, data, _, local_only, *_ in rows:
                if stopped() or self.floor != floor:
                    return
                if self._purge_seq != purge_seq:
                    break
                since = seq
                if prefix is not None and (not local_only or allow_local):
                    yield prefix + data + b"\n\n"


class Gateway(SetupOnboarding):
    def __init__(self, *, data_dir="data", config=None, web_dist=None, demo=False, local_node=None,
                 discover=discover_peers, pair=pair_remote_node, ext_dirs=None, notify_transport=None,
                 lan_source_ip=_lan_source_ip, ephemeral_endpoint=None, clock=None,
                 heartbeat_timeout_s=25.0, grace_period_s=120.0, room_dispatch=None):
        self._started_at = datetime.now(timezone.utc)
        self._ext_dirs = tuple(ext_dirs or ())
        data, self.config, self._startup_ext_dirs, self.web_dist = startup_paths(
            data_dir, config, self._ext_dirs, web_dist)
        ensure_state_dir(data)
        self.theme = data / "theme-custom"
        self.demo_mode, self.discover, self.pair = demo, discover, pair
        self._lan_source_ip = lan_source_ip
        self.local, self.data, self.seed_path, self.remote = local_node, data, data / "identity" / "mesh.key", {}
        # Even a demo Hub can enter _real() later. Hold through the last store close.
        self._mode_cv = Condition()
        self._closing = False
        self._instance_refs = 1
        self.store = None
        self._instance_lock = instance_lock(data / INSTANCE_LOCK)
        try:
            with self._hold_instance():
                self._instance_lock.verify_dir(self.data)
                self._start(notify_transport, ephemeral_endpoint, clock, heartbeat_timeout_s, grace_period_s,
                            room_dispatch)
        except BaseException:
            if not self._closing:  # Failure before _start could call close().
                self._release_instance()
            raise

    def _start(self, notify_transport, ephemeral_endpoint, clock, heartbeat_timeout_s, grace_period_s, room_dispatch):
        data, demo = self.data, self.demo_mode
        self.theme.mkdir(mode=0o700, exist_ok=True)
        self.theme_store = ThemeStore(self.theme)
        self.registry_warning = None
        self.registry, self._registry_authoritative = read_registry(self.config, with_presence=True)
        cfg = self.registry["hub"]
        self.networks = tuple(map(ipaddress.ip_network, cfg.get("allowed_cidrs", DEFAULT_ALLOWED_CIDRS)))
        self._lan_networks = tuple(map(ipaddress.ip_network, cfg.get("lan_pair_cidrs", ())))
        self.access = AccessVerifier(**cfg.get("cloudflare_access", {}))
        self.ingress = "cloudflare-access" if self.access.enabled else cfg["ingress_mode"]
        self.assets = AssetCache(self.web_dist)
        self.web_error = web_cache_error(self.assets)
        if self.web_error:
            logger.warning("Web UI unavailable: %s", self.web_error)
        self.closed, self.lock, self.pair_lock = Event(), RLock(), RLock()
        self._verify_lock = Lock()
        self._decision_handlers, self._decision_handlers_lock = {}, Lock()
        self._reconciler = None
        self._search_version = 0
        self._unowned_search_ids = set()  # Read-only legacy indexes, not a transport reservation.
        self._ssh_snapshot_incomplete = False
        self._reconcile_pending, self._reconcile_wake = {}, Event()
        self.log = EventLog(generation_of=self._node_generation, unowned_search_ids=self._unowned_search_ids)
        # Only owner-initiated requests take this guard; incoming Node callbacks never do.
        self._mesh_requests = Lock()
        self._write_local = local()
        self._extension_version = 0
        self._drain_timeout = 10.0
        self._close_lock_timeout = 2.0
        self._active_writes = 0
        self._mode_switching = False
        self._switching_thread = None
        self._mode_epoch = 0
        self._recovery_pending = False
        self._conn_seq = 0
        self._removed_mesh_nodes = set()
        self._pending_mesh_cleanup = set()
        self._recovering_mesh_ids = set()  # Reserved until registry recovery, never a cleanup queue.
        self._pending_reverse_revokes = {}
        self._mesh_generations = {}
        self._handoff_origins = OrderedDict()
        self._node_instances = {}
        self._probe_locks = {}
        self._retired_instances = deque(maxlen=64)
        self.updater = UpdateManager(data)
        self.local_id = validate_node_id(getattr(self.local, "node_id", "local"))
        self.local_ip = "127.0.0.1"
        self.seed, self.public = generate_keypair()
        self.simulated = {node: DemoNode(node, name, self._publish_demo) for node, name in
                          (("workstation-1", "Workstation"), ("laptop-2", "Laptop"))}
        self.ephemeral = EphemeralManager(self, endpoint=ephemeral_endpoint,
                                          heartbeat_timeout_s=heartbeat_timeout_s, grace_period_s=grace_period_s,
                                          **({"clock": clock} if clock is not None else {}))
        self.notify_store = NotifyStore(data, transport=notify_transport)
        self.automations = Automations(self, clock=clock, room_dispatch=room_dispatch)
        self.composer = ComposerStore(data)
        self.ssh_nodes = SshNodeManager(self)
        self.approvals = ExternalApprovalStore(on_change=self._publish_approval, paused=demo)
        self.room_broker = RoomBroker(self)
        self.room_runner = RoomRunner(self)
        if self.automations.room_dispatch is None:
            self.automations.room_dispatch = self.room_runner.dispatch
            if self.automations.room_cancel is None:
                self.automations.room_cancel = self.room_runner.cancel_run
            self.room_runner.on_run_finished = self.automations.finish_room_run
        self._init_setup()
        try:
            if not demo:
                pending = self._real()
            self._reload_extensions()
            if not demo:
                self._restore_host()
                self.ssh_nodes.restore()
                self._start_reconciliation(pending)
                self.automations.start()
        except BaseException:
            self.close()
            raise

    def _verify_store(self, store):
        lock = self._instance_lock
        lock.verify_dir(self.data)
        # Check SQLite's actual main filename as well as the StateStore path.
        # An lstat relative to the locked fd is independent of the directory name.
        with store.transaction() as db:
            main = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
        try:
            info = lock.file_stat("state.db")
            opened = os.lstat(main)
            reported = store.path.lstat()
        except OSError as exc:
            raise PermissionError("Cannot verify Hub database") from exc
        if not all(os.path.samestat(info, item) for item in (opened, reported, self._store_identity)):
            raise PermissionError("Hub database changed during startup")
        lock.verify_dir(self.data)

    def _verify_instance(self, store=None):
        if store is None:
            store = self.store
        if store is None:
            self._instance_lock.verify_dir(self.data)
            return
        try:
            self._verify_store(store)
        except BaseException:
            if self.store is store:
                self.store = None
            store.close()
            raise

    def _real(self):
        # Both initial startup and the entire mode transition hold an instance reference.
        with self._setup_lock, self.lock:
            if self._closing or self.closed.is_set():
                raise AdapterError(503, "hub_closing", "Hub is shutting down")
        self._verify_instance()
        self._load_setup()
        fresh = self.store is None
        lock = self._instance_lock
        if fresh:
            lock.verify_dir(self.data)
            directory = lock.anchored_dir()
            self._store_identity = lock.file_stat("state.db", reserve=True)
            lock.verify_dir(self.data)
            try:
                store = StateStore(directory)
            except ValueError as exc:
                # Only the store's version check can diagnose an incompatible database.
                detail = str(exc).lower()
                if (("schema" in detail or "database" in detail or "state.db" in detail)
                        and ("newer" in detail or "too new" in detail)):
                    raise HubDatabaseTooNew("Hub database version is too new; check state.db") from exc
                raise
            self._verify_instance(store)
            self.store = store
        else:
            self._verify_instance()
        if self.closed.is_set():
            raise AdapterError(503, "hub_closing", "Hub is shutting down")
        try:
            if fresh:
                self.automations.reconcile_stale_runs()  # First live boot only, never a resume from demo.
            with self.lock:
                self._load_mesh_generations()
            with self.store.transaction() as db:
                inbox.cancel_stale_mcp(db)
                cancelled_room = inbox.cancel_stale_room(db)
                if fresh:
                    self.room_runner.reconcile_stale(db)
                inbox.mark_stale_resolving(db, reason="hub_restarted")
                pending = tasks.pending(db)
                latest = db.execute("""SELECT max(version) FROM (
                    SELECT max(read_version, metadata_version) AS version FROM search_threads
                    UNION ALL SELECT read_version FROM search_workspaces)""").fetchone()[0]
                self._search_version = max(self._search_version, latest or 0)
        except BaseException:
            if fresh and not self.closed.is_set():
                store, self.store = self.store, None
                store.close()
            raise
        if self.closed.is_set():
            raise AdapterError(503, "hub_closing", "Hub is shutting down")
        if not self.demo_mode and self.log.store is not self.store:
            self.log = EventLog(self.store, generation_of=self._node_generation,
                                unowned_search_ids=self._unowned_search_ids)
            self.notify_store.bind_store(self.store)
        inbox_service.discard_decision_handlers(self, cancelled_room)
        if self.local is None:
            node = create_local_node(self.data, custom_acp=self._setup["custom_acp"])
            # A timed close may already have passed the local-node cleanup point.
            with self._mode_cv:
                closing = self._closing or self.closed.is_set()
                if not closing:
                    self.local = node
            if closing:
                node.close()
                raise AdapterError(503, "hub_closing", "Hub is shutting down")
        if isinstance(self.local, EmbeddedNode):
            self.local.app._read_setup_conflicts = lambda: self.setup_store.custom_acp_conflicts
            self.local.app._resolve_setup_conflict = self._resolve_acp_conflict
            self.local.app._local_acp_edit = self._local_acp_edit
            self.local.app.set_mesh_callbacks(on_mutual_pair=self.on_mutual_pair, on_peer_revoked=self.on_peer_revoked,
                                              on_pair_confirmed=self.on_pair_confirmed,
                                              transaction_lock=self.pair_lock)
        with self._setup_lock, self.lock:
            if self._closing or self.closed.is_set():
                raise AdapterError(503, "hub_closing", "Hub is shutting down")
        peers = self._peers()
        if not self.remote:
            try:
                self.seed = bytes.fromhex(current(self.seed_path))
                self.public = public_key_from_seed(self.seed)
            except FileNotFoundError:
                if peers:
                    raise MissingHubIdentity("Paired peers require the original hub identity") from None
            for row in peers:
                self._connect(row)
        if not getattr(self, "_local_started", False):
            self._local_started = True
            if hasattr(self.local, "events"):
                source = self.local.events
                if isinstance(self.local, EmbeddedNode):
                    source = partial(source, heartbeats=True)
                Thread(target=self._pump, args=(self.local_id, source), daemon=True).start()
            else:
                for adapter in self.local.adapters.values():
                    def source(since, a=adapter):
                        return (ev.to_dict() for ev in a.stream_events(since_seq=since))
                    Thread(target=self._pump, args=(self.local_id, source), daemon=True).start()
        return pending

    def _publish_demo(self, event):
        self._publish(event, demo=True)

    def _live_event(self, event):
        started = getattr(self, "_started_at", None)
        ts = event.get("ts")
        if started is None or not isinstance(ts, str) or not ts.endswith("Z"):
            return False
        try:
            return datetime.fromisoformat(ts[:-1] + "+00:00") >= started
        except (ValueError, TypeError):
            return False

    def _unregistered_mesh_history(self, db, stored, ssh_ids, unregistered_search):
        # A name is not proof of ownership: v7 and early v8 have untagged remote history.
        history = set(stored) | unregistered_search
        for node_id, gen in db.execute("""
                SELECT node_id, node_generation FROM events
                WHERE NOT (node_generation='' AND origin IS NULL AND (
                    (node_id IN ('hub','system') AND adapter_id IS 'system' AND type='mesh.updated')
                    OR (node_id='hub' AND adapter_id IS 'system' AND type IN (
                        'mesh.peer_paired','system.update_available','system.update_progress',
                        'drop.clip_added','extensions.updated','inbox.updated','room.updated','room.paused',
                        'automation.run_finished'))
                    OR (node_id='hub' AND adapter_id IS 'mcp' AND type='approval.external')))
                UNION SELECT node_id, node_generation FROM tasks WHERE revoked=0"""):
            if not gen or gen != ssh_ids.get(node_id):
                history.add(node_id)
        return history - {None, "", self.local_id}

    def _load_mesh_generations(self, *, ssh_snapshot=None):
        if self.store is None:
            return
        peer_ids = {row["id"] for row in self._peers()}
        if ssh_snapshot is None:
            ssh_nodes = getattr(self, "ssh_nodes", None)
            ssh_snapshot = ssh_nodes.snapshot_for_recovery() if ssh_nodes is not None else ({}, set(), set(), False)
        ssh_ids, search_owners, active_legacy, ssh_err = ssh_snapshot
        # A missing SSH file leaves ownership unknown, without disabling ordinary Mesh cleanup.
        complete = not ssh_err and search_owners is not None
        retry = self._ssh_snapshot_incomplete and complete
        self._ssh_snapshot_incomplete = not complete
        if ssh_err:
            ssh_ids, search_owners, active_legacy = {}, set(), set()
        with self.store.transaction() as db:
            stored = dict(db.execute("SELECT node_id, generation FROM node_generations").fetchall())
            indexed = {row[0] for row in db.execute("""
                SELECT node_id FROM search_threads UNION SELECT node_id FROM search_workspaces""")}
            # A restored Mesh peer cannot inherit an SSH index, even when its ID is in both files.
            bound = {row[0] for row in db.execute("SELECT node_id FROM ssh_search_owners")}
            verified = search.recover_ssh(db, ssh_ids, search_owners - peer_ids) if complete else set()
            unowned = indexed - verified - {None, self.local_id}
            if ssh_err:
                # A partial snapshot cannot disprove ownership. Protect in memory only.
                quarantine = unowned - peer_ids
            else:
                quarantine = unowned.intersection(ssh_ids)
                if self._registry_authoritative or search_owners is None:
                    # An old Hub may already have removed the SSH entry. Don't adopt its leftover
                    # rows on first reuse, or interfere with normal generation-backed orphan cleanup.
                    quarantine.update(unowned - stored.keys())
                quarantine.difference_update(peer_ids)
            quarantine.update(unowned.intersection(bound))
            if complete:
                search.quarantine_nodes(db, quarantine)
            # Refresh the shared EventLog guard in place without dropping any durable quarantine.
            quarantine.update(row[0] for row in db.execute("SELECT node_id FROM search_quarantine"))
            self._unowned_search_ids.intersection_update(quarantine)
            self._unowned_search_ids.update(quarantine)
            if not self._registry_authoritative:
                retired = set()
                history_ids = dict(ssh_ids)
                if not ssh_err:
                    # DB revocation can commit before the final registry write. A pending
                    # flag alone is not proof; still check all independent Mesh history.
                    retired = {r[0] for r in db.execute("SELECT node_id FROM ssh_search_retirements")}
                    for node, reg in ssh_ids.items():
                        if search.ssh_revoked(db, node, reg):
                            retired.add(node)
                            # A stale backup doesn't turn the current SSH owner's events into Mesh history.
                            if owner := search.ssh_owner(db, node):
                                history_ids[node] = owner[0]
                history = self._unregistered_mesh_history(db, stored, history_ids, unowned - active_legacy - retired)
                if retry:
                    self._recovering_mesh_ids.difference_update((ssh_ids.keys() | retired) - history)
                self._recovering_mesh_ids.update(history)
                if self._recovering_mesh_ids:
                    self.registry_warning = (f"nodes.json missing at startup; preserved history for "
                                             f"{len(self._recovering_mesh_ids)} remote node(s). "
                                             "Restore the registry and restart the Hub before pairing.")
                    logger.warning(self.registry_warning)
                    return
                self.registry_warning = None
                self._registry_authoritative = True
                return
            for node_id in peer_ids:
                if node_id in bound and node_id not in indexed:
                    # An empty SSH reservation must not attach to a future Mesh projection.
                    db.execute("DELETE FROM ssh_search_owners WHERE node_id=?", (node_id,))
                gen = stored.get(node_id)
                if not gen:
                    gen = secrets.token_hex(16)
                    db.execute("INSERT OR REPLACE INTO node_generations(node_id, generation) VALUES (?, ?)",
                               (node_id, gen))
                if not ssh_err and node_id not in ssh_ids:
                    tasks.bind_node_generation(db, node_id, gen)
                self._mesh_generations[node_id] = gen
            orphans = [(nid, gen) for nid, gen in stored.items() if nid not in peer_ids and nid != self.local_id]
        for node_id, old_gen in orphans:
            if ssh_err:
                # Keep the durable generation as retry evidence until SSH ownership is known.
                self._pending_mesh_cleanup.add(node_id)
                continue
            try:
                ssh_owned = node_id in ssh_ids
                with self.store.transaction() as db:
                    if old_gen:
                        tasks.revoke_node(db, node_id, old_gen, include_legacy=not ssh_owned)
                    if not ssh_owned:
                        events.purge_node(db, node_id)
                        cancelled_room = rooms.revoke_node(db, node_id)
                        inbox.cancel_node(db, node_id)
                    db.execute("DELETE FROM node_generations WHERE node_id=?", (node_id,))
                self._mesh_generations.pop(node_id, None)
                if not ssh_owned:
                    inbox_service.discard_decision_handlers(self, cancelled_room)
                    self.room_runner.node_revoked(node_id)
                    self.log.purge_node(node_id)
                    self._removed_mesh_nodes.add(node_id)
                    search.update(self.store, search.purge_nodes, {node_id})
                if node_id not in self._pending_reverse_revokes:
                    self._pending_mesh_cleanup.discard(node_id)
            except sqlite3.Error:
                self._pending_mesh_cleanup.add(node_id)

    def _ensure_mesh_generation(self, node_id, *, force_new=False):
        if not force_new and node_id in self._mesh_generations:
            return self._mesh_generations[node_id]
        gen = secrets.token_hex(16)
        if self.store is not None:
            with self.store.transaction() as db:
                # Persist the guard before a new generation can make a pre-existing index
                # look like Mesh property on the next boot.
                if node_id in self._unowned_search_ids:
                    search.quarantine_nodes(db, (node_id,))
                elif not search.has_index(db, node_id):
                    db.execute("DELETE FROM ssh_search_owners WHERE node_id=?", (node_id,))
                db.execute("INSERT OR REPLACE INTO node_generations(node_id, generation) VALUES (?, ?)",
                           (node_id, gen))
        with self.lock:
            self._mesh_generations[node_id] = gen
        return gen

    def _node_generation(self, node_id):
        if not node_id:
            return None
        if (node_id in getattr(self, "_pending_mesh_cleanup", ())
                or node_id in getattr(self, "_recovering_mesh_ids", ())):
            return None
        ssh_nodes = getattr(self, "ssh_nodes", None)
        if ssh_nodes is not None:
            gen = ssh_nodes.generation(node_id)
            if gen is not None:
                return gen
            if node_id in ssh_nodes:
                return None  # Pending removal: never match "" or a live generation.
        mesh_gens = getattr(self, "_mesh_generations", None)
        if mesh_gens is not None and node_id in mesh_gens:
            return mesh_gens[node_id]
        return ""

    def _node_identity(self, node_id, node=None):
        if not node_id:
            return None
        if node is None:
            node = self._node(node_id, False)
        if node is None:
            return None
        if isinstance(node, EmbeddedNode):
            return f"local:{node.app.instance_id}"
        if node_id == self.local_id:
            return f"local:{id(node)}"
        ssh_nodes = getattr(self, "ssh_nodes", None)
        if ssh_nodes is not None and node_id in ssh_nodes:
            gen = ssh_nodes.generation(node_id)
            return f"ssh:{node_id}:{gen}" if gen else None
        gen = self._node_generation(node_id)
        if gen is None:
            return None
        peer = getattr(node, "peer", None)
        if isinstance(peer, dict) and peer.get("public_key"):
            return f"mesh:{node_id}:{peer['public_key']}:{gen}:{getattr(node, '_hub_conn_id', id(node))}"
        if gen:
            return f"node:{node_id}:{gen}:{id(node)}"
        return f"node:{node_id}:{id(node)}"

    def purge_node_instance(self, node_id):
        with self.lock:
            self.room_runner.node_revoked(node_id)
            for slot in [k for k in self._node_instances if k[0] == node_id]:
                del self._node_instances[slot]
            for slot in [k for k in self._probe_locks if k[0] == node_id]:
                del self._probe_locks[slot]
            self._retired_instances = deque(
                (item for item in self._retired_instances if item[0][0] != node_id),
                maxlen=64,
            )

    def _scrub_node_memory(self, node_id):
        self.log.purge_node(node_id)
        self.log.purge_projections(node_id)
        self._drop_pending_reconciliation(node_id)
        self.purge_handoff_origins(node_id)
        self.purge_node_instance(node_id)

    def _purge_mesh_db(self, node_ids, *, reset_cursor=False):
        # pair_lock serializes registry writers. Pending IDs stay unroutable
        # through the entire cleanup, including search and cursor persistence.
        cancelled_inbox, cancelled_room = 0, []
        if self.store is not None and node_ids:
            with self.store.transaction() as db:
                for node_id in node_ids:
                    old_gen = self._mesh_generations.get(node_id) or ""
                    if not old_gen:
                        row = db.execute("SELECT generation FROM node_generations WHERE node_id=?", (node_id,)).fetchone()
                        if row is not None:
                            old_gen = row[0]
                    tasks.revoke_node(db, node_id, old_gen)
                    events.purge_node(db, node_id)
                    cancelled_room.extend(rooms.revoke_node(db, node_id))
                    cancelled_inbox += inbox.cancel_node(db, node_id)
                    db.execute("DELETE FROM node_generations WHERE node_id=?", (node_id,))
            inbox_service.discard_decision_handlers(self, cancelled_room)
            search.update(self.store, search.purge_nodes, set(node_ids) - self._unowned_search_ids)
            if reset_cursor:
                self.log.reset(self.store)
        with self.lock:
            for node_id in node_ids:
                self._mesh_generations.pop(node_id, None)
                self._removed_mesh_nodes.add(node_id)
                if not reset_cursor and node_id not in self._pending_reverse_revokes:
                    self._pending_mesh_cleanup.discard(node_id)
        if cancelled_inbox or cancelled_room:
            inbox_service.broadcast_inbox_updated(self)

    def _publish(self, event, *, demo):
        event, filtered = inbox_service.sanitize_event(event)
        with self.lock:
            if self.demo_mode != demo or self.closed.is_set():
                return
            gen = None if demo else self._node_generation(event.get("node_id"))
            if not demo and event.get("node_id") and gen is None:
                return
            notify_store = getattr(self, "notify_store", None)
            subscription = notify_store.subscription(event) if not demo and notify_store is not None and self._live_event(event) else nullcontext()
            try:
                with subscription as active:
                    added = self.log.add(event, outbox=active.outbox if active else None, node_generation=gen)
            except sqlite3.Error:
                if event.get("type") == "extensions.updated":
                    logger.warning("Could not persist extension update")
                    return
                raise
            if added and not demo and getattr(self, "store", None) is not None:
                if event["type"] in ("turn.completed", "turn.failed", "turn.stopped"):
                    self.automations.observe_turn((event.get("node_id"), event.get("adapter_id"), event.get("thread_id")))
                inbox_service.observe_published(self, event, gen, filtered=filtered)
                self.room_runner.observe(event, gen)
            if added and not demo and (self.log.seq % 128 == 0 or event["type"] in
                                       ("turn.completed", "turn.failed", "turn.stopped", "turn.checkpoint")):
                self._wake_reconciler()

    def _pump(self, node_id, source, client=None):
        stop = self.closed if client is None else client.stopped
        since = 0
        live_edge = None
        backoff = 0.25
        gap = False

        while not self.closed.is_set() and not stop.is_set():
            if self.demo_mode:
                stop.wait(0.5)
                continue
            try:
                cursor = since if since is not None else live_edge
                # A heartbeat alone does not provide a replay cursor for the next connection.
                gap = gap or cursor is None
                events = source(cursor)
                with (closing(events) if client is not None else nullcontext(events)) as stream:
                    for event in stream:
                        if self.closed.is_set() or stop.is_set() or self.demo_mode:
                            break
                        if since is None and event["type"] != "heartbeat":
                            # Pin the first live frame in case a SQLite operation fails.
                            live_edge = event["seq"] - 1
                        if gap and self.store is not None:
                            # Sources are lazy. Only a frame (including a heartbeat)
                            # proves the new subscription covers the detail reads.
                            with self.lock:
                                if client is not None and self.remote.get(node_id) is not client:
                                    break
                                gen = self._node_generation(node_id)
                                if gen is None:
                                    break
                                with self.store.transaction() as db:
                                    pending = tasks.pending(db, node_id, node_generation=gen)
                                self._start_reconciliation(pending)
                            gap = False
                        if client is not None and event["type"] != "mesh.updated":
                            client.schedule_adapters()
                        if event["type"] == "heartbeat" or since is not None and event["seq"] <= since:
                            continue
                        if event["type"] == "mesh.updated":
                            if client is None:
                                self._mesh_changed()
                            elif self.remote.get(node_id) is client:
                                client.schedule_adapters(force=True, changed=self._mesh_changed)
                        elif client is None or client.allowlist is None or event["adapter_id"] in client.allowlist:
                            with self.lock:
                                if client is not None and self.remote.get(node_id) is not client:
                                    break
                                self._publish(dict(event, node_id=node_id), demo=False)
                        since = event["seq"]
                        backoff = 0.25
            except CursorReset:
                gap = True
                live_edge = None
                if since is not None:
                    # Replay from zero after a restart; an evicted zero needs the live edge instead.
                    since = 0 if since > 0 else None
                    continue
            except sqlite3.Error:
                logger.warning("Could not persist node events; retrying from last committed cursor")
                stop.wait(backoff)
                backoff = min(backoff * 2, 5)
                continue
            except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException, AdapterError) as exc:
                if isinstance(client, RemoteNode) and not client.connected:
                    # Bind the failure to this connection, never to a reusable node ID.
                    client._hub_handshake_error = _handshake_error(getattr(exc, "code", None))
            stop.wait(0.5)

    def _remote_connection_changed(self, client, connected):
        node_id = client.peer["id"]
        with self.lock:
            if self.demo_mode or self.closed.is_set() or client.stopped.is_set() or self.remote.get(node_id) is not client:
                return
            if connected:
                client._hub_handshake_error = None
            self.notify_store.dispatch_event({"type": "node.online" if connected else "node.offline",
                                              "ts": utc_now(), "node_id": node_id, "adapter_id": "system",
                                              "payload": {"node_name": client.peer["name"]}})
            if "reverse_peer_id" in client.peer or node_id in self.ssh_nodes:
                self._mesh_changed()

    def _publish_approval(self, item, *, notify=False, epoch=None):
        event = {"type": "approval.external", "ts": item.get("resolved_at", item["created_at"]),
                 "node_id": "hub", "adapter_id": "mcp", "payload": item}
        with self.lock:
            if (self.demo_mode or self._closing or self.closed.is_set()
                    or (epoch is not None and not self.approvals.can_emit(item["id"], epoch=epoch, notify=False))):
                return
            try:
                self._publish(event, demo=False)
            except sqlite3.Error:
                logger.warning("Could not persist external approval event")
            _, filtered = inbox_service.sync_external_approval(self, item)
        if not notify or item["status"] != "pending":
            return
        payload, _ = inbox_service.sanitize_approval_payload({
            "approval_id": item["id"], "request_id": item["id"],
            "title": f"[{item['risk_level'].upper()}] {strip_artifacts(item['title'])}",
            "summary": strip_artifacts(item["summary"]),
        })
        if filtered:
            payload = dict(payload, filtered=True)
        notice = {"type": "turn.approval_required", "ts": item["created_at"],
                  "node_id": "hub", "adapter_id": "mcp", "payload": payload}
        # Cancellation takes effect in the authority before its mirror callback.
        # Recheck *after* projection and sanitization, not before slow work.
        try:
            if self.approvals.get(item["id"])["status"] != "pending":
                return
        except AdapterError:
            return  # Already retired.
        if (self.demo_mode or self._closing or self.closed.is_set()
                or (epoch is not None and not self.approvals.can_emit(item["id"], epoch=epoch, notify=True))):
            return
        self.notify_store.dispatch_event(notice)

    def _mesh_changed(self):
        try:
            self._publish({"type": "mesh.updated", "node_id": "hub", "adapter_id": "system",
                           "ts": utc_now(), "payload": {}}, demo=False)
        except sqlite3.Error:
            logger.warning("Could not persist mesh update")

    def list_inbox(self, filters):
        return inbox_service.list_inbox(self, filters)

    def room_permission_context(self, node_id, *, owner_on_loopback=False):
        """Use the live target and authenticated request context, never a transport label or body flags."""
        with self.lock:
            embedded = (not self.demo_mode and node_id == self.local_id and isinstance(self.local, EmbeddedNode)
                        and self._peek_node(node_id) is self.local)
            return {"is_local_embedded": embedded, "is_loopback_owner": owner_on_loopback is True}

    def request_room_tool_decision(self, room_id, seat_id, tool_name, *, expected_room_epoch, expected_seat_epoch,
                                   handler=None, turn=None, **request):
        """Room coordinator gate, before any automatic tier policy. Only human settlement runs the handler."""
        epochs = dict(expected_room_epoch=expected_room_epoch, expected_seat_epoch=expected_seat_epoch)

        def guarded(item, decision, reason, answer, *, owner_on_loopback=False):
            with self.lock, self.store.transaction() as db:
                seat = rooms.get_seat(db, room_id, seat_id)
                context = self.room_permission_context(seat["node_id"], owner_on_loopback=owner_on_loopback)
                rooms.assert_seat_dispatch_allowed(db, room_id, seat_id, **epochs, **context)
                current = inbox.get_item(db, item["id"])
                if current is None or current["status"] != "resolving":
                    raise rooms.StaleEpoch()
                if turn is not None and self.room_runner._live(db, turn) not in ("RUNNING", "WAITING_APPROVAL"):
                    raise rooms.StaleEpoch()
            return handler(item, decision, reason, answer)

        # Event/detail projection already holds the registry lock; never wait there for a mode switch.
        with (self.write_scope() if turn is None else nullcontext()), self.lock:
            # A claimant must not see a committed item before its callback is installed.
            with self._decision_handlers_lock:
                with self.store.transaction() as db:
                    if turn is not None:
                        if turn.key != (room_id, seat_id) or self.room_runner._live(db, turn) not in (
                                "RUNNING", "WAITING_APPROVAL"):
                            raise rooms.StaleEpoch()
                        request["turn_request_id"] = turn.request_id
                    item, created = rooms.record_tool_decision(db, room_id, seat_id, tool_name,
                                                               extra_redact=redact, **epochs, **request)
                if handler is not None and item["status"] == "pending":
                    self._decision_handlers.setdefault(item["id"], guarded)
            if created:
                inbox_service.broadcast_inbox_updated(self)
            return item

    @contextmanager
    def _room_transaction(self):
        """Under the Hub write scope and lock, invalidate callbacks only after the Room change commits."""
        cancelled = []
        with self.store.transaction() as db:
            yield db, cancelled
        if cancelled:
            inbox_service.discard_decision_handlers(self, cancelled)
            inbox_service.broadcast_inbox_updated(self)

    def reserve_unassisted_turn(self, room_id, *, expected_room_epoch, seat_id=None, expected_seat_epoch=None,
                                owner_on_loopback=False):
        """Pass the seat and its epoch for dispatch: authenticate the live binding before charging the room."""
        with self.write_scope(), ExitStack() as finish, self.lock:
            with self._room_transaction() as (db, cancelled):
                if seat_id is not None:
                    seat = rooms.get_seat(db, room_id, seat_id)
                    context = self.room_permission_context(seat["node_id"], owner_on_loopback=owner_on_loopback)
                    rooms.assert_seat_dispatch_allowed(db, room_id, seat_id, expected_room_epoch=expected_room_epoch,
                                                       expected_seat_epoch=expected_seat_epoch, **context)
                result = rooms.reserve_unassisted_turn(db, room_id, expected_room_epoch=expected_room_epoch,
                                                       cancelled_decision_ids=cancelled)
                if result["paused_now"]:
                    self.room_runner._release(db, room_id)
            if result["paused_now"]:
                self.room_runner._interrupt(finish, room_id)
                self._publish_room_event(result["event"])
        return result

    def stop_seat(self, room_id, seat_id, *, pause_room=True, expected_room_epoch=None):
        with self.write_scope(), ExitStack() as finish, self.lock:
            with self._room_transaction() as (db, cancelled):
                self.room_runner._release(db, room_id, None if pause_room else seat_id)
                result = rooms.stop_seat(db, room_id, seat_id, pause_room=pause_room,
                                         expected_room_epoch=expected_room_epoch, cancelled_decision_ids=cancelled)
            self.room_runner._interrupt(finish, room_id, None if pause_room else seat_id)
            for event in result["events"]:
                self._publish_room_event(event)
        return result

    def _publish_room_event(self, event):
        self._publish(dict(event, node_id="hub", adapter_id="system", ts=utc_now()), demo=False)

    def record_decision(self, **kwargs):
        return inbox_service.record_decision(self, **kwargs)

    def cancel_decision(self, item_id=None, **kwargs):
        return inbox_service.cancel_decision(self, item_id, **kwargs)

    def resolve_decision(self, item_id, decision, **kwargs):
        return inbox_service.resolve_decision(self, item_id, decision, **kwargs)

    def resolve_external_approval(self, approval_id, decision, *, expected_epoch=None, owner_on_loopback=False):
        return inbox_service.resolve_external_approval(self, approval_id, decision, expected_epoch=expected_epoch,
                                                       owner_on_loopback=owner_on_loopback)

    def resolve_inbox_request(self, item_id, payload, *, expected_epoch=None, owner_on_loopback=False):
        return inbox_service.resolve_inbox_request(self, item_id, payload, expected_epoch=expected_epoch,
                                                   owner_on_loopback=owner_on_loopback)

    def task_digest(self, *, expected_epoch=None):
        with self.write_scope(expected_epoch=expected_epoch, allow_demo=True):
            if self.demo_mode:
                return summary.digest(None)
            with self.store.transaction() as db:
                return summary.digest(db)

    def list_tasks(self, filters):
        if filters.keys() - {"node_id", "adapter_id", "state"}:
            raise ValueError("Unexpected task filter")
        if "node_id" in filters:
            validate_node_id(filters["node_id"])
        if "adapter_id" in filters:
            validate_adapter_id(filters["adapter_id"])
        with self.lock:
            if self.demo_mode:
                return {"tasks": []}
            with self.store.transaction() as db:
                rows = tasks.list_tasks(db, **filters)
        return {"tasks": [{key: "N/A" if value is None else (bool(value) if key in ("revoked", "terminal_inferred") else value)
                           for key, value in row.items()} for row in rows]}

    def search(self, filters):
        q = filters.get("q", "")
        if filters.keys() - {"q", "node_id", "adapter_id", "limit"} or len(q) > 256:
            raise ValueError("Invalid search")
        node, adapter = filters.get("node_id"), filters.get("adapter_id")
        if node:
            validate_node_id(node)
        if adapter:
            validate_adapter_id(adapter)
        limit = max(1, min(100, int(filters.get("limit", 30))))
        with self.lock:
            if self.demo_mode or not q.strip():
                return {"results": []}
            # Adapter discovery may be empty while a paired node is offline.
            nodes = {peer["id"]: adapter_allowlist(peer.get("adapters", ADAPTER_IDS)) for peer in self._peers()}
            for key, client in self.remote.items():
                allowed = getattr(client, "allowlist", None)
                if nodes.get(key) is None:
                    nodes[key] = allowed
                elif allowed is not None:
                    nodes[key] &= allowed
            nodes[self.local_id] = None
            for quarantined in self._unowned_search_ids:
                nodes.pop(quarantined, None)
            with self.store.transaction() as db:
                hidden = self.room_runner.blind_threads(db)
                rows = search.query(db, q, nodes=nodes, node_id=node, adapter_id=adapter, limit=limit)
                return {"results": [r for r in rows if not hidden(r)]}

    def _thread_failure(self, key, data):
        if self.store is None:
            return _failure_error(data)
        if key is not None:
            with self.store.transaction() as db:
                row = db.execute("""SELECT type, payload_json FROM events
                                    WHERE node_id=? AND adapter_id=? AND thread_id=? AND node_generation=?
                                      AND type IN ('turn.completed','turn.failed','turn.stopped')
                                    ORDER BY seq DESC LIMIT 1""", key).fetchone()
            if row and row[0] == "turn.failed":
                payload = decode_json(row[1], max_bytes=JSON_LIMIT).get("payload")
                if isinstance(payload, dict):
                    return _failure_error(payload)
        return None, None

    def read_agent(self, node_id, node, target):
        """Read a thread, thread page or workspace list through the authorized Node route."""
        adapter, resource, *rest = target.partition("?")[0].removeprefix(PREFIX + "/agents/").split("/")
        # Reads and accepted receipts can share an SSE cursor, but not an update order.
        with self.lock:
            since = self.log.cursor()
            read_started = time()
            generation = self._node_generation(node_id)
            self._search_version += 1
            version = self._search_version
        result = node.request("GET", target, {}, None)
        if result[0] != 200:
            return result, None
        try:
            data = decode_json(result[2], max_bytes=JSON_LIMIT)
        except ValueError:
            return result, None
        result, data = inbox_service.sanitize_thread_detail(result, data)
        if rest:
            if not search.valid_detail(data):
                return result, None
            thread = unquote(rest[0])
        usage = summarize_thread_usage(data["messages"]) if rest and isinstance(data.get("messages"), list) else None
        metrics = []
        with self.lock:
            if usage is not None:
                live = not self.demo_mode and self.store is not None and generation is not None and not self.closed.is_set()
                key = (node_id, adapter, thread, generation) if live else None
                failure = self._thread_failure(key, data)
                if live and not usage.turns_with_metrics:
                    with self.store.transaction() as db:
                        metrics = db.execute("""SELECT payload_json FROM events
                                                WHERE node_id=? AND adapter_id=? AND thread_id=? AND node_generation=?
                                                  AND type='turn.metrics' ORDER BY seq ASC""", key).fetchall()
            if not self.demo_mode and not self.closed.is_set() and self._node(node_id, False) is node:
                if rest:
                    detail = {"id": thread, **data}
                    if self.store is not None and generation is not None and self._node_generation(node_id) == generation:
                        inbox_service.sync_thread_detail(self, (node_id, adapter, thread), generation, detail, read_started)
                    if node_id not in self._unowned_search_ids:
                        search.update(self.store, search.index_thread, node_id, adapter, detail, since, version)
                else:
                    rows = data.get(resource) if isinstance(data, dict) else data
                    if node_id not in self._unowned_search_ids and search.valid_rows(rows):
                        project = search.index_list if resource == "threads" else search.index_workspaces
                        search.update(self.store, project, node_id, adapter, rows, version)
        if usage is not None:
            # EmbeddedNode.adapters exposes the local health snapshot without a remote probe.
            catalog = getattr(node, "adapters", None)
            online = []
            if isinstance(catalog, dict):
                for aid, meta in catalog.items():
                    if not isinstance(meta, dict) and callable(getattr(meta, "health", None)):
                        meta = meta.health()
                    if isinstance(meta, dict) and meta.get("online") is True:
                        online.append(aid)
            hint = classify_quota_failure(*failure, current_adapter=adapter, available_adapters=online)
            if metrics:
                usage = summarize_thread_usage(decode_json(row[0], max_bytes=JSON_LIMIT) for row in metrics)
            data["usage_summary"] = usage.to_dict()
            data["quota_hint"] = dict(hint.to_dict(), suggested_adapters=list(hint.suggested_adapters))
            raw = encode_json(data)
            headers = {k: v for k, v in result[1].items() if k.lower() != "content-length"}
            result = result[0], {**headers, "Content-Length": str(len(raw))}, raw
        return result, data

    @staticmethod
    def _probe_remote_instance(node):
        try:
            status, _, raw = node.request("GET", PREFIX + "/status", {}, None)
            if status != 200:
                return None
            data = decode_json(raw, max_bytes=JSON_LIMIT)
        except (OSError, ValueError, TypeError, http.client.HTTPException, AdapterError):
            return None
        inst = data.get("instance_id") if isinstance(data, dict) else None
        return inst if isinstance(inst, str) and inst else None

    def _record_confirmed_instance(self, slot, inst):
        current_id = self._node_instances.get(slot)
        if current_id is not None and current_id != inst and (slot, current_id) not in self._retired_instances:
            self._retired_instances.append((slot, current_id))
        self._node_instances[slot] = inst
        return inst

    def _track_instance(self, node_id, node_gen, node, seen):
        if isinstance(node, EmbeddedNode):
            return node.app.instance_id
        slot = (node_id, node_gen)
        auth = getattr(node, "instance_id", None)
        if isinstance(auth, str) and auth:
            return self._record_confirmed_instance(slot, auth)
        current_id = self._node_instances.get(slot)
        if not isinstance(seen, str) or not seen:
            return current_id
        if seen == current_id or (slot, seen) in self._retired_instances:
            return current_id
        # Never promote a new instance solely from an out-of-order HTTP receipt over a confirmed one.
        if current_id is None and not isinstance(node, RemoteNode):
            self._node_instances[slot] = seen
            return seen
        return current_id

    @staticmethod
    def _managed_worktree(node, adapter, request):
        """Match the exact registered root against the node's Git-verified list, not a sibling checkout."""
        def read(suffix):
            status, _, raw = node.request("GET", f"{PREFIX}/agents/{adapter}/{suffix}", {}, None)
            return decode_json(raw, max_bytes=JSON_LIMIT) if status == 200 else None

        wid = request.get("workspace_id")
        tid = request.get("thread_id")
        try:
            if isinstance(tid, str) and tid:
                thread = read("threads/" + quote(tid, safe=""))
                if not isinstance(thread, dict) or thread.get("id") != tid:
                    return False
                bound = thread.get("workspace_id")
                if wid is not None and wid != bound:
                    return False
                wid = bound
            if not isinstance(wid, str) or not wid:
                return False
            catalog = read("workspaces")
            paths = [w["path"] for w in catalog if w.get("id") == wid or adapter == "codex" and w.get("path") == wid]
            if len(paths) != 1 or not isinstance(paths[0], str) or not paths[0]:
                return False
            if isinstance(node, EmbeddedNode):
                root = Path(paths[0])
                if root.parent.parent != node.app.data_dir / "worktrees" or root.resolve() != root:
                    return False
            trees = read("worktrees?" + urlencode({"workspace_id": wid}))
            return any(row.get("is_hyperade") is True and row.get("path") == paths[0]
                       and row.get("task_id") and row.get("branch") == "hyperade/" + row["task_id"]
                       for row in trees)
        except (AdapterError, OSError, http.client.HTTPException, ValueError, TypeError, AttributeError, KeyError, RuntimeError):
            return False

    def task_request(self, node_id, node, target, headers, body, *, expected_epoch=None, expected_session=None,
                     validate_receipt=None, owner_on_loopback=False, direct_loopback_owner=False, room_mcp=None):
        """Only successful user commands can reopen a finished turn or answer a wait."""
        route, _, query = target.partition("?")
        _, adapter, *path, action = route.removeprefix(PREFIX + "/").split("/")
        request = object_body(body)
        reject_room_fields(headers, request, (unquote(pair.partition("=")[0]) for pair in query.split("&")))
        if room_mcp is not None and (not isinstance(node, EmbeddedNode) or node is not self.local
                                     or expected_session is not None or adapter not in ROOM_ADAPTERS
                                     or target != f"{PREFIX}/agents/{adapter}/turns"):
            raise AdapterError(403, "forbidden", "Room launch requires the embedded node")
        thread = unquote(path[-1]) if path else None
        approval = ((node_id, adapter, thread), request.get("request_id")) if action == "approve" else None
        with self.write_scope(expected_epoch=expected_epoch, allow_demo=isinstance(node, DemoNode)):
            self._ensure_node(node_id, node)
            if action == "turns":
                policy = request.get("execution_policy", "default")
                # Only the Node ledger can distinguish replay from a new checkout claim.
                meta = turn_adapter_meta(node, adapter)
                deferred = meta.get("verifies_workspace_auto") is True and not isinstance(node, DemoNode)
                policy, enforcement = check_turn_execution_policy(
                    policy, direct_loopback_owner=direct_loopback_owner,
                    is_local_embedded=(not self.demo_mode and node_id == self.local_id
                                       and isinstance(node, EmbeddedNode) and node is self.local),
                    verify_on_node=deferred,
                    is_managed_worktree=(policy == "workspace_auto" and not deferred
                                         and self._managed_worktree(node, adapter, request)),
                    adapter_meta=meta)
            with self.log.command(approval) as since:
                if approval and not isinstance(node, DemoNode):
                    settled = inbox_service.resolve_approve_route(
                        self, node_id, node, target, headers, body, request, expected_epoch=expected_epoch,
                        owner_on_loopback=owner_on_loopback,
                    )
                    if settled is not None:
                        return settled
                options = {"expected_session": expected_session} if expected_session is not None else {}
                if action == "turns" and policy == "full_access":
                    options["allow_full_access"] = True  # T3 and embedded identity checked above.
                if room_mcp is not None:
                    options["room_mcp"] = room_mcp
                result = node.request("POST", target, headers, body, **options)
                if not 200 <= result[0] < 300:
                    return result
                receipt = None
                if not approval:
                    try:
                        receipt = decode_json(result[2])
                        if validate_receipt is not None and validate_receipt(receipt) is False:
                            raise ValueError("Invalid receipt")
                    except ValueError:
                        if validate_receipt is None:
                            raise
                        raise AdapterError(502, "invalid_turn_receipt", "Invalid node turn receipt") from None
                    if action == "steer":
                        if receipt.get("mode") != "restart":
                            return result
                        policy = receipt.get("execution_policy", "default")
                        enforcement = policy_enforcement(policy, turn_adapter_meta(node, adapter))
                    receipt.setdefault("execution_policy", policy)
                    receipt.setdefault("policy_enforcement", enforcement)
                    if action == "turns" and "execution_policy" in request:
                        result = result[0], result[1], encode_json(receipt)
                    for name in ("workspace_id", "request_id"):
                        if name in request:
                            receipt[name] = request[name]
                need_probe = False
                probe_lock = None
                seen_inst = receipt.get("node_instance_id") if receipt is not None else None
                with self.lock:
                    if self.demo_mode or self.closed.is_set() or self._node(node_id, False) is not node:
                        return result
                    node_gen = self._node_generation(node_id)
                    if node_gen is None:
                        return result
                    slot = (node_id, node_gen)
                    if not approval:
                        live_instance = self._track_instance(node_id, node_gen, node, seen_inst)
                        need_probe = (
                            isinstance(node, RemoteNode) and isinstance(seen_inst, str) and bool(seen_inst)
                            and live_instance != seen_inst
                            and (slot, seen_inst) not in self._retired_instances
                        )
                        if need_probe:
                            probe_lock = self._probe_locks.setdefault(slot, Lock())
                # Serialize /status confirmation probes per slot strictly outside self.lock.
                with (probe_lock if probe_lock is not None else nullcontext()):
                    confirmed = None
                    do_probe = False
                    if need_probe:
                        with self.lock:
                            if (self.demo_mode or self.closed.is_set() or self._node(node_id, False) is not node
                                    or self._node_generation(node_id) != node_gen):
                                return result
                            cur_live = self._track_instance(node_id, node_gen, node, seen_inst)
                            do_probe = cur_live != seen_inst and (slot, seen_inst) not in self._retired_instances
                        if do_probe:
                            confirmed = self._probe_remote_instance(node)
                    with self.lock:
                        if (self.demo_mode or self.closed.is_set() or self._node(node_id, False) is not node
                                or self._node_generation(node_id) != node_gen):
                            return result
                        live_instance = None
                        if not approval:
                            if do_probe:
                                if confirmed is not None:
                                    live_instance = self._record_confirmed_instance(slot, confirmed)
                                    if seen_inst != confirmed and (slot, seen_inst) not in self._retired_instances:
                                        self._retired_instances.append((slot, seen_inst))
                                else:
                                    live_instance = self._node_instances.get(slot)
                            else:
                                live_instance = self._track_instance(node_id, node_gen, node, seen_inst)
                            key = node_id, adapter, receipt.get("thread_id", thread)
                            self.automations.observe_turn(key, replacing=True)
                            self._search_version += 1
                            version = self._search_version

                        def project(db):
                            if approval:
                                tasks.answer(db, *approval, since=since, node_generation=node_gen)
                            elif tasks.start(db, key, receipt, explicit=True, since=since,
                                             node_generation=node_gen, live_instance=live_instance) is not None:
                                event = dict(type="turn.started", node_id=node_id, adapter_id=adapter, thread_id=key[2],
                                             payload=dict(receipt, prompt=request.get("prompt") or request.get("text")))
                                return event, since, version

                        try:
                            self.log.project(project, node_id=node_id, node_generation=node_gen)
                        except sqlite3.Error:
                            logger.warning("Node command succeeded; retrying its task projection")
                            self._wake_reconciler()
        return result

    def _drop_pending_reconciliation(self, node_id):
        with self.lock:
            self._reconcile_pending = {tid: task for tid, task in self._reconcile_pending.items()
                                       if task["node_id"] != node_id}

    def _start_reconciliation(self, pending):
        if not pending:
            return
        with self.lock:
            self._reconcile_pending.update((task["id"], task) for task in pending)
            self._wake_reconciler()

    def _wake_reconciler(self):
        self._reconcile_wake.set()
        if self._reconciler is None:
            self._reconciler = Thread(target=self._reconcile, name="hyperade-reconcile", daemon=True)
            self._reconciler.start()

    @staticmethod
    def _adapter_available(node, adapter):
        # Remote adapter snapshots may predate a node restart.
        if isinstance(node, RemoteNode):
            status, _, raw = node.request("GET", f"{PREFIX}/agents/{adapter}/health", {}, None)
            metadata = decode_json(raw) if status == 200 else None
        else:
            metadata = node.adapters.get(adapter)
        return metadata is not None and (not isinstance(metadata, dict) or metadata.get("online") is not False)

    def _reconcile_task(self, task):
        """Return False when the node cannot yet give an authoritative answer."""
        node_id, adapter = task["node_id"], task["adapter_id"]
        expected_gen = task.get("node_generation") or ""
        path = f"/api/nodes/{node_id}/agents/{adapter}/threads/" + quote(task["thread_id"], safe="")
        with self.lock:
            if self.closed.is_set() or self.demo_mode or self._node_generation(node_id) != expected_gen:
                return True
            node, target = self.route_node("GET", path, "")
            if node is None:
                # Paired adapters aren't routable until the authenticated snapshot arrives.
                return node_id not in self.remote and node_id not in self.ssh_nodes
        try:
            result, detail = self.read_agent(node_id, node, target)
            status = result[0]
        except AdapterError as exc:
            status, detail = exc.status, None
        if status == 404 and not self._adapter_available(node, adapter):
            return False
        if status not in (404, 410) and not isinstance(detail, dict):
            return False
        terminal = None
        with self.lock:
            if (not self.closed.is_set() and not self.demo_mode and self._node(node_id, False) is node
                    and self._node_generation(node_id) == expected_gen):
                self.log.project()
                with self.store.transaction() as db:
                    tasks.reconcile(db, task, detail)
                    terminal = db.execute("""SELECT r.request_id FROM tasks t JOIN task_receipts r
                                             ON r.task_id=t.id AND r.turn_count=t.turn_count
                                             WHERE t.id=? AND t.node_generation=? AND t.turn_count=?
                                             AND NOT t.revoked AND t.state IN ('DONE','ABORTED')""",
                                          (task["id"], expected_gen, task["turn_count"])).fetchone()
        if terminal and terminal[0]:
            self.room_runner.reconciled(terminal[0])
        return True

    def _reconcile(self):
        while True:
            try:
                with self.lock:
                    if self.closed.is_set():
                        return
                    self._reconcile_wake.clear()
                    self.log.project()
                    pending, self._reconcile_pending = self._reconcile_pending, {}
            except sqlite3.Error:
                self._reconcile_wake.wait(2)
                continue
            # Tokenize coalesced replies outside the publication and SSE locks.
            search.update(self.store, search.flush)
            retry = []
            for task in pending.values():
                if self.closed.is_set() or self.demo_mode:
                    break
                try:
                    if self._reconcile_task(task):
                        continue
                except sqlite3.Error:
                    logger.warning("Could not persist thread reconciliation; retrying")
                except (AdapterError, OSError, ValueError, http.client.HTTPException):
                    pass
                retry.append(task)
            with self.lock:
                if self.closed.is_set():
                    return
                for task in retry:
                    self._reconcile_pending.setdefault(task["id"], task)
            self._reconcile_wake.wait(2 if retry else None)

    def _connect(self, row):
        # Registry entries without hub_id were paired with the visible local ID.
        client = RemoteNode(row, row.get("hub_id", self.local_id), self.seed,
                            require_encryption=self.require_encryption,
                            on_connection_change=self._remote_connection_changed)
        self._conn_seq += 1
        client._hub_conn_id = self._conn_seq
        self.remote[row["id"]] = client
        client.pump = Thread(target=self._pump, args=(row["id"], client.events, client), daemon=True)
        client.pump.start()

    def _self(self, address="127.0.0.1", *, pairing=False):
        name = getattr(self.local, "name", "Local node") if self.local is not None else "Local node"
        identity = "hub-" + self.public.hex()[:24] if pairing else self.local_id
        return {"id": identity, "name": name, "port": getattr(self, "port", 18089), "tailscale_ip": address,
                    "public_key": format_public_key(self.public)}

    def _peers(self):
        return [row for row in self.registry["nodes"] if row["id"] != self.local_id]

    def state(self):
        # Capture before collecting nodes so events published during recovery remain replayable.
        event_cursor = self.log.cursor()
        available = aead.is_available()
        with self.lock:
            peers = self._peers()
            remote = self.remote.copy()
            demo = self.demo_mode
        if demo:
            nodes = [_node_state(
                {"id": node.node_id, "name": node.name, "adapters": list(node.adapters),
                 "drop_enabled": _drop_enabled(node), "extensions": {}, "online": True},
                transport="loopback" if node.node_id == "workstation-1" else "tailscale",
                rtt_ms=0.0 if node.node_id == "workstation-1" else 2.4)
                for node in self.simulated.values()]
        else:
            local = self.local
            local_row = next((row for row in self.registry["nodes"] if row["id"] == self.local_id), {})
            if isinstance(local, EmbeddedNode):
                health = local.app.health()
                adapters, extensions = list(health["adapters"].values()), health.get("extensions", {})
            else:
                health = {"capabilities": getattr(local, "capabilities", None), "compute": getattr(local, "compute", None)}
                adapters, extensions = list(local.adapters), getattr(local, "extensions", {})
            online = not isinstance(local, UnavailableNode)
            nodes = [_node_state(
                {"id": self.local_id, "name": local.name, "adapters": adapters,
                 "kind": local_row.get("kind", "host"), "drop_enabled": _drop_enabled(local),
                 "online": online, "extensions": extensions if isinstance(extensions, dict) else {}},
                transport="loopback", rtt_ms=0.0 if online else None,
                configured=local_row.get("capabilities"), reported=health.get("capabilities"),
                compute=snapshot_compute(health.get("compute")))]
            for row in peers + self.ssh_nodes.rows():
                if (node := remote.get(row["id"])) is None:
                    if row.get("transport") == "ssh":
                        nodes.append(_node_state(dict(row, adapters=[], drop_enabled=False, online=False,
                                                      extensions={}), transport="ssh", rtt_ms=None))
                    continue
                online = node.connected
                transport = row.get("transport") or classify_transport(row["tailscale_ip"])
                handshake = {}
                if transport != "ssh":
                    handshake = _handshake_fields(available, transport=transport, online=online,
                                                  error=getattr(node, "_hub_handshake_error", None))
                nodes.append(_node_state(dict(row, adapters=list(node.adapters.values()), drop_enabled=_drop_enabled(node),
                                              online=online, extensions=deepcopy(node.extensions), **handshake),
                                         transport=transport,
                                         rtt_ms=node.rtt_ms if online else None, configured=row.get("capabilities"),
                                         reported=node.capabilities, compute=deepcopy(node.compute)))
        keys = ("id", "name", "tailscale_ip", "port", "public_key")
        ephemeral, archived = self.ephemeral.snapshot() if not demo else ([], [])
        return {"self": self._self(self.local_ip), "peers": [] if demo else [{k: n[k] for k in keys} for n in peers],
                     "nodes": nodes + ephemeral, "demo_mode": demo, "event_cursor": event_cursor,
                     "archived_ephemeral": archived, "crypto_available": available, "web_build_id": self.assets.build_id}

    def discover_nodes(self):
        if self.demo_mode:
            return {"tailscale_available": False, "self": None, "peers": [], "crypto_available": aead.is_available()}
        result = self.discover(self._peers())
        if result["self"]:
            self.local_ip = result["self"]["tailscale_ip"]
        return dict(result, crypto_available=aead.is_available())

    def onboarding_qr(self, host=None):
        with self._setup_lock:
            return self._onboarding_qr(host)

    def _onboarding_qr(self, host):
        demo = self.demo_mode
        port, bound = getattr(self, "port", 18089), getattr(self, "bound_host", "127.0.0.1")
        secondary = self._mobile_server if not demo else None
        secondary_ip = secondary.server_address[0] if secondary else None
        primary = self._primary
        if secondary_ip is not None and host in (None, secondary_ip):
            bound = secondary_ip
        explicit = host is not None
        try:
            listener = ipaddress.ip_address(bound.strip("[]"))
        except ValueError:
            listener = None
        localhost = bound.lower().rstrip(".") == "localhost"
        loopback = localhost or (listener is not None and listener.is_loopback)
        concrete = listener is not None and not (listener.is_loopback or listener.is_unspecified)
        tail_ip = secondary_ip
        if not demo and not tail_ip and not explicit and not concrete:
            tail_ip = tailnet_ipv4(self.local_ip) or self._tail_ip()
        warnings = []
        if demo:
            warnings.append("Demo mode: this QR does not connect to a live node.")
        if not explicit:
            if demo:
                host = "127.0.0.1"
            else:
                fallback = "127.0.0.1" if localhost else bound
                if loopback or not bound or listener is not None and listener.is_unspecified:
                    if tail_ip:
                        host = tail_ip
                    elif is_allowed_ip(self.local_ip, TAILNET):
                        host = self.local_ip
                if host is None:
                    try:
                        build_mobile_connect_url(fallback, port, ticket=None, scheme="http")
                    except ValueError:
                        warnings.append("Listener host is outside private/Tailscale HTTP QR bounds; using loopback.")
                        host = "127.0.0.1"
                    else:
                        host = fallback
        rendered = mobile_connect_qr(host, port, ticket=None, scheme="http")
        address = ipaddress.ip_address(host.strip("[]"))
        if address.is_loopback:
            warnings.append("Loopback target only works on the hub machine, not a separate phone.")
        elif loopback:
            warnings.append("Loopback listener cannot accept connections from a separate phone.")
        if explicit and concrete and listener != address:
            warnings.append(f"The hub is bound specifically to {bound} and will not listen on {host}.")
        if self.ingress == "cloudflare-access":
            warnings.append("Cloudflare Access ingress still requires authorization; the direct HTTP QR does not include it.")
        reachable = (not demo and not (address.is_loopback or address.is_unspecified) and not loopback
                     and (not concrete or listener == address) and self.ingress == "tailscale-direct")
        if reachable and tuple(map(str, self.networks)) != DEFAULT_ALLOWED_CIDRS:
            warnings.append("The phone's source IP must be allowed by hub.allowed_cidrs.")
        return dict(url=rendered["url"], svg=rendered["svg"], host=host, port=port, ingress=self.ingress,
                    bound_host=bound, demo_mode=demo, warnings=warnings, reachable_from_phone=reachable,
                    tailscale_available=tail_ip is not None, tailscale_ip=tail_ip,
                    mobile_tailscale_enabled=secondary is not None,
                    mobile_tailscale_configured=self._setup["mobile_tailscale"]["enabled"],
                    mobile_tailscale_can_enable=bool(not demo and primary and primary.loopback_only
                                                     and self.ingress == "tailscale-direct"),
                    **({"error": self._mobile_error or self._setup_error} if self._mobile_error or self._setup_error else {}))

    @property
    def require_encryption(self):
        return bool((getattr(self, "registry", None) or {}).get("hub", {}).get("require_encryption", False))

    def lan_security(self):
        with self.lock:
            return {"require_encryption": self.require_encryption,
                    "lan_pair_cidrs": list(self.registry["hub"].get("lan_pair_cidrs", ())),
                    "crypto_available": aead.is_available()}

    def set_lan_security(self, changes):
        if not isinstance(changes, dict) or not changes or changes.keys() - {"lan_pair_cidrs", "require_encryption"}:
            raise ValueError("Expected LAN pairing policy")
        # An outbound pairing releases pair_lock during the network exchange.
        with self._mesh_requests, self.pair_lock, self._hold_instance():
            if not self._registry_authoritative:
                raise AdapterError(503, "mesh_registry_unavailable", "Restore nodes.json before editing")
            cfg = self.registry["hub"] | deepcopy(changes)
            registry = validate_nodes_registry(dict(self.registry, hub=cfg))
            networks = tuple(map(ipaddress.ip_network, cfg.get("lan_pair_cidrs", ())))
            self._save_registry(registry)
            with self.lock:
                required = cfg.get("require_encryption", False)
                if required != self.require_encryption:
                    for row in self._peers():
                        client = self.remote.get(row["id"])
                        if isinstance(client, RemoteNode):
                            client.set_require_encryption(required)
                self.registry, self._lan_networks = registry, networks
                return self.lan_security()

    def pair_node(self, request, *, owner_on_loopback=True):
        with self._mesh_requests:
            return self._pair_node(request, owner_on_loopback=owner_on_loopback)

    def _ensure_pairing_identity(self):
        try:
            seed = bytes.fromhex(current(self.seed_path))
        except FileNotFoundError:
            write_private(self.seed_path, self.seed.hex().encode("ascii"))
            return
        public = public_key_from_seed(seed)
        with self.lock:
            self.seed, self.public = seed, public

    def _pair_node(self, request, *, owner_on_loopback):
        epoch = self.mode_epoch()
        with self.pair_lock:
            mutual = request.get("mutual", False)
            if mutual is True and not owner_on_loopback:
                return reply({"error": "local_setup_only"}, 403)
            if self.demo_mode:
                return reply({"error": "pairing_disabled_in_demo"}, 409)
            if not self._registry_authoritative:
                return reply({"error": "mesh_registry_unavailable"}, 503)
            if self.ssh_nodes.load_error:
                return reply({"error": "ssh_registry_unavailable"}, 503)
            if type(mutual) is not bool:
                raise ValueError("Expected mutual boolean")
            if mutual and not isinstance(self.local, EmbeddedNode):
                return reply({"error": "node_agent_unavailable"}, 503)
            if self.closed.is_set():
                return reply({"error": "closing"}, 503)
            target = request.get("peer", request)
            if not isinstance(target, dict):
                raise AdapterError(400, "invalid_request", "Expected a peer object")
            ip, port, code = target.get("tailscale_ip"), target.get("port", 18090), request.get("code")
            tailnet = is_allowed_ip(ip, TAILNET)
            if (not (tailnet or is_allowed_ip(ip, self._lan_networks))
                    or type(port) is not int or not 1024 <= port <= 65535
                    or not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code)):
                raise ValueError("Expected a tailnet or explicitly allowed LAN IP, node port and six-digit code")
            ip = str(ipaddress.ip_address(ip))
            if any(n["tailscale_ip"] == ip and n["port"] == port for n in self.registry["nodes"]):
                return reply({"error": "node_already_paired"}, 409)
            check_pairing_transport(ip, self.require_encryption)
        if tailnet:
            transport, options = classify_transport(ip), {}
            local = self.discover_nodes()["self"]
            if not local:
                return reply({"error": "tailscale_unavailable"}, 503)
            source_ip = local["tailscale_ip"]
        else:
            transport, options = "lan", {"allowed_cidrs": self._lan_networks}
            try:
                source_ip = self._lan_source_ip(ip, port)
            except OSError as exc:
                raise ValueError("No LAN route to the peer") from exc
            if (not is_allowed_ip(source_ip, self._lan_networks) or classify_transport(source_ip) != "lan"
                    or ipaddress.ip_address(source_ip).version != ipaddress.ip_address(ip).version):
                raise ValueError("Hub source IP must be inside an explicitly allowed LAN network")
            source_ip = str(ipaddress.ip_address(source_ip))
        with (self._setup_lock if mutual else nullcontext()), self.pair_lock:
            if self.closed.is_set() or self.mode_epoch() != epoch:
                return reply({"error": "pairing_interrupted"}, 409)
            self._ensure_pairing_identity()
            identity = self._self(source_ip, pairing=True)
            seed = self.seed
            server, provisional = None, False
            revision = self._host_revision
            if mutual and tailnet and is_allowed_ip(ip, self.local.app.allowed_cidrs):
                server, provisional = self._mutual_host(source_ip)
                if server is not None:
                    app = self.local.app
                    options["mutual_node"] = {"id": app.mesh_node_id, "name": app.name, "public_key": app.public_key,
                                              "tailscale_ip": source_ip, "port": server.server_address[1]}
            # LAN configuration authorizes outbound pairing, not a new inbound listener.
        committed = keep_host = False
        row = None
        reverse = None
        try:
            result = self.pair(ip, port, code, identity, **options)
            peer = {k: v for k, v in result.items() if k not in ("mutual", "reverse_peer", "confirmation_id")}
            if "mutual_node" in options and result.get("mutual") is True:
                reverse = validate_reverse_peer(result.get("reverse_peer"), ip, identity, options["mutual_node"], peer)
                row = self._mesh_row(peer, transport, identity["id"], reverse["id"])
            with (self._setup_lock if reverse else nullcontext()), self.pair_lock, self._hold_instance():
                if (self.demo_mode or self.closed.is_set() or self.mode_epoch() != epoch
                        or self.seed != seed or (reverse and self._host_server is not server)):
                    return reply({"error": "pairing_interrupted"}, 409)
                try:
                    with self.lock, self.ephemeral.cv:
                        old = self._check_mesh_id(peer, reverse["id"] if reverse else None)
                except AdapterError as exc:
                    return reply({"error": exc.code}, exc.status)
                if row is None:
                    row = self._mesh_row(peer, transport, identity["id"], None)
                if old is not None and (not reverse or any(old.get(k) != row[k] for k in
                       ("public_key", "tailscale_ip", "port", "hub_id", "reverse_peer_id"))):
                    return reply({"error": "node_id_already_registered"}, 409)
                registry = self._registry_with_peer(row)
                saved_host = registered = False
                try:
                    if reverse:
                        previous_host = self._setup["host_node"]
                        registered = self.local.app.register_peer(reverse)
                        if provisional and self._host_revision == revision:
                            self._save_setup(host_node={"enabled": True, "port": server.server_address[1]})
                            saved_host = True
                    if old is None:
                        self._install_mesh_row(row, registry)
                    committed = True
                    keep_host = reverse is not None
                except Exception:
                    if registered:
                        self.local.app.revoke_peer(reverse["id"], notify=False)
                    if saved_host:
                        self._save_setup(host_node=previous_host)
                    raise
            if reverse:
                self._mesh_changed()
            response = {"paired": True, "peer": peer, "transport": transport}
            confirmation = result.get("confirmation_id")
            if reverse and confirmation:
                # Do not notify the receiving side until our trust and registry writes succeed.
                response["host_confirmed"] = self._confirm_remote_pair(row["id"], confirmation)
            if "mutual" in request:
                response["mutual"] = reverse is not None
            return reply(response, 201)
        finally:
            if provisional and not keep_host:
                with self._setup_lock:
                    if self._host_server is server and self._host_revision == revision:
                        self._stop_host()
            if reverse is not None and row is not None and not committed:
                # Best-effort rollback using the pinned identity, never a registry lock.
                with self.pair_lock:
                    existing = any(n["id"] == row["id"] and n["public_key"] == row["public_key"] for n in self._peers())
                if not existing:
                    cleanup = RemoteNode(row, identity["id"], seed, require_encryption=self.require_encryption)
                    try:
                        cleanup.revoke()
                    finally:
                        cleanup.close()

    @staticmethod
    def _mesh_row(peer, transport, hub_id, reverse_id=None):
        # The full allowlist permits discovery, not a capability claim.
        row = dict(peer, adapters=list(ADAPTER_IDS), drop_enabled=False, kind="host", transport=transport, hub_id=hub_id)
        if reverse_id is not None:
            row["reverse_peer_id"] = reverse_id
        return row

    def _confirm_remote_pair(self, node_id, challenge_id):
        client = self.remote.get(node_id)
        if client is None:
            return False
        for _ in range(2):
            try:
                status, _, body = client.request("POST", PREFIX + "/pair/confirm", {"Content-Type": JSON},
                                                 encode_json({"challenge_id": challenge_id}))
                return status == 200 and decode_json(body) == {"confirmed": True}
            except (ValueError, AdapterError):
                return False
            except (OSError, http.client.HTTPException):
                pass
        return False

    def _check_mesh_id(self, peer, reverse_id):
        def conflict():
            return AdapterError(409, "node_id_already_registered", "Node identity conflicts with a registered node")

        node_id = peer["id"]
        if self.ssh_nodes.load_error:
            raise AdapterError(503, "ssh_registry_unavailable", "SSH registry is unavailable")
        if (node_id == self.local_id or self.ssh_nodes.is_blocked(node_id)
                or node_id in self._pending_mesh_cleanup or self.ephemeral.get(node_id) is not None):
            raise conflict()
        if reverse_id and isinstance(self.local, EmbeddedNode):
            if node_id == self.local.app.mesh_node_id or peer["public_key"] == self.local.app.public_key:
                raise conflict()
        existing = next((row for row in self._peers() if row["id"] == node_id), None)
        if existing and (existing["public_key"] != peer["public_key"] or
                         (reverse_id and existing.get("reverse_peer_id", reverse_id) != reverse_id)):
            raise conflict()
        if reverse_id and any(n["id"] != node_id and n.get("reverse_peer_id") == reverse_id for n in self._peers()):
            raise conflict()
        return existing

    def _registry_with_peer(self, row):
        validate_nodes_registry(dict(self.registry, nodes=[row]), strict_transport=True)
        nodes = [n for n in self.registry["nodes"] if n["id"] != row["id"]]
        registry = validate_nodes_registry(dict(self.registry, nodes=[*nodes, row]))
        self._registry_bytes(registry)  # Before reverse registration or detaching a previous generation.
        return registry

    def _install_mesh_row(self, row, registry):
        """Under pair_lock: reserve the ID, persist unlocked from Hub readers, then publish once."""
        node_id = row["id"]
        with self.lock, self.ephemeral.cv:
            # Never replace a missing authoritative registry with a partial one.
            if not self._registry_authoritative:
                raise AdapterError(503, "mesh_registry_unavailable", self.registry_warning)
            self._check_mesh_id(row, row.get("reverse_peer_id"))
            base = self.registry
            previous = self.remote.pop(node_id, None)
            replaced = previous is not None or node_id in self._removed_mesh_nodes
            existed_gen = node_id in self._mesh_generations and not replaced
            self._pending_mesh_cleanup.add(node_id)
        saved = False
        created_gen = client = None
        clean = not replaced
        try:
            if replaced:
                with self.lock:
                    self._scrub_node_memory(node_id)
                self._purge_mesh_db({node_id}, reset_cursor=True)
                clean = True
            gen = self._ensure_mesh_generation(node_id, force_new=replaced)
            if not existed_gen:
                created_gen = gen
            self._save_registry(registry)
            saved = True
            with self.lock, self.ephemeral.cv:
                if (self.closed.is_set() or self.demo_mode or not self._registry_authoritative or self.registry is not base
                        or self._mesh_generations.get(node_id) != gen or node_id in self.remote
                        or node_id not in self._pending_mesh_cleanup):
                    raise AdapterError(409, "pairing_interrupted", "Pairing changed during persistence")
                self._pending_mesh_cleanup.remove(node_id)
                try:
                    self._check_mesh_id(row, row.get("reverse_peer_id"))
                    self._connect(row)
                except BaseException:
                    client = self.remote.pop(node_id, None)
                    self._pending_mesh_cleanup.add(node_id)
                    raise
                self.registry = registry
                self._removed_mesh_nodes.discard(node_id)
        except BaseException:
            if client is not None:
                with suppress(BaseException):
                    client.close()
            if saved and self.registry is base:
                try:
                    self._save_registry(base)
                except (AdapterError, OSError):
                    clean = False
            if created_gen is not None:
                with self.lock:
                    if self._mesh_generations.get(node_id) == created_gen:
                        self._mesh_generations.pop(node_id)
                if self.store is not None:
                    try:
                        with self.store.transaction() as db:
                            db.execute("DELETE FROM node_generations WHERE node_id=? AND generation=?",
                                       (node_id, created_gen))
                    except BaseException:
                        clean = False
            with self.lock:
                if clean and previous is None and self.registry is base:
                    self._pending_mesh_cleanup.discard(node_id)
            raise
        finally:
            if previous is not None:
                with suppress(BaseException):
                    previous.close()

    def on_mutual_pair(self, mutual_node, remote_hub_peer):
        with self.pair_lock:
            server = self._host_server
            if self.demo_mode or self.closed.is_set() or server is None:
                return None
            local_ip = server.server_address[0]
            if not is_allowed_ip(mutual_node["tailscale_ip"], TAILNET):
                return None
            check_pairing_transport(mutual_node["tailscale_ip"], self.require_encryption)
            self._ensure_pairing_identity()
            reverse = self._self(local_ip, pairing=True)
            if any(reverse["id"] == peer["id"] or reverse["public_key"] == peer["public_key"]
                   for peer in (remote_hub_peer, mutual_node)):
                raise AdapterError(409, "peer_key_conflict", "Hub and node signing identities must be distinct")
            node = validate_reverse_peer(mutual_node, remote_hub_peer["tailscale_ip"], reverse, remote_hub_peer)
            reverse_id = remote_hub_peer["id"]
            with self.lock, self.ephemeral.cv:
                old = self._check_mesh_id(node, reverse_id)
            row = dict(old or self._mesh_row(node, classify_transport(node["tailscale_ip"]), reverse["id"]),
                       **node, kind="host", transport=classify_transport(node["tailscale_ip"]),
                       hub_id=reverse["id"], reverse_peer_id=reverse_id)
            if old != row:
                with self._hold_instance():
                    self._install_mesh_row(row, self._registry_with_peer(row))
        if old != row:
            self._mesh_changed()
        return reverse

    def on_pair_confirmed(self, receipt):
        with self.pair_lock:
            if self.demo_mode or self.closed.is_set():
                return
            try:
                with self._hold_instance():
                    self.log.add({"type": "mesh.peer_paired", "node_id": "hub", "adapter_id": "system",
                                  "ts": utc_now(), "payload": receipt})
            except Exception:
                logger.warning("Could not publish host pairing updates", exc_info=True)

    @staticmethod
    def _registry_bytes(registry):
        raw = encode_json(registry)
        if len(raw) > 1 << 20:
            raise AdapterError(413, "registry_too_large", "nodes.json exceeds 1 MiB")
        return raw

    def _save_registry(self, registry):
        base = self.registry
        raw = self._registry_bytes(registry)
        self.config.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.config.parent, delete=False) as stream:
                tmp = Path(stream.name)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if self.registry is not base:
                raise AdapterError(409, "pairing_interrupted", "Registry changed during persistence")
            os.replace(tmp, self.config)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def _collect_reverse_peers(self, node_id, client=None):
        found = set()
        if client is not None and (rid := client.peer.get("reverse_peer_id")):
            found.add(rid)
        for row in self.registry["nodes"]:
            if row["id"] == node_id and (rid := row.get("reverse_peer_id")):
                found.add(rid)
        if found:
            self._pending_reverse_revokes.setdefault(node_id, set()).update(found)

    def _flush_reverse_revokes(self, node_id) -> bool | None:
        """Return whether peers were revoked, or None if revocation must wait."""
        pending = self._pending_reverse_revokes.get(node_id)
        if not pending:
            return False
        if not isinstance(self.local, EmbeddedNode):
            return None
        for rid in list(pending):
            self.local.app.revoke_peer(rid, notify=False)
            pending.discard(rid)
        self._pending_reverse_revokes.pop(node_id, None)
        return True

    def unpair_node(self, node_id: str):
        with self._mesh_requests:
            client = None
            revoked = False
            removed = False
            try:
                with self.pair_lock, self._hold_instance():
                    with self.lock:
                        if self.demo_mode:
                            return reply({"error": "pairing_disabled_in_demo"}, 409)
                        node_id = validate_node_id(node_id)
                        if node_id == self.local_id:
                            return reply({"error": "cannot_unpair_local"}, 400)
                        if node_id in self.ssh_nodes:
                            return reply({"error": "local_setup_only"}, 403)
                        client = self.remote.get(node_id)
                        if client is None:
                            if node_id not in self._pending_mesh_cleanup and node_id not in self._pending_reverse_revokes:
                                return reply({"error": "not_found"}, 404)
                            if self.ssh_nodes.load_error:
                                return reply({"error": "ssh_registry_unavailable"}, 503)
                        self._pending_mesh_cleanup.add(node_id)
                        self._collect_reverse_peers(node_id, client)
                    had_reverse = self._flush_reverse_revokes(node_id)
                    if had_reverse is None:
                        return reply({"error": "reverse_revoke_unavailable"}, 503)
                    self._remove_mesh_nodes({node_id})
                    removed = True
            finally:
                if client is not None:
                    if not removed:
                        with self.pair_lock, self.lock:
                            if self.remote.get(node_id) is client:
                                self.remote.pop(node_id)
                                self._pending_mesh_cleanup.add(node_id)
                    try:
                        revoked = client.revoke()
                    except BaseException:
                        if removed:
                            raise
                    finally:
                        with suppress(BaseException):
                            client.close()
                        with suppress(BaseException):
                            client.pump.join(timeout=2.25)
            if had_reverse:
                self._mesh_changed()
            return reply({"unpaired": True, "node_id": node_id, "remote_revoked": revoked})

    def _remove_mesh_nodes(self, node_ids):
        # Detach and reserve node_ids first so a DB/IO failure never leaves old peers routable or reusable.
        with self.lock:
            base = self.registry
            clients = [client for node_id in node_ids if (client := self.remote.pop(node_id, None)) is not None]
            self._pending_mesh_cleanup.update(node_ids)
            for node_id in node_ids:
                self._scrub_node_memory(node_id)
        registry = dict(base, nodes=[row for row in base["nodes"] if row["id"] not in node_ids])
        self._save_registry(registry)
        with self.lock:
            if self.registry is not base:
                raise AdapterError(409, "pairing_interrupted", "Registry changed during removal")
            self.registry = registry
        self._purge_mesh_db(node_ids)
        return clients

    def on_peer_revoked(self, peer_id):
        with self.pair_lock, self._hold_instance():
            matches = {n["id"] for n in self._peers() if n.get("reverse_peer_id") == peer_id}
            if matches:
                clients = [c for nid in matches if (c := self.remote.get(nid)) is not None]
                try:
                    self._remove_mesh_nodes(matches)
                finally:
                    for client in clients:
                        with suppress(BaseException):
                            client.close()  # Never send another revoke from the receiving side.
        if matches:
            self._mesh_changed()

    def mode_epoch(self):
        with self._mode_cv:
            return self._mode_epoch

    def _ensure_node(self, node_id, node):
        with self.lock:
            if self._node(node_id, self.demo_mode) is not node:
                raise AdapterError(409, "node_changed", "Target node is no longer active")

    @contextmanager
    def write_scope(self, *, expected_epoch=None, allow_demo=False, demo_error=None):
        """Block mode flips while a write is dispatched without holding registry locks.

        Re-entrant on the same thread. Strict lock order: _setup_lock -> pair_lock -> lock -> _mode_cv (leaf).
        """
        depth = getattr(self._write_local, "depth", 0)
        with self._mode_cv:
            if depth == 0:
                while self._mode_switching and not (self._closing or self.closed.is_set()):
                    if self._switching_thread == get_ident():
                        raise AdapterError(409, "demo_mode_changed", "Cannot write while switching mode")
                    self._mode_cv.wait()
            if self._closing or self.closed.is_set():
                raise AdapterError(503, "hub_closing", "Hub is shutting down")
            if expected_epoch is not None and self._mode_epoch != expected_epoch:
                raise AdapterError(409, "demo_mode_changed", "Demo mode changed during request")
            if not allow_demo and self.demo_mode:
                code, status, msg = demo_error or ("forbidden", 403, "Action is disabled in demo mode")
                raise AdapterError(status, code, msg)
            if depth == 0:
                self._active_writes += 1
        self._write_local.depth = depth + 1
        try:
            yield
        finally:
            self._write_local.depth = depth
            if depth == 0:
                with self._mode_cv:
                    self._active_writes -= 1
                    if self._active_writes == 0:
                        self._mode_cv.notify_all()

    @contextmanager
    def _acquire_lifecycle_locks(self, deadline):
        acquired = []
        try:
            for lk in (self._setup_lock, self.pair_lock, self.lock):
                if not lk.acquire(timeout=max(0.0, deadline - monotonic())):
                    if self._closing or self.closed.is_set():
                        raise AdapterError(503, "hub_closing", "Hub is shutting down")
                    raise AdapterError(503, "hub_busy", "Hub is busy")
                acquired.append(lk)
            yield
        finally:
            for lk in reversed(acquired):
                lk.release()

    def toggle_demo(self, enabled):
        deadline = monotonic() + getattr(self, "_drain_timeout", 10.0)
        tid = get_ident()
        with self._mode_cv:
            while self._mode_switching and not (self._closing or self.closed.is_set()):
                if self._switching_thread == tid:
                    raise AdapterError(409, "demo_mode_changed", "Cannot switch mode while switching mode")
                rem = deadline - monotonic()
                if rem <= 0:
                    raise AdapterError(503, "hub_busy", "Hub is busy switching modes")
                self._mode_cv.wait(rem)
            if self._closing or self.closed.is_set():
                raise AdapterError(503, "hub_closing", "Hub is shutting down")
            self._mode_switching = True
            self._switching_thread = tid
        committed = False
        failed_runs = []
        retired = []
        local_terminals = None
        cancelled_setup = None
        try:
            if enabled:
                cancelled_setup = self._agent_setup_cancel
                cancelled_setup.set()
            with self._mode_cv:
                while self._active_writes > 0 and not (self._closing or self.closed.is_set()):
                    rem = deadline - monotonic()
                    if rem <= 0:
                        raise AdapterError(503, "hub_busy", "In-flight write did not finish in time")
                    self._mode_cv.wait(rem)
                if self._closing or self.closed.is_set():
                    raise AdapterError(503, "hub_closing", "Hub is shutting down")
            with self._hold_instance(), self._acquire_lifecycle_locks(deadline):
                if self._closing or self.closed.is_set():
                    raise AdapterError(503, "hub_closing", "Hub is shutting down")
                if enabled != self.demo_mode or (not enabled and self._recovery_pending):
                    was_demo = self.demo_mode
                    if enabled:
                        def cancel_live(db):
                            inbox.cancel_stale_mcp(db, reason="demo_mode_enabled")
                            inbox.cancel_stale_room(db, reason="demo_mode_enabled")
                            self.room_runner.enter_demo(db)

                        self.log.reset(change=cancel_live)
                    else:
                        pending = self._real()
                        self.log.reset(self.store)
                    self.notify_store.bind_store(None if enabled else self.store)
                    self._handoff_origins.clear()
                    if enabled:
                        self.approvals.set_paused(True)
                        with self._decision_handlers_lock:
                            self._decision_handlers.clear()
                    with self._mode_cv:
                        self.demo_mode = enabled
                        self._mode_epoch += 1
                    committed = True
                    if enabled:
                        failed_runs = self.room_runner.clear_runs(retired)
                        self.room_broker.enter_demo()
                        self.automations.stop()
                        if isinstance(self.local, EmbeddedNode):
                            local_terminals = self.local.app.terminals
                        self._recovery_pending = False
                        self._agent_setup_cancel.set()
                        self._stop_cloudflare()
                        self._stop_mobile()
                        self._stop_host()
                        self.ephemeral.enter_demo()
                        self._reload_extensions()
                    else:
                        self._recovery_pending = True
                        self._agent_setup_cancel = Event()
                        prev_ext = getattr(self, "extensions", None)
                        app = self.local.app if isinstance(self.local, EmbeddedNode) else None
                        prev_node_ext = app.extensions if app is not None else None
                        try:
                            self._reload_extensions()
                        except BaseException:
                            if was_demo:
                                # Flip back to demo FIRST, completely independent of SQLite.
                                with self._mode_cv:
                                    self.demo_mode = True
                                    self._mode_epoch += 1
                                self._recovery_pending = False
                                cur_ext = getattr(self, "extensions", None)
                                cur_node_ext = app.extensions if app is not None else None
                                if cur_ext is not prev_ext or cur_node_ext is not prev_node_ext:
                                    with suppress(BaseException):
                                        self._reload_extensions_locked()
                                    if getattr(self, "extensions", None) is cur_ext and cur_ext is not prev_ext:
                                        self.extensions = prev_ext
                                        if cur_ext is not None:
                                            with suppress(BaseException):
                                                cur_ext.close()
                                    if app is not None and app.extensions is cur_node_ext and cur_node_ext is not prev_node_ext:
                                        app.extensions = None
                                        self._managed_node_ext = False
                                        if cur_node_ext is not None:
                                            with suppress(BaseException):
                                                cur_node_ext.close()
                                with suppress(Exception):
                                    self.log.reset(None)
                                with self.log.ready:
                                    if self.log.store is not None:
                                        self.log.store = None
                                        self.log.floor = self.log.seq = self.log.seq + 1
                                        self.log.rows.clear()
                                        self.log.bytes = 0
                                        self.log.ready.notify_all()
                                with suppress(Exception):
                                    self.notify_store.bind_store(None)
                            raise
                        self._restore_host()
                        self.ssh_nodes.restore()
                        self._restore_mobile()
                        self._restore_cloudflare()
                        self._start_reconciliation(pending)
                        self.automations.start()
                        self._recovery_pending = False
                        self.approvals.set_paused(False)
            if enabled:
                self.ssh_nodes.pause(demo=True)
                self.ephemeral.stop_quick_tunnel(demo=True)
        finally:
            if enabled and local_terminals is not None:
                try:
                    local_terminals.close(permanent=False)
                except AdapterError:
                    logger.warning("Could not reclaim local terminal when entering demo mode")
            if enabled and not committed and cancelled_setup is not None and not (self._closing or self.closed.is_set()):
                got = self._setup_lock.acquire(timeout=0.5)
                try:
                    if (not self.demo_mode and not (self._closing or self.closed.is_set())
                            and self._agent_setup_cancel is cancelled_setup):
                        self._agent_setup_cancel = Event()
                finally:
                    if got:
                        self._setup_lock.release()
            with self._mode_cv:
                self._mode_switching = False
                self._switching_thread = None
                self._mode_cv.notify_all()
            self.room_runner._stop(retired)
            self.room_runner.notify_runs(failed_runs)

    def second_look(self, node_id, adapter_id, raw_tid, body, *, expected_epoch=None):
        return run_second_look(self, node_id, adapter_id, raw_tid, body, expected_epoch=expected_epoch)

    @contextmanager
    def handoff_scope(self, node_id, adapter_id, *, expected_epoch=None):
        with self.write_scope(expected_epoch=expected_epoch, allow_demo=False,
                              demo_error=("forbidden", 403, "Handoff is disabled in demo mode")):
            with self.lock:
                node = self._node(node_id, False)
                node_identity = self._node_identity(node_id, node)
                generation = self._node_generation(node_id)  # Event key, not the connection-bound origin identity.
            if (node is None or not node_identity or isinstance(node, EphemeralNode)
                    or isinstance(node, RemoteNode) and adapter_id not in node.adapters):
                raise AdapterError(404, "not_found", "Unknown handoff target")
            yield node, node_identity, generation

    def handoff_provenance(self, node_id, generation, args, root_sha256, response):
        try:
            return project_handoff_provenance(self.store, node_id, args["adapter_id"], args["thread_id"],
                                              generation, root_sha256=root_sha256, response=response)
        except sqlite3.Error:
            raise AdapterError(503, "state_unavailable", "Cannot read handoff events") from None

    def finish_handoff_prepare(self, node_id, node, identity, generation, origin):
        with self.lock:
            if (self._node(node_id, False) is not node or self._node_generation(node_id) != generation
                    or self._node_identity(node_id, node) != identity):
                raise AdapterError(409, "node_changed", "Handoff source is no longer active")
            if origin is not None:
                handoff, workspace_id = origin
                self.record_handoff_origin(handoff["handoff_id"], node_id, identity, workspace_id, node,
                                           repo_ref=handoff["repo_ref"], patch_sha256=handoff["patch_sha256"])

    def _prune_handoff_origins(self, now):
        for hid in [k for k, entry in self._handoff_origins.items() if entry[5] <= now]:
            del self._handoff_origins[hid]

    def record_handoff_origin(self, handoff_id, node_id, node_generation, workspace_id, node, *,
                              repo_ref=None, patch_sha256=None):
        if not node_generation or not isinstance(workspace_id, str) or not workspace_id:
            return
        now = monotonic()
        with self.lock:
            if (self.demo_mode or self.closed.is_set() or self._node(node_id, False) is not node
                    or self._node_identity(node_id, node) != node_generation):
                raise AdapterError(409, "node_changed", "Handoff source is no longer active")
            self._prune_handoff_origins(now)
            self._handoff_origins[handoff_id] = (
                node_id, node_generation, workspace_id, deepcopy(repo_ref), patch_sha256, now + 3600.0
            )
            self._handoff_origins.move_to_end(handoff_id)
            while len(self._handoff_origins) > 256:
                self._handoff_origins.popitem(last=False)

    def verify_handoff_origin(self, handoff_id, node_id, node_generation, workspace_id, *,
                              repo_ref=None, patch_sha256=None):
        if not node_generation or not isinstance(workspace_id, str) or not workspace_id:
            return False
        now = monotonic()
        with self.lock:
            self._prune_handoff_origins(now)
            entry = self._handoff_origins.get(handoff_id)
            return entry is not None and entry[:5] == (node_id, node_generation, workspace_id, repo_ref, patch_sha256)

    def purge_handoff_origins(self, node_id):
        with self.lock:
            for hid in [k for k, entry in self._handoff_origins.items() if entry[0] == node_id]:
                del self._handoff_origins[hid]

    @contextmanager
    def agent_setup_scope(self, *, write=False):
        with self._setup_lock:
            self._live_setup(write=write)
            cancel = self._agent_setup_cancel
        # Never hold the gateway's setup lock across a CLI handshake.
        with stop_probe_on(cancel):
            yield cancel

    def require_live_extensions(self):
        if self.demo_mode:
            raise AdapterError(409, "extensions_disabled_in_demo", "Extensions are disabled in demo mode")

    def _extension_change(self, reason, action, *args, **kwargs):
        from .extensions import publish_extension_update

        # Reload consumes the reason on this thread. A config-only save may not reload.
        previous = getattr(self._write_local, "extension_reason", None)
        self._write_local.extension_reason = reason
        try:
            result = action(*args, **kwargs)
            if self._write_local.extension_reason:
                publish_extension_update(self)
            return result
        finally:
            self._write_local.extension_reason = previous

    def install_extension(self, *args, **kwargs):
        return self._extension_change("install", super().install_extension, *args, **kwargs)

    def toggle_extension(self, ext_id, payload):
        reason = "enable" if isinstance(payload, dict) and payload.get("enabled") else "disable"
        return self._extension_change(reason, super().toggle_extension, ext_id, payload)

    def delete_extension(self, ext_id):
        return self._extension_change("remove", super().delete_extension, ext_id)

    def extension_config(self, ext_id, values=None):
        if not isinstance(values, dict) or "_preflight" in values:
            return super().extension_config(ext_id, values)
        return self._extension_change("config", super().extension_config, ext_id, values)

    def _peek_node(self, node_id):
        """Identity check under the registry lock, including inside a store transaction."""
        if node_id in self._pending_mesh_cleanup:
            return None
        return self.local if node_id == self.local_id else self.remote.get(node_id) or self.ephemeral.peek(node_id)

    def _node(self, node_id, demo):
        if demo:
            return self.simulated.get(node_id)
        if node_id in getattr(self, "_pending_mesh_cleanup", ()):
            return None
        return self.local if node_id == self.local_id else self.remote.get(node_id) or self.ephemeral.get(node_id)

    def notify_drop_share(self, node_id, share_id):
        # Read the grant from the selected node, never from the browser's copy.
        node, target = self.route_node("GET", f"/api/nodes/{node_id}/drop/outbox", "")
        if node is None:
            raise AdapterError(404, "not_found", "Unknown Drop node")
        try:
            status, _, raw = node.request("GET", target, {}, None)
            if status != 200:
                raise AdapterError(502, "node_request_failed", "Cannot read Outbox")
            items = decode_json(raw, max_bytes=JSON_LIMIT)["items"]
            item = next((row for row in items if row["share_id"] == share_id), None)
            if item is None:
                raise AdapterError(404, "not_found", "Unknown share")
            name, size, expires = item["name"], item["size"], item["expires_at"]
            if (item["source"] not in ("drop", "outbox") or not isinstance(name, str) or len(name) > 255
                    or not plain_segment(name) or sensitive_segment(name)
                    or type(size) is not int or size < 0 or type(expires) not in (int, float)):
                raise ValueError("Invalid share")
        except (OSError, http.client.HTTPException):
            raise AdapterError(502, "node_transport_failed", "Cannot reach Drop node") from None
        except (ValueError, TypeError, KeyError):
            raise AdapterError(502, "invalid_node_response", "Invalid Outbox response") from None
        with self.lock:
            if self.demo_mode:
                raise AdapterError(403, "outbox_disabled_in_demo", "Outbox is disabled in demo mode")
            if self._node(node_id, False) is not node or not _drop_enabled(node) or expires <= time():
                raise AdapterError(404, "not_found", "Share is no longer available")
            self.notify_store.notify_drop_share(node_id, share_id, name, size)
        return reply({"queued": True}, 202)

    def _clip_changed(self, meta, change):
        # Existing clients treat this metadata-only event as a list invalidation.
        return self.log.add({"type": "drop.clip_added", "ts": utc_now(), "node_id": "hub",
                             "adapter_id": "system", "payload": meta}, change=change)

    def drop_clips(self, method, clip_id, payload):
        with self.lock:
            if self.demo_mode:
                raise AdapterError(403, "clips_disabled_in_demo", "Clips are disabled in demo mode")
            now = time()
            if method == "GET":
                with self.store.transaction() as db:
                    return reply({"items": list_clips(db, now)})
            if method == "DELETE":
                if self._clip_changed({"id": clip_id, "deleted": True}, lambda db: delete_clip(db, clip_id, now)):
                    return reply({"ok": True})
                return reply({"error": "not_found"}, 404)
            text = payload.get("text")
            if payload.keys() - {"text", "target_node"} or not isinstance(text, str) or not text.strip():
                raise ValueError("Expected nonempty text and optional target_node")
            if len(text.encode("utf-8")) > 64 << 10:
                raise AdapterError(413, "clip_too_large", "Clip exceeds 64 KiB")
            meta = dict(id=secrets.token_hex(16), created_at=now, expires_at=now + 86400)
            if "target_node" in payload:
                meta["target_node"] = validate_node_id(payload["target_node"])
            clip = dict(meta, text=text)
            self._clip_changed(meta, lambda db: add_clip(db, clip))
            return reply(clip, 201)

    @staticmethod
    def _handoff_request(node, suffix, headers, body, expected):
        try:
            status, response_headers, raw = node.request("POST", PREFIX + suffix, headers, body)
        except (OSError, http.client.HTTPException):
            raise AdapterError(502, "node_transport_failed", "Drop handoff request failed") from None
        except (ValueError, TypeError, KeyError, AttributeError):
            raise AdapterError(502, "invalid_node_response", "Invalid Drop handoff response") from None
        if status != expected:
            if type(status) is int and 400 <= status <= 599:
                code = "not_found" if status == 404 else "node_request_failed"
                raise AdapterError(status, code, "Drop handoff request rejected")
            raise AdapterError(502, "invalid_node_response", "Invalid Drop handoff response")
        return response_headers, raw

    def drop_handoff(self, request, *, expected_epoch=None):
        if not isinstance(request, dict) or request.keys() != {"source_node_id", "target_node_id", "filename"}:
            raise ValueError("Expected source_node_id, target_node_id and filename")
        source_id, target_id, filename = request["source_node_id"], request["target_node_id"], request["filename"]
        plan = plan_cross_node_handoff(source_id, target_id, filename, 0)
        with self.write_scope(expected_epoch=expected_epoch, allow_demo=True):
            with self.lock:
                source, target = self._node(source_id, self.demo_mode), self._node(target_id, self.demo_mode)
            if source is None or target is None:
                raise AdapterError(404, "not_found", "Node not found")
            if isinstance(target, EphemeralNode):
                raise AdapterError(404, "not_found", "Drop handoff target must be a host")
            if not _drop_enabled(source):
                raise AdapterError(403, "forbidden", "Source node has Drop disabled")
            headers, body = {"Content-Type": JSON}, encode_json({"filename": filename})
            if not plan["requires_relay"]:
                response, raw = self._handoff_request(source, "/drop/handoff", headers, body, 201)
                mime, size = None, None
            else:
                media_headers, raw = self._handoff_request(source, "/drop/read", headers, body, 200)
                try:
                    name = drop_media_name(media_headers["X-HyperADE-Media-Name"])
                    mime = media_headers["X-HyperADE-Media-Mime"]
                    if (not isinstance(raw, bytes) or media_headers.get("Content-Type") != "application/octet-stream"
                            or name != filename or not valid_media_mime(mime)):
                        raise ValueError
                    size = len(raw)
                    plan_cross_node_handoff(source_id, target_id, name, size)
                except (ValueError, TypeError, KeyError, AttributeError):
                    raise AdapterError(502, "invalid_node_response", "Invalid Drop handoff source media") from None
                upload = {"Content-Type": "application/octet-stream", "X-HyperADE-Media-Name": quote(name, safe=""),
                          "Content-Length": str(size)}
                response, raw = self._handoff_request(target, "/media", upload, raw, 201)
        try:
            if response.get("Content-Type") != JSON:
                raise ValueError
            saved = decode_json(raw)
            key, saved_size = saved["media_id"], saved["size"]
            mime = saved["mime"] if size is None else mime
            if (saved["name"] != filename or not isinstance(key, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", key)
                    or type(saved_size) is not int or not 0 <= saved_size <= MEDIA_LIMIT
                    or size is not None and size != saved_size or not valid_media_mime(mime)):
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError):
            raise AdapterError(502, "invalid_node_response", "Invalid Drop handoff media result") from None
        return reply(dict(mode=plan["mode"], source_node_id=source_id, target_node_id=target_id,
                          media_id=key, name=filename, size=saved_size, mime=mime), 201)

    def terminal_node(self, node_id):
        with self.lock:
            if (not self.demo_mode and node_id == self.local_id
                    and isinstance(self.local, EmbeddedNode) and self.local.node_id == node_id):
                return self.local
        return None

    def terminal_request(self, node, route, method, query, body, epoch, listener):
        def stopped():
            return (self.closed.is_set() or listener.listener_closed.is_set() or self.demo_mode
                    or self._primary is not listener or self.mode_epoch() != epoch or self.local is not node)

        # Validate again after reading the body. Only opening a cursor is in
        # the write scope; socket writes and stream waits never hold it.
        try:
            with self.write_scope(expected_epoch=epoch):
                if node is None or self.terminal_node(route[1]) is not node or stopped():
                    raise AdapterError(403, "forbidden", "Local terminal unavailable")
                return node.app.terminals.request(method, route[2], route[3], extension_query(query), body, stopped)
        except AdapterError as exc:
            if exc.code == "demo_mode_changed":
                raise AdapterError(403, "forbidden", "Mode changed") from None
            raise

    def route_node(self, method, path, query):
        checkpoint = CHECKPOINT_ROUTE.fullmatch(path)
        git_action = GIT_ACTION_ROUTE.fullmatch(path)
        if method == "DELETE":
            match = WORKTREE_DELETE.fullmatch(path) or OUTBOX_DELETE.fullmatch(path)
        else:
            match = checkpoint or git_action or FILES_ROUTE.fullmatch(path) or _ROUTE.fullmatch(path)
        if not match or (checkpoint and query):
            return None, ""
        node_id, suffix = match.groups()
        if suffix.startswith(("/drop/outbox", "/drop/download/")):
            expected = "GET"
            if suffix.startswith("/drop/outbox/"):
                expected = "POST" if suffix.endswith("/share") else "DELETE"
            if method != expected or query:
                return None, ""
            if self.demo_mode:
                raise AdapterError(403, "outbox_disabled_in_demo", "Outbox is disabled in demo mode")
            node = self._node(node_id, False)
            if isinstance(node, EphemeralNode) or not _drop_enabled(node):
                return None, ""
            return node, PREFIX + suffix
        management = AGENT_MANAGEMENT.fullmatch(suffix)
        if management:
            if query or method != ("GET" if suffix.endswith("/setup") else "POST"):
                return None, ""
            if self.demo_mode:
                raise AdapterError(409, "setup_disabled_in_demo", "示范模式不执行 Agent 管理")
            node = self._node(node_id, False)
            if not isinstance(node, (EmbeddedNode, RemoteNode)):
                return None, ""
            if isinstance(node, RemoteNode) and suffix.endswith("/probe"):
                aid = suffix.split("/")[2]
                if node.allowlist is not None and aid not in node.allowlist:
                    return None, ""
                if aid not in ADAPTER_IDS and aid not in node.adapters:
                    return None, ""
            return node, PREFIX + suffix
        ext = suffix.startswith("/ext/")
        if ext:
            self.require_live_extensions()
            _, _, ext_id, tail = suffix.split("/", 3)
            validate_ext_id(unquote(ext_id, errors="strict"))
            for part in tail.split("/"):
                decoded = unquote(part, errors="strict")
                if "/" in decoded:
                    raise ValueError("Encoded extension separator")
                extension_subpath(decoded)
            extension_query(query)
        if suffix.startswith("/agents/"):
            try:
                validate_adapter_id(suffix.split("/", 3)[2])
            except ValueError:
                return None, ""
        if suffix == "/drop/status" and query:
            return None, ""
        workspace = (suffix.startswith("/agents/") and suffix.count("/") == 3
                     and suffix.endswith(("/workspaces", "/worktrees")))
        prune = suffix.startswith("/agents/") and suffix.endswith("/worktrees/prune")
        post = prune or suffix in ("/media", "/drop/init", "/drop/chunk", "/drop/finish", "/drop/cancel", "/drop/status") or (
            suffix.startswith("/agents/") and suffix.endswith(("/turns", "/steer", "/stop", "/approve"))
            and ("/threads/" not in suffix or suffix.count("/") == 5))
        if checkpoint:
            post = suffix.endswith("/restore")
        if git_action:
            post = not suffix.endswith("/pr/status")
            if post and query:
                raise ValueError("Unexpected Git action query")
        if method != "DELETE" and (method not in ("GET", "POST")
                                   or not (workspace or ext) and (method == "POST") != post):
            return None, ""
        demo = self.demo_mode
        if git_action and demo:
            raise AdapterError(403, "git_actions_disabled_in_demo", "Demo Git actions are disabled")
        if checkpoint and demo:
            raise AdapterError(403, "checkpoints_disabled_in_demo", "Demo checkpoints are disabled")
        if demo and (method == "DELETE" or method == "POST" and (prune or workspace and suffix.endswith("/worktrees"))):
            raise AdapterError(409, "worktrees_disabled_in_demo", "Demo worktrees are read-only")
        if ext and demo:
            self.require_live_extensions()
        node = self._node(node_id, demo)
        if FILES_ROUTE.fullmatch(path):
            args = extension_query(query)
            limit = args.get("limit", "40")
            if (args.keys() - {"workspace_id", "q", "limit"} or not args.get("workspace_id")
                    or len(args.get("q", "")) > 200 or not re.fullmatch("[0-9]{1,3}", limit)
                    or not 1 <= int(limit) <= 100):
                raise ValueError("Invalid file query")
            if demo and (not node or suffix.split("/")[2] not in node.adapters):
                return None, ""
        if isinstance(node, EphemeralNode) and (not suffix.startswith("/drop/") or not node.drop_enabled or query):
            return None, ""
        if isinstance(node, RemoteNode) and (suffix.startswith("/drop/") and not _drop_enabled(node)
                or suffix.startswith("/agents/") and suffix.split("/")[2] not in node.adapters):
            return None, ""
        return node, PREFIX + suffix + ("?" + query if query else "")

    @contextmanager
    def _hold_instance(self):
        if getattr(self, "_mode_cv", None) is None:
            yield
            return
        # close() may time out waiting for the lifecycle locks even while StateStore
        # is still constructing (and hence not yet visible in self.store).
        with self._mode_cv:
            if self._closing:
                raise AdapterError(503, "hub_closing", "Hub is shutting down")
            self._instance_refs += 1
        try:
            yield
        finally:
            self._release_instance()

    def _release_instance(self):
        with self._mode_cv:
            self._instance_refs -= 1
            if self._instance_refs:
                return
        with self._instance_lock:
            if self.store is not None:
                try:
                    search.update(self.store, search.flush)
                finally:
                    self.store.close()

    def close(self, timeout=None):
        wait = self._close_lock_timeout if timeout is None else max(0.0, float(timeout))
        deadline = monotonic() + wait
        if hasattr(self, "room_runner"):
            self.room_runner.seal()
        with self._mode_cv:
            if self._closing:
                return
            self.closed.set()
            self._closing = True
            self._mode_cv.notify_all()
        try:
            self._close_services(deadline)
        finally:
            self._release_instance()

    def _close_services(self, deadline):
        self.ephemeral.begin_close()
        self.automations.stop()
        self._reconcile_wake.set()
        self._agent_setup_cancel.set()
        self.approvals.close()
        self.room_runner.close()
        self.room_broker.close(deadline=deadline)
        with self._decision_handlers_lock:
            self._decision_handlers.clear()
        acquired = []
        for lk in (self._setup_lock, self.pair_lock, self.lock):
            if lk.acquire(timeout=max(0.0, deadline - monotonic())):
                acquired.append(lk)
            else:
                break
        try:
            if len(acquired) == 3:
                self.room_runner.finalize_close()
                self._stop_cloudflare(permanent=True)
                self._stop_mobile()
                self._stop_host()
            else:
                with suppress(BaseException):
                    self._cloudflare.close()
                for attr in ("_cloudflare_server", "_mobile_server", "_host_server"):
                    server = getattr(self, attr, None)
                    if server is not None:
                        setattr(self, attr, None)
                        with suppress(BaseException):
                            if hasattr(server, "listener_closed"):
                                server.listener_closed.set()
                            stop_listener(server)
        finally:
            for lk in reversed(acquired):
                lk.release()
        if self.log.ready.acquire(timeout=max(0.0, deadline - monotonic())):
            try:
                self.log.ready.notify_all()
            finally:
                self.log.ready.release()
        self.ssh_nodes.close(deadline=deadline)
        self.ephemeral.close()
        self.notify_store.close()
        if hasattr(self, "extensions"):
            self.extensions.close()
        for client in tuple(self.remote.values()):
            client.close()
        if self.local is not None:
            close_before(self.local.app if isinstance(self.local, EmbeddedNode) else self.local, deadline)
        self.room_runner.drain_stops(deadline)
        if self._reconciler is not None:
            self._reconciler.join(timeout=max(0.0, deadline - monotonic()))
