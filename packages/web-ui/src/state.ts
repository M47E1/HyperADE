import { t } from './i18n';
import { lazyRecovery, useSyncExternalStore } from './kit';
import { apiFetch, controlTurn, errorText, frameEvents, readExtensions, readMesh, readTheme, readThread, toggleDemo, watchEvents } from './api';
import { extractRetryAtMs, isRateLimitError, markAdapterCooldown } from './cooldown';
import { loadFleetSeats, pickFleetSeat, reconcileFleetSeats, saveFleetSeats, swapFleetSeatsState, togglePinSeatState } from './fleetSeats';
import { hasAvailableAgents, isAvailableAgent } from './onboarding';
import type { FleetSeatsState } from './fleetSeats';
import { visibleMessages as mergeText, type StreamMessage } from './replyText';
import { commercial, isAdapterId, tabFromHash } from './types';
import type {
  AdapterId, AgentEvent, AgentTarget, Approval, Artifact, ExtensionEntry, MeshAdapter, MeshNode, MeshState, Message, Tab, ThemeConfig,
  Checkpoint, ContentBlock, Thread, ThreadDetail, TurnMeta, TurnReceipt,
} from './types';

export const defaultTheme: ThemeConfig = { preset: 'dark', locale: 'auto', start_tab: 'auto', sprite_enabled: !commercial, sprite_model: 'codex', sprite_mood: 'idle' };

export interface ObservedTurn {
  time: number;
  openThread?: string;
  seq?: number;
  outcome?: 'done' | 'failed';
  duration_ms?: number;
}

export interface LiveThread {
  detail?: ThreadDetail;
  detailVersion?: number;
  turnSeq?: number;
  inst?: string;
  version: number;
  revision: number;
  running?: boolean;
  runningVersion?: number;
  turn?: string;
  redirect?: string;
  prompt?: string;
  request?: string;
  error?: string;
  retryAtMs?: number;
  messages: StreamMessage[];
  blocks?: ContentBlock[];
  metrics?: TurnMeta;
  checkpoint?: Checkpoint;
  approvals: Approval[];
  dismissed: string[];
  artifacts: Artifact[];
}

// Keep the text-only projection for callers that do not render content blocks.
export function visibleMessages(history: Message[] | undefined, prompt: string | undefined, messages: StreamMessage[]) {
  return mergeText(history?.filter(row => row.text.trim()), prompt, messages);
}

const emptyTurn = { messages: [], blocks: undefined, metrics: undefined, checkpoint: undefined, error: '', retryAtMs: undefined };
const resetTurn = { ...emptyTurn, turn: undefined, prompt: undefined, request: undefined };
const blankThread: LiveThread = { version: 0, revision: 0, ...emptyTurn, approvals: [], dismissed: [], artifacts: [] };
export interface Selection { node: string; adapter: AdapterId | ''; workspace: string; thread: string; intent?: 'new' | 'diff' | 'chat' }
const blankSelection: Selection = { node: '', adapter: '', workspace: '', thread: '' };
export type KnownNode = Omit<MeshNode, 'adapters'> & { adapters: MeshAdapter[] };
type RunningObservation = { running: boolean; readAt: number };

export type HubStatus = 'connected' | 'reconnecting' | 'restarting' | 'exited' | 'error';
interface State {
  hubStatus: HubStatus;
  hubOffline: boolean;
  tab: Tab;
  mesh?: MeshState;
  nodes: KnownNode[];
  extensions: ExtensionEntry[];
  extensionsError: string;
  extensionsLoading: boolean;
  hubRtt?: number;
  connection: 'connecting' | 'live' | 'offline';
  demo: boolean;
  switching: boolean;
  epoch: number;
  writes: number;
  commanderBusy: ReadonlyMap<string, string>;
  meshError: string;
  meshLoading: boolean;
  modeError: string;
  themeError: string;
  theme: ThemeConfig;
  selection: Selection;
  selectionPicked: boolean;
  dropNode: string;
  fleetSeats: FleetSeatsState;
  threads: ReadonlyMap<string, LiveThread>;
  usage: ReadonlyMap<string, ObservedTurn>;
  pendingApprovals: number;
  inboxCount: number;
  threadLists: ReadonlyMap<string, number>;
  runningLists: ReadonlyMap<string, RunningObservation>;
  recovery: number;
  roomsUnavailable: boolean;
}

function locationTab(): Tab {
  return tabFromHash(location.hash);
}

function modeState(epoch: number) {
  return {
    epoch, selectionPicked: false, inboxCount: 0, roomsUnavailable: false, theme: defaultTheme, themeError: '', extensions: [], extensionsError: '', extensionsLoading: false,
    commanderBusy: new Map(), threads: new Map(), usage: new Map(), threadLists: new Map(), runningLists: new Map(),
  };
}

let current: State = {
  ...modeState(0), tab: locationTab(), nodes: [], connection: 'connecting', demo: false, switching: false,
  writes: 0, meshError: '', meshLoading: false, modeError: '', selection: blankSelection, dropNode: '', fleetSeats: loadFleetSeats(),
  pendingApprovals: 0, recovery: 0, hubStatus: 'connected', hubOffline: false,
};
const listeners = new Set<() => void>();
export const subscribeState = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; };
export const getState = () => current;
export const setHubStatus = (hubStatus: HubStatus) => update({ hubStatus });
export const nodeIsOnline = (node: Pick<MeshNode, 'online'>) => node.online === true;
export const nodeAvailability = (node: Pick<MeshNode, 'online'>) =>
  node.online === true ? t('online') : node.online === false ? t('offline') : t('unknown');

