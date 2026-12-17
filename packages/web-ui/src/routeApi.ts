import { t, type Key } from './i18n';
import { agentPath, ApiError, apiFetch, post, segment, threadPath } from './api';
import type {
  AgentHealth, AgentTarget, ApprovalDecision, Discovery, DropChunk, DropHandoffResponse, DropReceipt, DropRecent,
  DropSession, DropStatus, GitDiffResponse, GitSummary, MediaReceipt, ModelCatalog, NotifyConfig, NotifyTestResponse,
  OnboardingQrResponse, PairRequest, PairResponse, ThemeUploadKind, ThemeUploadResponse, ThreadsPage, TurnReceipt,
  TurnRequest, UnpairResponse, Workspace, WorkspaceRequest,
} from './types';

export function turnConflict(error: unknown) {
  if (!(error instanceof ApiError) || error.status !== 409) return '';
  return error.code === 'thread_busy' ? t('threadBusy')
    : error.code === 'stale_turn_seq' ? t('staleTurn') : '';
}

const dropPath = (node: string) => `/api/nodes/${segment(node)}/drop`;
export const discoverMesh = (signal?: AbortSignal) => apiFetch<Discovery>('/api/mesh/discover', { signal });
export const pairPeer = (payload: PairRequest) => post<PairResponse>('/api/mesh/pair', payload);
export const unpairPeer = (node_id: string) => post<UnpairResponse>('/api/mesh/unpair', { node_id });
export const readAgent = (target: AgentTarget, signal?: AbortSignal) => apiFetch<AgentHealth>(`${agentPath(target)}/health`, { signal });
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
export const readRecent = (node: string, signal?: AbortSignal) => apiFetch<DropRecent>(`${dropPath(node)}/recent`, { signal });
export const handoffDrop = (payload: { source_node_id: string; target_node_id: string; filename: string }) =>
  post<DropHandoffResponse>('/api/drop/handoff', payload);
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
export const readNotifyConfig = (signal?: AbortSignal) => apiFetch<NotifyConfig>('/api/notify/config', { signal });
export const writeNotifyConfig = (patch: Record<string, unknown>) => post<NotifyConfig>('/api/notify/config', patch);
export const testNotify = (channelId?: string) =>
  post<NotifyTestResponse>('/api/notify/test', channelId ? { channel_id: channelId } : {});
export const readOnboardingQr = (host?: string, signal?: AbortSignal) =>
  apiFetch<OnboardingQrResponse>(`/api/onboarding/qr${host?.trim() ? `?${new URLSearchParams({ host: host.trim() })}` : ''}`, { signal });

export const MAX_MEDIA_SIZE = 25 * 2 ** 20;
export const MAX_MEDIA_COUNT = 8;
const MEDIA_NAME_LIMIT = 1500;

function mediaNameHeader(name: string) {
  const encoded = encodeURIComponent(name);
  if (encoded.length <= MEDIA_NAME_LIMIT) return encoded;
  const dot = name.lastIndexOf('.');
  const suffix = dot > 0 ? encodeURIComponent(name.slice(dot)) : '';
  if (suffix.length >= MEDIA_NAME_LIMIT) throw new Error(t('suffix'));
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
  if (file.size > MAX_MEDIA_SIZE) throw new Error(t('mediaSize'));
  const result = await apiFetch<MediaReceipt>(`/api/nodes/${segment(node)}/media`, {
    method: 'POST', body: file, signal,
    headers: { 'Content-Type': 'application/octet-stream', 'X-HyperADE-Media-Name': mediaNameHeader(file.name) },
  });
  if (!result || typeof result.media_id !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(result.media_id) ||
      result.size !== file.size || typeof result.name !== 'string') {
    throw new Error(t('mediaReceipt'));
  }
  return result;
}

export const CHUNK_SIZE = 8 * 2 ** 20;
export const MAX_FILE = 100 * 2 ** 30;
export const DROP_CANCEL = Symbol();
const validSession = (id: unknown): id is string => typeof id === 'string' && /^[a-f0-9]{32}$/.test(id);
const transientDrop = (error: unknown) => error instanceof TypeError || error instanceof SyntaxError ||
  (error instanceof ApiError && (error.status >= 500 || [408, 409, 425, 429].includes(error.status)));

export class DropError extends Error {
  constructor(readonly key: Key, options?: ErrorOptions) { super(t(key), options); }
}

export class DropInterrupted extends DropError {
  constructor(readonly resumeSessionId: string) { super('interrupted'); }
}

export const cancelDrop = (node: string, session_id: string) =>
  post(`${dropPath(node)}/cancel`, { session_id }, AbortSignal.timeout(5_000));

