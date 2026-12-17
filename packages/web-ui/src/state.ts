import { setLocale, t } from './i18n';
import { useSyncExternalStore } from 'preact/compat';
import { controlTurn, errorText, readExtensions, readMesh, readTheme, readThread, recoverSession, toggleDemo, watchEvents } from './api';
import { loadFleetSeats, pickFleetSeat, reconcileFleetSeats, saveFleetSeats, swapFleetSeatsState, togglePinSeatState } from './fleetSeats';
import type { FleetSeatsState } from './fleetSeats';
import { commercial, isAdapterId, tabFromHash } from './types';
import type {
  AdapterId, AgentEvent, AgentTarget, Approval, Artifact, ExtensionEntry, MeshAdapter, MeshNode, MeshState, Message, Tab, ThemeConfig,
  Thread, ThreadDetail, TurnReceipt,
} from './types';

export const defaultTheme: ThemeConfig = { preset: 'dark', sprite_enabled: !commercial, sprite_model: 'codex', sprite_mood: 'idle', locale: 'auto' };

export interface LiveThread {
  detail?: ThreadDetail;
  detailVersion?: number;
  turnSeq?: number;
  version: number;
  revision: number;
  running?: boolean;
  runningVersion?: number;
  turn?: string;
  redirect?: string;
  prompt?: string;
  request?: string;
  error?: string;
  messages: StreamMessage[];
  structured?: Pick<Message, 'blocks' | 'meta'>;
  approvals: Approval[];
  dismissed: string[];
  artifacts: Artifact[];
}

export type StreamMessage = { id: string; text: string; replay?: string };

const blankThread: LiveThread = { version: 0, revision: 0, messages: [], approvals: [], dismissed: [], artifacts: [] };
export interface Selection { node: string; adapter: AdapterId | ''; workspace: string; thread: string }
const blankSelection: Selection = { node: '', adapter: '', workspace: '', thread: '' };
type KnownNode = Omit<MeshNode, 'adapters'> & { adapters: MeshAdapter[] };
type RunningObservation = { running: boolean; readAt: number };

interface State {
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
  meshError: string;
  modeError: string;
  themeError: string;
  theme: ThemeConfig;
  themeLoaded: boolean;
  selection: Selection;
  dropNode: string;
  fleetSeats: FleetSeatsState;
  threads: ReadonlyMap<string, LiveThread>;
  pendingApprovals: number;
  threadLists: ReadonlyMap<string, number>;
  runningLists: ReadonlyMap<string, RunningObservation>;
  recovery: number;
}

function locationTab(): Tab {
  return tabFromHash(location.hash);
}