const localSession = (s: State) => s.mesh?.local_setup === true && !s.demo && !s.mesh.demo_mode && !s.switching;
export const mobileSnapshot = (s: State) => localSession(s) && !s.hubOffline && s.connection === 'live' && !s.meshError ? s.mesh : undefined;

// A paired peer (including a reverse compute tunnel) is not a phone listener.
export async function mobileIngress(signal: AbortSignal): Promise<'unknown' | 'ready' | 'standbyLink' | 'offline'> {
  const mesh = mobileSnapshot(current);
  if (!mesh || signal.aborted) return 'unknown';
  if ('reachable_from_phone' in mesh && mesh.reachable_from_phone === true) return 'ready';
  const tunnel = await apiFetch<{ demo_mode: boolean; config?: { enabled: boolean }; listener_running: boolean }>(
    '/api/onboarding/cloudflare', { signal });
  if (signal.aborted || mesh !== mobileSnapshot(current) ||
      tunnel.demo_mode !== false || typeof tunnel.config?.enabled !== 'boolean') return 'unknown';
  if (!tunnel.config.enabled) return 'standbyLink';
  return tunnel.listener_running === true ? 'ready' : tunnel.listener_running === false ? 'offline' : 'unknown';
}

export function observedRunning(state: State, key: string) {
  const live = state.threads.get(key);
  if (live?.redirect) return false;
  const listed = state.runningLists.get(key);
  return listed && (live?.running === undefined || (live.runningVersion ?? live.version) <= listed.readAt) ? listed.running : live?.running;
}
export function telemetry(state: State) {
  const agents = new Set<string>();
  for (const key of state.threads.keys()) if (observedRunning(state, key)) agents.add(agentKey(selectionFromKey(key)));
  for (const key of state.runningLists.keys()) if (observedRunning(state, key)) agents.add(agentKey(selectionFromKey(key)));
  return {
    online: state.hubOffline ? 0 : state.nodes.filter(nodeIsOnline).length,
    running: agents.size,
    pending: state.pendingApprovals,
  };
}
export function useStore<T>(select: (state: State) => T): T {
  return useSyncExternalStore(subscribeState, () => select(current));
}

function update(patch: Partial<State>) {
  if (patch.threads) {
    patch.pendingApprovals = 0;
    for (const row of patch.threads.values()) if (!row.redirect) patch.pendingApprovals += row.approvals.length;
  }
  current = { ...current, ...patch };
  // Derive once per snapshot; keep mesh and selection intact across reconnects.
  current.hubOffline = !current.demo && (current.connection === 'offline' || current.hubStatus !== 'connected');
  listeners.forEach(listener => listener());
}

export const threadKey = (target: AgentTarget, id: string) => JSON.stringify([target.node, target.adapter, id]);
const agentKey = (target: AgentTarget) => threadKey(target, '');
export const getListRevision = (state: State, target: AgentTarget) => state.threadLists.get(agentKey(target)) ?? 0;
export const getThreadState = (state: State, key: string) => state.threads.get(key) ?? blankThread;
export function observeThreadList(target: AgentTarget, rows: Thread[], readAt: number, epoch: number, append = false) {
  if (epoch !== current.epoch || readAt < snapshotFloor || current.switching ||
      !current.nodes.some(node => node.id === target.node)) return;
  const prefix = JSON.stringify([target.node, target.adapter]).slice(0, -1) + ',';
  const runningLists = new Map(current.runningLists);
  // A newer front page replaces earlier observations for that agent. A late
  // page from an older request cannot erase the newer list or a newer SSE event.
  if (!append) for (const [key, row] of runningLists) {
    if (key.startsWith(prefix) && row.readAt <= readAt) runningLists.delete(key);
  }
  for (const row of rows) {
    if (typeof row.running !== 'boolean' || !row.id) continue;
    const key = threadKey(target, row.id);
    if ((runningLists.get(key)?.readAt ?? -1) <= readAt) runningLists.set(key, { running: row.running, readAt });
  }
  while (runningLists.size > 512) runningLists.delete(runningLists.keys().next().value!);
  update({ runningLists });
}
export function controlSelectedTurn(target: AgentTarget, id: string, action: 'stop' | 'steer', text?: string) {
  const { detail, turnSeq } = getThreadState(current, threadKey(target, id));
  if (!detail) throw new Error(t('readFirst'));
  return controlTurn(target, id, action, text, detail.turn_seq ?? turnSeq);
}
export const selectCommander = (selection: Selection) => update({ selection, selectionPicked: true });
export const getCommanderBusy = (state: State, target: AgentTarget = state.selection) => state.commanderBusy.get(agentKey(target));
export function setCommanderBusy(epoch: number, target: AgentTarget, kind?: string) {
  if (epoch !== current.epoch) return;
  const commanderBusy = new Map(current.commanderBusy);
  const key = agentKey(target);
  if (kind) commanderBusy.set(key, kind);
  else commanderBusy.delete(key);
  update({ commanderBusy });
}
export const selectDrop = (dropNode: string) => update({ dropNode });
export function focusFleetNode(nodeId: string) {
  const next = pickFleetSeat(current.fleetSeats, nodeId, current.nodes);
  saveFleetSeats(next);
  const source = (current.demo ? current.nodes[0]?.id : current.mesh?.self?.id) ?? current.nodes[0]?.id;
  const patch: Partial<State> = { fleetSeats: next };
  if (nodeId !== source && current.nodes.some(row => row.id === nodeId && row.drop_enabled)) patch.dropNode = nodeId;
  update(patch);
}
export function swapFleetSeats() {
  const next = swapFleetSeatsState(current.fleetSeats);
  saveFleetSeats(next);
  update({ fleetSeats: next });
}
export function pinFleetSeat(side: 'left' | 'right') {
  const next = togglePinSeatState(current.fleetSeats, side);
  saveFleetSeats(next);
  update({ fleetSeats: next });
}
export function waitingElsewhere(state: State) {
  if (!state.pendingApprovals) return;
  const selected = threadKey(state.selection, state.selection.thread);
  for (const [key, row] of state.threads) {
    if (!row.redirect && row.approvals.length && (state.tab !== 'commander' || key !== selected)) return key;
  }
}

