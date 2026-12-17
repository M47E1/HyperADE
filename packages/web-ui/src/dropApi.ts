import { ApiError, apiFetch, post, segment } from './api';
import { t } from './i18n/drop';
import type { DropChunk, DropHandoffResponse, DropRecent, DropReceipt, DropSession, DropStatus } from './types';

const dropPath = (node: string) => `/api/nodes/${segment(node)}/drop`;
export const readRecent = (node: string, signal?: AbortSignal) => apiFetch<DropRecent>(`${dropPath(node)}/recent`, { signal });
export const handoffDrop = (payload: { source_node_id: string; target_node_id: string; filename: string }) =>
  post<DropHandoffResponse>('/api/drop/handoff', payload);

export const CHUNK_SIZE = 8 * 2 ** 20;
export const MAX_FILE = 100 * 2 ** 30;
export const DROP_CANCEL = Symbol();
const validSession = (id: unknown): id is string => typeof id === 'string' && /^[a-f0-9]{32}$/.test(id);
const transientDrop = (error: unknown) => error instanceof TypeError || error instanceof SyntaxError ||
  (error instanceof ApiError && (error.status >= 500 || [408, 409, 425, 429].includes(error.status)));

export class DropInterrupted extends Error {
  constructor(readonly resumeSessionId: string) { super(t('api.transferInterrupted')); }
}

export const cancelDrop = (node: string, session_id: string) =>
  post(`${dropPath(node)}/cancel`, { session_id }, AbortSignal.timeout(5_000));

export async function uploadInChunks(
  node: string, file: File, signal: AbortSignal, onProgress: (received: number, total: number) => void,
  resumeSessionId?: string,
): Promise<DropReceipt> {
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
      signal.throwIfAborted();
      const next = Math.min(offset + chunkSize, file.size);
      try {
        const result = await apiFetch<DropChunk>(`${path}/chunk`, {
          method: 'POST', body: file.slice(offset, next), signal,
          headers: { 'Content-Type': 'application/octet-stream', 'X-HyperADE-Drop-Session': session_id!, 'X-HyperADE-Drop-Offset': String(offset) },
        });
        if (result?.ok !== true || result.session_id !== session_id || result.received !== next || result.size !== file.size) {
          throw new SyntaxError(t('api.chunkNotConfirmed'));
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
