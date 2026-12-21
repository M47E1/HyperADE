import type { Locale } from './i18n';
import type { ExecutionPolicy, Message, PolicyEnforcement, PolicySupport } from '../../protocol/ts';
export type { Message, ContentBlock, TurnMeta, TurnBlock, EventType as AgentEventType, AgentEvent } from '../../protocol/ts';

export const tabs = ['topology', 'commander', 'drop', 'theme'] as const;
export type CoreTab = typeof tabs[number];
export type Tab = CoreTab | `ext/${string}`;
const settingsSections = ['general', 'agents', 'compute', 'extensions', 'appearance'] as const;
export type SettingsSection = typeof settingsSections[number];
export function tabFromHash(hash: string): Tab {
  const name = hash.slice(1);
  if (/^ext\/[a-z0-9][a-z0-9_-]{0,31}\/\d+$/.test(name)) return name as Tab;
  if (/^#\/?settings(?:\/.*)?$/i.test(hash)) return 'theme';
  return tabs.find(tab => tab === name) ?? 'topology';
}
export function settingsSectionFromHash(hash: string): SettingsSection {
  const name = hash.replace(/^#\/?/, '').toLowerCase();
  if (name === 'theme') return 'appearance';
  return settingsSections.find(section => name === 'settings/' + section) ?? 'general';
}
export type AdapterId = string;
export const isAdapterId = (id: unknown): id is AdapterId => typeof id === 'string' && /^[a-z0-9][a-z0-9_-]{0,31}$/.test(id);
const labels = new Map([
  ['codex', 'Codex'], ['agy-acp', 'Antigravity'], ['claude-code', 'Claude Code'], ['opencode', 'OpenCode'],
  ['gemini-cli', 'Gemini CLI'], ['kimi-code', 'Kimi Code'], ['qwen-code', 'Qwen Code'], ['pi-rpc', 'Pi RPC'], ['dsh', 'DeepSeek Harness'],
]);
export const agentDisplay = (id: AdapterId, displayName?: string) => labels.get(id) ?? (displayName || id);

export interface MeshPeer {
  id: string;
  name: string;
  tailscale_ip: string;
  port: number;
  public_key: string;
}

export type NodeKind = 'host' | 'ephemeral' | 'endpoint';
export type NodeTransport = import('../../protocol/ts').NodeTransport;
export interface NodeCapabilities {
  compute?: boolean;
  agents?: boolean;
  drop?: boolean;
  telemetry?: boolean;
}
export interface NodeComputeInfo {
  provider?: string;
  gpu_name?: string;
  vram_used_mb?: number;
  vram_total_mb?: number;
  model_id?: string;
  tok_s?: number;
  openai_proxy_ready?: boolean;
  bound_consumers?: string[];
}
export interface NodeEphemeralInfo {
  session_id: string;
  joined_at: string;
  expires_at: string;
  warning_before_s: number;
  auto_archive: boolean;
}

export type HandshakeStatus = 'saved' | 'handshaking' | 'connected' | 'failed';
interface HandshakeInfo {
  handshake_status?: HandshakeStatus;
  handshake_error?: string;
  crypto_available?: boolean;
}

export interface MeshNode extends Pick<MeshPeer, 'id' | 'name'>, HandshakeInfo {
  tailscale_ip?: string;
  port?: number;
  icon?: string;
  kind?: NodeKind;
  transport?: NodeTransport;
  capabilities?: NodeCapabilities;
  online?: boolean;
  rtt_ms?: number | null;
  adapters?: AdapterId[] | MeshAdapter[];
  drop_enabled?: boolean;
  compute?: NodeComputeInfo;
  ephemeral?: NodeEphemeralInfo;
  extensions?: Record<string, Record<string, unknown>>;
}

export interface ArchivedEphemeralNode {
  id: string;
  name: string;
  provider?: string | null;
  gpu_name?: string | null;
  joined_at: string;
  archived_at: string;
  reason: string;
}

export interface EphemeralInviteRequest {
  label?: string;
  ttl_seconds?: number;
  session_ttl_seconds?: number;
  warning_before_s?: number;
  capabilities?: ('compute' | 'drop' | 'telemetry')[];
  endpoint_url?: string;
}

export interface EphemeralInviteResponse {
  invite_token: string;
  expires_in: number;
  expires_at: string;
  session_ttl_seconds: number;
  warning_before_s: number;
  hub_node_id: string;
  hub_public_key: string;
  endpoint_url: string;
  endpoint_mode: 'quick-tunnel' | 'loopback' | 'custom' | 'configured' | 'quick-tunnel-required';
  worker_sha256: string;
  quick_tunnel_cmd: string;
  colab_snippet: string;
  endpoint_hint?: string;
  demo?: boolean;
}

export interface ComputeSnippetResponse {
  node_id: string;
  node_name: string;
  base_url: string;
  compute_token: string | null;
  model_id?: string | null;
  bound_consumers: string[];
  openai_proxy_ready: boolean;
  env_snippet: string;
  curl_snippet: string;
  bind_hint?: string;
}

export interface ComputeBindResponse {
  node_id: string;
  bound_consumers: string[];
}

export interface MeshState {
  web_build_id?: string;
  crypto_available?: boolean;
  can_check_update?: boolean;
  can_open_workspace?: boolean;
  can_full_access?: boolean;
  local_setup?: boolean;
  self?: MeshPeer & MeshNode;
  peers?: (MeshPeer & MeshNode)[];
  nodes?: MeshNode[];
  archived_ephemeral?: ArchivedEphemeralNode[];
  demo?: boolean;
  demo_mode?: boolean;
  event_cursor?: number;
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
export interface Discovery { peers: DiscoveredPeer[]; self?: { tailscale_ip: string } | null; crypto_available?: boolean }
export interface PairRequest { code: string; tailscale_ip: string; port: number; mutual?: boolean }
export interface PairResponse extends HandshakeInfo { paired: boolean; peer?: MeshPeer; transport?: 'loopback' | 'lan' | 'tailscale'; mutual?: boolean; host_confirmed?: boolean; error?: string }
export interface UnpairResponse { unpaired: boolean; node_id: string; remote_revoked: boolean }
export interface Workspace { id: string; name: string; path?: string }
export interface Checkpoint {
  seq: number;
  kind: 'before' | 'after' | 'pre_restore';
  turn_id?: string;
  files_changed: number;
  additions: number;
  deletions: number;
}
export interface WorkspaceRequest { name: string; parent_id?: string; git_init: boolean }
export interface AgentTarget { node: string; adapter: AdapterId }
export type AgentCapabilities = Partial<Record<'steer' | 'approvals' | 'media' | 'models' | 'workspaces' | 'read_only_enforced', boolean>>;
export type ProbeStatus = 'ready' | 'needs_login' | 'error' | 'not_installed' | 'unverified';
export const probeLabel = { ready: 'connected', needs_login: 'login', error: 'startError', not_installed: 'missing', unverified: 'checking' } as const;
export interface AgentHealth { online: boolean; policy_support?: Partial<PolicySupport>; capabilities?: AgentCapabilities; steer_mode?: 'native' | 'restart'; probe_status?: ProbeStatus }
export interface MeshAdapter extends Partial<AgentHealth> { id: AdapterId; display_name?: string }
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
  filtered?: boolean;
  method?: string;
  reason?: string;
  command?: string | string[];
  cwd?: string;
  grantRoot?: string;
  message?: string;
  summary?: string;
  options?: { optionId: string; name?: string; kind?: string }[];
  questions?: ApprovalQuestion[];
}
export type ApprovalDecision = 'accept' | 'decline' | 'cancel' | { optionId: string } | Record<string, { answers: string[] }>;
export interface ThreadUsageSummary {
  turns_with_metrics: number;
  has_tokens: boolean;
  has_input_tokens?: boolean;
  has_output_tokens?: boolean;
  total_input_tokens: number;
  total_output_tokens: number;
  total_duration_ms: number;
  total_files_changed: number;
  last_model: string | null;
  last_effort: string | null;
}
export interface QuotaFallbackHint {
  is_quota_error: boolean;
  suggested_adapters: string[];
  reason: string | null;
}
export interface ThreadDetail extends Thread {
  usage_summary?: ThreadUsageSummary;
  quota_hint?: QuotaFallbackHint;
  messages: Message[];
  pending_approvals?: Approval[];
  artifacts?: Artifact[];
  turn_seq?: number;
  node_instance_id?: string;
}
export interface TurnRequest {
  execution_policy?: ExecutionPolicy;
  prompt: string; thread_id?: string; workspace_id?: string; request_id: string;
  model?: string; effort?: string; media_ids?: string[];
  expected_turn_seq?: number;
}
export interface TurnReceipt {
  thread_id: string; turn_id?: string; status: string; turn_seq?: number; node_instance_id?: string;
  execution_policy?: ExecutionPolicy; policy_enforcement?: PolicyEnforcement;
}

export interface DropFile { name: string; size: number; mtime: number }
export interface DropRecent { files: DropFile[]; truncated?: boolean }
export interface DropShare {
  share_id: string;
  name: string;
  source: 'drop' | 'outbox';
  size: number;
  mime: string;
  previewable: boolean;
  created_at: number;
  expires_at: number;
}
export interface DropClip { id: string; text: string; created_at: number; expires_at: number; target_node?: string }
export interface DropSession { session_id: string; node_id: string; name: string; size: number; chunk_size: number }
export interface DropChunk { ok: boolean; session_id: string; received: number; size: number }
export interface DropStatus extends DropSession { ok: boolean; received: number; busy: boolean }
export interface DropReceipt { ok: boolean; node_id: string; name: string; size: number; saved_at: number }

export const presets = {
  dark: { label: 'dark', bg: '#231c33' },
  light: { label: 'light', bg: '#f3ecf0' },
  geek: { label: 'geek', bg: '#142436' },
} as const;
export type Preset = keyof typeof presets;
export const commercial = typeof __COMMERCIAL__ !== 'undefined' && __COMMERCIAL__;
export const spriteModels = ['codex', 'agy-acp', 'claude-code', 'dsh', 'qwen-code', 'opencode', 'kimi-code'] as const;
export type SpriteModel = typeof spriteModels[number];
export type SpriteMood = 'idle' | 'focus' | 'happy';
export type Expression = 'smile' | 'focus' | 'happy' | 'full';
const spriteFamilies = new Map<string, readonly [string, string]>([
  ['codex', ['gpt', '#34e0b8']], ['agy-acp', ['gemini', '#c98eff']], ['gemini-cli', ['gemini', '#c98eff']],
  ['claude-code', ['claude', '#ff9c6e']], ['dsh', ['deepseek', '#5cd2ff']], ['qwen-code', ['qwen', '#a58bff']],
  ['kimi-code', ['minimax', '#eb7ad9']],
]);
export const spriteFamily = (adapter: string) => spriteFamilies.get(adapter) ?? ['glm', '#72d6ff'] as const;
export const spriteUrl = (enabled: boolean, adapter: string, expression: Expression) =>
  enabled && !commercial ? `/theme/sprites/${spriteFamily(adapter)[0]}_${expression}.webp` : undefined;
export interface ThemeConfig {
  preset: Preset;
  locale: Locale;
  start_tab: 'auto' | 'topology' | 'commander';
  sprite_enabled: boolean;
  sprite_model: SpriteModel;
  sprite_mood: SpriteMood;
  wallpaper_url?: string | null;
  wallpapers?: Partial<Record<Preset, string | null>>;
  node_icons?: Record<string, string>;
  agent_descriptions?: Record<string, string>;
}
export const wallpaperFor = (theme: ThemeConfig, preset = theme.preset) => theme.wallpapers?.[preset] ?? theme.wallpaper_url;
export type ThemeUploadKind = 'wallpaper' | `wallpaper_${Preset}` | 'node_icon';
export interface ThemeUploadResponse { ok: true; url: string; theme: ThemeConfig }

export type SlotKind = 'nav_tab' | 'topology_node_card' | 'topology_header_widget' | 'patch_bay_item' | 'commander_hero_widget' | 'fleet_compute_card';
export type SlotNodeKind = NodeKind | 'all';
export interface ExtensionSlot {
  kind: SlotKind;
  id?: string;
  label?: string;
  short_label?: string;
  icon?: string;
  node_scope?: 'local' | 'remote' | 'all';
  node_kind?: SlotNodeKind;
  adapter_scope?: AdapterId[];
  position?: 'before_agents' | 'after_agents';
  order?: number;
  badge_endpoint?: string;
}
export type ExtensionConfigFieldType = 'url' | 'string' | 'number' | 'boolean' | 'select' | 'secret';
export type ExtensionConfigOption = string | { value: string; label: string };
export interface ExtensionConfigField {
  key: string;
  label: string;
  type: ExtensionConfigFieldType;
  required?: boolean;
  default?: string | number | boolean;
  options?: ExtensionConfigOption[];
  description?: string;
}
export interface ContextProvider {
  id: string;
  label: string;
  trigger: string;
  description: string;
  endpoint: string;
}
export interface ExtensionFinding {
  severity: 'error' | 'warning' | 'info' | string;
  code: string;
  path: string;
  line: number | null;
  message: string;
}
export type ExtensionStatus = 'active' | 'error' | 'disabled' | 'untrusted';
export interface ExtensionEntry {
  id: string;
  name: string;
  version: string;
  target: 'hub' | 'node' | 'both';
  status?: ExtensionStatus;
  error?: string;
  description?: string;
  author?: string;
  permissions_note?: string;
  enabled?: boolean;
  trusted?: boolean;
  managed?: boolean;
  sha256?: string;
  needs_trust_confirmation?: boolean;
  config_schema?: ExtensionConfigField[];
  context_provider?: ContextProvider;
  files?: string[];
  findings?: ExtensionFinding[];
  ui?: { entry: string; style?: string; slots: ExtensionSlot[] };
}

export interface GitFileStatus {
  path: string;
  orig_path: string | null;
  index_status: string;
  worktree_status: string;
  redacted: boolean;
}
export interface GitSummary {
  git_available: boolean;
  is_git_repo: boolean;
  workspace_id: string;
  workspace_name?: string;
  branch: string | null;
  head: string | null;
  unborn?: boolean;
  merging?: boolean;
  merge_source?: string | null;
  dirty?: boolean;
  truncated?: boolean;
  counts?: { staged: number; unstaged: number; untracked: number; conflicted: number };
  files?: GitFileStatus[];
}
export interface GitDiffFile {
  path: string;
  orig_path: string | null;
  diff: string;
  additions: number;
  deletions: number;
  binary: boolean;
  truncated: boolean;
  redacted: boolean;
  untracked?: boolean;
}
export interface GitDiffResponse {
  git_available: boolean;
  is_git_repo: boolean;
  workspace_id: string;
  scope: 'all' | 'staged' | 'unstaged';
  files: GitDiffFile[];
  diff: string;
  additions: number;
  deletions: number;
  binary?: boolean;
  truncated?: boolean;
  redacted?: boolean;
}
export interface DropHandoffResponse {
  mode: string;
  source_node_id: string;
  target_node_id: string;
  media_id: string;
  name: string;
  size: number;
  mime: string;
}
export type NotifyEventType = 'turn.approval_required' | 'turn.completed' | 'turn.failed' | 'node.online' | 'node.offline' | 'ephemeral.expiring';
export type NotifyChannelType = 'feishu' | 'dingtalk' | 'wecom' | 'telegram' | 'bark' | 'ntfy' | 'webhook';
export interface NotifyChannelEntry {
  id: string;
  label: string;
  config: Record<string, unknown>;
}
export interface NotifyConfig {
  enabled: boolean;
  events: NotifyEventType[];
  min_interval: number;
  dedup_ttl: number;
  channels: NotifyChannelEntry[];
  stats?: Record<string, unknown>;
}
export interface NotifyTestResponse { ok: boolean; sent: number; failed: number }
export interface OnboardingQrResponse {
  url: string;
  svg: string;
  host: string;
  port: number;
  ingress: string;
  bound_host: string;
  demo_mode: boolean;
  warnings: string[];
  reachable_from_phone: boolean;
  tailscale_available: boolean;
  tailscale_ip: string | null;
  mobile_tailscale_enabled: boolean;
  mobile_tailscale_configured: boolean;
  mobile_tailscale_can_enable: boolean;
  error?: string;
}
