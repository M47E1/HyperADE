import { ApiError, apiFetch, post, segment } from './api';
import { t } from './i18n/drop';
import type { DropChunk, DropHandoffResponse, DropRecent, DropReceipt, DropSession, DropStatus } from './types';

const dropPath = (node: string) => `/api/nodes/${segment(node)}/drop`;
export const readRecent = (node: string, signal?: AbortSignal) => apiFetch<DropRecent>(`${dropPath(node)}/recent`, { signal });
export const handoffDrop = (payload: { source_node_id: string; target_node_id: string; filename: string }) =>
  post<DropHandoffResponse>('/api/drop/handoff', payload);

export interface DropOutboxItem {
  share_id: string;
  name: string;
  source: 'drop' | 'outbox';
  size: number;
  mime: string;
  created_at: number;
  expires_at: number;
  previewable: boolean;
}
export interface DropClip {
  id: string;
  text: string;
  created_at: number;
  expires_at: number;
  target_node?: string;
}
type DropShare = Pick<DropOutboxItem, 'source' | 'name'> & { ttl_seconds?: number };
type NewDropClip = Pick<DropClip, 'text' | 'target_node'>;
export type DropUploadReceipt = DropReceipt & { saved_name?: string };

export const readDropOutbox = (node: string, signal?: AbortSignal) =>
  apiFetch<{ items: DropOutboxItem[] }>(`${dropPath(node)}/outbox`, { signal });
export const shareDropFile = (node: string, payload: DropShare, signal?: AbortSignal) =>
  post<DropOutboxItem>(`${dropPath(node)}/outbox/share`, payload, signal);
export const revokeDropShare = (node: string, id: string, signal?: AbortSignal) =>
  apiFetch<void>(`${dropPath(node)}/outbox/${segment(id)}`, { method: 'DELETE', signal });
export const dropDownloadPath = (node: string, id: string) => `${dropPath(node)}/download/${segment(id)}`;
// Never derive the link from location.href: entry URLs can contain auth material.
export const dropDownloadUrl = (node: string, id: string) => location.origin + dropDownloadPath(node, id);

const clipsPath = '/api/drop/clips';
export const MAX_CLIP_BYTES = 64 * 1024;
export const clipBytes = (value: string) => new TextEncoder().encode(value).length;
export const readDropClips = (signal?: AbortSignal) => apiFetch<{ items: DropClip[] }>(clipsPath, { signal });
export async function addDropClip(payload: NewDropClip, signal?: AbortSignal) {
  if (!payload.text.trim() || clipBytes(payload.text) > MAX_CLIP_BYTES) throw new Error(t('drop.clipSizeError'));
  return post<DropClip>(clipsPath, payload, signal);
}
export const deleteDropClip = (id: string, signal?: AbortSignal) =>
  apiFetch<void>(`${clipsPath}/${segment(id)}`, { method: 'DELETE', signal });

export const dropEndpointUnsupported = (error: unknown) =>
  error instanceof ApiError && (error.status === 404 || error.status === 501);

export function dropWriteAvailability(demo: boolean, switching: boolean, canShare: boolean) {
  return { clips: !demo && !switching, outbox: !demo && !switching && canShare };
}

export async function copyDropText(text: string, canCopy = () => true): Promise<boolean> {
  if (!canCopy()) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* Fall back for denied or insecure clipboard contexts. */ }
  if (!canCopy()) return false;
  const active = document.activeElement;
  const field = document.createElement('textarea');
  field.value = text;
  field.readOnly = true;
  field.style.cssText = 'position:fixed;top:0;left:0;opacity:0;pointer-events:none';
  // Keep focus within the active dialog when copying from a modal.
  (active?.closest('dialog[open]') ?? document.body).appendChild(field);
  try { field.select(); return document.execCommand('copy'); }
  catch { return false; }
  finally { field.remove(); if (active instanceof HTMLElement) active.focus({ preventScroll: true }); }
}

export const CHUNK_SIZE = 8 * 2 ** 20;
export const MAX_FILE = 100 * 2 ** 30;
export const DROP_CANCEL = Symbol();
const chunkTimeout = 90_000; // Give a slow chunk the same window as the Hub.
const statusTimeout = 30_000;
const validSession = (id: unknown): id is string => typeof id === 'string' && /^[a-f0-9]{32}$/.test(id);
const transientDrop = (error: unknown) => error instanceof TypeError || error instanceof SyntaxError ||
  (error instanceof DOMException && error.name === 'TimeoutError') ||
  (error instanceof ApiError && (error.status >= 500 || [408, 409, 425, 429].includes(error.status)));

export class DropInterrupted extends Error {
  constructor(readonly resumeSessionId: string) { super(t('api.transferInterrupted')); }
}

export function combineSignals(signals: AbortSignal[]) {
  if (typeof AbortSignal.any === 'function') return { signal: AbortSignal.any(signals), dispose: () => {} };
  const combined = new AbortController();
  const listeners: [AbortSignal, () => void][] = [];
  function dispose() {
    for (const [source, abort] of listeners) source.removeEventListener('abort', abort);
    listeners.length = 0;
  }
  for (const source of signals) {
    const abort = () => { dispose(); combined.abort(source.reason); };
    if (source.aborted) { abort(); break; }
    listeners.push([source, abort]);
    source.addEventListener('abort', abort, { once: true });
  }
  return { signal: combined.signal, dispose };
}