function selectionFromKey(key: string): Selection {
  const [node, adapter, thread] = JSON.parse(key) as [string, AdapterId, string];
  return { node, adapter, thread, workspace: '' };
}

export function jumpToApproval(key: string) {
  selectCommander(selectionFromKey(key));
  location.hash = '#commander';
}

function meshNodes(mesh: MeshState): KnownNode[] {
  const rows = mesh.nodes ?? [...(mesh.peers ?? []), ...(mesh.self ? [mesh.self] : [])];
  const nodes = new Map<string, KnownNode>();
  for (const node of rows) {
    const known = (node.adapters ?? []).map(entry => typeof entry === 'string' ? { id: entry } : entry)
      .filter(entry => isAdapterId(entry?.id));
    nodes.set(node.id, { ...node, adapters: known });
  }
  return [...nodes.values()];
}

let initialWebBuildId: string | undefined;
let legacyPage = false;
const connected = () => current.hubStatus === 'connected' && !current.hubOffline;
lazyRecovery.useConnected = () => useStore(connected);
lazyRecovery.check = maybeReloadForBuildUpdate;

export async function maybeReloadForBuildUpdate(active = () => true) {
  if (!connected()) return false;
  try {
    const signal = AbortSignal.timeout(3000);
    const initial = initialWebBuildId;
    let webBuildId = current.mesh?.web_build_id;
    if (!webBuildId || webBuildId === initial) webBuildId = (await refreshMesh(signal))?.web_build_id;
    // After a legacy Hub upgrade the first ID can belong to the *new* page.
    if (!initial || legacyPage && webBuildId === initial) {
      const entry = (doc: Document) => doc.querySelector('script[type="module"][src^="/assets/"]')?.getAttribute('src');
      const src = entry(document);
      if (!src) return false;
      const response = await fetch('/', { cache: 'no-store', redirect: 'error', signal });
      if (!response.ok) return false;
      const next = entry(new DOMParser().parseFromString(await response.text(), 'text/html'));
      if (!next || src === next) return false;
      webBuildId ||= next;
    } else if (webBuildId === initial) return false;
    const key = 'hyperade.reloaded_build';
    if (!active() || !connected() || !isText(webBuildId) || !webBuildId ||
        sessionStorage.getItem(key) === webBuildId) return false;
    sessionStorage.setItem(key, webBuildId);
    location.reload();
    return true;
  } catch { return false; } // No persistent guard, no automatic reload.
}

function applyMesh(mesh: MeshState, requestedMode?: boolean, hubRtt?: number) {
  initialWebBuildId ||= mesh.web_build_id;
  legacyPage ||= !initialWebBuildId;
  const demo = mesh.demo ?? mesh.demo_mode ?? requestedMode ?? current.demo;
  const nodes = meshNodes(mesh);
  const changed = demo !== current.demo;
  const selection = changed ? blankSelection : current.selection;
  const kept = nodes.find(row => row.id === selection.node);
  const picked = kept?.adapters.find(entry => entry.id === selection.adapter);
  const node = kept && (picked || hasAvailableAgents(kept)) ? kept
    : nodes.find(row => row.online !== false && hasAvailableAgents(row)) ?? nodes.find(hasAvailableAgents);
  const adapter = picked?.id ?? node?.adapters.find(isAvailableAgent)?.id ?? '';
  const valid = node?.id === selection.node && adapter === selection.adapter;
  const drop = changed ? '' : current.dropNode;
  const source = (demo ? nodes[0]?.id : mesh.self?.id) ?? nodes[0]?.id;
  const fleetSeats = reconcileFleetSeats(nodes, source ?? '', changed ? loadFleetSeats() : current.fleetSeats);
  if (nodes.length >= 3) saveFleetSeats(fleetSeats);
  const eligible = nodes.filter(row => row.drop_enabled);
  const remote = eligible.filter(row => row.id !== source);
  const mruRemote = fleetSeats.seats.map(id => remote.find(r => r.id === id)).find(Boolean);
  const dropNode = (eligible.find(row => row.id === drop) ?? mruRemote ?? remote.find(nodeIsOnline)
    ?? remote.find(row => row.online !== false) ?? remote[0] ?? eligible[0])?.id ?? '';
  const removed = new Set(current.nodes.filter(row => !nodes.some(node => node.id === row.id)).map(row => row.id));
  update({ mesh, nodes, demo, meshError: '', dropNode, fleetSeats, hubRtt,
    ...(removed.size ? { threads: new Map([...current.threads].filter(([key]) => !removed.has(selectionFromKey(key).node))),
      runningLists: new Map([...current.runningLists].filter(([key]) => !removed.has(selectionFromKey(key).node))) } : {}),
    selection: valid ? selection : { ...blankSelection, node: node?.id ?? '', adapter },
    ...(changed ? { ...modeState(current.epoch + 1), connection: 'connecting' } : {}),
    ...(demo && current.tab.startsWith('ext/') ? { tab: 'topology' as const } : {}),
  });
}

