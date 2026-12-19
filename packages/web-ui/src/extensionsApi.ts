import { ApiError, apiFetch, errorText, post } from './api';
import { lookup, t, type Key } from './i18n';
import type {
  ContextProvider, ExtensionConfigField, ExtensionEntry, ExtensionFinding, SlotKind,
} from './types';

export const EXT_ID_RE = /^[a-z0-9][a-z0-9_-]{0,31}$/;
export const SHA256_RE = /^[0-9a-f]{64}$/;
export const RESERVED_EXT_IDS: ReadonlySet<string> = new Set(['catalog', 'install', 'scaffold', 'reload']);
export const EXTENSION_TEMPLATES = ['rag', 'feed', 'compute', 'api'] as const;
export type ExtensionTemplate = typeof EXTENSION_TEMPLATES[number];
export const MAX_CONTEXT_TEXT_BYTES = 32 * 1024;
export const MAX_CONTEXT_BLOCK_BYTES = MAX_CONTEXT_TEXT_BYTES;
export const MAX_API_DOC_CHARS = 8000;

const CONTEXT_BLOCK_OPEN = '<attached_context>\n';
const CONTEXT_BLOCK_SEP = '\n---\n';
const CONTEXT_BLOCK_CLOSE = '\n</attached_context>';

const UNSAFE_SUBPATH_RE = /[%\\:?#<>|"*\u0000-\u001f\u007f-\u009f]/;
const encoder = new TextEncoder();

export interface CatalogModule {
  id: string;
  name: string;
  version: string;
  url: string;
  sha256: string;
  description?: string;
  slots?: SlotKind[];
  author?: string;
}

export interface ExtensionCatalogResponse {
  schema: 1;
  modules: CatalogModule[];
}

export interface ExtensionStateSnapshot {
  hub: ExtensionEntry[];
  node?: ExtensionEntry[];
}

export interface InstallExtensionResponse {
  ok: true;
  id: string;
  version: string;
  path: string;
  sha256: string;
  archive_sha256?: string;
  enabled: boolean;
  trusted: boolean;
  reloaded: boolean;
  findings?: ExtensionFinding[];
  extensions?: ExtensionStateSnapshot;
}

export interface ScaffoldExtensionResponse {
  ok: true;
  id: string;
  template: ExtensionTemplate;
  path: string;
  files?: string[];
  extensions?: ExtensionStateSnapshot;
}

export interface ExtensionConfigResponse {
  revision: string;
  values: Record<string, unknown>;
  schema: ExtensionConfigField[];
}

export interface ExtensionConfigPreflight {
  revision: string;
  origin_changed: boolean;
  origin_status: Record<string, 'http' | 'https' | '//' | 'opaque' | 'invalid'>;
}

export interface ExtensionScanResponse {
  id: string;
  name: string;
  version: string;
  sha256: string;
  permissions_note: string;
  files: string[];
  findings: ExtensionFinding[];
  ok: boolean;
}

export interface ExtensionRefreshState {
  epoch: number;
  demo: boolean;
  extensionsLoading: boolean;
  switching?: boolean;
  extensions?: readonly ExtensionEntry[];
}

export interface ContextItem {
  title: string;
  source: string;
  snippet: string;
}

export interface ContextQueryRequest {
  query: string;
  workspace_id?: string;
  max_items?: number;
}

export interface ContextQueryResponse {
  items: ContextItem[];
}

export interface AttachedContext extends ContextItem {
  key: string;
  extId: string;
  trigger: string;
  label: string;
}

export type ActiveContextProvider = ExtensionEntry & { context_provider: ContextProvider };

export interface TriggerMatch {
  start: number;
  end: number;
  token: string;
  query: string;
  providers: ActiveContextProvider[];
}

export function isValidExtId(value: unknown): value is string {
  return typeof value === 'string' && EXT_ID_RE.test(value);
}

export function isReservedExtId(value: string): boolean {
  return RESERVED_EXT_IDS.has(value);
}

export function isValidSha256(value: unknown): value is string {
  return typeof value === 'string' && SHA256_RE.test(value);
}

export function isSafeSubpath(value: unknown): value is string {
  if (typeof value !== 'string' || !value || value.startsWith('/') || value.endsWith('/') || UNSAFE_SUBPATH_RE.test(value)) {
    return false;
  }
  return value.split('/').every(part => Boolean(part) && part !== '.' && !part.includes('..'));
}

function safeExtId(id: string): string {
  if (!isValidExtId(id)) throw new Error(t('badExt'));
  return encodeURIComponent(id);
}

function safeManagedExtId(id: string): string {
  if (!isValidExtId(id) || isReservedExtId(id)) throw new Error(t('badExt'));
  return encodeURIComponent(id);
}

function safeEndpoint(endpoint: string): string {
  if (!isSafeSubpath(endpoint)) throw new Error(t('badPath'));
  return endpoint.split('/').map(encodeURIComponent).join('/');
}

export function isManageableExtension(ext: Pick<ExtensionEntry, 'id' | 'error' | 'enabled' | 'managed'>): boolean {
  return isValidExtId(ext.id) && !isReservedExtId(ext.id) &&
    ext.error !== 'duplicate_id' &&
    typeof ext.enabled === 'boolean' &&
    typeof ext.managed === 'boolean';
}

export function isExtensionEnabled(ext: Pick<ExtensionEntry, 'enabled' | 'status'>): boolean {
  return ext.enabled === true && ext.status !== 'disabled' && ext.status !== 'untrusted';
}

export function isExtensionContextActive(ext: ExtensionEntry): ext is ActiveContextProvider {
  const provider = ext.context_provider;
  if (!provider || !isValidExtId(ext.id)) return false;
  if (ext.status !== 'active' || ext.enabled === false) return false;
  if (ext.target !== 'hub' && ext.target !== 'both') return false;
  if (typeof provider.trigger !== 'string' || !provider.trigger.startsWith('@') || provider.trigger.length < 2 ||
    typeof provider.label !== 'string') {
    return false;
  }
  return isSafeSubpath(provider.endpoint);
}

export function isValidExtensionScan(value: unknown, expectedId: string): value is ExtensionScanResponse {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const rec = value as Record<string, unknown>;
  if (rec.id !== expectedId || !isValidSha256(rec.sha256) || typeof rec.ok !== 'boolean') return false;
  if (typeof rec.name !== 'string' || typeof rec.version !== 'string' || typeof rec.permissions_note !== 'string') return false;
  if (!Array.isArray(rec.files) || !rec.files.every(file => typeof file === 'string')) return false;
  if (!Array.isArray(rec.findings)) return false;
  return rec.findings.every(item => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return false;
    const row = item as Record<string, unknown>;
    return typeof row.severity === 'string' &&
      typeof row.code === 'string' &&
      typeof row.message === 'string' &&
      (row.path === undefined || typeof row.path === 'string') &&
      (row.line === undefined || row.line === null || typeof row.line === 'number');
  });
}

