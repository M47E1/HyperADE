import { isAdapterId } from './types';
import type {
  AgentEvent, AgentEventType, AgentHealth, AgentTarget, ApprovalDecision, Discovery, DropChunk, DropHandoffResponse,
  DropReceipt, DropRecent, DropSession, DropStatus, ExtensionEntry, GitDiffResponse, GitSummary, MediaReceipt, MeshState,
  ModelCatalog, NotifyConfig, NotifyTestResponse, OnboardingQrResponse, PairRequest, PairResponse, ThemeConfig, UnpairResponse,
  ThemeUploadKind, ThemeUploadResponse, ThreadDetail, ThreadsPage, TurnReceipt, TurnRequest, Workspace, WorkspaceRequest,
} from './types';

export function errorText(error: unknown) {
  return error instanceof Error ? error.message : '请求失败，请重试。';
}

class ApiError extends Error {
  constructor(readonly status: number, message: string, readonly code?: unknown) { super(message); }
}

let restoreSession: (() => Promise<boolean>) | undefined;
export function installSessionRecovery(recover: () => Promise<boolean>) {
  restoreSession = recover;
  return () => { if (restoreSession === recover) restoreSession = undefined; };
}
export const recoverSession = () => restoreSession?.();

export function turnConflict(error: unknown) {
  if (!(error instanceof ApiError) || error.status !== 409) return '';
  return error.code === 'thread_busy' ? '另一客户端正在操作此会话，请稍后再试。'
    : error.code === 'stale_turn_seq' ? '会话已被另一客户端更新，请确认最新内容后重试。' : '';
}

function segment(value: string) {
  if (!value || value === '.' || value === '..') throw new Error('无效的标识符。');
  return encodeURIComponent(value);
}

async function fetchApiResponse(path: string, init: RequestInit = {}, accept = 'application/json', retry = true): Promise<Response> {
  const url = new URL(path, location.origin);
  if (url.origin !== location.origin || !url.pathname.startsWith('/api/') || url.hash) {
    throw new Error('只允许访问同源 API。');
  }
  const headers = new Headers(init.headers);
  if (accept !== '*/*' || !headers.has('Accept')) headers.set('Accept', accept);
  const response = await fetch(url.pathname + url.search, {
    ...init, headers, credentials: 'same-origin', redirect: 'error', cache: 'no-store',
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null) as { message?: unknown; error?: unknown } | null;
    const message = body?.message ?? body?.error;
    // Only retry the Hub's pre-dispatch auth denial, not an ambiguous failure or a consumed stream.
    if (retry && response.status === 401 && body?.error === 'authentication_required' &&
        !(init.body instanceof ReadableStream) && !init.signal?.aborted && await recoverSession()) {
      init.signal?.throwIfAborted();
      return fetchApiResponse(path, init, accept, false);
    }
    throw new ApiError(response.status, typeof message === 'string' ? message : `请求失败（HTTP ${response.status}）`, body?.error);
  }
  return response;
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetchApiResponse(path, init);
  return response.status === 204 ? undefined as T : response.json() as Promise<T>;
}

function post<T>(route: string, payload: object, signal?: AbortSignal) {
  return apiFetch<T>(route, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal,
  });
}

const agentPath = ({ node, adapter }: AgentTarget) => {
  if (!isAdapterId(adapter)) throw new Error('无效的代理 ID。');
  return `/api/nodes/${segment(node)}/agents/${adapter}`;
};
const threadPath = (target: AgentTarget, id: string) => `${agentPath(target)}/threads/${segment(id)}`;
const dropPath = (node: string) => `/api/nodes/${segment(node)}/drop`;