export const MESH_TIMEOUT_MS = 30_000;
let meshRead = 0;
let meshInFlight: { epoch: number; controller: AbortController; promise: Promise<MeshState | undefined> } | undefined;
let themeRead = 0;
let themeWrite = 0;
let themePending = 0;
let themeQueue: Promise<unknown> = Promise.resolve();
let extensionsRead = 0;

// A caller can stop waiting without cancelling a read shared with other views.
function waitForMesh(read: Promise<MeshState | undefined>, signal: AbortSignal) {
  return new Promise<MeshState | undefined>((resolve, reject) => {
    const abort = () => resolve(undefined);
    signal.addEventListener('abort', abort, { once: true });
    read.then(resolve, reject).finally(() => signal.removeEventListener('abort', abort));
    if (signal.aborted) abort();
  });
}

async function readMeshBounded(controller = new AbortController()) {
  const timer = setTimeout(() => controller.abort(), MESH_TIMEOUT_MS);
  try {
    const value = await waitForMesh(readMesh(controller.signal), controller.signal);
    if (controller.signal.aborted) throw new Error(t('meshTimeout'));
    if (!value) throw new Error(t('meshFailed'));
    return value;
  } finally { clearTimeout(timer); }
}

async function loadMesh(controller: AbortController, request: number) {
  const start = performance.now();
  try {
    const value = await readMeshBounded(controller);
    if (request !== meshRead) return;
    applyMesh(value, undefined, Math.round(performance.now() - start));
    return value;
  } catch (error) {
    if (request === meshRead) {
      const message = errorText(error);
      const network = /^(?:TypeError: )?(?:Failed to fetch|Fetch failed|Load failed|Network request failed|Network ?Error(?: when attempting to fetch resource)?)\.?$/i;
      const failed = network.test(message);
      update({ meshError: failed ? t('meshFailed') : message,
        ...(!current.mesh && failed ? { connection: 'offline' } : {}) });
    }
  } finally {
    if (request === meshRead) {
      meshInFlight = undefined;
      update({ meshLoading: false });
    }
  }
}

export function refreshMesh(signal?: AbortSignal): Promise<MeshState | undefined> {
  if (current.switching || signal?.aborted) return Promise.resolve(undefined);
  if (meshInFlight?.epoch !== current.epoch) {
    const controller = new AbortController();
    meshInFlight = { epoch: current.epoch, controller, promise: loadMesh(controller, ++meshRead) };
  }
  const { promise } = meshInFlight;
  if (!current.meshLoading) update({ meshLoading: true });
  return signal ? waitForMesh(promise, signal) : promise;
}

function invalidateMeshRead() {
  ++meshRead;
  meshInFlight?.controller.abort();
  meshInFlight = undefined;
}

// Polls may share a read; a committed write must never consume a pre-write snapshot.
export function refreshMeshAfterWrite(signal?: AbortSignal): Promise<MeshState | undefined> {
  if (current.switching || signal?.aborted) return Promise.resolve(undefined);
  invalidateMeshRead();
  return refreshMesh(signal);
}

export async function refreshExtensions(signal?: AbortSignal) {
  if (!current.mesh || current.demo || current.switching || current.extensionsLoading || signal?.aborted) return;
  const epoch = current.epoch;
  const request = ++extensionsRead;
  const active = () => request === extensionsRead && current.epoch === epoch;
  const live = () => active() && !current.demo && !current.switching && !signal?.aborted;
  update({ extensionsLoading: true });
  try {
    const extensions = await readExtensions(signal);
    if (!Array.isArray(extensions)) throw new Error(t('badList'));
    if (live()) update({ extensions, extensionsError: '' });
  } catch (error) {
    if (live()) update({ extensionsError: errorText(error) });
  } finally {
    if (active()) update({ extensionsLoading: false });
  }
}

export async function refreshTheme(signal?: AbortSignal) {
  const epoch = current.epoch;
  const revision = themeWrite;
  if (themePending || current.switching) return;
  const read = ++themeRead;
  const active = () => read === themeRead && epoch === current.epoch && revision === themeWrite && !current.switching && !signal?.aborted;
  for (let attempt = 0; attempt < 2 && active(); attempt++) {
    const controller = new AbortController();
    const abort = () => controller.abort(signal?.reason);
    const timer = setTimeout(abort, 2000);
    signal?.addEventListener('abort', abort);
    try {
      const theme = await readTheme(controller.signal);
      if (active()) setTheme(theme);
      return;
    } catch (error) {
      if (!active()) return;
      if (attempt) return update({ themeError: errorText(error) });
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
    }
    await new Promise(resolve => setTimeout(resolve, 500));
  }
}

function setTheme(theme: Partial<ThemeConfig>) {
  update({ theme: { ...current.theme, ...theme, ...(commercial ? { sprite_enabled: false } : {}) }, themeError: '' });
}

export async function mutateTheme(epoch: number, operation: () => Promise<Partial<ThemeConfig>>) {
  const end = beginWrite(epoch);
  themePending++;
  themeWrite++;
  const next = themeQueue.then(async () => {
    if (current.epoch !== epoch || current.switching) throw new Error(t('themeChanged'));
    const result = await operation();
    if (current.epoch === epoch && !current.switching) setTheme(result);
  });
  themeQueue = next.catch(() => {});
  try { await next; }
  finally { themePending--; end(); }
}

