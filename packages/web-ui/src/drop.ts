import { t as tx } from './i18n/drop';
import { errorText } from './api';
import { cancelDrop, DROP_CANCEL, DropInterrupted, uploadInChunks } from './dropApi';
import { beginWrite, getState, subscribeState } from './state';
import type { DropReceipt } from './types';

type Stage = 'queued' | 'sending' | 'stopping' | 'done' | 'cancelled' | 'failed';
interface Job {
  id: number;
  node: string;
  nodeName: string;
  name: string;
  size: number;
  sent: number;
  speed: number;
  stage: Stage;
  message?: string;
  receipt?: DropReceipt;
  resumeSessionId?: string;
  file?: File;
}
type UploadTask = { id: number; node: string; file: File; resumeSessionId?: string; abort: AbortController; release: () => void };
const stageKeys = { queued: 'drop.stageQueued', sending: 'drop.stageSending', stopping: 'drop.stageStopping',
  done: 'drop.stageDone', cancelled: 'drop.stageCancelled', failed: 'drop.stageFailed' } as const;
export const stageLabel = (stage: Stage) => tx(stageKeys[stage]);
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
    }, task.resumeSessionId);
    patch(task.id, { stage: 'done', receipt, file: undefined, resumeSessionId: undefined });
  } catch (error) {
    patch(task.id, task.abort.signal.aborted
      ? { stage: 'cancelled', file: undefined, resumeSessionId: undefined, message: tx('drop.msgLocalStopped') }
      : { stage: 'failed', message: errorText(error), ...(error instanceof DropInterrupted
        ? { resumeSessionId: error.resumeSessionId, file: task.file } : { resumeSessionId: undefined, file: undefined }) });
  } finally {
    active = undefined;
    task.release();
    void drain();
  }
}

export function enqueue(node: string, nodeName: string, files: File[], epoch: number) {
  if (!files.length) return;
  const rows: Job[] = [];
  for (const file of files) {
    const release = beginWrite(epoch);
    const next = ++id;
    rows.push({ id: next, node, nodeName, name: file.name, size: file.size, sent: 0, speed: 0, stage: 'queued' });
    waiting.push({ id: next, node, file, abort: new AbortController(), release });
  }
  publish([...queue, ...rows]);
  void drain();
}

export function resume(row: Job, epoch: number) {
  if (!row.file || !row.resumeSessionId || queue.find(job => job.id === row.id)?.stage !== 'failed') return;
  const release = beginWrite(epoch);
  waiting.push({ id: row.id, node: row.node, file: row.file, resumeSessionId: row.resumeSessionId, abort: new AbortController(), release });
  patch(row.id, { stage: 'queued', message: undefined, speed: 0 });
  void drain();
}

export async function cancel(row: Job, epoch: number) {
  const { id } = row;
  const index = waiting.findIndex(task => task.id === id);
  if (index >= 0) {
    const [task] = waiting.splice(index, 1);
    task.release();
    if (!row.resumeSessionId) patch(id, { stage: 'cancelled', message: tx('drop.msgNotStarted') });
  } else if (active?.id === id) {
    patch(id, { stage: 'stopping' });
    active.abort.abort(DROP_CANCEL);
    return;
  }
  if (row.resumeSessionId) {
    const release = beginWrite(epoch);
    patch(id, { stage: 'stopping' });
    try {
      await cancelDrop(row.node, row.resumeSessionId);
      patch(id, { stage: 'cancelled', message: tx('drop.msgCancelConfirmed'), file: undefined, resumeSessionId: undefined });
    } catch (error) { patch(id, { stage: 'failed', message: tx('drop.msgCancelUnconfirmed', { error: errorText(error) }) }); }
    finally { release(); }
  }
}


export const getQueue = () => queue;
export function clearFinished() {
  publish(queue.filter(row => row.resumeSessionId || ['queued', 'sending', 'stopping'].includes(row.stage)));
}
