import { agentPath, apiFetch, MAX_MEDIA_SIZE, post, segment, threadPath } from './api';
import { t } from './i18n/commander';
import type { AgentHealth, AgentTarget, ApprovalDecision, GitDiffResponse, GitSummary, MediaReceipt, ModelCatalog,
  ThreadsPage, TurnReceipt, TurnRequest, Workspace, WorkspaceRequest } from './types';

export async function readWorkspaces(target: AgentTarget, signal?: AbortSignal) {
  const result = await apiFetch<Workspace[] | { workspaces: Workspace[] }>(`${agentPath(target)}/workspaces`, { signal });
  return Array.isArray(result) ? result : result.workspaces;
}
export const createWorkspace = (target: AgentTarget, body: WorkspaceRequest) =>
  post<Workspace>(`${agentPath(target)}/workspaces`, body);
export const readModels = (target: AgentTarget, signal?: AbortSignal) =>
  apiFetch<ModelCatalog>(`${agentPath(target)}/models`, { signal });
export const readThreads = (target: AgentTarget, signal?: AbortSignal, cursor?: string | number) =>
  apiFetch<ThreadsPage>(`${agentPath(target)}/threads${cursor == null ? '' : `?cursor=${encodeURIComponent(cursor)}`}`, { signal });
export const startTurn = (target: AgentTarget, body: TurnRequest) => post<TurnReceipt>(`${agentPath(target)}/turns`, body);
export const answerApproval = (target: AgentTarget, id: string, request_id: string, decision: ApprovalDecision) =>
  post<void>(`${threadPath(target, id)}/approve`, { request_id, decision });
export const readGitSummary = (target: AgentTarget, workspaceId: string, signal?: AbortSignal) =>
  apiFetch<GitSummary>(`${agentPath(target)}/git/summary?${new URLSearchParams({ workspace_id: workspaceId })}`, { signal });
export const readGitDiff = (
  target: AgentTarget,
  opts: { workspace_id: string; scope?: 'all' | 'staged' | 'unstaged'; path?: string; include_untracked?: boolean },
  signal?: AbortSignal,
) => {
  const params = new URLSearchParams({ workspace_id: opts.workspace_id });
  if (opts.scope) params.set('scope', opts.scope);
  if (opts.path) params.set('path', opts.path);
  if (opts.include_untracked) params.set('include_untracked', '1');
  return apiFetch<GitDiffResponse>(`${agentPath(target)}/git/diff?${params}`, { signal });
};

export const MAX_MEDIA_COUNT = 8;
const MEDIA_NAME_LIMIT = 1500;

function mediaNameHeader(name: string) {
  const encoded = encodeURIComponent(name);
  if (encoded.length <= MEDIA_NAME_LIMIT) return encoded;
  const dot = name.lastIndexOf('.');
  const suffix = dot > 0 ? encodeURIComponent(name.slice(dot)) : '';
  if (suffix.length >= MEDIA_NAME_LIMIT) throw new Error(t('api.mediaExtTooLong'));
  let prefix = '';
  // Iterate Unicode code points: never split a surrogate pair or an encoded byte.
  for (const char of dot > 0 ? name.slice(0, dot) : name) {
    const part = encodeURIComponent(char);
    if (prefix.length + part.length + suffix.length > MEDIA_NAME_LIMIT) break;
    prefix += part;
  }
  return (prefix || '_') + suffix;
}

export async function uploadMedia(node: string, file: File, signal: AbortSignal) {
  if (file.size > MAX_MEDIA_SIZE) throw new Error(t('api.mediaTooLarge'));
  const result = await apiFetch<MediaReceipt>(`/api/nodes/${segment(node)}/media`, {
    method: 'POST', body: file, signal,
    headers: { 'Content-Type': 'application/octet-stream', 'X-HyperADE-Media-Name': mediaNameHeader(file.name) },
  });
  if (!result || typeof result.media_id !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(result.media_id) ||
      result.size !== file.size || typeof result.name !== 'string') {
    throw new Error(t('api.invalidMediaReceipt'));
  }
  return result;
}

export const readAgent = (target: AgentTarget, signal?: AbortSignal) => apiFetch<AgentHealth>(`${agentPath(target)}/health`, { signal });
