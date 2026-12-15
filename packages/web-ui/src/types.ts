export type Tab = 'commander' | 'drop' | 'mesh' | 'theme';
export type AdapterId = 'codex' | 'agy-acp' | 'claude-code';

export interface MeshPeer {
  id: string;
  name: string;
  tailscale_ip: string;
  port: number;
  public_key: string;
}

export interface MeshNode extends Pick<MeshPeer, 'id' | 'name'> {
  tailscale_ip?: string;
  icon?: string;
  online?: boolean;
  rtt_ms?: number | null;
  adapters?: AdapterId[] | MeshAdapter[];
  drop_enabled?: boolean;
}

export interface MeshState {
  self?: MeshPeer & MeshNode;
  peers?: (MeshPeer & MeshNode)[];
  nodes?: MeshNode[];
  demo?: boolean;
  demo_mode?: boolean;
}

export interface TailnetPeer {
  hostname: string;
  tailscale_ip: string;
  online: boolean;
  paired: boolean;
  node_id: string | null;
  port?: number;
}
export type DiscoveredPeer = MeshPeer | TailnetPeer;
export interface Discovery { peers: DiscoveredPeer[]; self?: { tailscale_ip: string } | null }
export interface PairRequest { code: string; tailscale_ip: string; port: number }
export interface PairResponse { paired: boolean; peer?: MeshPeer; error?: string }
export interface Workspace { id: string; name: string }
export interface WorkspaceRequest { name: string; parent_id?: string; git_init: boolean }
export interface AgentTarget { node: string; adapter: AdapterId }
export type AgentCapabilities = Partial<Record<'steer' | 'approvals' | 'media' | 'models' | 'workspaces', boolean>>;
export interface AgentHealth { online: boolean; capabilities?: AgentCapabilities; steer_mode?: 'native' | 'restart' }
export interface MeshAdapter extends Partial<AgentHealth> { id: AdapterId }
export interface ModelCatalog {
  models: { id: string; label: string; efforts: string[]; default_effort: string | null }[];
  default_model: string;
}
export interface MediaReceipt { media_id: string; name: string; size: number }

export interface Thread {
  id: string;
  title: string;
  preview?: string;
  workspace_id?: string | null;
  updated_at?: string;
  running?: boolean;
}

export interface ThreadsPage { threads: Thread[]; next_cursor?: string | number | null; has_more?: boolean }
export interface Message { id?: string; role: 'user' | 'assistant' | 'system'; text: string }
export interface Artifact { url: string; name?: string }
export interface ApprovalQuestion {
  id: string;
  header?: string;
  question: string;
  options?: { label: string; description?: string }[] | null;
  isOther?: boolean;
  isSecret?: boolean;
}
export interface Approval {
  request_id: string;
  method?: string;
  reason?: string;
  command?: string | string[];
  cwd?: string;
  grantRoot?: string;
  message?: string;
  questions?: ApprovalQuestion[];
}
export type ApprovalDecision = 'accept' | 'decline' | 'cancel' | Record<string, { answers: string[] }>;
export interface ThreadDetail extends Thread {
  messages: Message[];
  pending_approvals?: Approval[];
  artifacts?: Artifact[];
}
export interface TurnRequest {
  prompt: string; thread_id?: string; workspace_id?: string; request_id: string;
  model?: string; effort?: string; media_ids?: string[];
}
export interface TurnReceipt { thread_id: string; turn_id?: string; status: string }
export type AgentEventType = 'heartbeat' | 'thread.updated' | 'turn.started' | 'turn.delta' |
  'turn.approval_required' | 'turn.artifact' | 'turn.completed' | 'turn.failed';
export interface AgentEvent {
  seq: number;
  ts: string;
  node_id: string;
  adapter_id: AdapterId;
  type: AgentEventType;
  thread_id?: string;
  payload: Record<string, unknown>;
}

export interface DropFile { name: string; size: number; mtime: number }
export interface DropRecent { files: DropFile[]; truncated?: boolean }
export interface DropSession { session_id: string; node_id: string; name: string; size: number; chunk_size: number }
export interface DropChunk { ok: boolean; session_id: string; received: number; size: number }
export interface DropReceipt { ok: boolean; node_id: string; name: string; size: number; saved_at: number }

export type Preset = 'obsidian' | 'slate' | 'daylight';
export type SpriteModel = AdapterId;
export type SpriteMood = 'idle' | 'focus' | 'happy';
export interface ThemeConfig {
  preset: Preset;
  sprite_enabled: boolean;
  sprite_model: SpriteModel;
  sprite_mood: SpriteMood;
  wallpaper_url?: string | null;
  node_icons?: Record<string, string>;
}
export type ThemeUploadKind = 'wallpaper' | 'node_icon';
export interface ThemeUploadResponse { ok: true; url: string; theme: ThemeConfig }
