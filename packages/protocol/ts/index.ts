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
  "event_version": "X-HyperADE-Event-Version",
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

export const ADAPTER_IDS = [
  "codex", "agy-acp", "claude-code", "opencode", "gemini-cli", "kimi-code", "qwen-code", "pi-rpc", "dsh",
  "goose", "auggie", "cline", "copilot", "claude-acp"
] as const;
export const EXECUTION_POLICIES = ["default", "read_only", "workspace_auto", "full_access"] as const;
export const POLICY_ENFORCEMENTS = ["enforced", "prompt_only", "unsupported"] as const;
export const POLICY_ERRORS = {
  "owner_loopback_required": {"status": 403, "code": "owner_loopback_required"},
  "worktree_required_for_auto": {"status": 400, "code": "worktree_required_for_auto"},
  "unsupported_policy": {"status": 400, "code": "unsupported_policy"}
} as const;
export const WORKTREE_SLOT_MIN = 1;
export const WORKTREE_SLOT_MAX = 64;
export const WORKTREE_PORT_BASE = 19000;
export const WORKTREE_PORT_STRIDE = 10;
export const WORKTREE_ENV_KEYS = ["HYPERADE_WORKTREE_ID", "HYPERADE_WORKTREE_SLOT", "HYPERADE_PORT_BASE"] as const;
export const NODE_KINDS = ["host", "ephemeral", "endpoint"] as const;
export const NODE_TRANSPORTS = ["loopback", "lan", "tailscale", "reverse_tunnel", "ssh"] as const;
export const SLOT_NODE_KINDS = ["host", "ephemeral", "endpoint", "all"] as const;
export const EVENT_VERSION = "1b" as const;
export const EVENT_TYPES = [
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
  "extensions.updated",
  "approval.external",
  "inbox.updated",
  "room.updated",
  "room.paused",
  "turn.stopped",
  "automation.run_finished"
] as const;

export const DEFAULT_LISTEN = "0.0.0.0:18089" as const;
export const DEFAULT_ALLOWED_CIDRS = ["127.0.0.0/8","100.64.0.0/10"] as const;
export const DEFAULT_ICON = "chip" as const;
export const CHUNK_SIZE = 8_388_608;
export const MAX_CHUNK = 16_777_216;
export const MAX_FILE = 107_374_182_400;
export const HEARTBEAT_INTERVAL = 15;
export const DEFAULT_MAX_JSON_BYTES = 1_048_576;
export const MAX_TOOL_OUTPUT_BYTES = 65_536;
export const MAX_BLOCKS_BYTES = 262_144;

export type BuiltinAdapterId = typeof ADAPTER_IDS[number];
export type ExecutionPolicy = typeof EXECUTION_POLICIES[number];
export type PolicyEnforcement = typeof POLICY_ENFORCEMENTS[number];
export type PolicySupport = Record<ExecutionPolicy, PolicyEnforcement>;
export type AdapterId = string;
export type EventType = typeof EVENT_TYPES[number];
export type IngressMode = "tailscale-direct" | "cloudflare-access";
export type NodeKind = typeof NODE_KINDS[number];
export type NodeTransport = typeof NODE_TRANSPORTS[number];
export type SlotNodeKind = typeof SLOT_NODE_KINDS[number];

export type NodeCapabilities = {
  compute?: boolean;
  agents?: boolean;
  drop?: boolean;
  telemetry?: boolean;
};

export type NodeComputeInfo = {
  provider?: string;
  gpu_name?: string;
  vram_used_mb?: number;
  vram_total_mb?: number;
  model_id?: string;
  tok_s?: number;
  openai_proxy_ready?: boolean;
  bound_consumers?: string[];
};

export type NodeEphemeralInfo = {
  session_id: string;
  joined_at: string;
  expires_at: string;
  warning_before_s: number;
  auto_archive: boolean;
};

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
  lan_pair_cidrs?: string[];
  cloudflare_access?: CloudflareAccess;
};

export type NodeConfig = {
  id: string;
  hub_id?: string;
  reverse_peer_id?: string;
  name: string;
  icon?: string;
  tailscale_ip: string;
  port: number;
  public_key: string;
  adapters: AdapterId[];
  drop_enabled: boolean;
  kind?: Exclude<NodeKind, "ephemeral">;
  transport?: Exclude<NodeTransport, "reverse_tunnel" | "ssh">;
  capabilities?: NodeCapabilities;
};

export type NodesRegistry = { schema: 1; hub: HubConfig; nodes: NodeConfig[] };
export type TurnRequest = {
  prompt: string;
  execution_policy?: ExecutionPolicy;
  thread_id?: string;
  workspace_id?: string;
  model?: string;
  effort?: string;
  request_id?: string;
  media_ids?: string[];
  expected_turn_seq?: number;
};
export type AdapterCapabilities = { supports_approvals: boolean; supports_artifacts: boolean };

export type ContentBlock =
  | { kind: "text"; text: string }
  | { kind: "thinking"; text: string; duration_ms?: number }
  | { kind: "tool_call"; call_id: string; name: string; summary?: string; status: "running" | "ok" | "error";
      duration_ms?: number; output?: string; truncated?: boolean }
  | { kind: "file_change"; path: string; status: "A" | "M" | "D" | "R"; additions?: number; deletions?: number };

export type TurnMeta = {
  model?: string;
  effort?: string;
  duration_ms?: number;
  input_tokens?: number;
  output_tokens?: number;
  checkpoint_seq?: number;
  files_changed?: number;
  additions?: number;
  deletions?: number;
};

export type Message = {
  id?: string;
  role: "user" | "assistant" | "system";
  text: string;
  blocks?: ContentBlock[];
  meta?: TurnMeta;
};
export type TurnBlock = { turn_id: string } & (
  | { op: "append"; block: ContentBlock }
  | { op: "upsert"; block: Extract<ContentBlock, { kind: "tool_call" }> }
);

type ThreadOptionalEventType = "heartbeat" | "mesh.updated" | "mesh.peer_paired"
  | "system.update_available" | "system.update_progress" | "drop.clip_added" | "drop.outbox_updated" | "extensions.updated" | "approval.external" | "inbox.updated"
  | "room.updated" | "room.paused" | "automation.run_finished";

export type AgentEvent = {
  seq: number;
  ts: string;
  node_id: string;
  adapter_id: AdapterId;
  payload: Record<string, unknown>;
} & (
  | { type: ThreadOptionalEventType; thread_id?: string }
  | { type: "turn.block"; thread_id: string; payload: TurnBlock }
  | { type: Exclude<EventType, ThreadOptionalEventType | "turn.block">; thread_id: string }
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
export type PairRequest = { code: string; peer: MeshPeer; mutual_node?: MeshPeer };
export type PairResponse = {
  paired: boolean;
  local?: MeshIdentity;
  peer?: MeshPeer;
  error?: string;
  mutual?: boolean;
  reverse_peer?: MeshPeer;
  transport?: Exclude<NodeTransport, "reverse_tunnel" | "ssh">;
};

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
