import { t, type Key } from './i18n';
import { ApiError, errorText } from './api';
import { cancelDrop, DROP_CANCEL, DropError, DropInterrupted, shareDrop, uploadInChunks } from './routeApi';
import { beginWrite, deferredListeners, getState, subscribeState } from './state';
import type { AgentEvent, DropClip, DropReceipt, MeshNode, MeshState } from './types';

// The Hub's own node is still a remote upload for a phone using a tunnel.
export function isRemoteDrop(node: MeshNode, mesh?: MeshState) {
  return mesh?.local_setup === false || node.id !== mesh?.self?.id ||
    node.kind === 'ephemeral' || (node.transport !== undefined && node.transport !== 'loopback');
}

export function watchDropUpdates(
  type: 'drop.outbox_updated' | 'drop.clip_added', node: string, refresh: (deletedId?: string) => void,
) {
  const handle = (event: AgentEvent) => {
    if (event.type !== type || event.node_id !== node) return;
    const { deleted, id } = event.payload;
    refresh(deleted === true && typeof id === 'string' ? id : undefined);
  };
  deferredListeners.add(handle);
  return () => { deferredListeners.delete(handle); };
}

// Another Hub can change its own Outbox without an event on this Hub.
export function watchDropList<T>(
  read: (signal: AbortSignal) => Promise<{ items: T[] }>,
  setItems: (items: T[]) => void, setError: (message: string) => void, poll = false,
) {
  const abort = new AbortController();
  let loading = false;
  async function load() {
    if (loading || (poll && document.hidden)) return;
    loading = true;
    setError('');
    try {
      const { items } = await read(abort.signal);
      if (!abort.signal.aborted) setItems(items);
    } catch (err) {
      if (!abort.signal.aborted) setError(errorText(err));
    } finally { loading = false; }
  }
  void load();
  const timer = poll ? setInterval(load, 30_000) : undefined;
  return () => { clearInterval(timer); abort.abort(); };
}

export function liveClips(items: DropClip[]) {
  const now = Date.now();
  return items.filter(item => item.expires_at * 1000 > now);
}

function beginDropWrite(epoch: number) {
  if (getState().demo) throw new DropError('dropDemo');
  return beginWrite(epoch);
}

export async function dropWrite<T>(epoch: number, operation: () => Promise<T>) {
  const release = beginDropWrite(epoch);
  try { return await operation(); }
  finally { release(); }
}

type Stage = 'queued' | 'sending' | 'sharing' | 'stopping' | 'done' | 'cancelled' | 'failed';
type UploadOptions = { remote?: boolean; share?: boolean; chunkLimit?: number; confirmed?: number };
interface Job {
  id: number;
  node: string;
  nodeName: string;
  name: string;
  size: number;
  sent: number;
  speed: number;
  stage: Stage;
  options: UploadOptions;
  message?: string | { key: Key; params?: Record<string, string | number> };
  receipt?: DropReceipt;
  resumeSessionId?: string;
  file?: File;
}
type UploadTask = Pick<Job, 'id' | 'node' | 'resumeSessionId' | 'options'> & { file: File; abort: AbortController; release: () => void };
const stageLabel: Record<Stage, Key> = { queued: 'queued', sending: 'sending', sharing: 'sharingDrop', stopping: 'stopping', done: 'delivered', cancelled: 'cancelled', failed: 'failed' };

export function jobMessage({ message, stage }: Job) {
  if (!message) return t(stageLabel[stage]);
  return typeof message === 'string' ? message : t(message.key, message.params);
}

function jobError(error: unknown): Job['message'] {
  if (error instanceof DropError) return { key: error.key };
  if (error instanceof ApiError && error.detail === undefined) return { key: 'httpError', params: { status: error.status } };
  if (typeof error === 'string') return error;
  return error instanceof Error ? error.message : { key: 'requestFailed' };
}

const queueListeners = new Set<() => void>();
const waiting: UploadTask[] = [];
let queue: Job[] = [];
let active: UploadTask | undefined;
let id = 0;
let queueEpoch = getState().epoch;

function publish(rows: Job[]) { queue = rows; queueListeners.forEach(listener => listener()); }
function patch(id: number, value: Partial<Job>) { publish(queue.map(row => row.id === id ? { ...row, ...value } : row)); }
export function subscribe(listener: () => void) { queueListeners.add(listener); return () => { queueListeners.delete(listener); }; }

