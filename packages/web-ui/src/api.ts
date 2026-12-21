import { lookup, t } from './i18n';
import { isAdapterId } from './types';
import type {
  AgentEvent, AgentEventType, AgentTarget, ExtensionEntry, MeshState, ThemeConfig, ThreadDetail,
} from './types';

let authExpired = false;
const wakePaused = new Set<() => void>();
function authorized() {
  authExpired = false;
  for (const wake of wakePaused) wake();
}
export const isSessionExpired = () => authExpired;
export function errorText(error: unknown) {
  if (error instanceof ApiError) {
    const code = error.code ?? error.detail;
    if (code === 'authentication_required' && error.status === 401)
      return lookup('errAuthExpired') ?? `${t('hubLost')} (${t('expired')} · hyperade up --open · ${code})`;
    if (code === 'timed_out' || code === 'node_transport_failed')
      return lookup(code === 'timed_out' ? 'errTimedOut' : 'errNodeTransport') ?? `${t('requestFailed')} (${t('retryLink')} · ${code})`;
  }
  return error instanceof Error ? error.message : t('requestFailed');
}

type ErrorBody = { message?: unknown; error?: unknown; dirty_paths?: string[]; pre_restore_seq?: number };
export class ApiError extends Error {
  constructor(readonly status: number, readonly detail: string | undefined, readonly code?: unknown, readonly data?: ErrorBody) {
    super(detail ?? t('httpError', { status }));
  }
}

let restoreSession: (() => Promise<boolean>) | undefined;
export function installSessionRecovery(recover: () => Promise<boolean>) {
  restoreSession = recover;
  return () => { if (restoreSession === recover) restoreSession = undefined; };
}
export const recoverSession = () => restoreSession?.();

export function segment(value: string) {
  if (!value || value === '.' || value === '..') throw new Error(t('badId'));
  return encodeURIComponent(value);
}

export async function fetchApiResponse(path: string, init: RequestInit = {}, accept = 'application/json', retry = true): Promise<Response> {
  const url = new URL(path, location.origin);
  if (url.origin !== location.origin || !url.pathname.startsWith('/api/') || url.hash) {
    throw new Error(t('origin'));
  }
  const headers = new Headers(init.headers);
  if (accept !== '*/*' || !headers.has('Accept')) headers.set('Accept', accept);
  const response = await fetch(url.pathname + url.search, {
    ...init, headers, credentials: 'same-origin', redirect: 'error', cache: 'no-store',
  });
  if (!response.ok) {
    const body = await response.json().catch(() => undefined) as ErrorBody | undefined;
    const message = body?.message ?? body?.error;
    // Only retry the Hub's pre-dispatch auth denial, not an ambiguous failure or a consumed stream.
    if (response.status === 401 && body?.error === 'authentication_required') {
      if (retry && !(init.body instanceof ReadableStream) && !init.signal?.aborted && await recoverSession()) {
        init.signal?.throwIfAborted();
        return fetchApiResponse(path, init, accept, false);
      }
      authExpired = true;
    }
    throw new ApiError(response.status, typeof message === 'string' ? message : undefined, body?.error, body);
  }
  if (authExpired && url.pathname !== '/api/health') authorized();
  return response;
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetchApiResponse(path, init);
  return response.status === 204 ? undefined as T : response.json() as Promise<T>;
}

export function post<T>(route: string, payload: object, signal?: AbortSignal) {
  return apiFetch<T>(route, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal,
  });
}