/** A pending write and a requested mode switch cannot run at the same time. */
export function beginWrite(epoch = current.epoch) {
  if (!current.mesh || current.switching || current.epoch !== epoch) throw new Error(t('readOnly'));
  update({ writes: current.writes + 1 });
  return () => update({ writes: Math.max(0, current.writes - 1) });
}

export async function changeDemo() {
  if (!current.mesh || current.switching || current.writes) return;
  const enabled = !current.demo;
  invalidateMeshRead();
  clearDeltas();
  update({ switching: true, meshLoading: false, meshError: '', modeError: '', connection: 'connecting' });
  try {
    const result = await toggleDemo(enabled);
    applyMesh(await readMeshBounded(), result.enabled);
    if (current.demo !== enabled) throw new Error(t('modeFailed'));
  } catch (error) {
    try { applyMesh(await readMeshBounded()); }
    catch { update({ ...modeState(current.epoch + 1), mesh: undefined, nodes: [], hubRtt: undefined, selection: blankSelection, dropNode: '' }); }
    update({ modeError: errorText(error) });
  } finally {
    try { await recoverThreads(AbortSignal.timeout(10_000)); }
    finally { update({ switching: false }); }
  }
}

function putThreads(rows: Iterable<[string, LiveThread]>, listTarget?: AgentTarget, usage = current.usage) {
  const threads = new Map(current.threads);
  for (const [key, thread] of rows) {
    threads.delete(key);
    threads.set(key, thread);
  }
  if (threads.size > 160) {
    const { node, adapter, thread: id } = current.selection;
    const selected = adapter ? threadKey({ node, adapter }, id) : '';
    for (const older of threads.keys()) {
      const row = threads.get(older)!;
      if (older !== selected && (row.redirect || (!row.running && !row.approvals.length))) threads.delete(older);
      if (threads.size <= 160) break;
    }
  }
  if (!listTarget) { update({ threads, usage }); return; }
  const threadLists = new Map(current.threadLists);
  threadLists.set(agentKey(listTarget), getListRevision(current, listTarget) + 1);
  update({ threads, threadLists, usage });
}

const putThread = (key: string, thread: LiveThread, listTarget?: AgentTarget) => putThreads([[key, thread]], listTarget);
let version = 0; // Local ordering survives a reset of the Hub's event sequence.
let snapshotFloor = 0;
type PendingFrame = { chunks: Map<string, StreamMessage>; patch: Partial<LiveThread> };
const pending = new Map<string, PendingFrame>();
let frame: number | undefined;

function setRunning(row: LiveThread, running: boolean, at = row.version) {
  row.running = running;
  row.runningVersion = at;
}

function clearDeltas() {
  if (frame !== undefined) cancelAnimationFrame(frame);
  frame = undefined;
  pending.clear();
}

function flushDeltas() {
  if (!pending.size) return;
  const rows: [string, LiveThread][] = [];
  for (const [key, { chunks, patch }] of pending) {
    const next = { ...getThreadState(current, key), ...patch };
    // Stream content is not a lifecycle change: do not invalidate approval reads.
    if (chunks.size || patch.blocks) setRunning(next, true, ++version);
    if (chunks.size) {
      next.messages = next.messages.map(row => {
        const chunk = chunks.get(row.id);
        if (!chunk) return row;
        chunks.delete(row.id);
        return { id: row.id, text: row.text + chunk.text,
          replay: chunk.replay ? (row.replay ?? '') + chunk.replay : row.replay };
      });
      next.messages.push(...chunks.values());
    }
    rows.push([key, next]);
  }
  clearDeltas();
  putThreads(rows);
}

const isText = (value: unknown): value is string => typeof value === 'string';
const cancelled = (p: AgentEvent['payload']) =>
  p.cancelled || ['interrupted', 'cancelled', 'canceled'].includes(String(p.status));
function statusError(payload: AgentEvent['payload']) {
  if (cancelled(payload)) return '';
  const value = payload.message ?? payload.error ?? payload.code;
  return isText(value) ? value : t('turnFailed');
}

// Usage outlives the thread LRU. The Hub sequence identifies replays without a turn ID.
function observeTurn({ type, payload: p, ts, seq }: AgentEvent, key: string, previous: LiveThread, turn?: string) {
  const time = Date.parse(ts);
  const cutoff = Date.now() - 7 * 86_400_000;
  const usage = new Map(current.usage);
  // A reconnect snapshot can already be idle when the terminal event replays.
  let open: string | undefined;
  for (const [id, row] of usage) {
    if (row.time < cutoff) usage.delete(id);
    else if (!turn && row.seq === seq) return usage;
    else if (row.openThread === key) open = id;
  }
  if (!Number.isFinite(time) || time < cutoff) return usage;
  const identity = (token: string | number) => JSON.stringify([key, token]);
  const id = (!turn && open) || identity(turn ?? seq);
  const row: ObservedTurn = { time, openThread: key, ...usage.get(id) };
  if (type !== 'turn.started') {
    row.openThread = undefined;
    if (!turn) row.seq = seq;
    const ms = ((p.meta ?? p.metrics ?? p) as TurnMeta).duration_ms
      ?? (previous.turn && id === identity(previous.turn) ? previous.metrics?.duration_ms : undefined);
    if (typeof ms === 'number') row.duration_ms = ms;
    if (type !== 'turn.stopped' && !cancelled(p) && p.status !== 'stopped') {
      row.outcome = type === 'turn.completed' ? 'done' : 'failed';
    }
  }
  usage.set(id, row);
  if (usage.size > 4096) usage.delete(usage.keys().next().value!);
  return usage;
}