export function flattenExtensionState(value: unknown): ExtensionEntry[] | undefined {
  if (Array.isArray(value)) return value as ExtensionEntry[];
  if (!value || typeof value !== 'object') return undefined;
  const record = value as { hub?: unknown; node?: unknown };
  if (!Array.isArray(record.hub)) return undefined;
  const hub = record.hub as ExtensionEntry[];
  const known = new Set(hub.map(row => row.id));
  const node = Array.isArray(record.node)
    ? (record.node as ExtensionEntry[]).filter(row => row.target === 'node' && !known.has(row.id))
    : [];
  return [...hub, ...node];
}

export async function fetchExtensionCatalog(signal?: AbortSignal): Promise<ExtensionCatalogResponse> {
  const res = await apiFetch<ExtensionCatalogResponse>('/api/extensions/catalog', { signal });
  if (!res || typeof res !== 'object' || !Array.isArray(res.modules)) {
    throw new ApiError(502, undefined, 'invalid_catalog');
  }
  return res;
}

export function installExtension(
  id: string,
  opts?: { release_tag?: string; expected_version?: string; sha256?: string; trust?: boolean; accept_warnings?: boolean },
  signal?: AbortSignal,
): Promise<InstallExtensionResponse> {
  const cleanId = safeManagedExtId(id);
  const payload: {
    id: string;
    release_tag?: string;
    expected_version?: string;
    sha256?: string;
    trust: boolean;
    accept_warnings?: boolean;
  } = { id: decodeURIComponent(cleanId), trust: opts?.trust === true };
  if (opts?.release_tag !== undefined) payload.release_tag = opts.release_tag;
  if (opts?.expected_version !== undefined) payload.expected_version = opts.expected_version;
  if (opts?.sha256 !== undefined) {
    const normalized = opts.sha256.toLowerCase();
    if (!isValidSha256(normalized)) throw new Error(t('badId'));
    payload.sha256 = normalized;
  }
  if (opts?.accept_warnings === true) payload.accept_warnings = true;
  return post<InstallExtensionResponse>('/api/extensions/install', payload, signal);
}

