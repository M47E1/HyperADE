import { agentPath, apiFetch, fetchApiResponse, post, segment, threadPath } from './api';
import { t } from './i18n';
import { readWorkspaces } from './routeApi';
import type { AgentTarget, Checkpoint, GitDiffResponse, Workspace } from './types';

export type Worktree = { task_id: string; branch: string };
export type CreatedTree = Worktree & { workspace_id: string; workspace: Workspace };
export type GitAction = (write: () => Promise<void>, report: (message: string) => void) => void;
type TreeEntry = Worktree & { path: string; is_hyperade: boolean };
export type Patch = Pick<GitDiffResponse, 'files' | 'diff' | 'truncated' | 'redacted' | 'binary'>;

export const readWorktrees = (target: AgentTarget, workspace_id: string, signal: AbortSignal) =>
  apiFetch<TreeEntry[]>(`${agentPath(target)}/worktrees?${new URLSearchParams({ workspace_id })}`, { signal });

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
      return { task_id, branch, workspace, workspace_id: workspace.id };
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
