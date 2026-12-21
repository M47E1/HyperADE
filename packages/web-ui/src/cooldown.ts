export const DEFAULT_COOLDOWN_MS = 15 * 60_000;
export const AUTO_SWITCH_429_KEY = 'hyperade-auto-switch-429';

export interface CooldownEntry {
  until: number;
  reason?: string;
}

export interface FallbackAdapterLike {
  id: string;
  display_name?: string;
  online?: boolean;
  probe_status?: string;
}

export interface FallbackNodeLike {
  id: string;
  online?: boolean;
  adapters?: readonly FallbackAdapterLike[];
}

const cooldowns = new Map<string, CooldownEntry>();
const listeners = new Set<() => void>();
let revision = 0;

const keyOf = (nodeId: string, adapterId: string) => `${nodeId}:${adapterId}`;

function notify() {
  revision++;
  for (const listener of listeners) listener();
}

export function getCooldownRevision(): number {
  return revision;
}

export function subscribeCooldown(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function markAdapterCooldown(
  nodeId: string,
  adapterId: string,
  retryAtMs?: number,
  reason?: string,
  now = Date.now(),
): CooldownEntry {
  const until = typeof retryAtMs === 'number' && Number.isFinite(retryAtMs) && retryAtMs > now
    ? retryAtMs
    : now + DEFAULT_COOLDOWN_MS;
  const entry: CooldownEntry = reason ? { until, reason } : { until };
  if (nodeId && adapterId) {
    cooldowns.set(keyOf(nodeId, adapterId), entry);
    notify();
  }
  return entry;
}

export function clearAdapterCooldown(nodeId: string, adapterId: string): void {
  if (cooldowns.delete(keyOf(nodeId, adapterId))) notify();
}

export function resetCooldowns(): void {
  if (!cooldowns.size) return;
  cooldowns.clear();
  notify();
}

export function getAdapterCooldown(nodeId: string, adapterId: string, now = Date.now()): CooldownEntry | undefined {
  if (!nodeId || !adapterId) return undefined;
  const key = keyOf(nodeId, adapterId);
  const entry = cooldowns.get(key);
  if (!entry) return undefined;
  if (entry.until <= now) {
    cooldowns.delete(key);
    return undefined;
  }
  return entry;
}

export function isAdapterCooling(nodeId: string, adapterId: string, now = Date.now()): boolean {
  return Boolean(getAdapterCooldown(nodeId, adapterId, now));
}

export function formatCooldownTime(untilMs: number): string {
  const date = new Date(untilMs);
  if (!Number.isFinite(date.getTime())) return '--:--';
  const hh = String(date.getHours()).padStart(2, '0');
  const mm = String(date.getMinutes()).padStart(2, '0');
  return `${hh}:${mm}`;
}

const RATE_LIMIT_CODES = new Set([
  'rate_limited',
  'rate_limit',
  'rate_limit_exceeded',
  'quota_exceeded',
  'quota_limit',
  'too_many_requests',
  'insufficient_quota',
]);

const RATE_LIMIT_RE = new RegExp(
  [
    '\\b(?:http\\s*429|status\\s*429|error\\s*429|429\\s+too\\s+many\\s+requests)\\b',
    '\\b(?:rate[_\\s-]?limit(?:ed|ing)?|too\\s+many\\s+requests|quota[_\\s-]?(?:exceeded|exhausted|limit|reached|depleted)|insufficient[_\\s-]?quota|usage\\s+limit\\s+reached)\\b',
    '\\u989d\\u5ea6(?:\\u5df2)?(?:\\u7528\\u5b8c|\\u7528\\u5c3d|\\u8017\\u5c3d|\\u4e0d\\u8db3|\\u8d85\\u9650)|\\u89e6\\u53d1\\u9650\\u6d41|\\u8bf7\\u6c42\\u8fc7\\u4e8e\\u9891\\u7e41',
  ].join('|'),
  'i',
);

export function extractRetryAtMs(source: unknown, now = Date.now()): number | undefined {
  if (!source || typeof source !== 'object') return undefined;
  const obj = source as Record<string, unknown>;
  const nested = obj.data && typeof obj.data === 'object' ? obj.data as Record<string, unknown> : undefined;
  const readNum = (key: string): number | undefined => {
    for (const src of nested ? [obj, nested] : [obj]) {
      const value = src[key];
      if (typeof value === 'number' && Number.isFinite(value) && value > 0) return value;
    }
    return undefined;
  };
  const retryAt = readNum('retry_at');
  if (retryAt !== undefined) {
    const ms = retryAt > 1e12 ? retryAt : Math.round(retryAt * 1000);
    return ms > now ? ms : undefined;
  }
  const retryAfterS = readNum('retry_after_s');
  if (retryAfterS !== undefined) {
    return Math.round(now + retryAfterS * 1000);
  }
  return undefined;
}

export function isRateLimitError(errOrText: unknown): boolean {
  if (errOrText == null) return false;
  if (typeof errOrText === 'string') return RATE_LIMIT_RE.test(errOrText);
  if (typeof errOrText === 'object') {
    const obj = errOrText as { status?: unknown; code?: unknown; message?: unknown };
    if (obj.status === 429) return true;
    if (typeof obj.code === 'string' && RATE_LIMIT_CODES.has(obj.code.trim().toLowerCase())) return true;
    if (typeof obj.message === 'string' && RATE_LIMIT_RE.test(obj.message)) return true;
  }
  return false;
}

export function getAutoSwitchOn429(): boolean {
  try {
    return localStorage.getItem(AUTO_SWITCH_429_KEY) === 'true';
  } catch {
    return false;
  }
}

export function setAutoSwitchOn429(enabled: boolean): void {
  try {
    localStorage.setItem(AUTO_SWITCH_429_KEY, enabled ? 'true' : 'false');
  } catch { /* Storage can be unavailable. */ }
}

const UNHEALTHY_PROBE = new Set(['needs_login', 'error', 'not_installed']);

export function pickHealthyFallbackAdapter<T extends FallbackAdapterLike>(
  node: { id: string; online?: boolean; adapters?: readonly T[] } | undefined,
  failedAdapterId: string,
  now = Date.now(),
): T | undefined {
  if (!node || node.online === false || !node.adapters?.length) return undefined;
  const candidates = node.adapters.filter(
    adapter => adapter.id !== failedAdapterId
      && adapter.online !== false
      && !UNHEALTHY_PROBE.has(adapter.probe_status ?? ''),
  );
  if (!candidates.length) return undefined;
  return candidates.find(adapter => !isAdapterCooling(node.id, adapter.id, now)) ?? candidates[0];
}

const MAX_MSG_CHARS = 360;
const MAX_TOTAL_CONTEXT_CHARS = 1800;

function trimSnippet(text: string, limit: number): string {
  const clean = text.trim();
  if (clean.length <= limit) return clean;
  return clean.slice(0, limit).trimEnd() + '…';
}

export function buildRelayPrompt(
  userPrompt: string,
  recentMessages: ReadonlyArray<{ role: string; text: string }>,
  fromLabel: string,
): string {
  const current = userPrompt.trim();
  const nonEmpty = recentMessages
    .filter(msg => typeof msg?.text === 'string' && msg.text.trim().length > 0)
    .map(msg => ({ role: msg.role, text: msg.text.trim() }));
  if (current && nonEmpty.length && nonEmpty[nonEmpty.length - 1].role === 'user' && nonEmpty[nonEmpty.length - 1].text === current) {
    nonEmpty.pop();
  }
  const recent = nonEmpty.slice(-4);
  const lines: string[] = [];
  let used = 0;
  for (const msg of recent) {
    const speaker = msg.role === 'user' ? 'User' : msg.role === 'assistant' ? (fromLabel || 'Previous assistant') : 'System';
    const body = trimSnippet(msg.text, MAX_MSG_CHARS);
    const row = `- ${speaker}: ${body}`;
    if (used + row.length > MAX_TOTAL_CONTEXT_CHARS) {
      const remain = MAX_TOTAL_CONTEXT_CHARS - used;
      if (remain > 32) lines.push(trimSnippet(row, remain));
      break;
    }
    lines.push(row);
    used += row.length;
  }

  const parts: string[] = [
    `[Relay] ${fromLabel || 'Previous assistant'} reached its usage limit. Continue seamlessly based on the context below:`,
  ];
  if (lines.length) {
    parts.push('Recent context:\n' + lines.join('\n'));
  }
  parts.push(current ? `Current request:\n${current}` : 'Continue from the latest step above.');
  return parts.join('\n\n');
}
