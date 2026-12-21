import { WORKTREE_ENV_KEYS, WORKTREE_PORT_BASE, WORKTREE_PORT_STRIDE } from '../../protocol/ts';
import { agentPath, apiFetch, fetchApiResponse, post, segment, threadPath } from './api';
import { t } from './i18n';
import { readWorkspaces } from './routeApi';
import type { AgentTarget, Checkpoint, GitDiffResponse, ThreadUsageSummary, Workspace } from './types';

export interface VerifyProfile { argv: string[]; timeout_s: number }
export interface VerifyProfileResponse {
  workspace_id: string; profile: VerifyProfile | null; round_idx?: number; circuit_broken?: boolean;
}
export type VerifyNextStep = 'verified_green' | 'retry_turn' | 'circuit_broken_needs_human';
export interface VerifyRunRequest {
  workspace_id: string; worktree_path?: string; round_idx?: number; max_rounds?: number;
  thread_id?: string; reset_rounds?: boolean; reset_only?: boolean;
}
export interface VerifyRunResponse {
  exit_code: number | null; timed_out: boolean; duration_ms: number; output_tail: string;
  next_step: VerifyNextStep; repair_prompt: string | null; round_idx: number; max_rounds: number;
}

const profiles = '/api/verify-profiles';
export function readVerifyProfile(workspace_id: string, scope?: { adapter_id?: string; thread_id?: string }, signal?: AbortSignal) {
  const query = new URLSearchParams({ workspace_id });
  if (scope?.adapter_id?.trim() && scope.thread_id?.trim()) {
    query.set('adapter_id', scope.adapter_id);
    query.set('thread_id', scope.thread_id);
  }
  return apiFetch<VerifyProfileResponse>(profiles + '?' + query, { signal });
}
export const saveVerifyProfile = (workspace_id: string, argv: string[] | null, timeout_s?: number, signal?: AbortSignal) =>
  apiFetch<VerifyProfileResponse>(profiles, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ workspace_id, argv, timeout_s }), signal,
  });
export const runVerify = (target: AgentTarget, req: VerifyRunRequest, signal?: AbortSignal) =>
  post<VerifyRunResponse>(agentPath(target) + '/verify', req, signal);
export const resetVerifyRounds = (target: AgentTarget, workspace_id: string, thread_id: string, signal?: AbortSignal) =>
  post<{ ok: true; round_idx: 0; circuit_broken: false }>(agentPath(target) + '/verify',
    { workspace_id, thread_id, reset_only: true }, signal);

export const verifyLocked = (roundIdx: number, result?: VerifyRunResponse, circuitBroken = false) =>
  Boolean(circuitBroken) ||
  result?.next_step === 'circuit_broken_needs_human' ||
  (Boolean(result) && result?.next_step !== 'verified_green' && Math.max(roundIdx, result?.round_idx ?? 0) >= 2);

export function parseVerifyArgv(raw: string): string[] | null {
  const value = raw.trim();
  if (!value) return [];
  if (value.startsWith('[')) {
    try {
      const args: unknown = JSON.parse(value);
      return Array.isArray(args) && args.length && args.every(arg => typeof arg === 'string' && arg.trim()) ? args : null;
    } catch { return null; }
  }
  const tokens: string[] = [];
  let quote: '' | "'" | '"' = '';
  let token = '';
  let hasToken = false;
  for (let i = 0; i < value.length; i++) {
    const ch = value[i];
    if (quote) {
      if (quote === '"' && ch === '\\' && i + 1 < value.length && (value[i + 1] === '"' || value[i + 1] === '\\')) {
        token += value[++i];
      } else if (ch === quote) {
        quote = '';
      } else {
        token += ch;
      }
      continue;
    }
    if (/\s/.test(ch)) {
      if (hasToken) {
        if (!token.trim()) return null;
        tokens.push(token);
        token = '';
        hasToken = false;
      }
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      hasToken = true;
      continue;
    }
    token += ch;
    hasToken = true;
  }
  if (quote) return null;
  if (hasToken) {
    if (!token.trim()) return null;
    tokens.push(token);
  }
  return tokens;
}