export function scaffoldExtension(
  id: string,
  template: ExtensionTemplate,
  signal?: AbortSignal,
): Promise<ScaffoldExtensionResponse> {
  const cleanId = decodeURIComponent(safeManagedExtId(id));
  if (!EXTENSION_TEMPLATES.includes(template)) throw new Error(t('badExt'));
  return post<ScaffoldExtensionResponse>('/api/extensions/scaffold', { id: cleanId, template }, signal);
}

export function reloadExtensions(signal?: AbortSignal): Promise<ExtensionStateSnapshot> {
  // Backend rejects any non-empty payload on /api/extensions/reload.
  return apiFetch<ExtensionStateSnapshot>('/api/extensions/reload', { method: 'POST', signal });
}

function configRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

function checkedConfig(result: ExtensionConfigResponse, expected?: ExtensionConfigField[]) {
  const invalid = () => new ApiError(502, undefined, 'invalid_config');
  if (!isValidSha256(result?.revision) || !Array.isArray(result.schema) || !configRecord(result.values) ||
      (expected && result.schema.length !== expected.length)) throw invalid();
  const keys = new Set<string>();
  for (const [i, field] of result.schema.entries()) {
    if (!configRecord(field) || typeof field.key !== 'string' || !/^[a-z]\w{0,31}$/.test(field.key) || keys.has(field.key) ||
        typeof field.label !== 'string' || !field.label.trim() ||
        (field.required !== undefined && typeof field.required !== 'boolean') ||
        (field.description !== undefined && typeof field.description !== 'string')) throw invalid();
    const { key, type, options } = field;
    if (expected && (expected[i].key !== key || expected[i].type !== type)) throw invalid();
    keys.add(key);
    let choices: Set<string> | undefined;
    if (type === 'select') {
      if (!Array.isArray(options) || !options.length || options.length > 64) throw invalid();
      choices = new Set();
      for (const opt of options) {
        const value = typeof opt === 'string' ? opt : opt?.value;
        if (typeof value !== 'string' || choices.has(value) ||
            (typeof opt !== 'string' && (typeof opt.label !== 'string' || Object.keys(opt).length !== 2))) throw invalid();
        choices.add(value);
      }
    } else if (options !== undefined) throw invalid();
    const value = result.values[key];
    if (type === 'secret') {
      if (field.default !== undefined || !configRecord(value) || typeof value.configured !== 'boolean' ||
          Object.keys(value).length !== 1) throw invalid();
      continue;
    }
    if (!['number', 'boolean', 'url', 'string', 'select'].includes(type)) throw invalid();
    const valid = (v: unknown) => type === 'number' ? Number.isFinite(v)
      : type === 'boolean' ? typeof v === 'boolean' : typeof v === 'string' && (!choices || choices.has(v));
    if (field.default !== undefined && !valid(field.default)) throw invalid();
    // Older boolean settings may need the declared default on read, never on save.
    if (!expected && type === 'boolean' && typeof field.default === 'boolean' && typeof value === 'string') continue;
    if (Object.hasOwn(result.values, key) && !valid(value)) throw invalid();
  }
  if (Object.keys(result.values).some(key => !keys.has(key))) throw invalid();
  return result;
}

export function readExtensionConfig(id: string, signal?: AbortSignal) {
  return apiFetch<ExtensionConfigResponse>(`/api/extensions/${safeManagedExtId(id)}/config`, { signal }).then(checkedConfig);
}

function validOriginStatus(status: ExtensionConfigPreflight['origin_status'], schema: ExtensionConfigField[],
  normal: Record<string, unknown>) {
  if (!configRecord(status)) return false;
  if (schema.some(f => f.type === 'url' && Object.hasOwn(normal, f.key) && !Object.hasOwn(status, f.key))) return false;
  return Object.entries(status).every(([key, value]) => {
    const type = schema.find(f => f.key === key)?.type;
    if (type === 'url') return ['http', 'https', Object.hasOwn(normal, key) ? 'invalid' : 'opaque'].includes(value);
    return (type === 'string' || type === 'select') && ['http', 'https', '//', 'opaque'].includes(value);
  });
}

