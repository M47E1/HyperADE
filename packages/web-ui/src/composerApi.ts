import { agentPath, apiFetch, post, segment } from './api';
import type { AgentTarget } from './types';

export type Template = { id: string; trigger: string; label: string; body: string };
export type SttConfig = { enabled: boolean; base_url: string; model: string; allow_loopback: boolean; has_api_key: boolean };
export type Token = { type: '@' | '/'; start: number; end: number; query: string };

export function composerToken(draft: string, end: number): Token | undefined {
  const prefix = draft.slice(0, end);
  const match = /(?:^|\s)(@[^\s@]*)$/.exec(prefix) ?? /(?:^|\n)(\/[a-z0-9_-]{0,32})$/i.exec(prefix);
  if (!match || [...match[1]].length > 201) return;
  return { type: match[1][0] as Token['type'], start: end - match[1].length, end, query: match[1].slice(1) };
}

export function insertSuggestion(draft: string, token: Token, value: string) {
  const rest = draft.slice(token.end);
  const insert = token.type === '@' ? '@' + value + (/^\s/.test(rest) ? '' : ' ') : value;
  const before = draft.slice(0, token.start) + insert;
  return { text: before + rest, caret: before.length };
}

export const filterTemplates = (rows: Template[], query: string) =>
  rows.filter(row => row.trigger.startsWith(query.toLowerCase()));

export const readFiles = (target: AgentTarget, workspace_id: string, q: string, signal: AbortSignal) =>
  apiFetch<{ files: string[]; truncated: boolean }>(
    `${agentPath(target)}/files?${new URLSearchParams({ workspace_id, q, limit: '40' })}`, { signal });
export const readTemplates = (signal?: AbortSignal) =>
  apiFetch<{ templates: Template[] }>('/api/templates', { signal }).then(data => data.templates);
export const saveTemplate = ({ id, ...item }: Template) =>
  post<Template>('/api/templates', id ? { id, ...item } : item);
export const deleteTemplate = (id: string) =>
  apiFetch('/api/templates/' + segment(id) + '/delete', { method: 'POST' });

export const readStt = (signal?: AbortSignal) => apiFetch<SttConfig>('/api/stt/config', { signal });
const listeners = new Set<(enabled: boolean) => void>();
export function watchStt(change: (enabled: boolean) => void) {
  const pending = new AbortController();
  const saved = (enabled: boolean) => { pending.abort(); change(enabled); };
  listeners.add(saved);
  // A failed config read must not silently switch a private microphone to a browser service.
  readStt(pending.signal).then(c => { if (!pending.signal.aborted) change(c.enabled); }).catch(() => {});
  return () => { pending.abort(); listeners.delete(saved); };
}
export async function saveStt({ enabled, base_url, model, allow_loopback }: SttConfig, api_key: string | null) {
  const config = await post<SttConfig>('/api/stt/config', { enabled, base_url, model, allow_loopback, api_key });
  listeners.forEach(update => update(config.enabled));
  return config;
}
export const transcribe = (body: Blob, signal: AbortSignal) =>
  apiFetch<{ text: string }>('/api/stt/transcribe', { method: 'POST', headers: { 'Content-Type': body.type }, body, signal });