export function formatUsageCapsule(summary: ThreadUsageSummary) {
  const count = (n: number) => n < 1000 ? n : Math.round(n / 100) / 10 + 'k';
  const hasIn = summary.has_tokens && summary.has_input_tokens !== false;
  const hasOut = summary.has_tokens && summary.has_output_tokens !== false;
  const tokens = hasIn && hasOut
    ? t('cmdUsageTokens', { input: count(summary.total_input_tokens), output: count(summary.total_output_tokens) })
    : hasIn ? t('cmdUsageTokens', { input: `${count(summary.total_input_tokens)} `, output: ' N/A' })
    : hasOut ? t('cmdUsageTokens', { input: 'N/A ', output: ` ${count(summary.total_output_tokens)}` })
    : t('cmdUsageUnavailable');
  const ms = summary.total_duration_ms;
  return ms > 0 ? tokens + ' · ' + (ms < 1000 ? ms + 'ms' : Math.round(ms / 100) / 10 + 's') : tokens;
}

export const isLoopbackHost = (hostname: string) => ['127.0.0.1', 'localhost', '::1', '[::1]'].includes(hostname);
export const slotPorts = (portBase: number) => Number.isInteger(portBase) && portBase >= 1024 && portBase + 9 <= 65535
  ? Array.from({ length: 10 }, (_, i) => portBase + i) : [];

export type Worktree = {
  task_id: string; branch: string; head?: string | null; dirty?: boolean | null; dirty_count?: number | null;
  ahead?: number | null; behind?: number | null; slot_id?: number | null; port_base?: number | null; linked_dirs?: string[];
};
export type CreatedTree = Worktree & { workspace_id: string; workspace: Workspace; path: string; skipped_links?: string[] };
export type GitAction = (write: () => Promise<void>, report: (message: string) => void) => void;
export type WorktreeEntry = Omit<Worktree, 'task_id' | 'branch'> & {
  task_id: string | null; branch: string | null; path: string; is_hyperade: boolean; locked: boolean;
};
type PruneEntry = Pick<Worktree, 'task_id' | 'branch'>;
type Removed = PruneEntry & { ok: true; path: string; branch_deleted: boolean };
export type PruneResult = {
  target_ref: string; pruned: Removed[]; skipped: ((PruneEntry | Removed) & { reason: string })[];
};
export type Patch = Pick<GitDiffResponse, 'files' | 'diff' | 'truncated' | 'redacted' | 'binary'>;

export const readWorktrees = (target: AgentTarget, workspace_id: string, signal: AbortSignal) =>
  apiFetch<WorktreeEntry[]>(`${agentPath(target)}/worktrees?${new URLSearchParams({ workspace_id })}`, { signal });

export const pruneWorktrees = (target: AgentTarget, workspace_id: string, target_ref?: string) =>
  post<PruneResult>(`${agentPath(target)}/worktrees/prune`, { workspace_id, target_ref });

export const worktreePort = (entry: WorktreeEntry | Worktree) =>
  entry.port_base ?? (entry.slot_id == null ? undefined : WORKTREE_PORT_BASE + entry.slot_id * WORKTREE_PORT_STRIDE);

export function worktreeEnvSnippet(entry: WorktreeEntry | Worktree) {
  if (!entry.task_id || entry.slot_id == null) return '';
  const values = [entry.task_id, entry.slot_id, worktreePort(entry)];
  return WORKTREE_ENV_KEYS.map((key, i) => key + '=' + values[i]).join(' ');
}

