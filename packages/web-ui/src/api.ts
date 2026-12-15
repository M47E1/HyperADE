import type {
  AgentEvent, AgentEventType, AgentHealth, AgentTarget, ApprovalDecision, Discovery, DropChunk,
  DropReceipt, DropRecent, DropSession, MediaReceipt, MeshState, ModelCatalog, PairRequest, PairResponse, ThemeConfig,
  ThemeUploadKind, ThemeUploadResponse, ThreadDetail, ThreadsPage, TurnReceipt, TurnRequest, Workspace, WorkspaceRequest,
} from './types';

export function errorText(error: unknown) {
  return error instanceof Error ? error.message : '请求失败，请重试。';
}

function segment(value: string) {
  if (!value || value === '.' || value === '..') throw new Error('无效的标识符。');
  return encodeURIComponent(value);
}

export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const url = new URL(path, location.origin);
  if (url.origin !== location.origin || !url.pathname.startsWith('/api/') || url.hash) {
    throw new Error('只允许访问同源 API。');
  }
  const headers = new Headers(init.headers);
  headers.set('Accept', 'application/json');
  const response = await fetch(url.pathname + url.search, {
    ...init, headers, credentials: 'same-origin', redirect: 'error', cache: 'no-store',
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null) as { message?: unknown; error?: unknown } | null;
    const message = body?.message ?? body?.error;
    throw new Error(typeof message === 'string' ? message : `请求失败（HTTP ${response.status}）`);
  }
  return response.status === 204 ? undefined as T : response.json() as Promise<T>;
}

function post<T>(route: string, payload: object, signal?: AbortSignal) {
  return apiFetch<T>(route, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal,
  });
}

const agentPath = ({ node, adapter }: AgentTarget) => `/api/nodes/${segment(node)}/agents/${segment(adapter)}`;
const threadPath = (target: AgentTarget, id: string) => `${agentPath(target)}/threads/${segment(id)}`;
const dropPath = (node: string) => `/api/nodes/${segment(node)}/drop`;

export const readMesh = (signal?: AbortSignal) => apiFetch<MeshState>('/api/mesh/state', { signal });
export const discoverMesh = (signal?: AbortSignal) => apiFetch<Discovery>('/api/mesh/discover', { signal });
export const pairPeer = (payload: PairRequest) => post<PairResponse>('/api/mesh/pair', payload);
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
export const controlTurn = (target: AgentTarget, id: string, action: 'steer' | 'stop', text?: string) =>
  post<void>(`${threadPath(target, id)}/${action}`, text === undefined ? {} : { text });
export const answerApproval = (target: AgentTarget, id: string, request_id: string, decision: ApprovalDecision) =>
  post<void>(`${threadPath(target, id)}/approve`, { request_id, decision });
export const readRecent = (node: string, signal?: AbortSignal) => apiFetch<DropRecent>(`${dropPath(node)}/recent`, { signal });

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

const eventTypes = ['heartbeat', 'thread.updated', 'turn.started', 'turn.delta', 'turn.approval_required',
  'turn.artifact', 'turn.completed', 'turn.failed'] as const satisfies readonly AgentEventType[];