export async function preflightExtensionConfig(
  id: string, normal: Record<string, unknown>, revision: string, schema: ExtensionConfigField[], signal: AbortSignal,
) {
  const result = await post<ExtensionConfigPreflight>(
    `/api/extensions/${safeManagedExtId(id)}/config`, { _preflight: normal, _revision: revision }, signal,
  );
  if (!isValidSha256(result?.revision) || typeof result.origin_changed !== 'boolean' ||
      !validOriginStatus(result.origin_status, schema, normal)) {
    throw new ApiError(502, undefined, 'invalid_config_preflight');
  }
  if (result.revision !== revision) throw new ApiError(409, undefined, 'config_changed');
  return result;
}

export function scanExtension(id: string, signal?: AbortSignal): Promise<ExtensionScanResponse> {
  return apiFetch<ExtensionScanResponse>(`/api/extensions/${safeManagedExtId(id)}/scan`, { signal });
}

export function saveExtensionConfig(
  id: string,
  values: Record<string, unknown>,
  revision: string,
  schema: ExtensionConfigField[],
  signal?: AbortSignal,
): Promise<ExtensionConfigResponse> {
  return post<ExtensionConfigResponse>(`/api/extensions/${safeManagedExtId(id)}/config`,
    { ...values, _revision: revision }, signal).then(result => checkedConfig(result, schema));
}

export function toggleExtension(
  id: string,
  body: { enabled: boolean; confirm_trust_sha256?: string; accept_warnings?: boolean },
  signal?: AbortSignal,
): Promise<ExtensionStateSnapshot> {
  const payload: { enabled: boolean; confirm_trust_sha256?: string; accept_warnings?: boolean } = {
    enabled: Boolean(body.enabled),
  };
  if (body.confirm_trust_sha256 !== undefined) {
    if (!isValidSha256(body.confirm_trust_sha256)) throw new Error(t('badId'));
    payload.confirm_trust_sha256 = body.confirm_trust_sha256;
  }
  if (body.accept_warnings === true) payload.accept_warnings = true;
  return post<ExtensionStateSnapshot>(`/api/extensions/${safeManagedExtId(id)}/toggle`, payload, signal);
}

export function deleteExtension(id: string, signal?: AbortSignal): Promise<ExtensionStateSnapshot> {
  return apiFetch<ExtensionStateSnapshot>(`/api/extensions/${safeManagedExtId(id)}`, { method: 'DELETE', signal });
}

function validateContextItems(value: unknown): ContextItem[] {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new ApiError(502, undefined, 'invalid_context_response');
  }
  const obj = value as Record<string, unknown>;
  const keys = Object.keys(obj);
  if (keys.length !== 1 || keys[0] !== 'items' || !Array.isArray(obj.items)) {
    throw new ApiError(502, undefined, 'invalid_context_response');
  }
  let totalBytes = 0;
  const items: ContextItem[] = [];
  for (const entry of obj.items) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) {
      throw new ApiError(502, undefined, 'invalid_context_response');
    }
    const row = entry as Record<string, unknown>;
    const rowKeys = Object.keys(row);
    if (
      rowKeys.length !== 3 ||
      typeof row.title !== 'string' ||
      typeof row.source !== 'string' ||
      typeof row.snippet !== 'string'
    ) {
      throw new ApiError(502, undefined, 'invalid_context_response');
    }
    totalBytes += utf8Bytes(row.title) + utf8Bytes(row.source) + utf8Bytes(row.snippet);
    if (totalBytes > MAX_CONTEXT_TEXT_BYTES) {
      throw new ApiError(502, undefined, 'invalid_context_response');
    }
    items.push({ title: row.title, source: row.source, snippet: row.snippet });
  }
  return items;
}

export async function queryExtensionContext(
  id: string,
  endpoint: string,
  body: ContextQueryRequest,
  signal?: AbortSignal,
): Promise<ContextQueryResponse> {
  const cleanId = safeExtId(id);
  const cleanEndpoint = safeEndpoint(endpoint);
  const query = body.query.trim();
  if (!query) throw new ApiError(400, undefined, 'invalid_request');
  const payload: ContextQueryRequest = { query };
  const workspace = body.workspace_id?.trim();
  if (workspace) payload.workspace_id = workspace;
  if (body.max_items !== undefined) {
    const count = Math.trunc(body.max_items);
    if (Number.isFinite(count) && count >= 1 && count <= 100) payload.max_items = count;
  }
  const raw = await post<unknown>(`/api/ext/${cleanId}/${cleanEndpoint}`, payload, signal);
  return { items: validateContextItems(raw) };
}

