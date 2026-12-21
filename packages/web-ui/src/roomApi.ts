import { ApiError, apiFetch, post, segment } from './api';
import { t } from './i18n';

export interface Room {
  id: string;
  title: string;
  mode: 'divide' | 'independent';
  status: 'active' | 'paused' | 'archived' | 'deleted';
  lead_seat_id: string | null;
  phase: 'idle' | 'running' | 'blind_collect' | 'synthesizing';
  epoch: number;
  unassisted_turns: number;
  max_turns: number;
  created_at: number;
  updated_at: number;
  deleted_at: number | null;
}

export const tiers = ['read_only', 'plan', 'ask', 'auto_edit', 'full_access'] as const;
export type Tier = typeof tiers[number];
export const isPromptOnly = (tier?: Tier) => tier === 'read_only' || tier === 'plan';

export interface SeatInput {
  node_id: string;
  adapter_id: string;
  workspace_id: string;
  permission_tier?: Tier;
  is_starter?: boolean;
  nickname?: string;
}
export interface RoomSeat extends Required<SeatInput> {
  id: string;
  room_id: string;
  status: 'idle' | 'busy' | 'waiting' | 'dormant' | 'removed';
  worktree_branch: string | null;
  worktree_task_id: string | null;
  worktree_workspace_id?: string | null;
  thread_id: string | null;
  epoch: number;
  last_activity_at: number | null;
}
export interface RoomSnapshot {
  room_id: string;
  seat_id: string;
  stream_key: string;
  last_seq: number;
  text_buf: string;
  truncated?: boolean;
  meta?: { truncated?: boolean };
  updated_at: number;
}
export interface RoomTask {
  id: string;
  room_id: string;
  title: string;
  description: string;
  kind: 'work' | 'review';
  status: 'open' | 'doing' | 'need' | 'done' | 'cancelled';
  owner_seat_id: string | null;
  needs: string[];
  result_summary: string | null;
  epoch: number;
  updated_at: number;
}
export interface RoomMessage {
  id: number;
  room_id: string;
  root_id: string;
  from_seat_id: string | null;
  to_seat_id: string | null;
  reply_to_msg_id: number | null;
  room_epoch: number;
  kind: 'user' | 'peer' | 'question' | 'answer' | 'review' | 'system';
  head_line: string;
  body: string;
  char_len: number;
  created_at: number;
}
export interface RoomDetail {
  room: Room;
  seats: RoomSeat[];
  tasks: RoomTask[];
  active_snapshots: RoomSnapshot[];
}
export const roomFilters = ['active', 'paused', 'archived', 'all'] as const;
export type RoomFilter = typeof roomFilters[number];
export type RoomInput = Pick<Room, 'title' | 'mode'> & { max_turns?: number; seats?: SeatInput[] };
type SeatUpdate = Partial<Omit<SeatInput, 'is_starter' | 'nickname'>> & {
  action?: 'dormant' | 'wake' | 'rebind' | 'afresh' | 'stop';
  pause_room?: boolean;
  expected_seat_epoch?: number;
};
type TaskInput = { title: string } & Partial<Pick<RoomTask, 'description' | 'kind' | 'needs'>>;
export type MessagePage = { messages: RoomMessage[]; has_more?: boolean };
export const pageSize = 50;

export interface ChronicleEvent {
  id?: string | number;
  event_id?: string | number;
  room_id?: string;
  kind?: string;
  type?: string;
  ts?: number;
  created_at?: number;
  updated_at?: number;
  requested_at?: number | null;
  settled_at?: number | null;
  filtered?: boolean;
  summary?: string;
  title?: string;
  result_summary?: string | null;
  head_line?: string;
  body?: string;
  status?: string;
  from_seat_id?: string | null;
  from_seat_ids?: string[] | null;
  to_seat_id?: string | null;
  seat_id?: string | null;
  message_id?: string | number;
  reply_to_msg_id?: number | null;
  task_id?: string;
  epoch?: number;
  needs?: string[];
  decision_id?: string;
  handoff_id?: string;
  worktree_branch?: string;
}
export type ChroniclePage = {
  events: ChronicleEvent[];
  has_more?: boolean;
  next_before?: string | number | null;
  next_cursor?: string | number | null;
};

const rooms = '/api/rooms';
const roomPath = (id: string) => `${rooms}/${segment(id)}`;
const seatPath = (id: string, sid: string) => `${roomPath(id)}/seats/${segment(sid)}`;

export const listRooms = (status: RoomFilter = 'active', signal?: AbortSignal) =>
  apiFetch<{ rooms: Room[] }>(`${rooms}?status=${status}&limit=${pageSize}`, { signal });
