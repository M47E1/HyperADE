import type { MediaReceipt } from './types';

export interface QueuedHandoff extends MediaReceipt {
  targetNode: string;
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

export function takeHandoffs(targetNode: string): QueuedHandoff[] {
  const matched = pending.filter(row => row.targetNode === targetNode);
  if (matched.length) pending = pending.filter(row => row.targetNode !== targetNode);
  return matched;
}