export function utf8Bytes(text: string): number {
  return encoder.encode(text).byteLength;
}

export function contextItemBytes(item: ContextItem): number {
  return utf8Bytes(item.title) + utf8Bytes(item.source) + utf8Bytes(item.snippet);
}

let nextContextKey = 1;

function formatContextEntry(item: Pick<AttachedContext, 'trigger' | 'title' | 'source' | 'snippet'>): string {
  return `[${item.trigger} | ${item.title} | ${item.source}]\n${item.snippet}`;
}

function formatContextBlockRaw(attachments: readonly AttachedContext[]): string {
  if (!attachments.length) return '';
  return `${CONTEXT_BLOCK_OPEN}${attachments.map(formatContextEntry).join(CONTEXT_BLOCK_SEP)}${CONTEXT_BLOCK_CLOSE}`;
}

export function mergeAttachedContexts(
  existing: readonly AttachedContext[],
  provider: { id: string; trigger: string; label: string },
  incoming: readonly ContextItem[],
  maxBytes = MAX_CONTEXT_BLOCK_BYTES,
): { rows: AttachedContext[]; added: number; truncated: boolean } {
  const seen = new Set<string>();
  const rows: AttachedContext[] = [];
  let truncated = false;
  for (const item of existing) {
    if (utf8Bytes(formatContextBlockRaw([...rows, item])) > maxBytes) {
      truncated = true;
      continue;
    }
    seen.add(JSON.stringify([item.extId, item.title, item.source, item.snippet]));
    rows.push(item);
  }
  let added = 0;
  for (const item of incoming) {
    const sig = JSON.stringify([provider.id, item.title, item.source, item.snippet]);
    if (seen.has(sig)) continue;
    const entry: AttachedContext = {
      ...item,
      key: `ctx-${nextContextKey}`,
      extId: provider.id,
      trigger: provider.trigger,
      label: provider.label,
    };
    if (utf8Bytes(formatContextBlockRaw([...rows, entry])) > maxBytes) {
      truncated = true;
      continue;
    }
    nextContextKey++;
    seen.add(sig);
    rows.push(entry);
    added++;
  }
  return { rows, added, truncated };
}

export function matchContextTrigger(draft: string, providers: readonly ActiveContextProvider[]): TriggerMatch | null {
  if (!draft || !providers.length) return null;
  const match = /(?:^|\s)(@[a-z0-9_-]{1,31})(?:\s+([^\n]*))?$/i.exec(draft);
  if (!match) return null;
  const token = match[1];
  const lower = token.toLowerCase();
  const hasQuery = match[2] !== undefined;
  const query = (match[2] ?? '').trim();
  const hits = providers.filter(ext => {
    const trigger = ext.context_provider.trigger.toLowerCase();
    return hasQuery ? trigger === lower : trigger.startsWith(lower);
  });
  if (!hits.length) return null;
  const start = match.index + (match[0].startsWith('@') ? 0 : 1);
  return { start, end: draft.length, token, query, providers: hits };
}

export function stripTriggerMatch(draft: string, match: Pick<TriggerMatch, 'start' | 'end'>): string {
  const before = draft.slice(0, match.start).replace(/[ \t]+$/, '');
  const after = draft.slice(match.end).replace(/^[ \t]+/, '');
  return before && after ? `${before} ${after}` : before || after;
}

export function formatContextBlock(
  attachments: readonly AttachedContext[],
  maxBytes = MAX_CONTEXT_BLOCK_BYTES,
): string {
  if (!attachments.length || maxBytes <= 0) return '';
  const accepted: AttachedContext[] = [];
  for (const item of attachments) {
    const candidate = [...accepted, item];
    if (utf8Bytes(formatContextBlockRaw(candidate)) > maxBytes) continue;
    accepted.push(item);
  }
  return formatContextBlockRaw(accepted);
}

let pendingRefreshEpoch: number | null = null;
let pendingRefreshUnsub: (() => void) | undefined;

let pendingInstallEpoch: number | null = null;
const pendingInstallIds = new Map<string, number>();
let pendingInstallTimer: ReturnType<typeof setTimeout> | undefined;
let pendingInstallUnsub: (() => void) | undefined;
const pendingInstallListeners = new Set<() => void>();

function notifyPendingInstalls(): void {
  for (const listener of [...pendingInstallListeners]) listener();
}