export const createRoom = (input: RoomInput) => post<{ room: Room }>(rooms, input);
export const readRoom = (id: string, signal?: AbortSignal) => apiFetch<RoomDetail>(roomPath(id), { signal });
export const archiveRoom = (id: string) => post<{ room: Room }>(roomPath(id) + '/archive', {});
export const deleteRoom = (id: string) =>
  apiFetch<{ ok: true; room?: Room }>(roomPath(id), { method: 'DELETE' });
export const pauseRoom = (id: string, expected_room_epoch?: number) =>
  post<{ room: Room }>(roomPath(id) + '/pause', { expected_room_epoch });
export const resumeRoom = (id: string, expected_room_epoch?: number, reset_turns?: boolean) =>
  post<{ room: Room }>(roomPath(id) + '/resume', { expected_room_epoch, reset_turns });
export const addSeat = (id: string, input: SeatInput) =>
  post<{ seat: RoomSeat }>(roomPath(id) + '/seats', input);
export const updateSeat = (id: string, sid: string, input: SeatUpdate) =>
  post<{ seat: RoomSeat }>(seatPath(id, sid), input);
export const removeSeat = (id: string, sid: string) =>
  apiFetch<{ ok: true; seat?: RoomSeat }>(seatPath(id, sid), { method: 'DELETE' });
export const listTasks = (id: string, signal?: AbortSignal) =>
  apiFetch<{ tasks: RoomTask[] }>(roomPath(id) + '/tasks', { signal });
export const createTask = (id: string, input: TaskInput) =>
  post<{ task: RoomTask }>(roomPath(id) + '/tasks', input);
export const sendMessage = (id: string, body: string, expected_room_epoch?: number) =>
  post<{ message: RoomMessage; room: Room }>(roomPath(id) + '/message', { body, expected_room_epoch });

function pageLimit(limit: number) {
  if (!Number.isInteger(limit) || limit < 1 || limit > 200) throw new RangeError(t('roomPageSizeError'));
  return String(limit);
}

export function listMessages(id: string, beforeId?: number, signal?: AbortSignal, limit = pageSize) {
  const query = new URLSearchParams();
  if (beforeId !== undefined) {
    if (!Number.isSafeInteger(beforeId) || beforeId < 1) throw new Error(t('badId'));
    query.set('before_id', String(beforeId));
  }
  query.set('limit', pageLimit(limit));
  return apiFetch<MessagePage>(`${roomPath(id)}/messages?${query}`, { signal });
}

export function listChronicle(id: string, { limit = 200, before }: { limit?: number; before?: string | number } = {},
  signal?: AbortSignal) {
  const query = new URLSearchParams({ limit: pageLimit(limit) });
  if (before !== undefined) {
    if (typeof before === 'string' ? !before.trim() : !Number.isFinite(before) || before < 0) throw new Error(t('badId'));
    query.set('before', String(before));
  }
  return apiFetch<ChroniclePage>(`${roomPath(id)}/chronicle?${query}`, { signal });
}

export interface AutomationSchedule {
  mode: 'daily' | 'every_days' | 'weekdays' | 'interval_only' | 'webhook';
  time?: string;
  every_days?: number;
  anchor_date?: string;
  days?: number[];
  notify_desktop: boolean;
  notify_mobile: boolean;
  fallback_on_429?: boolean;
  fallback_adapter_id?: string | null;
}
export interface Automation {
  id: string;
  name: string;
  enabled: boolean;
  trigger_kind: 'interval' | 'webhook';
  interval_s: number | null;
  webhook_mode: 'custom_v2' | 'github' | null;
  allow_tunnel: boolean;
  target_kind: 'thread' | 'room';
  target: Record<string, unknown>;
  prompt_template: string;
  cooldown_s: number;
  max_concurrent: number;
  max_runs_per_hour: number;
  timeout_s: number;
  schedule?: AutomationSchedule;
  last_triggered_at: number | null;
  created_at: number;
  updated_at: number;
  secret: { configured: boolean };
}
export interface AutomationRunDigest {
  excerpt?: string;
  target_adapter?: string;
  node_id?: string;
  thread_id?: string;
  fallback_from?: string;
  error_code?: string;
}
export interface AutomationRun {
  run_id: string;
  auto_id: string;
  status: 'running' | 'ok' | 'failed' | 'timeout';
  worktree_task_id?: string | null;
  dedupe_key: string | null;
  started_at: number;
  finished_at: number | null;
  summary: string | null;
  digest?: AutomationRunDigest | null;
}
export interface AutomationBriefItem {
  run_id: string;
  auto_id: string;
  auto_name: string;
  status: 'running' | 'ok' | 'failed' | 'timeout';
  started_at: number;
  finished_at: number | null;
  summary: string | null;
  target_kind: 'thread' | 'room';
  target?: Record<string, unknown>;
  digest?: AutomationRunDigest | null;
}
export interface AutomationBriefResponse {
  rules_count: number;
  hours: number;
  runs: AutomationBriefItem[];
}
export type AutomationInput = Omit<Automation, 'id' | 'secret' | 'last_triggered_at' | 'created_at' | 'updated_at'>
  & { secret?: string | null };