function turnIdOf(value: unknown): string | undefined {
  if (!value || typeof value !== 'object') return undefined;
  const row = value as Record<string, unknown>;
  return isText(row.turn_id) && row.turn_id ? row.turn_id : isText(row.turnId) && row.turnId ? row.turnId : undefined;
}

function inferredTurn(detail: ThreadDetail | undefined, approvals: readonly Approval[]): string | undefined {
  const fromDetail = detail?.running ? turnIdOf(detail) : undefined;
  if (fromDetail) return fromDetail;
  const ids = new Set(approvals.map(turnIdOf).filter((id): id is string => Boolean(id)));
  return ids.size === 1 ? [...ids][0] : undefined;
}

function staleTerminal(next: LiveThread, p: Record<string, unknown>, turn?: string): 'inst' | 'turn' | 'seq' | false {
  const inst = isText(p.node_instance_id) && p.node_instance_id ? p.node_instance_id : undefined;
  if (inst && next.inst && inst !== next.inst) return 'inst';
  if (turn) {
    const active = next.turn ?? inferredTurn(next.detail, next.approvals);
    if (active && turn !== active) return 'turn';
  }
  if (Number.isSafeInteger(p.turn_seq) && typeof next.turnSeq === 'number' && (p.turn_seq as number) < next.turnSeq) return 'seq';
  return false;
}

function applyEvent(event: AgentEvent, replay: boolean, target: AgentTarget, id: string, key: string) {
  const { type, payload: p } = event;
  const turn = turnIdOf(p);
  if (frameEvents.includes(type)) {
    const row = getThreadState(current, key);
    const buffer: PendingFrame = pending.get(key) ?? { chunks: new Map(), patch: {} };
    const { chunks, patch } = buffer;
    const active = patch.turn ?? row.turn;
    if (type !== 'turn.checkpoint' && turn && active && turn !== active) return;
    if (type === 'turn.delta') {
      const text = p.delta ?? p.text;
      if ((p.sessionUpdate && p.sessionUpdate !== 'agent_message_chunk') || !isText(text) || !text) return;
      const item = isText(p.itemId) ? p.itemId : 'stream';
      const chunk = chunks.get(item) ?? { id: item, text: '' };
      if (replay && (row.detailVersion ?? -1) >= snapshotFloor && row.detail?.messages?.length) {
        chunk.replay = (chunk.replay ?? '') + text;
      } else chunk.text += text;
      chunks.set(item, chunk);
    } else if (type === 'turn.block') {
      const { block, op } = p;
      if (!block?.kind) return;
      if (turn) patch.turn = turn;
      const blocks = patch.blocks ??= row.blocks?.slice() ?? [];
      const last = blocks.at(-1);
      if (op === 'upsert' && block.kind === 'tool_call') {
        const index = blocks.findIndex(b => b.kind === 'tool_call' && b.call_id === block.call_id);
        blocks[index < 0 ? blocks.length : index] = block;
      } else if (last && 'text' in last && block.kind === last.kind && !('duration_ms' in last || 'duration_ms' in block)) {
        blocks[blocks.length - 1] = { ...last, text: last.text + block.text };
      } else blocks.push(block);
    } else if (type === 'turn.metrics') {
      patch.metrics = { ...row.metrics, ...patch.metrics, ...(p.meta ?? p.metrics ?? p) as TurnMeta };
    } else if (Number.isSafeInteger(p.seq)) {
      patch.checkpoint = p as unknown as Checkpoint;
    }
    pending.set(key, buffer);
    frame ??= requestAnimationFrame(flushDeltas);
    return;
  }
  // Deliver buffered content before lifecycle, approval and artifact state changes.
  flushDeltas();
  let previous = getThreadState(current, key);
  const alias = p.initial_thread_id;
  if (type === 'thread.updated' && isText(alias) && alias !== id) {
    const oldKey = threadKey(target, alias);
    const old = getThreadState(current, oldKey);
    if (!old.redirect) {
      if (previous === blankThread) previous = old;
      putThread(oldKey, { ...old, redirect: id });
      const selected = current.selection;
      if (selected.node === target.node && selected.adapter === target.adapter && selected.thread === alias) {
        selectCommander({ ...selected, thread: id });
      }
    }
  }
  const next: LiveThread = { ...previous, version: ++version };
  const trackTurn = () => observeTurn(event, isText(alias) ? threadKey(target, alias) : key, previous, turn);
  let usage = current.usage;
  let refreshList = false;
  switch (type) {
    case 'thread.updated':
      if (typeof p.running === 'boolean') setRunning(next, p.running);
      if (isText(p.resolved_approval_id)) resolveApproval(next, p.resolved_approval_id);
      next.revision++;
      refreshList = true;
      break;
    case 'turn.started': {
      if (turn) usage = trackTurn();
      const received = (turn && turn === previous.turn) || (p.request_id && p.request_id === previous.request);
      setRunning(next, true);
      Object.assign(next, emptyTurn, { turn, prompt: received ? previous.prompt : undefined, approvals: [] });
      break;
    }
    case 'turn.approval_required':
      if (isText(p.request_id) && !next.dismissed.includes(p.request_id)) {
        next.approvals = [...next.approvals.filter(row => row.request_id !== p.request_id), p as unknown as Approval];
      }
      break;
    case 'turn.artifact': {
      const item = (p.artifact ?? p) as Partial<Artifact>;
      if (isText(item?.url) && !next.artifacts.some(row => row.url === item.url)) {
        next.artifacts = [...next.artifacts, { url: item.url, name: isText(item.name) ? item.name : undefined }];
      }
      break;
    }
    case 'turn.stopped':
    case 'turn.failed':
    case 'turn.completed':
      const stale = staleTerminal(next, p, turn);
      // A late terminal event with a distinct turn ID closes only its own usage entry, not a newer live turn.
      if (!stale || stale === 'turn') usage = trackTurn();
      if (stale) break;
      if (turn) next.turn = turn;
      setRunning(next, false);
      next.approvals = [];
      next.error = type === 'turn.completed' ? '' : statusError(p);
      next.retryAtMs = type === 'turn.failed' ? extractRetryAtMs(p) : undefined;
      if (!replay && !current.demo && type === 'turn.failed' && isRateLimitError({ code: p.code, message: next.error })) {
        markAdapterCooldown(target.node, target.adapter, next.retryAtMs);
      }
      if (isText(p.text) && p.text && next.messages.length <= 1) next.messages = [{ id: next.messages[0]?.id ?? 'stream', text: p.text }];
      next.revision++;
      refreshList = true;
      break;
  }
  putThreads([[key, next]], refreshList ? target : undefined, usage);
}