export async function createWorktree(target: AgentTarget, workspace_id: string, task_id: string, retry: boolean) {
  const signal = AbortSignal.timeout(60_000);
  const branch = 'hyperade/' + task_id;
  // A lost POST response may already have registered this checkout.
  if (retry) {
    const entries = await readWorktrees(target, workspace_id, signal);
    const entry = entries.find(row => row.branch === branch);
    if (entry) {
      const workspace = (await readWorkspaces(target, signal)).find(row => row.path && row.path === entry.path);
      if (!entry.is_hyperade || entry.task_id !== task_id || !workspace?.id || workspace.id === workspace_id)
        throw new Error(t('worktreeAck'));
      return { ...entry, task_id, branch, workspace, workspace_id: workspace.id };
    }
  }
  const tree = await post<CreatedTree>(`${agentPath(target)}/worktrees`, { workspace_id, task_id }, signal);
  if (!tree?.workspace_id || tree.workspace_id === workspace_id || tree.task_id !== task_id || tree.branch !== branch)
    throw new Error(t('worktreeAck'));
  return tree;
}

export function deleteWorktree(target: AgentTarget, workspace_id: string, task: string, force = false, deleteBranch = false) {
  const query = new URLSearchParams({ workspace_id });
  if (force) query.set('force', '1');
  if (deleteBranch) query.set('delete_branch', '1');
  return apiFetch<{ ok: boolean; branch_deleted: boolean; checkpoint_cleanup_pending?: boolean }>(
    `${agentPath(target)}/worktrees/${segment(task)}?${query}`, { method: 'DELETE' });
}

const checkpoints = (target: AgentTarget, thread: string) => `${threadPath(target, thread)}/checkpoints`;
const checkpoint = (target: AgentTarget, thread: string, seq: number) => `${checkpoints(target, thread)}/${segment(String(seq))}`;
export const readCheckpoints = (target: AgentTarget, thread: string, signal: AbortSignal) =>
  apiFetch<Checkpoint[]>(checkpoints(target, thread), { signal });
export const readCheckpointDiff = (target: AgentTarget, thread: string, seq: number, signal: AbortSignal) =>
  apiFetch<Patch>(`${checkpoint(target, thread, seq)}/diff`, { signal });
export const restoreCheckpoint = (target: AgentTarget, thread: string, seq: number) =>
  post<{ ok: boolean; seq: number; pre_restore: Checkpoint }>(`${checkpoint(target, thread, seq)}/restore`, {});

export async function downloadThread(target: AgentTarget, thread: string, format: 'markdown' | 'html', redact = true) {
  const response = await fetchApiResponse(`${threadPath(target, thread)}/export`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ format, redact }),
  }, `text/${format}`);
  const link = document.createElement('a');
  const url = URL.createObjectURL(await response.blob());
  link.href = url;
  link.download = format === 'html' ? 'thread.html' : 'thread.md';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export type TaskSummary = {
  id: string; node_id: string; adapter_id: string; thread_id: string;
  workspace_id: string; state: string; created_at: number;
};
type TaskRow = Omit<TaskSummary, 'id'> & { id: string | number };
export type MadeArtifact = {
  artifact_id: string; scope: string; task_id: string; node_id: string; adapter_id: string;
  rel_path: string; size_bytes: number; sha256: string; created_at: number;
};

function normalizeTaskId(taskId: string | number): string {
  if (typeof taskId === 'number' && Number.isSafeInteger(taskId) && taskId >= 1) return String(taskId);
  if (typeof taskId !== 'string' || !taskId.trim() || /[\\/\p{Cc}]/u.test(taskId))
    throw new Error(t('madeInvalid'));
  segment(taskId); // Validate the path segment but keep the original string for matching.
  return taskId;
}

export async function listThreadTasks({ node, adapter }: AgentTarget, signal?: AbortSignal) {
  const query = new URLSearchParams({ node_id: node, adapter_id: adapter });
  const result = await apiFetch<{ tasks: TaskRow[] }>(`/api/tasks?${query}`, { signal, cache: 'no-store' });
  const tasks: TaskSummary[] = [];
  for (const row of result.tasks) {
    try { tasks.push({ ...row, id: normalizeTaskId(row.id) }); }
    catch { /* Skip invalid IDs without hiding other tasks. */ }
  }
  return { tasks };
}