export const AUTOMATION_MIN_TIMEOUT_S = 10;
const automations = '/api/automations';
const rulePath = (id: string) => `${automations}/${segment(id)}`;
export const webhookPath = (id: string) => '/api/webhooks/' + segment(id);

export function parseTarget(value: unknown): Record<string, unknown> | undefined {
  if (typeof value === 'string') {
    try { value = JSON.parse(value); } catch { return; }
  }
  if (value && typeof value === 'object' && !Array.isArray(value)) return value as Record<string, unknown>;
}

function publicRule({ target, target_json, secret, ...rule }: Automation & { target_json?: unknown }): Automation {
  const parsed = parseTarget(target ?? target_json);
  if (!parsed) throw new Error(t('autoInvalidTarget'));
  return { ...rule, target: parsed, secret: { configured: secret?.configured === true } };
}

export async function listAutomations(signal?: AbortSignal) {
  const result = await apiFetch<{ automations: Automation[] }>(automations, { signal });
  return { automations: result.automations.map(publicRule) };
}

async function saveRule(path: string, { secret, ...fields }: Partial<AutomationInput>) {
  // Never echo the read-side configuration marker or a blank input.
  const body = secret === null || (typeof secret === 'string' && secret.trim()) ? { ...fields, secret } : fields;
  const raw = await post<Automation | { automation: Automation }>(path, body);
  const automation = 'automation' in raw && raw.automation ? raw.automation : raw as Automation;
  return { automation: publicRule(automation) };
}

const automationInputFields = [
  'name', 'enabled', 'trigger_kind', 'interval_s', 'webhook_mode', 'allow_tunnel', 'target_kind', 'target',
  'prompt_template', 'cooldown_s', 'max_concurrent', 'max_runs_per_hour', 'timeout_s', 'schedule', 'secret',
] satisfies (keyof AutomationInput)[];
const automationFields = new Set<string>([
  ...automationInputFields, 'cron', 'id', 'automation',
  'target.room_id', 'target.node_id', 'target.adapter_id', 'target.workspace_id',
  'target.thread_id', 'target.model', 'target.effort', 'target.inject_memory',
  'schedule.mode', 'schedule.time', 'schedule.every_days', 'schedule.anchor_date', 'schedule.days',
  'schedule.notify_desktop', 'schedule.notify_mobile', 'schedule.fallback_on_429', 'schedule.fallback_adapter_id',
]);

function automationValidation(error: ApiError, secret?: string | null) {
  if (error.status !== 400 && error.status !== 422) return;
  const data = error.data as Record<string, unknown> | undefined;
  const field = data?.field;
  const reason = data?.reason ?? data?.message ?? data?.detail ?? error.detail;
  if (typeof field !== 'string' || !automationFields.has(field) || typeof reason !== 'string' ||
    reason.length > 256 || !reason.trim() || /[\r\n\0]/.test(reason)) return;
  if (typeof secret === 'string' && secret.trim() && reason.includes(secret.trim())) return;
  return reason.startsWith(field) ? reason : `${field}: ${reason}`;
}

async function safeAutomationWrite<T>(write: () => Promise<T>, secret?: string | null) {
  try {
    return await write();
  } catch (error) {
    // Never propagate the raw body, error code, or a reflected write-only value.
    if (error instanceof ApiError) throw new ApiError(error.status, automationValidation(error, secret));
    throw new Error(t('requestFailed'));
  }
}
export const createAutomation = (input: AutomationInput) => safeAutomationWrite(() => saveRule(automations, input), input.secret);
export const updateAutomation = (id: string, input: Partial<AutomationInput>) =>
  safeAutomationWrite(() => saveRule(rulePath(id), input), input.secret);
export const deleteAutomation = (id: string) =>
  safeAutomationWrite(() => apiFetch<{ ok: true }>(rulePath(id), { method: 'DELETE' }));
export const runAutomation = (id: string) =>
  safeAutomationWrite(() => post<{ run_id: string; status: 'running' | string }>(`${rulePath(id)}/run`, {}));
export const listRuns = (id: string, signal?: AbortSignal) =>
  apiFetch<{ runs: AutomationRun[] }>(`${rulePath(id)}/runs?limit=${pageSize}`, { signal });
export const readAutomationBrief = (hours = 24, signal?: AbortSignal) => {
  const safeHours = Number.isInteger(hours) && hours >= 1 && hours <= 168 ? hours : 24;
  return apiFetch<AutomationBriefResponse>(`${automations}/brief?hours=${safeHours}`, { signal });
};
