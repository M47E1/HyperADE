"""Shared HTTP and wire constants."""

from typing import get_args

from .types import BuiltinAdapterId, ThreadOptionalEventType

HEADERS = {
    "token": "X-HyperADE-Token",
    "nonce": "X-HyperADE-Nonce",
    "proof": "X-HyperADE-Proof",
    "node_id": "X-HyperADE-Node-Id",
    "timestamp": "X-HyperADE-Timestamp",
    "mesh_nonce": "X-HyperADE-Mesh-Nonce",
    "signature": "X-HyperADE-Signature",
    "session_id": "X-HyperADE-Session-Id",
    "mac": "X-HyperADE-MAC",
    "event_version": "X-HyperADE-Event-Version",
    "drop_session": "X-HyperADE-Drop-Session",
    "drop_offset": "X-HyperADE-Drop-Offset"
}
ROUTE_PREFIXES = {
    "nodes": "/api/nodes",
    "events": "/api/events",
    "turns": "/api/turns",
    "drop": "/api/drop",
    "mesh": "/api/mesh"
}

# Raw DELETE suffixes shared by the Hub and Node. Only worktrees take a query.
WORKTREE_DELETE_PATH = r"/agents/[a-z0-9][a-z0-9_-]{0,31}/worktrees/[a-z0-9][a-z0-9_-]{0,47}"
OUTBOX_DELETE_PATH = r"/drop/outbox/[0-9a-f]{32}"

ADAPTER_IDS = get_args(BuiltinAdapterId)
NODE_KINDS = ("host", "ephemeral", "endpoint")
NODE_TRANSPORTS = ("loopback", "lan", "tailscale", "reverse_tunnel", "ssh")
SLOT_NODE_KINDS = ("host", "ephemeral", "endpoint", "all")
EVENT_VERSION = "1b"
LEGACY_EVENT_TYPES = (
    "thread.updated",
    "turn.started",
    "turn.delta",
    "turn.approval_required",
    "turn.artifact",
    "turn.completed",
    "turn.failed",
    "heartbeat",
    "mesh.updated",
    "mesh.peer_paired",
    "system.update_available",
    "system.update_progress",
)
EVENT_TYPES = LEGACY_EVENT_TYPES + (
    "turn.block",
    "turn.metrics",
    "turn.checkpoint",
    "drop.clip_added",
    "drop.outbox_updated",
    "extensions.updated",
    "approval.external",
    "inbox.updated",
    "room.updated",
    "room.paused",
    "turn.stopped",
)
THREAD_OPTIONAL_EVENTS = get_args(ThreadOptionalEventType)

MAX_TOOL_OUTPUT_BYTES = 64 << 10
MAX_BLOCKS_BYTES = 256 << 10

DEFAULT_LISTEN = "0.0.0.0:18089"
DEFAULT_ALLOWED_CIDRS = ("127.0.0.0/8", "100.64.0.0/10")
DEFAULT_ICON = "chip"
CHUNK_SIZE = 8 << 20
MAX_CHUNK = 16 << 20
MAX_FILE = 100 << 30
HEARTBEAT_INTERVAL = 15
DEFAULT_MAX_JSON_BYTES = 1 << 20