function clearPendingInstalls(forceNotify = false): void {
  const had = forceNotify || pendingInstallIds.size > 0;
  pendingInstallEpoch = null;
  pendingInstallIds.clear();
  if (pendingInstallTimer !== undefined) {
    clearTimeout(pendingInstallTimer);
    pendingInstallTimer = undefined;
  }
  pendingInstallUnsub?.();
  pendingInstallUnsub = undefined;
  if (had) notifyPendingInstalls();
}

function clearPendingRefreshOnly(): void {
  pendingRefreshEpoch = null;
  pendingRefreshUnsub?.();
  pendingRefreshUnsub = undefined;
}

export function resetPendingExtensionRefresh(): void {
  clearPendingRefreshOnly();
  clearPendingInstalls();
}

export function hasPendingExtensionRefresh(): boolean {
  return pendingRefreshEpoch !== null || pendingInstallIds.size > 0;
}

export function getPendingExtensionInstalls(epoch: number): string[] {
  return pendingInstallEpoch === epoch ? [...pendingInstallIds.keys()] : [];
}

export function subscribePendingExtensionInstalls(listener: () => void): () => void {
  pendingInstallListeners.add(listener);
  return () => { pendingInstallListeners.delete(listener); };
}

export function watchPendingExtensionInstall(
  targetEpoch: number,
  extId: string,
  getStateFn: () => ExtensionRefreshState,
  refreshFn: () => Promise<unknown> | void,
  subscribeFn: (listener: () => void) => () => void,
  opts?: { intervalMs?: number; maxAttempts?: number },
): void {
  const current = getStateFn();
  if (current.epoch !== targetEpoch || current.demo || current.extensions?.some(ext => ext.id === extId)) {
    if (pendingInstallEpoch !== null && pendingInstallEpoch !== targetEpoch) clearPendingInstalls();
    return;
  }
  if (pendingInstallEpoch !== targetEpoch) clearPendingInstalls();
  const intervalMs = Math.max(10, opts?.intervalMs ?? 2000);
  const maxAttempts = Math.max(1, opts?.maxAttempts ?? 6);
  const existed = pendingInstallIds.has(extId);
  pendingInstallEpoch = targetEpoch;
  pendingInstallIds.set(extId, maxAttempts);
  if (!existed) notifyPendingInstalls();

  const prune = () => {
    const next = getStateFn();
    if (pendingInstallEpoch !== targetEpoch || next.epoch !== targetEpoch || next.demo) {
      clearPendingInstalls();
      return false;
    }
    let changed = false;
    for (const id of [...pendingInstallIds.keys()]) {
      if (next.extensions?.some(ext => ext.id === id)) {
        pendingInstallIds.delete(id);
        changed = true;
      }
    }
    if (!pendingInstallIds.size) {
      clearPendingInstalls(changed);
      return false;
    }
    if (changed) notifyPendingInstalls();
    return true;
  };

  if (!pendingInstallUnsub) {
    pendingInstallUnsub = subscribeFn(() => { prune(); });
  }

  const arm = () => {
    if (pendingInstallTimer !== undefined || !pendingInstallIds.size) return;
    pendingInstallTimer = setTimeout(() => {
      pendingInstallTimer = undefined;
      if (!prune()) return;
      const next = getStateFn();
      const canRefresh = !next.extensionsLoading && !next.switching;
      let changed = false;
      for (const [id, left] of [...pendingInstallIds.entries()]) {
        if (left <= 1) {
          pendingInstallIds.delete(id);
          changed = true;
        } else {
          pendingInstallIds.set(id, left - 1);
        }
      }
      const shouldClear = !pendingInstallIds.size;
      if (shouldClear) clearPendingInstalls(changed);
      else if (changed) notifyPendingInstalls();
      if (canRefresh) {
        void scheduleExtensionsRefresh(targetEpoch, getStateFn, refreshFn, subscribeFn);
      }
      if (!shouldClear) arm();
    }, intervalMs);
    if (typeof pendingInstallTimer === 'object' && pendingInstallTimer && 'unref' in pendingInstallTimer) {
      (pendingInstallTimer as { unref?: () => void }).unref?.();
    }
  };

  void scheduleExtensionsRefresh(targetEpoch, getStateFn, refreshFn, subscribeFn);
  if (prune()) arm();
}