function madePath(taskId: string | number) {
  const id = normalizeTaskId(taskId);
  return { id, path: `/api/tasks/${segment(id)}/made` };
}

const validArtifactId = (id: string) => typeof id === 'string' && /^art-[0-9a-f]{32}$/.test(id);

export function readTaskMade(taskId: string | number, signal?: AbortSignal) {
  const { id, path } = madePath(taskId);
  return apiFetch<{ items: MadeArtifact[] }>(path, { signal, cache: 'no-store' })
    .then(({ items }) => ({ items: items.filter(item => item.task_id === id && validArtifactId(item.artifact_id)) }));
}

function downloadName(path: string) {
  const base = path.split(/[\\/]/).pop()?.trim();
  if (!base || /^\.+$/.test(base)) return 'artifact';
  const name = base.replace(/[<>:"|?*\p{Cc}\p{Bidi_Control}]|\.$/gu, '_');
  return /^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(name) ? '_' + name : name;
}

export async function downloadTaskMade(taskId: string | number, artifactId: string, relPath: string, signal?: AbortSignal) {
  if (!validArtifactId(artifactId)) throw new Error(t('madeInvalid'));
  const { path } = madePath(taskId);
  const binary = 'application/octet-stream';
  const response = await fetchApiResponse(`${path}/${artifactId}/download`, { signal, cache: 'no-store' }, binary);
  const blob = await response.blob();
  signal?.throwIfAborted();
  const link = document.createElement('a');
  link.download = downloadName(relPath);
  // Never expose a renderable document, even if the server supplied an HTML MIME type.
  const url = URL.createObjectURL(blob.slice(0, blob.size, binary));
  try {
    link.href = url;
    link.click();
  } finally { setTimeout(() => URL.revokeObjectURL(url), 1000); }
}

export type ReadOnlyMode = 'enforced' | 'prompt_only';
export interface SecondLookRequest {
  target_node_id?: string;
  target_adapter_id: string;
  focus?: string;
  include_diff?: boolean;
  confirm_sensitive?: boolean;
  confirm_target?: boolean;
}
export interface SecondLookResponse {
  review_node_id: string;
  review_adapter_id: string;
  review_thread_id: string;
  read_only_mode: ReadOnlyMode;
  truncated: boolean;
  warnings: string[];
}
export function requestSecondLook(target: AgentTarget, thread: string, req: SecondLookRequest, signal?: AbortSignal) {
  return post<SecondLookResponse>(`${threadPath(target, thread)}/second-look`, {
    ...req,
    target_node_id: req.target_node_id?.trim() || undefined,
    focus: req.focus?.trim() || undefined,
  }, signal);
}

export type TerminalSize = { cols: number; rows: number };
type TerminalInfo = TerminalSize & { terminal_id: string; cwd_name: string; created_at: string };
const terminals = (node: string) => `/api/nodes/${segment(node)}/terminals`;

// Terminal POSTs are single-shot, including on an authentication failure.
async function terminalPost<T>(path: string, data: object, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(15_000);
  const response = await fetchApiResponse(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  }, 'application/json', false);
  return response.json();
}

export const createTerminal = (node: string, workspace_id: string, { cols, rows }: TerminalSize) =>
  terminalPost<TerminalInfo>(terminals(node), { workspace_id, cols, rows });

export function terminalSession(node: string, id: string) {
  const path = `${terminals(node)}/${segment(id)}`;
  return {
    stream: (since: number) => `${path}/stream?since=${since}`,
    input: (data_b64: string, signal: AbortSignal) => terminalPost(path + '/input', { data_b64 }, signal),
    resize: ({ cols, rows }: TerminalSize, signal: AbortSignal) => terminalPost(path + '/resize', { cols, rows }, signal),
    close: () => apiFetch<{ ok: true }>(path, { method: 'DELETE', signal: AbortSignal.timeout(10_000) }),
  };
}