export const agentPath = ({ node, adapter }: AgentTarget) => {
  if (!isAdapterId(adapter)) throw new Error(t('badAgent'));
  return `/api/nodes/${segment(node)}/agents/${adapter}`;
};
export const threadPath = (target: AgentTarget, id: string) => `${agentPath(target)}/threads/${segment(id)}`;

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
  if (!isAdapterId(extId) || (nodeId !== undefined && !isAdapterId(nodeId))) throw new Error(t('badExt'));
  const [relative, query] = path.split(/\?(.*)/s, 2);
  const parts = relative.split('/');
  if (parts.some(part => !part || part === '.' || part.includes('..') || /[%\\:?#<>|"*\u0000-\u001f\u007f-\u009f]/.test(part))) {
    throw new Error(t('badPath'));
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

export const readTheme = (signal?: AbortSignal) => apiFetch<ThemeConfig>('/api/theme', { signal });
export const writeTheme = (theme: Partial<ThemeConfig>) => post<ThemeConfig>('/api/theme', theme);
export const toggleDemo = (enabled: boolean) => post<{ enabled: boolean }>('/api/demo/toggle', { enabled });
export const readThread = (target: AgentTarget, id: string, signal?: AbortSignal) => apiFetch<ThreadDetail>(threadPath(target, id), { signal });
export const controlTurn = (target: AgentTarget, id: string, action: 'steer' | 'stop', text?: string, expected_turn_seq?: number) =>
  post<void>(`${threadPath(target, id)}/${action}`, { text, expected_turn_seq });

export const frameEvents: readonly AgentEventType[] = ['turn.delta', 'turn.block', 'turn.metrics', 'turn.checkpoint'];
const eventTypes: readonly string[] = [
  'drop.clip_added', 'drop.outbox_updated', 'approval.external', 'inbox.updated', 'automation.run_finished', 'mesh.updated', 'mesh.peer_paired', 'system.update_available', 'system.update_progress',
  'room.updated', 'room.paused', 'thread.updated', 'turn.started', ...frameEvents,
  'turn.approval_required', 'turn.artifact', 'turn.completed', 'turn.failed', 'turn.stopped',
] satisfies readonly (AgentEventType | 'automation.run_finished')[];
const cursorOf = (n?: number | void) => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0 ? n : undefined;

/** Read the SSE stream directly: native EventSource does not expose the Hub's comment heartbeats. */
async function streamEvents(
  signal: AbortSignal, cursor: number | undefined, receive: (event: AgentEvent) => void, opened: () => void, keepAlive: (heartbeat?: boolean) => void,
) {
  let seq = cursor ?? 0;
  const response = await fetch(cursor !== undefined ? `/api/events?since=${cursor}` : '/api/events', {
    signal, credentials: 'same-origin', redirect: 'error', cache: 'no-store', headers: { Accept: 'text/event-stream' },
  });
  if (response.status !== 200 || !response.body || response.headers.get('Content-Type')?.split(';')[0] !== 'text/event-stream') {
    throw new ApiError(response.status, t('streamError'));
  }
  authorized(); opened();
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
        if (data.length > 4 * 2 ** 20) throw new Error(t('eventSize'));
      }
      pending = pending.slice(offset);
      if (pending.length > 4 * 2 ** 20) throw new Error(t('eventSize'));
    }
  } finally { reader.releaseLock(); }
}

export function watchEvents(
  receive: (event: AgentEvent, replay: boolean) => void, connected: (live: boolean) => void,
  recover: (signal: AbortSignal, continuous: boolean) => Promise<number | undefined | void>, since?: number,
) {
  let active: AbortController | undefined;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let delay = 500;
  let cursor = cursorOf(since);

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
        const recovered = await recover(attempt.signal, cursor !== undefined);
        cursor ??= cursorOf(recovered);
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
      if (active === attempt && error instanceof ApiError) {
        if (error.status === 409) cursor = undefined;
        if (error.status === 401) {
          const renewed = await recoverSession();
          if (active === attempt) {
            if (renewed) { authorized(); delay = 500; }
            else authExpired = true;
          }
        }
      }
    } finally {
      clearTimeout(idle);
      attempt.abort();
      if (active === attempt) {
        connected(false);
        if (authExpired) return void wakePaused.add(wake);
        retry = setTimeout(() => void open(true), delay);
        delay = Math.min(delay * 2, 15_000);
      }
    }
  }

  async function wake() {
    if (authExpired && !restoreSession) return;
    // Coalesce recovery, visibility and online signals for the same attempt.
    const pending = active;
    await Promise.resolve();
    if (!active || pending !== active) return;
    wakePaused.delete(wake);
    clearTimeout(retry);
    active.abort();
    connected(false);
    delay = 500;
    void open(true);
  }
  const listeners = new AbortController();
  globalThis.document?.addEventListener('visibilitychange', () => document.visibilityState === 'visible' && wake(), listeners);
  globalThis.window?.addEventListener('online', wake, listeners);
  void open(false);
  return () => {
    listeners.abort();
    wakePaused.delete(wake);
    clearTimeout(retry);
    active?.abort();
    active = undefined;
  };
}