export function scheduleExtensionsRefresh(
  targetEpoch: number,
  getStateFn: () => ExtensionRefreshState,
  refreshFn: () => Promise<unknown> | void,
  subscribeFn: (listener: () => void) => () => void,
): Promise<unknown> | undefined {
  const current = getStateFn();
  if (pendingInstallEpoch !== null && (pendingInstallEpoch !== current.epoch || current.demo)) {
    clearPendingInstalls();
  }
  if (current.epoch !== targetEpoch || current.demo) {
    clearPendingRefreshOnly();
    return undefined;
  }
  if (!current.extensionsLoading && !current.switching) {
    clearPendingRefreshOnly();
    const out = refreshFn();
    return out instanceof Promise ? out : undefined;
  }
  if (pendingRefreshEpoch === targetEpoch && pendingRefreshUnsub) {
    return undefined;
  }
  clearPendingRefreshOnly();
  pendingRefreshEpoch = targetEpoch;
  pendingRefreshUnsub = subscribeFn(() => {
    const next = getStateFn();
    if (pendingRefreshEpoch !== targetEpoch || next.epoch !== targetEpoch || next.demo) {
      clearPendingRefreshOnly();
      return;
    }
    if (!next.extensionsLoading && !next.switching) {
      clearPendingRefreshOnly();
      void refreshFn();
    }
  });
  return undefined;
}

let pendingPrompt: { epoch: number; prompt: string } | undefined;

export function stageExtensionPrompt(epoch: number, prompt: string): void {
  pendingPrompt = prompt ? { epoch, prompt } : undefined;
}

export function consumeExtensionPrompt(epoch: number): string {
  const entry = pendingPrompt;
  pendingPrompt = undefined;
  return entry && entry.epoch === epoch ? entry.prompt : '';
}

export function buildAgentExtensionPrompt(opts: {
  id: string;
  template: ExtensionTemplate;
  goal: string;
  endpointUrl?: string;
  apiDoc?: string;
  scaffoldPath?: string;
  files?: readonly string[];
}): string {
  const target = opts.scaffoldPath || `<hyperade-data>/extensions/${opts.id}`;
  const lines = [
    `Implement the HyperADE extension \`${opts.id}\` (template: \`${opts.template}\`).`,
    `Directory: \`${target}\``,
    opts.files?.length ? `Scaffolded files: ${opts.files.join(', ')}` : '',
    '',
    'Goal:',
    opts.goal.trim(),
  ].filter((line, index) => line !== '' || index === 3);

  if (opts.endpointUrl?.trim()) {
    lines.push('', `Target endpoint URL (store via config_schema, never hardcode secrets): ${opts.endpointUrl.trim()}`);
  }
  const doc = opts.apiDoc?.trim();
  if (doc) {
    const excerpt = doc.length > MAX_API_DOC_CHARS
      ? `${doc.slice(0, MAX_API_DOC_CHARS)}\n...[truncated]`
      : doc;
    lines.push('', 'Reference API notes:', '```text', excerpt, '```');
  }
  lines.push(
    '',
    'Requirements (see `docs/extension-agent-guide.md` if present in the repository):',
    '- Manifest `extension.json`: `schema: 1`, `id` matching the directory name (`^[a-z0-9][a-z0-9_-]{0,31}$`), `name`, `version`, `target` (`"hub"` | `"node"` | `"both"`), plus optional `backend`, `ui` (`entry`, optional `style`, `slots`), `config_schema` (max 32 fields), `context_provider`, and `permissions_note`.',
    '- Zero external dependencies: Python 3.10+ stdlib only (must pass under `python -S`).',
    '- Register Hub routes in `register_hub(ctx)` (and Node routes in `register_node(ctx)` when needed) via `ctx.route(method, subpath, handler)`; clean up resources with `ctx.on_close(fn)` (module-level `close()` is not called). Context providers must return `{"items": [{"title", "source", "snippet"}]}` within 32 KiB UTF-8 total.',
    '- Declare settings/secrets in `extension.json` `config_schema` and read them via `ctx.get_config()`; never read external agent config/state files, dotfiles, or `.env*`.',
    '- UI is zero-build ES module `mount(slot, container, api)` returning an optional cleanup function; never use `innerHTML`.',
    '- Styling: reuse HyperADE theme CSS variables (`--panel`, `--card`, `--ink`, `--muted`, `--accent`, `--hair`, `--mono`, `--chamfer-*`). Do not add vertical stripes, edge bars, or leading-edge inset shadows; use tonal fills, spacing, chamfers, or badges.',
    `- Verify when finished with \`hyperade ext check ${opts.scaffoldPath || opts.id}\` (or \`python scripts/hyperade.py ext check ${opts.scaffoldPath || opts.id}\`). Do not auto-enable without owner review.`,
  );
  return lines.join('\n');
}

