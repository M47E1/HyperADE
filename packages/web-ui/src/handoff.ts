import type { MediaReceipt } from './types';

export interface QueuedHandoff extends MediaReceipt {
  targetNode: string;
  targetAdapter?: string;
  mime?: string;
  mode?: string;
}

let pending: QueuedHandoff[] = [];
const listeners = new Set<() => void>();

export function queueHandoff(item: QueuedHandoff) {
  pending = [...pending.filter(row => row.media_id !== item.media_id), item];
  for (const fn of listeners) fn();
}

export function subscribeHandoffs(fn: () => void): () => void {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
}

export function takeHandoffs(targetNode: string, targetAdapter?: string): QueuedHandoff[] {
  const match = (row: QueuedHandoff) =>
    row.targetNode === targetNode && (!row.targetAdapter || !targetAdapter || row.targetAdapter === targetAdapter);
  const matched = pending.filter(match);
  if (matched.length) pending = pending.filter(row => !match(row));
  return matched;
}