export const readMesh = (signal?: AbortSignal) => apiFetch<MeshState>('/api/mesh/state', { signal });
export const readExtensions = (signal?: AbortSignal) => apiFetch<ExtensionEntry[]>('/api/extensions', { signal });
export function extensionAsset(extId: string, url: unknown, kind: 'module' | 'style'): string | undefined {
  if (!isAdapterId(extId) || typeof url !== 'string') return;
  const prefix = `/api/ext-assets/${extId}/`;
  if (!url.startsWith(prefix) || /[?#\\:\s]/.test(url)) return;
  try {
    const parts = url.slice(prefix.length).split('/').map(decodeURIComponent);
    if (parts[0] !== 'ui' || parts.some(part => !part || part.startsWith('.') || part.includes('..') ||
      /[%/\\:?#<>|"*\u0000-\u001f\u007f-\u009f]/.test(part))) return;
    if ((kind === 'module' ? /\.m?js$/ : /\.css$/).test(parts.at(-1) ?? '')) return url;
  } catch { /* Invalid percent encoding. */ }
}

export type ExtensionResponse<T = unknown> = T | string | ArrayBuffer | undefined;

export function requestExtension<T = unknown>(extId: string, path: string, init?: RequestInit, nodeId?: string): Promise<ExtensionResponse<T>> {
  if (!isAdapterId(extId) || (nodeId !== undefined && !isAdapterId(nodeId))) throw new Error('无效的扩展或节点标识。');
  const [relative, query] = path.split(/\?(.*)/s, 2);
  const parts = relative.split('/');
  if (parts.some(part => !part || part === '.' || part.includes('..') || /[%\\:?#<>|"*\u0000-\u001f\u007f-\u009f]/.test(part))) {
    throw new Error('无效的扩展路径。');
  }
  const root = nodeId === undefined ? '/api/ext' : `/api/nodes/${nodeId}/ext`;
  return fetchApiResponse(`${root}/${extId}/${parts.map(encodeURIComponent).join('/')}${query ? '?' + new URLSearchParams(query) : ''}`,
    init, '*/*').then<ExtensionResponse<T>>(response => {
    if (response.status === 204 || response.status === 205) return undefined;
    const mime = response.headers.get('Content-Type')?.split(';', 1)[0].trim().toLowerCase() ?? '';
    if (mime === 'application/json' || mime.endsWith('+json')) return response.json() as Promise<T>;
    return mime.startsWith('text/') ? response.text() : response.arrayBuffer();
  });
}
export const discoverMesh = (signal?: AbortSignal) => apiFetch<Discovery>('/api/mesh/discover', { signal });
export const pairPeer = (payload: PairRequest) => post<PairResponse>('/api/mesh/pair', payload);
export const unpairPeer = (node_id: string) => post<UnpairResponse>('/api/mesh/unpair', { node_id });
export const readTheme = (signal?: AbortSignal) => apiFetch<ThemeConfig>('/api/theme', { signal });
export const writeTheme = (theme: Partial<ThemeConfig>) => post<ThemeConfig>('/api/theme', theme);
export const toggleDemo = (enabled: boolean) => post<{ enabled: boolean }>('/api/demo/toggle', { enabled });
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
export const readThread = (target: AgentTarget, id: string, signal?: AbortSignal) => apiFetch<ThreadDetail>(threadPath(target, id), { signal });
export const startTurn = (target: AgentTarget, body: TurnRequest) => post<TurnReceipt>(`${agentPath(target)}/turns`, body);
export const controlTurn = (target: AgentTarget, id: string, action: 'steer' | 'stop', text?: string, expected_turn_seq?: number) =>
  post<void>(`${threadPath(target, id)}/${action}`, { text, expected_turn_seq });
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
  if (suffix.length >= MEDIA_NAME_LIMIT) throw new Error('附件扩展名过长。');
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
  if (file.size > MAX_MEDIA_SIZE) throw new Error('单个附件不能超过 25 MiB。');
  const result = await apiFetch<MediaReceipt>(`/api/nodes/${segment(node)}/media`, {
    method: 'POST', body: file, signal,
    headers: { 'Content-Type': 'application/octet-stream', 'X-HyperADE-Media-Name': mediaNameHeader(file.name) },
  });
  if (!result || typeof result.media_id !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(result.media_id) ||
      result.size !== file.size || typeof result.name !== 'string') {
    throw new Error('未收到有效的附件回执。');
  }
  return result;
}

const eventTypes = ['heartbeat', 'mesh.updated', 'mesh.peer_paired', 'system.update_available', 'system.update_progress', 'thread.updated', 'turn.started', 'turn.delta', 'turn.approval_required',
  'turn.artifact', 'turn.completed', 'turn.failed'] as const satisfies readonly AgentEventType[];

/** Read the SSE stream directly: native EventSource does not expose the Hub's comment heartbeats. */
async function streamEvents(
  signal: AbortSignal, cursor: number | undefined, receive: (event: AgentEvent) => void, opened: () => void, keepAlive: (heartbeat?: boolean) => void,
) {
  let seq = cursor ?? 0;
  const response = await fetch(cursor !== undefined ? `/api/events?since=${cursor}` : '/api/events', {
    signal, credentials: 'same-origin', redirect: 'error', cache: 'no-store', headers: { Accept: 'text/event-stream' },
  });
  if (response.status !== 200 || !response.body || response.headers.get('Content-Type')?.split(';')[0] !== 'text/event-stream') {
    throw new ApiError(response.status, '无法连接事件流。');
  }
  opened();
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = '';
  let data = '';
  let type = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done || signal.aborted) return;
      pending += value;
      let offset = 0;
      for (let end; (end = pending.indexOf('\n', offset)) !== -1; offset = end + 1) {
        const line = pending.slice(offset, pending[end - 1] === '\r' ? end - 1 : end);
        if (line.startsWith(':')) keepAlive(true);
        else if (line.startsWith('data:')) data += line.slice(line[5] === ' ' ? 6 : 5) + '\n';
        else if (line.startsWith('event:')) type = line.slice(6).trim();
        else if (!line) {
          let event: AgentEvent | undefined;
          if (type !== 'heartbeat' && data) {
            try { event = JSON.parse(data) as AgentEvent; } catch { /* Ignore malformed frames. */ }
          }
          if (type === 'heartbeat' || event?.type === 'heartbeat') keepAlive(true);
          else if (event && eventTypes.includes(event.type) && Number.isSafeInteger(event.seq) &&
              event.seq > seq && event.payload && typeof event.payload === 'object' && !Array.isArray(event.payload)) {
            keepAlive();
            seq = event.seq;
            receive(event);
          }
          data = type = '';
        }
        if (data.length > 4 * 2 ** 20) throw new Error('事件超出大小上限。');
      }
      pending = pending.slice(offset);
      if (pending.length > 4 * 2 ** 20) throw new Error('事件超出大小上限。');
    }
  } finally { reader.releaseLock(); }
}

export function watchEvents(
  receive: (event: AgentEvent, replay: boolean) => void, connected: (live: boolean) => void,
  recover: (signal: AbortSignal) => Promise<number | undefined | void>, since?: number,
) {
  let active: AbortController | undefined;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let delay = 500;
  let closed = false;
  let cursor = typeof since === 'number' && Number.isSafeInteger(since) && since >= 0 ? since : undefined;
  let wakeQueued = false;

  async function open(reconnecting: boolean) {
    const attempt = active = new AbortController();
    let idle: ReturnType<typeof setTimeout> | undefined;
    const watchdog = () => {
      clearTimeout(idle);
      idle = setTimeout(() => attempt.abort(), 45_000);
    };
    watchdog();
    try {
      if (reconnecting) {
        const recovered = await recover(attempt.signal);
        if (cursor === undefined && typeof recovered === 'number' && Number.isSafeInteger(recovered) && recovered >= 0) {
          cursor = recovered;
        }
      }
      attempt.signal.throwIfAborted();
      let replay = reconnecting && cursor !== undefined;
      await streamEvents(attempt.signal, cursor, event => {
        cursor = event.seq;
        receive(event, replay);
      }, () => {
        watchdog();
        connected(true);
      }, heartbeat => { if (heartbeat) replay = false; delay = 500; watchdog(); });
    } catch (error) {
      if (active === attempt && error instanceof ApiError && error.status === 409) cursor = undefined;
    } finally {
      clearTimeout(idle);
      attempt.abort();
      if (!closed && active === attempt) {
        connected(false);
        retry = setTimeout(() => void open(true), delay);
        delay = Math.min(delay * 2, 15_000);
      }
    }
  }

  function wake() {
    if (closed || wakeQueued) return;
    wakeQueued = true;
    queueMicrotask(() => {
      wakeQueued = false;
      if (closed) return;
      clearTimeout(retry);
      active?.abort();
      connected(false);
      delay = 500;
      void open(true);
    });
  }
  const visible = () => { if (document.visibilityState === 'visible') wake(); };
  if (typeof document !== 'undefined') document.addEventListener('visibilitychange', visible);
  if (typeof window !== 'undefined') window.addEventListener('online', wake);
  void open(false);
  return () => {
    closed = true; clearTimeout(retry); active?.abort();
    if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', visible);
    if (typeof window !== 'undefined') window.removeEventListener('online', wake);
  };
}

export const CHUNK_SIZE = 8 * 2 ** 20;
export const MAX_FILE = 100 * 2 ** 30;
export const DROP_CANCEL = Symbol();
const validSession = (id: unknown): id is string => typeof id === 'string' && /^[a-f0-9]{32}$/.test(id);
const transientDrop = (error: unknown) => error instanceof TypeError || error instanceof SyntaxError ||
  (error instanceof ApiError && (error.status >= 500 || [408, 409, 425, 429].includes(error.status)));

export class DropInterrupted extends Error {
  constructor(readonly resumeSessionId: string) { super('连接中断，可从接收端确认的位置继续传输。'); }
}

export const cancelDrop = (node: string, session_id: string) =>
  post(`${dropPath(node)}/cancel`, { session_id }, AbortSignal.timeout(5_000));

export async function uploadInChunks(
  node: string, file: File, signal: AbortSignal, onProgress: (received: number, total: number) => void,
  resumeSessionId?: string,
): Promise<DropReceipt> {
  if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > MAX_FILE) {
    throw new Error('单文件须大于 0 字节，且不超过 100 GiB。');
  }
  const path = dropPath(node);
  if (resumeSessionId !== undefined && !validSession(resumeSessionId)) throw new Error('无效的传输会话。');
  let session_id = resumeSessionId;
  let finishing = false, retries = 0, offset = 0;
  function sessionInfo(value: DropSession) {
    if (!session_id || value?.session_id !== session_id || value.node_id !== node || value.size !== file.size ||
        typeof value.name !== 'string' || !Number.isSafeInteger(value.chunk_size) || value.chunk_size <= 0 || value.chunk_size > CHUNK_SIZE * 2) {
      throw new Error('接收端返回了无效的会话。');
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
            result.received < offset || result.received > file.size) throw new Error('接收端返回了无效的续传位置。');
        if (result.busy) throw new ApiError(409, '接收端正在写入分块。');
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
          throw new SyntaxError('接收端未确认预期分块。');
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
      throw new Error('未收到有效的完成回执；请检查接收端。');
    }
    return result;
  } catch (error) {
    const terminal = error instanceof ApiError && error.status >= 400 && error.status < 500 && !transientDrop(error);
    if (session_id && (signal.reason === DROP_CANCEL || terminal)) await cancelDrop(node, session_id).catch(() => {});
    if (finishing && !terminal) throw new Error('未确认传输是否完成，请查看接收端记录。', { cause: error });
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
  if (!file.size || !/^image\/(?:png|jpeg|webp)$/.test(file.type)) throw new Error('请选择 PNG、JPEG 或 WebP 图片。');
  const headers: Record<string, string> = {
    'Content-Type': file.type,
    'X-HyperADE-Filename': encodeURIComponent(file.name),
    'X-HyperADE-Theme-Kind': kind,
  };
  if (node !== undefined) headers['X-HyperADE-Node-Id'] = node;
  return apiFetch<ThemeUploadResponse>('/api/theme/upload', { method: 'POST', headers, body: file });
}