export async function withDropDeadline<T>(ms: number, run: (signal: AbortSignal) => Promise<T>, parent?: AbortSignal) {
  const deadline = new AbortController();
  const { signal, dispose } = combineSignals(parent ? [parent, deadline.signal] : [deadline.signal]);
  const timer = setTimeout(() => deadline.abort(new DOMException(t('api.dropRequestTimeout'), 'TimeoutError')), ms);
  try {
    throwIfDropAborted(signal);
    return await run(signal);
  } finally {
    clearTimeout(timer);
    dispose();
  }
}

function throwIfDropAborted(signal: AbortSignal) {
  if (signal.aborted) throw signal.reason ?? new DOMException('', 'AbortError');
}

export const cancelDrop = (node: string, session_id: string) =>
  withDropDeadline(5_000, signal => post(`${dropPath(node)}/cancel`, { session_id }, signal));

export async function uploadInChunks(
  node: string, file: File, signal: AbortSignal, onProgress: (received: number, total: number) => void,
  resumeSessionId?: string,
): Promise<DropUploadReceipt> {
  if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > MAX_FILE) {
    throw new Error(t('api.fileSizeRange'));
  }
  const path = dropPath(node);
  if (resumeSessionId !== undefined && !validSession(resumeSessionId)) throw new Error(t('api.invalidTransferSession'));
  let session_id = resumeSessionId;
  let finishing = false, retries = 0, offset = 0;
  function sessionInfo(value: DropSession) {
    if (!session_id || value?.session_id !== session_id || value.node_id !== node || value.size !== file.size ||
        typeof value.name !== 'string' || !Number.isSafeInteger(value.chunk_size) || value.chunk_size <= 0 || value.chunk_size > CHUNK_SIZE * 2) {
      throw new Error(t('api.receiverInvalidSession'));
    }
    return Math.min(CHUNK_SIZE, value.chunk_size);
  }
  async function retry(error: unknown) {
    throwIfDropAborted(signal);
    if (!transientDrop(error) || retries === 3) throw error;
    await new Promise<void>((resolve, reject) => {
      const abort = () => { clearTimeout(timer); reject(signal.reason ?? new DOMException('', 'AbortError')); };
      const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, 100 * 2 ** retries++);
      signal.addEventListener('abort', abort, { once: true });
    });
  }
  async function status() {
    for (;;) {
      try {
        const result = await withDropDeadline(statusTimeout,
          pollSignal => post<DropStatus>(`${path}/status`, { session_id }, pollSignal), signal);
        const chunkSize = sessionInfo(result);
        if (result.ok !== true || typeof result.busy !== 'boolean' || !Number.isSafeInteger(result.received) ||
            result.received < offset || result.received > file.size) throw new Error(t('api.receiverInvalidOffset'));
        if (result.busy) throw new ApiError(409, t('api.receiverBusy'));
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
      throwIfDropAborted(signal);
      const next = Math.min(offset + chunkSize, file.size);
      try {
        const result = await withDropDeadline(chunkTimeout, chunkSignal => apiFetch<DropChunk>(`${path}/chunk`, {
          method: 'POST', body: file.slice(offset, next), signal: chunkSignal,
          headers: { 'Content-Type': 'application/octet-stream', 'X-HyperADE-Drop-Session': session_id!, 'X-HyperADE-Drop-Offset': String(offset) },
        }), signal);
        if (result?.ok !== true || result.session_id !== session_id || result.received !== next || result.size !== file.size) {
          throw new SyntaxError(t('api.chunkNotConfirmed'));
        }
        offset = next;
        retries = 0;
      } catch (error) {
        await retry(error);
        // Keep the smaller size for the rest of this upload. Status, not the
        // failed request, tells us which bytes actually made it to disk.
        const stepDown = chunkSize > 2 * 2 ** 20 ? 2 * 2 ** 20 : 2 ** 20;
        chunkSize = Math.min(chunkSize, stepDown, await status());
      }
      onProgress(offset, file.size);
    }
    throwIfDropAborted(signal);
    finishing = true;
    const result = await post<DropUploadReceipt>(`${path}/finish`, { session_id }, signal);
    if (result?.ok !== true || result.node_id !== node || result.size !== file.size ||
        typeof result.name !== 'string' || !Number.isFinite(result.saved_at) || result.saved_at <= 0) {
      throw new Error(t('api.invalidFinishReceipt'));
    }
    return result;
  } catch (error) {
    const terminal = error instanceof ApiError && error.status >= 400 && error.status < 500 && !transientDrop(error);
    if (session_id && (signal.reason === DROP_CANCEL || terminal)) await cancelDrop(node, session_id).catch(() => {});
    if (finishing && !terminal) throw new Error(t('api.finishUnconfirmed'), { cause: error });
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
