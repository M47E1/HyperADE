// Shared wire types and constants; no runtime dependencies.

export const HEADERS = {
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
} as const;
export const ROUTE_PREFIXES = {
  "nodes": "/api/nodes",
  "events": "/api/events",
  "turns": "/api/turns",
  "drop": "/api/drop",
  "mesh": "/api/mesh"
} as const;

export const ADAPTER_IDS = ["codex", "agy-acp", "claude-code", "opencode", "gemini-cli", "kimi-code", "qwen-code", "pi-rpc", "dsh"] as const;
export const EVENT_TYPES = [
  "thread.updated",
  "turn.started",
  "turn.delta",
  "turn.approval_required",
  "turn.artifact",
  "turn.completed",
  "turn.failed",
  "heartbeat"
] as const;

export const DEFAULT_LISTEN = "0.0.0.0:18089" as const;
export const DEFAULT_ALLOWED_CIDRS = ["127.0.0.0/8","100.64.0.0/10"] as const;
export const DEFAULT_ICON = "chip" as const;
export const CHUNK_SIZE = 8_388_608;
export const MAX_CHUNK = 16_777_216;
export const MAX_FILE = 107_374_182_400;
export const HEARTBEAT_INTERVAL = 15;
export const DEFAULT_MAX_JSON_BYTES = 1_048_576;

export type BuiltinAdapterId = typeof ADAPTER_IDS[number];
export type AdapterId = string;
export type EventType = typeof EVENT_TYPES[number];
export type IngressMode = "tailscale-direct" | "cloudflare-access";

export type CloudflareAccess = {
  enabled: boolean;
  issuer: string;
  aud: string;
  owner_email: string;
};

export type HubConfig = {
  listen?: string;
  ingress_mode: IngressMode;
  allowed_cidrs?: string[];
  cloudflare_access?: CloudflareAccess;
};

export type NodeConfig = {
  id: string;
  name: string;
  icon?: string;
  tailscale_ip: string;
  port: number;
  public_key: string;
  adapters: AdapterId[];
  drop_enabled: boolean;
};

export type NodesRegistry = { schema: 1; hub: HubConfig; nodes: NodeConfig[] };
export type TurnRequest = {
  prompt: string;
  thread_id?: string;
  workspace_id?: string;
  model?: string;
  effort?: string;
  request_id?: string;
  media_ids?: string[];
  expected_turn_seq?: number;
};
export type AdapterCapabilities = { supports_approvals: boolean; supports_artifacts: boolean };

export type AgentEvent = {
  seq: number;
  ts: string;
  node_id: string;
  adapter_id: AdapterId;
  payload: Record<string, unknown>;
} & (
  | { type: "heartbeat"; thread_id?: string }
  | { type: Exclude<EventType, "heartbeat">; thread_id: string }
);

export type DropInitRequest = { name: string; size: number };
export type DropInitResponse = DropInitRequest & {
  session_id: string;
  node_id: string;
  chunk_size: number;
};
export type DropFinishRequest = { session_id: string };
export type DropCancelRequest = DropFinishRequest;
export type DropCancelResponse = { ok: boolean };
export type DropReceipt = DropInitRequest & DropCancelResponse & {
  node_id: string;
  saved_at: number;
};

type MeshIdentity = {
  id: string;
  name: string;
  public_key: string;
};
export type MeshPeer = MeshIdentity & {
  tailscale_ip: string;
  port: number;
};
export type MeshDiscoverResponse = { peers: MeshPeer[] };
export type MeshStateResponse = MeshDiscoverResponse & { self: MeshPeer };
export type PairRequest = { code: string; peer: MeshPeer };
export type PairResponse = { paired: boolean; local?: MeshIdentity; peer?: MeshPeer; error?: string };

export type HandshakeRequest = {
  initiator: string;
  responder: string;
  timestamp: string;
  nonce: string;
  ephemeral: string;
  signature: string;
};
export type HandshakeResponse = {
  ephemeral: string;
  ttl_seconds: number;
  signature: string;
};
export type ProtocolError = { status: number; code: string; message: string };