subscribeState(() => {
  if (queueEpoch === getState().epoch) return;
  queueEpoch = getState().epoch;
  active?.abort.abort();
  const removed = waiting.splice(0);
  publish([]);
  for (const task of removed) task.release();
});

async function drain() {
  if (active) return;
  const task = waiting.shift();
  if (!task) return;
  active = task;
  const start = performance.now();
  let initial: number | undefined;
  patch(task.id, { stage: 'sending' });
  try {
    const receipt = await uploadInChunks(task.node, task.file, task.abort.signal, sent => {
      initial ??= sent;
      patch(task.id, { sent, speed: (sent - initial) / 2 ** 20 / Math.max((performance.now() - start) / 1000, 0.05) });
    }, task.resumeSessionId, task.options);
    let message: Job['message'];
    if (task.options.share && !task.abort.signal.aborted) {
      patch(task.id, { stage: 'sharing', resumeSessionId: undefined });
      try {
        await shareDrop(task.node, receipt.name);
        message = { key: 'dropShared' };
      } catch (error) {
        // Sharing is a separate grant. Never retry an already published upload.
        message = error instanceof DropError ? { key: error.key }
          : { key: 'dropNotShared', params: { error: errorText(error) } };
      }
    }
    patch(task.id, { stage: 'done', receipt, message, file: undefined, resumeSessionId: undefined });
  } catch (error) {
    patch(task.id, task.abort.signal.aborted
      ? { stage: 'cancelled', file: undefined, resumeSessionId: undefined, message: { key: 'localStop' } }
      : { stage: 'failed', message: jobError(error), ...(error instanceof DropInterrupted
        ? { resumeSessionId: error.resumeSessionId, file: task.file, options: { ...task.options, chunkLimit: error.chunkLimit } }
        : { resumeSessionId: undefined, file: undefined }) });
  } finally {
    active = undefined;
    task.release();
    void drain();
  }
}

export function enqueue(node: string, nodeName: string, files: File[], epoch: number, options: UploadOptions = {}) {
  if (!files.length) return;
  const rows: Job[] = [];
  for (const file of files) {
    const release = beginDropWrite(epoch);
    const next = ++id;
    rows.push({ id: next, node, nodeName, name: file.name, size: file.size, sent: 0, speed: 0, stage: 'queued', options });
    waiting.push({ id: next, node, file, options, abort: new AbortController(), release });
  }
  publish([...queue, ...rows]);
  void drain();
}

export function resume(row: Job, epoch: number) {
  if (!row.file || !row.resumeSessionId || queue.find(job => job.id === row.id)?.stage !== 'failed') return;
  const release = beginDropWrite(epoch);
  waiting.push({ id: row.id, node: row.node, file: row.file, options: { ...row.options, confirmed: row.sent },
    resumeSessionId: row.resumeSessionId, abort: new AbortController(), release });
  patch(row.id, { stage: 'queued', message: undefined, speed: 0 });
  void drain();
}

export async function cancel(row: Job, epoch: number) {
  const { id } = row;
  const index = waiting.findIndex(task => task.id === id);
  if (index >= 0) {
    const [task] = waiting.splice(index, 1);
    task.release();
    if (!row.resumeSessionId) patch(id, { stage: 'cancelled', message: { key: 'notStarted' } });
  } else if (active?.id === id) {
    patch(id, { stage: 'stopping' });
    active.abort.abort(DROP_CANCEL);
    return;
  }
  if (row.resumeSessionId) {
    const release = beginDropWrite(epoch);
    patch(id, { stage: 'stopping', message: undefined });
    try {
      await cancelDrop(row.node, row.resumeSessionId);
      patch(id, { stage: 'cancelled', message: { key: 'cancelAck' }, file: undefined, resumeSessionId: undefined });
    } catch (error) {
      const reason = error instanceof ApiError ? error.detail ?? `HTTP ${error.status}`
        : error instanceof Error ? error.message : String(error);
      patch(id, { stage: 'failed', message: { key: 'cancelUnknown', params: { error: reason } } });
    } finally { release(); }
  }
}

export const getQueue = () => queue;
export function clearFinished() {
  publish(queue.filter(row => row.resumeSessionId || ['queued', 'sending', 'sharing', 'stopping'].includes(row.stage)));
}