let current: State = {
  tab: locationTab(), nodes: [], extensions: [], extensionsError: '', extensionsLoading: false, connection: 'connecting', demo: false, switching: false,
  epoch: 0, writes: 0, meshError: '', modeError: '', themeError: '', theme: defaultTheme, themeLoaded: false,
  selection: blankSelection, dropNode: '', fleetSeats: loadFleetSeats(), threads: new Map(), pendingApprovals: 0, threadLists: new Map(), runningLists: new Map(), recovery: 0,
};
const listeners = new Set<() => void>();
export const subscribeState = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; };
export const getState = () => current;
export const nodeIsOnline = (node: Pick<MeshNode, 'online'>) => node.online === true;
export const nodeAvailability = (node: Pick<MeshNode, 'online'>) =>
  node.online === true ? t('state.online') : node.online === false ? t('state.offline') : t('state.unknown');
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
    online: state.nodes.filter(nodeIsOnline).length,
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
  if (patch.theme && current.themeLoaded) {
    void setLocale(current.theme.locale ?? 'auto').catch(() => {});
  }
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
  if (!detail) throw new Error(t('state.loadThreadFirst'));
  return controlTurn(target, id, action, text, detail.turn_seq ?? turnSeq);
}
export const selectCommander = (selection: Selection) => update({ selection });
export const selectDrop = (dropNode: string) => update({ dropNode });
export function focusFleetNode(nodeId: string) {
  const next = pickFleetSeat(current.fleetSeats, nodeId, current.nodes);
  saveFleetSeats(next);
  const source = (current.demo ? current.nodes[0]?.id : current.mesh?.self?.id) ?? current.nodes[0]?.id;
  const patch: Partial<State> = { fleetSeats: next };
  const picked = current.nodes.find(r => r.id === nodeId);
  if (picked && picked.drop_enabled && picked.id !== source) patch.dropNode = picked.id;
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

function applyMesh(mesh: MeshState, requestedMode?: boolean, hubRtt?: number) {
  const demo = mesh.demo ?? mesh.demo_mode ?? requestedMode ?? current.demo;
  const nodes = meshNodes(mesh);
  const changed = demo !== current.demo;
  const selection = changed ? blankSelection : current.selection;
  const node = nodes.find(row => row.id === selection.node && row.adapters?.length)
    ?? nodes.find(row => row.online !== false && row.adapters?.length) ?? nodes.find(row => row.adapters?.length);
  const adapter = node?.adapters.find(entry => entry.id === selection.adapter)?.id
    ?? node?.adapters.find(entry => entry.online !== false)?.id ?? node?.adapters[0]?.id ?? '';
  const valid = node?.id === selection.node && adapter === selection.adapter;
  const drop = changed ? '' : current.dropNode;
  const source = (demo ? nodes[0]?.id : mesh.self?.id) ?? nodes[0]?.id;
  const fleetSeats = reconcileFleetSeats(nodes, source ?? '', changed ? loadFleetSeats() : current.fleetSeats);
  if (nodes.length >= 3) saveFleetSeats(fleetSeats);
  const eligible = nodes.filter(row => row.drop_enabled);
  const remote = eligible.filter(row => row.id !== source);
  const mruRemote = fleetSeats.seats.filter(id => id !== source).map(id => remote.find(r => r.id === id)).find(Boolean);
  const dropNode = (eligible.find(row => row.id === drop) ?? mruRemote ?? remote.find(nodeIsOnline)
    ?? remote.find(row => row.online !== false) ?? remote[0] ?? eligible[0])?.id ?? '';
  const removed = new Set(current.nodes.filter(row => !nodes.some(node => node.id === row.id)).map(row => row.id));
  update({ mesh, nodes, demo, meshError: '', dropNode, fleetSeats, hubRtt,
    ...(removed.size ? { threads: new Map([...current.threads].filter(([key]) => !removed.has(selectionFromKey(key).node))),
      runningLists: new Map([...current.runningLists].filter(([key]) => !removed.has(selectionFromKey(key).node))) } : {}),
    selection: { node: node?.id ?? '', adapter, workspace: valid ? selection.workspace : '', thread: valid ? selection.thread : '' },
    ...(changed ? { epoch: current.epoch + 1, threads: new Map(), threadLists: new Map(), runningLists: new Map(), theme: defaultTheme, themeLoaded: false, themeError: '',
      extensions: [], extensionsError: '', extensionsLoading: false, connection: 'connecting' } : {}),
    ...(demo && current.tab.startsWith('ext/') ? { tab: 'topology' as const } : {}),
  });
}

let meshRead = 0;
// Undefined before initialization; null after a read settles or is deferred by a write.
let themeRead: Promise<ThemeConfig> | null | undefined;
let themeWrite = 0;
let themePending = 0;
let themeQueue: Promise<unknown> = Promise.resolve();
let extensionsRead = 0;
export async function refreshMesh(signal?: AbortSignal): Promise<MeshState | undefined> {
  if (current.switching) return undefined;
  const request = ++meshRead;
  try {
    const start = performance.now();
    const value = await readMesh(signal);
    if (!signal?.aborted && request === meshRead) {
      applyMesh(value, undefined, Math.round(performance.now() - start));
      // The shell starts the initial read; subsequent mesh polls recover it.
      if (themeRead === null && !current.themeLoaded && !themePending) void refreshTheme(signal);
      return value;
    }
  } catch (error) {
    if (!signal?.aborted && request === meshRead) update({ meshError: errorText(error) });
  }
  return undefined;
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
    if (!Array.isArray(extensions)) throw new Error(t('state.invalidExtensions'));
    if (live()) update({ extensions, extensionsError: '' });
  } catch (error) {
    if (live()) update({ extensionsError: errorText(error) });
  } finally {
    if (active()) update({ extensionsLoading: false });
  }
}