// Borrowed and tunnel listeners advertise the same flags. Remember a denied read only for this connection.
export function markRoomsUnavailable(epoch: number, recovery: number) {
  if (current.epoch === epoch && current.recovery === recovery && current.mesh?.can_check_update !== true) {
    update({ roomsUnavailable: true });
  }
}

async function recoverThreads(signal: AbortSignal, continuous = false) {
  if (signal.aborted) return;
  const epoch = current.epoch;
  const reset = snapshotFloor = ++version;
  const threads = new Map<string, LiveThread>();
  const selected = current.selection;
  const reads = new Set<string>();
  if (selected.adapter && selected.thread) reads.add(threadKey(selected, selected.thread));
  for (const [key, row] of current.threads) {
    if (!row.redirect && (row.running || row.approvals.length)) reads.add(key);
    // After a cursor reset the next frame can belong to a different turn.
    const stream = continuous && row.running && row.turn ? { messages: [] } : resetTurn;
    threads.set(key, { ...row, ...stream, version: reset, artifacts: row.running ? [] : row.artifacts });
  }
  update({ threads, runningLists: new Map(), recovery: current.recovery + 1, roomsUnavailable: false });
  const queue = reads.values();
  await Promise.all(Array.from({ length: Math.min(6, reads.size) }, async () => {
    for (const key of queue) {
      if (signal.aborted || epoch !== current.epoch) return;
      const target = selectionFromKey(key);
      try { await refreshThread(target, target.thread, epoch, signal); }
      catch { /* Keep the last known approval state if the peer is unreachable. */ }
    }
  }));
}

export type PairedPeer = { challenge_id: string; node_id: string; name: string };
const pairedListeners = new Set<(peer: PairedPeer, seq: number) => void>();

export function subscribePeerPaired(listener: (peer: PairedPeer, seq: number) => void) {
  pairedListeners.add(listener);
  return () => { pairedListeners.delete(listener); };
}

export const deferredListeners = new Set<(event: AgentEvent) => void>();

// The desktop bridge and the stream can mount in either order.
type Monitor = (active: () => boolean) => { report(live: boolean): void; close(): void };
let monitor: Monitor | undefined, attach: (() => void) | undefined;
export function monitorHub(next?: Monitor) {
  monitor = next;
  attach?.();
}

export function connectEvents(epoch: number) {
  const abort = new AbortController();
  const active = () => !abort.signal.aborted && current.epoch === epoch && !current.switching;
  const replayReads = new Map<string, Promise<ThreadDetail | void>>();
  let observer: ReturnType<Monitor> | undefined;
  const bind = attach = () => {
    observer?.close();
    observer = monitor?.(() => active() && localSession(current));
  };
  bind();
  const close = watchEvents((event, replay) => {
    if (!active()) return;
    if (current.mesh && event.seq > (current.mesh.event_cursor ?? -1)) current.mesh.event_cursor = event.seq;
    const { type, node_id: node, adapter_id: adapter, thread_id: thread } = event;
    if (type.startsWith('drop.')) {
      for (const listener of deferredListeners) listener(event);
      return;
    }
    const fromHub = node === 'hub' && adapter === 'system';
    if (type.startsWith('system.update_')) {
      if (fromHub && current.mesh?.can_check_update)
        window.dispatchEvent(new CustomEvent(type, { detail: event.payload }));
      return;
    }
    // MCP lifecycle frames advance the stream cursor; only inbox.updated carries the count.
    if (type === 'approval.external') return;
    if (type === 'inbox.updated') {
      if (fromHub && !current.demo && typeof window !== 'undefined')
        window.dispatchEvent(new CustomEvent(type, { detail: event.payload }));
      return;
    }
    if (type === 'automation.run_finished') {
      if (fromHub && !current.demo && typeof window !== 'undefined')
        window.dispatchEvent(new CustomEvent('automation.run_finished', { detail: event.payload }));
      return;
    }
    if (type === 'mesh.peer_paired') {
      const { challenge_id, node_id, name } = event.payload;
      if (!current.demo && fromHub && isText(challenge_id) && /^[0-9a-f]{32}$/.test(challenge_id)
          && isText(node_id) && node_id && isText(name) && name) {
        for (const listener of pairedListeners) listener({ challenge_id, node_id, name }, event.seq);
      }
      return;
    }
    if (type === 'mesh.updated') {
      void refreshMeshAfterWrite(abort.signal);
      return;
    }
    if (!thread || !isAdapterId(adapter)) return;
    const target = { node, adapter };
    const key = threadKey(target, thread);
    if (node && current.nodes.some(row => row.id === node)) applyEvent(event, replay, target, thread, key);
    if (replay && type === 'turn.approval_required') {
      const read = (replayReads.get(key) ?? Promise.resolve()).then(() => refreshThread(target, thread, epoch, abort.signal)).catch(() => {});
      replayReads.set(key, read);
      void read.then(() => { if (replayReads.get(key) === read) replayReads.delete(key); });
    }
  }, live => {
    if (!active()) return;
    if (!live) flushDeltas();
    observer?.report(live);
    update({ connection: live ? 'live' : 'offline' });
  }, async (signal, continuous) => {
    if (!active()) return;
    const mesh = await refreshMesh(signal);
    if (!active() || signal.aborted) return;
    if (!mesh) throw new Error(t('meshFailed'));
    await recoverThreads(signal, continuous);
    return mesh.event_cursor;
  }, current.mesh?.event_cursor);
  return () => {
    if (attach === bind) attach = undefined;
    abort.abort(); observer?.close(); close(); clearDeltas();
  };
}