export function extractFindings(error: unknown): ExtensionFinding[] {
  if (!(error instanceof ApiError) || !error.data || typeof error.data !== 'object') return [];
  const raw = (error.data as Record<string, unknown>).findings;
  if (!Array.isArray(raw)) return [];
  return raw.filter((item): item is ExtensionFinding => Boolean(
    item && typeof item === 'object' &&
    typeof (item as Record<string, unknown>).message === 'string' &&
    typeof (item as Record<string, unknown>).severity === 'string' &&
    typeof (item as Record<string, unknown>).code === 'string',
  )).map(item => ({
    severity: item.severity,
    code: item.code,
    path: typeof item.path === 'string' ? item.path : '',
    line: typeof item.line === 'number' ? item.line : null,
    message: item.message,
  }));
}

export function extractTrustPrompt(error: unknown): { sha256: string; needsWarningConfirmation?: boolean } | null {
  if (!(error instanceof ApiError) || (error.status !== 409 && error.status !== 403)) return null;
  const data = error.data && typeof error.data === 'object' ? (error.data as Record<string, unknown>) : undefined;
  const code = typeof error.code === 'string' ? error.code : '';
  const needsWarning = data?.needs_warning_confirmation === true || code === 'warnings_confirmation_required';
  if (
    data?.needs_trust_confirmation === true ||
    needsWarning ||
    code === 'trust_confirmation_required' ||
    code === 'trust_required' ||
    code === 'hash_mismatch'
  ) {
    const sha = typeof data?.sha256 === 'string' ? data.sha256 : '';
    return needsWarning ? { sha256: sha, needsWarningConfirmation: true } : { sha256: sha };
  }
  return null;
}

const SETTINGS_ERROR_KEYS: Readonly<Record<string, Key>> = {
  local_setup_only: 'extErrLocalOnly',
  extensions_disabled_in_demo: 'extErrDemo',
  setup_disabled_in_demo: 'extErrDemo',
  catalog_unavailable: 'extErrCatalogUnavailable',
  invalid_catalog: 'extErrCatalogInvalid',
  already_installed: 'extErrAlreadyInstalled',
  already_exists: 'extErrAlreadyExists',
  unsafe_extension_tree: 'extErrUnsafeTree',
  scan_failed: 'extErrScanFailed',
  extension_scan_failed: 'extErrScanFailed',
  trust_confirmation_required: 'extErrTrustRequired',
  warnings_confirmation_required: 'extErrWarningsRequired',
  trust_required: 'extErrTrustRequired',
  hash_mismatch: 'extErrHashMismatch',
  sha256_mismatch: 'extErrHashMismatch',
  invalid_sha256: 'extErrHashMismatch',
  invalid_context_response: 'extErrInvalidContext',
  not_found: 'extErrNotFound',
  version_not_found: 'extErrVersionNotFound',
  invalid_version: 'extErrVersionNotFound',
  id_mismatch: 'extErrIdMismatch',
  version_mismatch: 'extErrVersionMismatch',
  download_failed: 'extErrDownloadFailed',
  origin_denied: 'extErrOriginDenied',
  forbidden: 'extErrForbidden',
  invalid_ext_id: 'extErrInvalidId',
  invalid_template: 'extErrInvalidTemplate',
  unsafe_directory: 'extErrUnsafeDir',
  state_lock_timeout: 'extErrBusy',
  state_write_failed: 'extErrStateWrite',
  reload_failed: 'extErrReloadFailed',
};

const CONTEXT_ERROR_KEYS: Readonly<Record<string, Key>> = {
  invalid_context_response: 'cmdCtxErrInvalid',
  payload_too_large: 'cmdCtxErrTooLarge',
  invalid_request: 'cmdCtxErrInvalidReq',
  extension_error: 'cmdCtxErrFailed',
  not_found: 'cmdCtxErrNotFound',
  extensions_disabled_in_demo: 'cmdCtxErrDemo',
};

export function extErrorText(error: unknown, scope: 'settings' | 'commander' = 'settings'): string {
  if (error instanceof ApiError && typeof error.code === 'string') {
    const table = scope === 'commander' ? CONTEXT_ERROR_KEYS : SETTINGS_ERROR_KEYS;
    const key = table[error.code];
    if (key && lookup(key)) return t(key);
  }
  return errorText(error);
}
