"""Shared HTTP and wire constants."""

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

ADAPTER_IDS = ("codex", "agy-acp", "claude-code", "opencode", "gemini-cli", "kimi-code", "qwen-code", "pi-rpc", "dsh")
NODE_KINDS = ("host", "ephemeral", "endpoint")
NODE_TRANSPORTS = ("loopback", "lan", "tailscale", "reverse_tunnel")
SLOT_NODE_KINDS = ("host", "ephemeral", "endpoint", "all")
EVENT_TYPES = (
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
    "turn.block",
    "turn.metrics",
    "turn.checkpoint",
    "drop.clip_added",
    "drop.outbox_updated",
)
THREAD_OPTIONAL_EVENTS = (
    "heartbeat", "mesh.updated", "mesh.peer_paired", "system.update_available", "system.update_progress",
    "drop.clip_added", "drop.outbox_updated",
)

DEFAULT_LISTEN = "0.0.0.0:18089"
DEFAULT_ALLOWED_CIDRS = ("127.0.0.0/8", "100.64.0.0/10")
DEFAULT_ICON = "chip"
CHUNK_SIZE = 8 << 20
MAX_CHUNK = 16 << 20
MAX_FILE = 100 << 30
HEARTBEAT_INTERVAL = 15
DEFAULT_MAX_JSON_BYTES = 1 << 20