export async function refreshThread(target: AgentTarget, id: string, epoch: number, signal: AbortSignal, retry = 0) {
  signal.throwIfAborted();
  const readAt = eventVersion();
  const detail = await readThread(target, id, signal);
  if (signal.aborted || !current.nodes.some(node => node.id === target.node)) return;
  const key = threadKey(target, id);
  if (saveDetail(key, detail, readAt, epoch) && retry < 2) {
    void refreshThread(target, id, epoch, signal, retry + 1).catch(() => {});
  }
  // A completed request may have lost to a newer detail or the reconnect snapshot floor.
  if (getThreadState(current, key).detailVersion === readAt) return detail;
}

export function saveDetail(key: string, detail: ThreadDetail | undefined, readAt: number, epoch: number): boolean | void {
  if (epoch !== current.epoch || readAt < snapshotFloor) return;
  flushDeltas();
  const old = getThreadState(current, key);
  if (readAt < (old.detailVersion ?? 0)) return;
  const swap = detail?.node_instance_id && old.inst && detail.node_instance_id !== old.inst;
  if (swap && old.version > readAt) return true;
  const next = { ...old, detail, detailVersion: readAt, turnSeq: detail?.turn_seq, inst: detail?.node_instance_id ?? old.inst };
  if (detail && old.version <= readAt) {
    if (swap) Object.assign(next, resetTurn, { dismissed: [] });
    next.approvals = (detail.pending_approvals ?? []).filter(row => !next.dismissed.includes(row.request_id));
    if (detail.running !== undefined && readAt >= (old.runningVersion ?? 0)) {
      // Even a continuous replay can start behind the newly read snapshot.
      if (snapshotFloor && old.version === snapshotFloor && old.turnSeq !== next.turnSeq) Object.assign(next, resetTurn);
      const staleSeq = !swap && typeof next.turnSeq === 'number' && typeof old.turnSeq === 'number' && next.turnSeq < old.turnSeq;
      const detailTurn = detail.running && !staleSeq ? inferredTurn(detail, next.approvals) : undefined;
      if (detailTurn) next.turn = detailTurn;
      setRunning(next, detail.running, readAt);
    }
  }
  putThread(key, next);
}

export function eventVersion() { flushDeltas(); return ++version; }

export function saveReceipt(target: AgentTarget, { thread_id, turn_id, status, turn_seq, node_instance_id: inst }: TurnReceipt, prompt: string, request: string, startedAfter: number) {
  flushDeltas();
  const id = getThreadState(current, threadKey(target, thread_id)).redirect ?? thread_id;
  const key = threadKey(target, id);
  const old = getThreadState(current, key);
  if (inst && old.inst && inst !== old.inst) {
    void refreshThread(target, id, current.epoch, new AbortController().signal).catch(() => {});
    return id;
  }
  const newer = old.version > startedAfter || (old.runningVersion ?? 0) > startedAfter;
  const ord = turn_seq! - old.turnSeq!;
  if (ord < 0 || (ord === 0 || newer) && !(ord > 0) && turn_id && old.turn && turn_id !== old.turn) return id;
  const next = { ...old, ...(newer ? {} : emptyTurn), prompt, request, inst: inst ?? old.inst,
    turn: turn_id ?? (newer ? old.turn : undefined), revision: old.revision + 1 };
  if (!newer || old.running === undefined) setRunning(next, !/^(completed|failed|stopped|cancell?ed|interrupted)$/i.test(status), ++version);
  if (turn_seq !== undefined) {
    next.turnSeq = turn_seq;
    next.detailVersion = ++version;
    if (old.detail) next.detail = { ...old.detail, turn_seq };
  }
  putThread(key, next, target);
  return id;
}

export function dismissApproval(key: string, request: string, epoch: number) {
  if (epoch !== current.epoch) return;
  const next = { ...getThreadState(current, key) };
  resolveApproval(next, request);
  putThread(key, next);
}

export function setInboxPending(inboxCount: number) {
  if (!Number.isSafeInteger(inboxCount) || inboxCount < 0) return false;
  if (inboxCount !== current.inboxCount) update({ inboxCount });
  return true;
}

function resolveApproval(row: LiveThread, request: string) {
  row.approvals = row.approvals.filter(item => item.request_id !== request);
  if (!row.dismissed.includes(request)) row.dismissed = [...row.dismissed.slice(-127), request];
}

export function syncTab() {
  const tab = locationTab();
  update({ tab: current.demo && tab.startsWith('ext/') ? 'topology' : tab });
}