export async function refreshTheme(signal?: AbortSignal) {
  if (signal?.aborted) return;
  if (themePending) { themeRead ??= null; return; }
  const epoch = current.epoch;
  const revision = themeWrite;
  const request = themeRead = readTheme(signal);
  const active = () => themeRead === request && epoch === current.epoch && revision === themeWrite && !signal?.aborted;
  try {
    const theme = await request;
    if (active()) setTheme({ ...theme, locale: theme.locale ?? 'auto' }, true);
  } catch (error) {
    if (active()) update({ themeError: errorText(error) });
  } finally {
    if (themeRead === request) themeRead = null;
  }
}

function setTheme(theme: Partial<ThemeConfig>, themeLoaded: boolean) {
  update({ theme: { ...current.theme, ...theme, ...(commercial ? { sprite_enabled: false } : {}) }, themeLoaded, themeError: '' });
}

export async function mutateTheme(epoch: number, operation: () => Promise<Partial<ThemeConfig>>) {
  const end = beginWrite(epoch);
  themePending++;
  themeWrite++;
  const next = themeQueue.then(async () => {
    if (current.epoch !== epoch || current.switching) throw new Error(t('state.contextSwitched'));
    const result = await operation();
    // A full write receipt supplies the portrait setting even before the first read.
    if (current.epoch === epoch && !current.switching) {
      setTheme(result, current.themeLoaded || result.sprite_enabled !== undefined);
    }
  });
  themeQueue = next.catch(() => {});
  try { await next; }
  finally { themePending--; end(); }
}

/** A pending write and a requested mode switch cannot run at the same time. */
export function beginWrite(epoch = current.epoch) {
  if (!current.mesh || current.switching || current.epoch !== epoch) throw new Error(t('state.modeReadOnly'));
  update({ writes: current.writes + 1 });
  return () => update({ writes: Math.max(0, current.writes - 1) });
}

export async function changeDemo() {
  if (!current.mesh || current.switching || current.writes) return;
  const enabled = !current.demo;
  ++meshRead;
  clearDeltas();
  update({ switching: true, modeError: '', connection: 'connecting' });
  try {
    const result = await toggleDemo(enabled);
    applyMesh(await readMesh(), result.enabled);
    if (current.demo !== enabled) throw new Error(t('state.modeSwitchFailed'));
  } catch (error) {
    try { applyMesh(await readMesh()); }
    catch { update({ mesh: undefined, nodes: [], epoch: current.epoch + 1, threads: new Map(), threadLists: new Map(), runningLists: new Map(),
      theme: defaultTheme, themeLoaded: false, extensions: [], extensionsError: '', extensionsLoading: false, hubRtt: undefined, selection: blankSelection, dropNode: '' }); }
    update({ modeError: errorText(error) });
  } finally {
    try { await recoverThreads(AbortSignal.timeout(10_000)); }
    finally { update({ switching: false }); }
  }
}

function putThreads(rows: Iterable<[string, LiveThread]>, listTarget?: AgentTarget) {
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
  if (!listTarget) { update({ threads }); return; }
  const threadLists = new Map(current.threadLists);
  threadLists.set(agentKey(listTarget), getListRevision(current, listTarget) + 1);
  update({ threads, threadLists });
}

const putThread = (key: string, thread: LiveThread, listTarget?: AgentTarget) => putThreads([[key, thread]], listTarget);
let version = 0; // Local ordering survives a reset of the Hub's event sequence.
let snapshotFloor = 0;
type Block = NonNullable<Message['blocks']>[number];
type StreamBatch = { deltas?: Map<string, StreamMessage>; blocks?: Block[] };
const pending = new Map<string, StreamBatch>();
let frame: number | undefined;

