import { agentPath, ApiError, apiFetch, post, segment, threadPath } from './api';
import type { AgentTarget, GitDiffResponse } from './types';

export interface Worktree {
  workspace_id?: string;
  branch: string | null;
  task_id?: string;
  path?: string;
  is_hyperade: boolean;
  dirty: boolean | null;
  ahead: number | null;
  behind: number | null;
}

export interface CreatedWorktree {
  workspace_id: string;
  branch: string;
  copied_files?: string[];
  skipped_files?: string[];
}

export interface Checkpoint {
  seq: number;
  kind: string;
  turn_id?: string;
  files_changed?: number;
  additions?: number;
  deletions?: number;
}

const workspaceQuery = (workspace_id: string) => new URLSearchParams({ workspace_id });
export async function readWorktrees(target: AgentTarget, workspaceId: string, signal?: AbortSignal) {
  try {
    const result = await apiFetch<{ worktrees: Worktree[] }>(`${agentPath(target)}/worktrees?${workspaceQuery(workspaceId)}`, { signal });
    return result.worktrees.length ? result.worktrees : null;
  } catch (error) {
    if (error instanceof ApiError && (
      error.status === 404 || error.status === 501 ||
      (error.status === 503 && (error.code === 'git_ops_unavailable' || error.code === 'git_unavailable')) ||
      (error.status === 400 && (error.code === 'not_git_repo' || (error.code === 'invalid_request' &&
        (error.message === 'Expected a Git workspace root' || error.message === 'Expected an existing Git workspace'))))
    )) return null;
    throw error;
  }
}
export const createWorktree = (target: AgentTarget, workspace_id: string, task_id: string) =>
  post<CreatedWorktree>(`${agentPath(target)}/worktrees`, { workspace_id, task_id });
export const deleteWorktree = (target: AgentTarget, workspaceId: string, task: string, force: boolean, deleteBranch: boolean) => {
  const query = workspaceQuery(workspaceId);
  query.set('force', force ? '1' : '0');
  query.set('delete_branch', deleteBranch ? '1' : '0');
  return apiFetch<{ removed: boolean; branch_deleted: boolean }>(`${agentPath(target)}/worktrees/${segment(task)}?${query}`, { method: 'DELETE' });
};
const checkpointPath = (target: AgentTarget, thread: string) => `${threadPath(target, thread)}/checkpoints`;
export async function readCheckpoints(target: AgentTarget, thread: string, signal?: AbortSignal) {
  try {
    return (await apiFetch<{ items: Checkpoint[] }>(checkpointPath(target, thread), { signal })).items;
  } catch (error) {
    if (error instanceof ApiError && [404, 501, 503].includes(error.status)) return null;
    throw error;
  }
}
export const readCheckpointDiff = (target: AgentTarget, thread: string, seq: number, signal?: AbortSignal) =>
  apiFetch<GitDiffResponse>(`${checkpointPath(target, thread)}/${segment(String(seq))}/diff`, { signal });
export const restoreCheckpoint = (target: AgentTarget, thread: string, seq: number) =>
  post<{ restored_seq: number; pre_restore_seq: number; files_restored?: number }>(`${checkpointPath(target, thread)}/${segment(String(seq))}/restore`, {});

type GitAction = {
  stage: [{ paths: string[] | '*' }, { staged: boolean; paths: string[] | '*' }];
  unstage: [{ paths: string[] | '*' }, unknown];
  discard: [{ paths: string[]; thread_id?: string }, { discarded: boolean; pre_discard_seq?: number | null }];
  commit: [{ message: string }, { commit: string; branch: string; summary: string }];
  merge: [{ target_branch?: string }, unknown];
  'merge/abort': [Record<string, never>, unknown];
  push: [{ remote?: string; set_upstream?: boolean }, { remote: string; branch: string; pushed: boolean }];
  pr: [{ title: string; body: string; base?: string; draft?: boolean }, { url: string; number?: number }];
};

export function writeGit<K extends keyof GitAction>(target: AgentTarget, workspace_id: string, action: K, body: GitAction[K][0]) {
  return post<GitAction[K][1]>(`${agentPath(target)}/git/${action}`, { ...body, workspace_id });
}

export const readGitPrStatus = (target: AgentTarget, workspaceId: string, signal?: AbortSignal) =>
  apiFetch<{ available: boolean; authenticated: boolean; reason?: string }>(
    `${agentPath(target)}/git/pr/status?${workspaceQuery(workspaceId)}`, { signal });