export async function uploadInChunks(
  node: string, file: File, signal: AbortSignal, onProgress: (received: number, total: number) => void,
  resumeSessionId?: string,
): Promise<DropReceipt> {
  if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > MAX_FILE) {
    throw new DropError('fileSize');
  }
  const path = dropPath(node);
  if (resumeSessionId !== undefined && !validSession(resumeSessionId)) throw new DropError('invalidSession');
  let session_id = resumeSessionId;
  let finishing = false, retries = 0, offset = 0;
  function sessionInfo(value: DropSession) {
    if (!session_id || value?.session_id !== session_id || value.node_id !== node || value.size !== file.size ||
        typeof value.name !== 'string' || !Number.isSafeInteger(value.chunk_size) || value.chunk_size <= 0 || value.chunk_size > CHUNK_SIZE * 2) {
      throw new DropError('receiverSession');
    }
    return Math.min(CHUNK_SIZE, value.chunk_size);
  }
  async function retry(error: unknown) {
    signal.throwIfAborted();
    if (!transientDrop(error) || retries === 3) throw error;
    await new Promise<void>((resolve, reject) => {
      const abort = () => { clearTimeout(timer); reject(signal.reason); };
      const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, 100 * 2 ** retries++);
      signal.addEventListener('abort', abort, { once: true });
    });
  }
  async function status() {
    for (;;) {
      try {
        const result = await post<DropStatus>(`${path}/status`, { session_id }, signal);
        const chunkSize = sessionInfo(result);
        if (result.ok !== true || typeof result.busy !== 'boolean' || !Number.isSafeInteger(result.received) ||
            result.received < offset || result.received > file.size) throw new DropError('invalidOffset');
        if (result.busy) throw new ApiError(409, t('writingChunk'));
        if (result.received > offset) retries = 0;
        offset = result.received;
        return chunkSize;
      } catch (error) { await retry(error); }
    }
  }
  try {
    let chunkSize: number;
    if (session_id) chunkSize = await status();
    else {
      const init = await post<DropSession>(`${path}/init`, { name: file.name, size: file.size }, signal);
      if (validSession(init?.session_id)) session_id = init.session_id;
      chunkSize = sessionInfo(init);
    }
    onProgress(offset, file.size);
    while (offset < file.size) {
      signal.throwIfAborted();
      const next = Math.min(offset + chunkSize, file.size);
      try {
        const result = await apiFetch<DropChunk>(`${path}/chunk`, {
          method: 'POST', body: file.slice(offset, next), signal,
          headers: { 'Content-Type': 'application/octet-stream', 'X-HyperADE-Drop-Session': session_id!, 'X-HyperADE-Drop-Offset': String(offset) },
        });
        if (result?.ok !== true || result.session_id !== session_id || result.received !== next || result.size !== file.size) {
          throw new SyntaxError(t('chunkAck'));
        }
        offset = next;
        retries = 0;
      } catch (error) {
        await retry(error);
        chunkSize = await status();
      }
      onProgress(offset, file.size);
    }
    signal.throwIfAborted();
    finishing = true;
    const result = await post<DropReceipt>(`${path}/finish`, { session_id }, signal);
    if (result?.ok !== true || result.node_id !== node || result.size !== file.size ||
        typeof result.name !== 'string' || !Number.isFinite(result.saved_at) || result.saved_at <= 0) {
      throw new DropError('finishAck');
    }
    return result;
  } catch (error) {
    const terminal = error instanceof ApiError && error.status >= 400 && error.status < 500 && !transientDrop(error);
    if (session_id && (signal.reason === DROP_CANCEL || terminal)) await cancelDrop(node, session_id).catch(() => {});
    if (finishing && !terminal) throw new DropError('uncertain', { cause: error });
    if (!signal.aborted && session_id && transientDrop(error)) throw new DropInterrupted(session_id);
    throw error;
  }
}

/** Read entries before any await. Drop v2 stores a flat set of receive filenames. */
export async function filesFromDrop(transfer: DataTransfer): Promise<File[]> {
  const fallback = Array.from(transfer.files);
  const roots = Array.from(transfer.items).filter(item => item.kind === 'file')
    .map(item => ({ entry: item.webkitGetAsEntry?.(), file: item.getAsFile() }));
  if (!roots.some(root => root.entry || root.file)) return fallback;
  const result: File[] = [];
  async function walk(entry: FileSystemEntry) {
    if (entry.isFile) {
      result.push(await new Promise<File>((yes, no) => (entry as FileSystemFileEntry).file(yes, no)));
    } else if (entry.isDirectory) {
      const reader = (entry as FileSystemDirectoryEntry).createReader();
      for (;;) {
        const entries = await new Promise<FileSystemEntry[]>((yes, no) => reader.readEntries(yes, no));
        if (!entries.length) break;
        for (const child of entries) await walk(child);
      }
    }
  }
  for (const { entry, file } of roots) {
    if (entry) await walk(entry);
    else if (file) result.push(file);
  }
  return result;
}

export function uploadTheme(kind: ThemeUploadKind, file: File, node?: string) {
  if (!file.size || !/^image\/(?:png|jpeg|webp)$/.test(file.type)) throw new Error(t('imageType'));
  const headers: Record<string, string> = {
    'Content-Type': file.type,
    'X-HyperADE-Filename': encodeURIComponent(file.name),
    'X-HyperADE-Theme-Kind': kind,
  };
  if (node !== undefined) headers['X-HyperADE-Node-Id'] = node;
  return apiFetch<ThemeUploadResponse>('/api/theme/upload', { method: 'POST', headers, body: file });
}