function streamBatch(key: string) {
  let batch = pending.get(key);
  if (!batch) pending.set(key, batch = {});
  frame ??= requestAnimationFrame(flushDeltas);
  return batch;
}

function clearDeltas() {
  if (frame !== undefined) cancelAnimationFrame(frame);
  frame = undefined;
  pending.clear();
}

function flushDeltas() {
  if (!pending.size) return;
  const rows: [string, LiveThread][] = [];
  for (const [key, { deltas, blocks }] of pending) {
    const old = getThreadState(current, key);
    const next = { ...old, version: ++version };
    if (deltas) {
      next.messages = old.messages.map(row => {
        const chunk = deltas.get(row.id);
        if (!chunk) return row;
        deltas.delete(row.id);
        return { id: row.id, text: row.text + chunk.text,
          replay: chunk.replay ? (row.replay ?? '') + chunk.replay : row.replay };
      });
      next.messages.push(...deltas.values());
      next.running = true;
      next.runningVersion = version;
    }
    if (blocks) next.structured = { ...old.structured, blocks };
    rows.push([key, next]);
  }
  clearDeltas();
  putThreads(rows);
}

const isText = (value: unknown): value is string => typeof value === 'string';
function statusError(payload: AgentEvent['payload']) {
  if (payload.cancelled || ['interrupted', 'cancelled', 'canceled'].includes(String(payload.status))) return '';
  const value = payload.message ?? payload.error ?? payload.code;
  return isText(value) ? value : t('state.agentTurnFailed');
}

