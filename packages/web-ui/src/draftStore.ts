import type { Selection } from './state';
import type { AgentTarget, MediaReceipt, ThreadsPage } from './types';

const memory = new Map<string, unknown>();
const mode = (demo: boolean) => demo ? 'demo' : 'live';

export function readSession<T>(key: string): T | undefined {
  if (!memory.has(key)) {
    try {
      const raw = sessionStorage.getItem('hyperade:' + key);
      if (raw) memory.set(key, JSON.parse(raw));
    } catch { /* Private browsing or malformed data. */ }
  }
  return memory.get(key) as T | undefined;
}

export function saveSession(key: string, value: unknown) {
  if (value === undefined) memory.delete(key);
  else memory.set(key, value);
  try {
    if (value === undefined) sessionStorage.removeItem('hyperade:' + key);
    else sessionStorage.setItem('hyperade:' + key, JSON.stringify(value));
  } catch { /* Keep the in-memory copy. */ }
}

export function saveSelection(demo: boolean, value?: Selection) {
  const { node, adapter, workspace, thread } = value ?? {};
  saveSession('commander:' + mode(demo), value && { node, adapter, workspace, thread });
}

export function readSavedSelection(demo: boolean) {
  const saved = readSession<Selection>('commander:' + mode(demo));
  if (saved && [saved.node, saved.adapter, saved.workspace, saved.thread].every(v => typeof v === 'string')) return saved;
}

// Scope is the existing JSON tuple [pane, node, adapter, thread, workspace].
// Empty strings are new slots, distinct even from a literal "__new__" ID.
const index = readSession<string[]>('draftIndex');
const recent = new Set(Array.isArray(index) ? index : []);
function touch(key: string, keep: boolean) {
  recent.delete(key);
  if (keep) recent.add(key);
  if (recent.size > 100) {
    const oldest = recent.values().next().value!;
    recent.delete(oldest);
    saveSession(oldest, undefined);
  }
  saveSession('draftIndex', [...recent]);
}

export function readDraft(demo: boolean, scope: string) {
  const key = 'draft:' + mode(demo) + scope;
  const text = readSession<string>(key);
  if (typeof text !== 'string') return '';
  recent.delete(key);
  recent.add(key);
  return text;
}

const listeners = new Set<(scope: string) => void>();
export function subscribeDrafts(fn: (scope: string) => void) {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
}

export function saveDraft(demo: boolean, scope: string, text: string) {
  const key = 'draft:' + mode(demo) + scope;
  if (readSession(key) === (text || undefined)) return;
  touch(key, !!text);
  saveSession(key, text || undefined);
  for (const fn of listeners) fn(scope);
}

// Receipts and server responses never enter browser storage.
const media = new Map<string, MediaReceipt[]>();
const pending = new Map<string, Set<string>>();
const pages = new Map<string, ThreadsPage>();
const pageKey = (epoch: number, target: AgentTarget) => JSON.stringify([epoch, target.node, target.adapter]);
export const readPage = (epoch: number, target: AgentTarget) => pages.get(pageKey(epoch, target));
export function cachePage(epoch: number, target: AgentTarget, page: ThreadsPage) {
  pages.set(pageKey(epoch, target), page);
}

export const readMedia = (epoch: number, scope: string) => media.get(epoch + scope) ?? [];
export function saveMedia(epoch: number, scope: string, rows: MediaReceipt[]) {
  const key = epoch + scope;
  if (rows.length) media.set(key, rows);
  else media.delete(key);
  const ids = pending.get(key);
  if (ids) {
    for (const id of ids) if (!rows.some(row => row.media_id === id)) ids.delete(id);
    if (!ids.size) pending.delete(key);
  }
  for (const fn of listeners) fn(scope);
}

export function markHandoffs(epoch: number, scope: string, rows: MediaReceipt[]) {
  const key = epoch + scope;
  const ids = pending.get(key) ?? new Set<string>();
  for (const row of rows) ids.add(row.media_id);
  pending.set(key, ids);
}

export function moveHandoffs(epoch: number, from: string, to: string, limit: number) {
  const ids = pending.get(epoch + from);
  if (!ids) return;
  const src = readMedia(epoch, from);
  const rows = [...readMedia(epoch, to)];
  for (const row of src) {
    if (ids.has(row.media_id) && !rows.some(r => r.media_id === row.media_id)) rows.push(row);
  }
  saveMedia(epoch, to, rows.slice(0, limit));
  saveMedia(epoch, from, src.filter(row => !ids.has(row.media_id)));
  return rows.length > limit;
}

const seen = new Map<boolean, Set<string>>();
export function seenClips(demo: boolean) {
  if (!seen.has(demo)) {
    const stored = readSession<string[]>('clips:' + mode(demo));
    seen.set(demo, new Set(Array.isArray(stored) ? stored : []));
  }
  return seen.get(demo)!;
}

export function markSeen(demo: boolean, ids: string[]) {
  const set = seenClips(demo);
  for (const id of ids) { set.delete(id); set.add(id); }
  while (set.size > 128) set.delete(set.values().next().value!);
  saveSession('clips:' + mode(demo), [...set]);
}