/** Read the SSE stream directly: native EventSource does not expose the Hub's comment heartbeats. */
async function streamEvents(
  signal: AbortSignal, seq: number, receive: (event: AgentEvent) => void, opened: () => void, keepAlive: () => void,
) {
  const response = await fetch(seq > 0 ? `/api/events?since=${seq}` : '/api/events', {
    signal, credentials: 'same-origin', redirect: 'error', cache: 'no-store', headers: { Accept: 'text/event-stream' },
  });
  if (response.status !== 200 || !response.body || response.headers.get('Content-Type')?.split(';')[0] !== 'text/event-stream') {
    throw new Error('无法连接事件流。');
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
        if (line.startsWith(':')) keepAlive();
        else if (line.startsWith('data:')) data += line.slice(line[5] === ' ' ? 6 : 5) + '\n';
        else if (line.startsWith('event:')) type = line.slice(6).trim();
        else if (!line) {
          let event: AgentEvent | undefined;
          if (type !== 'heartbeat' && data) {
            try { event = JSON.parse(data) as AgentEvent; } catch { /* Ignore malformed frames. */ }
          }
          if (type === 'heartbeat' || event?.type === 'heartbeat') keepAlive();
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
  receive: (event: AgentEvent) => void, connected: (live: boolean) => void,
  recover: (signal: AbortSignal) => Promise<void>, since = 0,
) {
  let active: AbortController | undefined;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let delay = 500;
  let closed = false;

  async function open(reconnecting: boolean) {
    const attempt = active = new AbortController();
    let idle: ReturnType<typeof setTimeout> | undefined;
    const watchdog = () => {
      clearTimeout(idle);
      idle = setTimeout(() => attempt.abort(), 45_000);
    };
    watchdog();
    try {
      if (reconnecting) await recover(attempt.signal);
      attempt.signal.throwIfAborted();
      await streamEvents(attempt.signal, reconnecting ? 0 : since, receive, () => {
        watchdog();
        connected(true);
      }, () => { delay = 500; watchdog(); });
    } catch {
      // In particular, 409 means replay is unavailable. The next request has no cursor.
    } finally {
      clearTimeout(idle);
      attempt.abort();
      if (!closed) {
        connected(false);
        retry = setTimeout(() => void open(true), delay);
        delay = Math.min(delay * 2, 15_000);
      }
    }
  }

  void open(false);
  return () => { closed = true; clearTimeout(retry); active?.abort(); };
}

export const CHUNK_SIZE = 8 * 2 ** 20;
export const MAX_FILE = 100 * 2 ** 30;

export async function uploadInChunks(
  node: string, file: File, signal: AbortSignal, onProgress: (received: number, total: number) => void,
): Promise<DropReceipt> {
  if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > MAX_FILE) {
    throw new Error('单文件须大于 0 字节，且不超过 100 GiB。');
  }
  const path = dropPath(node);
  let session_id: string | undefined;
  try {
    const init = await post<DropSession>(`${path}/init`, { name: file.name, size: file.size }, signal);
    if (/^[a-f0-9]{32}$/.test(init?.session_id)) session_id = init.session_id;
    if (!session_id || init.node_id !== node || init.size !== file.size || typeof init.name !== 'string' ||
        !Number.isSafeInteger(init.chunk_size) || init.chunk_size <= 0 || init.chunk_size > CHUNK_SIZE * 2) {
      throw new Error('接收端返回了无效的会话。');
    }
    const chunkSize = Math.min(CHUNK_SIZE, init.chunk_size);
    onProgress(0, file.size);
    for (let offset = 0; offset < file.size;) {
      signal.throwIfAborted();
      const next = Math.min(offset + chunkSize, file.size);
      const result: DropChunk = await apiFetch<DropChunk>(`${path}/chunk`, {
        method: 'POST', body: file.slice(offset, next), signal,
        headers: { 'Content-Type': 'application/octet-stream', 'X-HyperADE-Drop-Session': session_id, 'X-HyperADE-Drop-Offset': String(offset) },
      });
      if (result?.ok !== true || result.session_id !== session_id || result.received !== next || result.size !== file.size) {
        throw new Error('接收端未确认预期分块。');
      }
      offset = next;
      onProgress(offset, file.size);
    }
    const result = await post<DropReceipt>(`${path}/finish`, { session_id }, signal);
    if (result?.ok !== true || result.node_id !== node || result.size !== file.size ||
        typeof result.name !== 'string' || !Number.isFinite(result.saved_at) || result.saved_at <= 0) {
      throw new Error('未收到有效的完成回执；请检查接收端。');
    }
    return result;
  } catch (error) {
    if (session_id) await post(`${path}/cancel`, { session_id }, AbortSignal.timeout(5_000)).catch(() => {});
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