function applyEvent(event: AgentEvent, replay: boolean) {
  if (!event.thread_id || !event.node_id || !isAdapterId(event.adapter_id) || !current.nodes.some(node => node.id === event.node_id)) return;
  const target = { node: event.node_id, adapter: event.adapter_id };
  const id = event.thread_id;
  const key = threadKey(target, id);
  const p: Record<string, unknown> = event.payload;
  const turn = isText(p.turn_id) ? p.turn_id : undefined;
  if (event.type === 'turn.block') {
    const old = getThreadState(current, key);
    const block = p.block as Block | undefined;
    if (!block?.kind || !turn || (old.turn && old.turn !== turn)) return;
    const batch = streamBatch(key);
    const blocks = batch.blocks ??= [...(old.structured?.blocks ?? [])];
    const tail = blocks.at(-1);
    if (block.kind === 'text' && tail?.kind === 'text') {
      blocks[blocks.length - 1] = { kind: 'text', text: tail.text + block.text };
    } else {
      const index = p.op === 'upsert' && block.kind === 'tool_call'
        ? blocks.findIndex(row => row.kind === 'tool_call' && row.call_id === block.call_id) : -1;
      blocks[index < 0 ? blocks.length : index] = block;
    }
    return;
  }
  if (event.type === 'turn.delta') {
    const text = p.delta ?? p.text;
    if ((p.sessionUpdate && p.sessionUpdate !== 'agent_message_chunk') || !isText(text) || !text) return;
    const item = isText(p.itemId) ? p.itemId : 'stream';
    const chunks = streamBatch(key).deltas ??= new Map();
    const chunk = chunks.get(item) ?? { id: item, text: '' };
    const row = getThreadState(current, key);
    if (replay && (row.detailVersion ?? -1) >= snapshotFloor && row.detail?.messages?.length) {
      chunk.replay = (chunk.replay ?? '') + text;
    }
    else chunk.text += text;
    chunks.set(item, chunk);
    return;
  }
  // Metrics/checkpoints merge independently; lifecycle and approval transitions drain the frame.
  if (event.type !== 'turn.metrics' && event.type !== 'turn.checkpoint') flushDeltas();
  let previous = getThreadState(current, key);
  const alias = p.initial_thread_id;
  if (event.type === 'thread.updated' && isText(alias) && alias !== id) {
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
  let refreshList = false;
  switch (event.type) {
    case 'thread.updated':
      if (typeof p.running === 'boolean') {
        next.running = p.running;
        next.runningVersion = next.version;
      }
      if (isText(p.resolved_approval_id)) resolveApproval(next, p.resolved_approval_id);
      next.revision++;
      refreshList = true;
      break;
    case 'turn.started': {
      const received = (turn && turn === previous.turn) || (p.request_id && p.request_id === previous.request);
      Object.assign(next, { turn, running: true, runningVersion: next.version, error: '', prompt: received ? previous.prompt : undefined,
        messages: [], approvals: [], structured: turn === previous.turn ? previous.structured : undefined });
      break;
    }
    case 'turn.metrics':
    case 'turn.checkpoint': {
      if (!turn || (next.turn && next.turn !== turn)) return;
      const content = next.structured = { ...next.structured };
      const { turn_id, seq, kind, meta, ...fields } = p;
      content.meta = { ...content.meta, ...(meta ?? fields) as object };
      if (event.type === 'turn.checkpoint') {
        const checkpoint = p.checkpoint_seq ?? seq;
        if (typeof checkpoint !== 'number' || !Number.isSafeInteger(checkpoint) || checkpoint < 0) return;
        content.meta.checkpoint_seq = checkpoint;
      }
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
    case 'turn.failed':
    case 'turn.completed':
      if (turn && next.turn && turn !== next.turn) break;
      next.running = false;
      next.runningVersion = next.version;
      next.approvals = [];
      next.error = event.type === 'turn.failed' ? statusError(p) : '';
      if (isText(p.text) && p.text && next.messages.length <= 1) next.messages = [{ id: next.messages[0]?.id ?? 'stream', text: p.text }];
      next.revision++;
      refreshList = true;
      break;
  }
  putThread(key, next, refreshList ? target : undefined);
}

async function recoverThreads(signal: AbortSignal) {
  if (signal.aborted) return;
  const epoch = current.epoch;
  const reset = snapshotFloor = ++version;
  const threads = new Map<string, LiveThread>();
  const selected = current.selection;
  const reads = new Set<string>();
  if (selected.adapter && selected.thread) reads.add(threadKey(selected, selected.thread));
  for (const [key, row] of current.threads) {
    if (!row.redirect && (row.running || row.approvals.length)) reads.add(key);
    threads.set(key, { ...row, version: reset, messages: [], structured: undefined, artifacts: [], error: '' });
  }
  update({ threads, runningLists: new Map(), recovery: current.recovery + 1 });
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

export function connectEvents(epoch: number) {
  const active = () => current.epoch === epoch && !current.switching;
  const abort = new AbortController();
  const replayReads = new Map<string, Promise<void>>();
  let disconnects = 0;
  const initialCursor = typeof current.mesh?.event_cursor === 'number'
    && Number.isSafeInteger(current.mesh.event_cursor) && current.mesh.event_cursor >= 0
    ? current.mesh.event_cursor : undefined;
  const close = watchEvents((event, replay) => {
    if (!active()) return;
    if (event.type.startsWith('system.update_')) {
      if (current.mesh?.can_check_update && event.node_id === 'hub' && event.adapter_id === 'system')
        window.dispatchEvent(new CustomEvent(event.type, { detail: event.payload }));
      return;
    }
    if (event.type === 'mesh.peer_paired') {
      const { challenge_id, node_id, name } = event.payload;
      if (!current.demo && event.node_id === 'hub' && event.adapter_id === 'system'
          && typeof challenge_id === 'string' && /^[0-9a-f]{32}$/.test(challenge_id)
          && typeof node_id === 'string' && node_id && typeof name === 'string' && name) {
        for (const listener of pairedListeners) listener({ challenge_id, node_id, name }, event.seq);
      }
      return;
    }
    if (event.type === 'mesh.updated') {
      void refreshMesh(abort.signal);
      return;
    }
    applyEvent(event, replay);
    if (replay && event.type === 'turn.approval_required' && event.thread_id && isAdapterId(event.adapter_id)) {
      const target = { node: event.node_id, adapter: event.adapter_id };
      const key = threadKey(target, event.thread_id);
      const thread = event.thread_id;
      const read = (replayReads.get(key) ?? Promise.resolve()).then(() => refreshThread(target, thread, epoch, abort.signal)).catch(() => {});
      replayReads.set(key, read);
      void read.then(() => { if (replayReads.get(key) === read) replayReads.delete(key); });
    }
  }, live => {
    if (!active()) return;
    if (!live) flushDeltas();
    if (live) disconnects = 0;
    else if (++disconnects === 3) void recoverSession();
    update({ connection: live ? 'live' : 'offline' });
  }, async signal => {
    if (!active()) return undefined;
    const mesh = await refreshMesh(signal);
    if (!mesh) {
      if (active() && !signal.aborted) throw new Error(t('state.meshRefreshFailed'));
      return undefined;
    }
    if (active()) await recoverThreads(signal);
    return mesh.event_cursor;
  }, initialCursor);
  return () => { close(); abort.abort(); clearDeltas(); };
}

export async function refreshThread(target: AgentTarget, id: string, epoch: number, signal: AbortSignal) {
  signal.throwIfAborted();
  const readAt = eventVersion();
  const detail = await readThread(target, id, signal);
  if (!signal.aborted && current.nodes.some(node => node.id === target.node)) saveDetail(threadKey(target, id), detail, readAt, epoch);
}

export function saveDetail(key: string, detail: ThreadDetail, readAt: number, epoch: number) {
  if (epoch !== current.epoch || readAt < snapshotFloor) return;
  flushDeltas();
  const old = getThreadState(current, key);
  if (readAt < (old.detailVersion ?? 0)) return;
  const fresh = old.version <= readAt;
  const pending = (detail.pending_approvals ?? []).filter(row => !old.dismissed.includes(row.request_id));
  const approvals = fresh ? pending : old.approvals;
  const hasRunning = fresh && detail.running !== undefined && readAt >= (old.runningVersion ?? 0);
  putThread(key, { ...old, detail, detailVersion: readAt, turnSeq: detail.turn_seq,
    ...(hasRunning ? { running: detail.running, runningVersion: readAt } : {}), approvals });
}

export function eventVersion() { flushDeltas(); return ++version; }

export function saveReceipt(target: AgentTarget, receipt: TurnReceipt, prompt: string, request: string, startedAfter: number) {
  flushDeltas();
  const id = getThreadState(current, threadKey(target, receipt.thread_id)).redirect ?? receipt.thread_id;
  const key = threadKey(target, id);
  const old = getThreadState(current, key);
  const newer = old.version > startedAfter;
  const running = !/^(completed|failed|cancelled|canceled|interrupted)$/i.test(receipt.status);
  const keepRunning = old.running !== undefined && (newer || (old.runningVersion ?? 0) > startedAfter);
  putThread(key, { ...old, prompt, request, turn: receipt.turn_id ?? (newer ? old.turn : undefined), revision: old.revision + 1,
    ...(keepRunning ? {} : { running, runningVersion: ++version }),
    ...(receipt.turn_seq === undefined ? {} : { turnSeq: receipt.turn_seq, detailVersion: ++version,
      ...(old.detail ? { detail: { ...old.detail, turn_seq: receipt.turn_seq } } : {}) }),
    ...(newer ? {} : { messages: [], structured: undefined, error: '' }),
  }, target);
  return id;
}

export function dismissApproval(key: string, request: string, epoch: number) {
  if (epoch !== current.epoch) return;
  const next = { ...getThreadState(current, key) };
  resolveApproval(next, request);
  putThread(key, next);
}

function resolveApproval(row: LiveThread, request: string) {
  row.approvals = row.approvals.filter(item => item.request_id !== request);
  if (!row.dismissed.includes(request)) row.dismissed = [...row.dismissed.slice(-127), request];
}

export function syncTab() {
  const tab = locationTab();
  update({ tab: current.demo && tab.startsWith('ext/') ? 'topology' : tab });
}
