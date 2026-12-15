import { useSyncExternalStore } from 'preact/compat';
import { errorText, readMesh, readTheme, toggleDemo, watchEvents } from './api';
import type {
  AdapterId, AgentEvent, AgentTarget, Approval, Artifact, MeshAdapter, MeshNode, MeshState, Tab, ThemeConfig,
  ThreadDetail, TurnReceipt,
} from './types';

export const tabs = ['commander', 'drop', 'mesh', 'theme'] as const;
export const adapters = ['codex', 'agy-acp', 'claude-code'] as const;
export const agentLabel: Record<AdapterId, string> = { codex: 'Codex', 'agy-acp': 'Antigravity', 'claude-code': 'Claude Code' };
export const defaultTheme: ThemeConfig = { preset: 'obsidian', sprite_enabled: false, sprite_model: 'codex', sprite_mood: 'idle' };

export interface LiveThread {
  detail?: ThreadDetail;
  seq: number;
  revision: number;
  running?: boolean;
  turn?: string;
  redirect?: string;
  prompt?: string;
  request?: string;
  error?: string;
  messages: { id: string; text: string }[];
  approvals: Approval[];
  dismissed: string[];
  artifacts: Artifact[];
}

const blankThread: LiveThread = { seq: -1, revision: 0, messages: [], approvals: [], dismissed: [], artifacts: [] };
export interface Selection { node: string; adapter: AdapterId | ''; workspace: string; thread: string }
const blankSelection: Selection = { node: '', adapter: '', workspace: '', thread: '' };
type KnownNode = Omit<MeshNode, 'adapters'> & { adapters: MeshAdapter[] };

interface State {
  tab: Tab;
  mesh?: MeshState;
  nodes: KnownNode[];
  connection: 'connecting' | 'live' | 'offline';
  demo: boolean;
  switching: boolean;
  epoch: number;
  writes: number;
  meshError: string;
  modeError: string;
  themeError: string;
  theme: ThemeConfig;
  selection: Selection;
  dropNode: string;
  threads: ReadonlyMap<string, LiveThread>;
}

function locationTab(): Tab {
  return tabs.find(tab => `#${tab}` === location.hash) ?? 'commander';
}

let current: State = {
  tab: locationTab(), nodes: [], connection: 'connecting', demo: false, switching: false,
  epoch: 0, writes: 0, meshError: '', modeError: '', themeError: '', theme: defaultTheme,
  selection: blankSelection, dropNode: '', threads: new Map(),
};
const listeners = new Set<() => void>();
export const subscribeState = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; };
export const getState = () => current;
export function useStore<T>(select: (state: State) => T): T {
  return useSyncExternalStore(subscribeState, () => select(current));
}

function update(patch: Partial<State>) {
  current = { ...current, ...patch };
  listeners.forEach(listener => listener());
}

export const threadKey = (target: AgentTarget, id: string) => JSON.stringify([target.node, target.adapter, id]);
export const getThreadState = (state: State, key: string) => state.threads.get(key) ?? blankThread;
export const selectCommander = (selection: Selection) => update({ selection });
export const selectDrop = (dropNode: string) => update({ dropNode });

function meshNodes(mesh: MeshState): KnownNode[] {
  const rows = mesh.nodes ?? [...(mesh.peers ?? []), ...(mesh.self ? [mesh.self] : [])];
  const nodes = new Map<string, KnownNode>();
  for (const node of rows) {
    const known = (node.adapters ?? []).map(entry => typeof entry === 'string' ? { id: entry } : entry)
      .filter(entry => entry && adapters.includes(entry.id));
    nodes.set(node.id, { ...node, adapters: known });
  }
  return [...nodes.values()];
}

function applyMesh(mesh: MeshState, requestedMode?: boolean) {
  const nodes = meshNodes(mesh);
  const demo = mesh.demo ?? mesh.demo_mode ?? requestedMode ?? current.demo;
  const changed = demo !== current.demo;
  const selection = changed ? blankSelection : current.selection;
  const node = nodes.find(row => row.id === selection.node && row.adapters?.length)
    ?? nodes.find(row => row.online !== false && row.adapters?.length) ?? nodes.find(row => row.adapters?.length);
  const adapter = node?.adapters.find(entry => entry.id === selection.adapter)?.id
    ?? node?.adapters.find(entry => entry.online !== false)?.id ?? node?.adapters[0]?.id ?? '';
  const valid = node?.id === selection.node && adapter === selection.adapter;
  const drop = changed ? '' : current.dropNode;
  const dropNode = nodes.find(row => row.id === drop && row.drop_enabled)?.id
    ?? nodes.find(row => row.online !== false && row.drop_enabled)?.id ?? nodes.find(row => row.drop_enabled)?.id ?? '';
  update({ mesh, nodes, demo, meshError: '', dropNode,
    selection: { node: node?.id ?? '', adapter, workspace: valid ? selection.workspace : '', thread: valid ? selection.thread : '' },
    ...(changed ? { epoch: current.epoch + 1, threads: new Map(), theme: defaultTheme, themeError: '', connection: 'connecting' } : {}),
  });
}

let meshRead = 0;
let themeWrite = 0;
export async function refreshMesh(signal?: AbortSignal) {
  if (current.switching) return;
  const request = ++meshRead;
  try {
    const value = await readMesh(signal);
    if (!signal?.aborted && request === meshRead) applyMesh(value);
  } catch (error) {
    if (!signal?.aborted && request === meshRead) update({ meshError: errorText(error) });
  }
}

export async function refreshTheme(signal?: AbortSignal) {
  const epoch = current.epoch;
  const revision = themeWrite;
  try {
    const theme = await readTheme(signal);
    if (epoch === current.epoch && revision === themeWrite && !signal?.aborted) setTheme(theme);
  } catch (error) {
    if (epoch === current.epoch && revision === themeWrite && !signal?.aborted) update({ themeError: errorText(error) });
  }
}

export function setTheme(theme: Partial<ThemeConfig>) {
  themeWrite++;
  update({ theme: { ...current.theme, ...theme }, themeError: '' });
}

/** A pending write and a requested mode switch cannot run at the same time. */
export function beginWrite(epoch = current.epoch) {
  if (!current.mesh || current.switching || current.epoch !== epoch) throw new Error('当前模式不可写，请刷新后再试。');
  update({ writes: current.writes + 1 });
  return () => update({ writes: Math.max(0, current.writes - 1) });
}

export async function changeDemo() {
  if (!current.mesh || current.switching || current.writes) return;
  const enabled = !current.demo;
  ++meshRead;
  update({ switching: true, modeError: '', connection: 'connecting' });
  try {
    const result = await toggleDemo(enabled);
    const accepted = result?.demo ?? result?.demo_mode ?? result?.enabled ?? enabled;
    applyMesh(await readMesh(), accepted);
    if (current.demo !== enabled) throw new Error('网关未切换到请求的模式。');
  } catch (error) {
    try { applyMesh(await readMesh()); }
    catch { update({ mesh: undefined, nodes: [], epoch: current.epoch + 1, threads: new Map(), theme: defaultTheme, selection: blankSelection, dropNode: '' }); }
    update({ modeError: errorText(error) });
  } finally { update({ switching: false }); }
}

function putThread(key: string, thread: LiveThread) {
  const threads = new Map(current.threads);
  threads.delete(key);
  threads.set(key, thread);
  if (threads.size > 160) {
    const { node, adapter, thread: id } = current.selection;
    const selected = adapter ? threadKey({ node, adapter }, id) : '';
    for (const older of threads.keys()) {
      if (older !== selected) { threads.delete(older); break; }
    }
  }
  update({ threads });
}

const isText = (value: unknown): value is string => typeof value === 'string';
function statusError(payload: AgentEvent['payload']) {
  if (payload.cancelled || ['interrupted', 'cancelled', 'canceled'].includes(String(payload.status))) return '';
  const value = payload.message ?? payload.error ?? payload.code;
  return isText(value) ? value : '代理回报本轮失败。';
}

function applyEvent(event: AgentEvent) {
  if (!event.thread_id || !event.node_id || !adapters.includes(event.adapter_id)) return;
  const target = { node: event.node_id, adapter: event.adapter_id };
  const id = event.thread_id;
  const key = threadKey(target, id);
  const p = event.payload;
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
  const turn = isText(p.turn_id) ? p.turn_id : undefined;
  const next: LiveThread = { ...previous, seq: event.seq };
  switch (event.type) {
    case 'thread.updated':
      if (typeof p.running === 'boolean') next.running = p.running;
      next.revision++;
      break;
    case 'turn.started': {
      const received = (turn && turn === previous.turn) || (p.request_id && p.request_id === previous.request);
      Object.assign(next, { turn, running: true, error: '', prompt: received ? previous.prompt : undefined,
        messages: [], approvals: [], dismissed: [] });
      break;
    }
    case 'turn.delta': {
      if (p.sessionUpdate && p.sessionUpdate !== 'agent_message_chunk') break;
      const delta = p.delta ?? p.text;
      if (!isText(delta) || !delta) break;
      const item = isText(p.itemId) ? p.itemId : 'stream';
      const old = next.messages.find(message => message.id === item);
      const row = { id: item, text: (old?.text ?? '') + delta };
      next.messages = old ? next.messages.map(message => message === old ? row : message) : [...next.messages, row];
      next.running = true;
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
      next.approvals = [];
      next.error = event.type === 'turn.failed' ? statusError(p) : '';
      if (isText(p.text) && p.text && next.messages.length <= 1) next.messages = [{ id: next.messages[0]?.id ?? 'stream', text: p.text }];
      next.revision++;
      break;
  }
  putThread(key, next);
}

let cursorEpoch = -1;
let lastSeq = 0;
export function connectEvents(epoch: number) {
  if (cursorEpoch !== epoch) { lastSeq = 0; cursorEpoch = epoch; }
  return watchEvents(event => {
    if (current.epoch === epoch && !current.switching) {
      lastSeq = event.seq;
      if (event.type !== 'heartbeat') applyEvent(event);
    }
  }, live => {
    if (current.epoch === epoch && !current.switching) update({ connection: live ? 'live' : 'offline' });
  }, lastSeq);
}

export function saveDetail(key: string, detail: ThreadDetail, since: number, epoch: number) {
  if (epoch !== current.epoch) return;
  const old = getThreadState(current, key);
  const fresh = old.seq === since;
  const pending = (detail.pending_approvals ?? []).filter(row => !old.dismissed.includes(row.request_id));
  const approvals = fresh ? pending : old.approvals;
  putThread(key, { ...old, detail, running: fresh ? detail.running ?? old.running : old.running, approvals });
}

export function saveReceipt(target: AgentTarget, receipt: TurnReceipt, prompt: string, request: string, startedAfter: number) {
  const id = getThreadState(current, threadKey(target, receipt.thread_id)).redirect ?? receipt.thread_id;
  const key = threadKey(target, id);
  const old = getThreadState(current, key);
  const newer = old.seq > startedAfter;
  putThread(key, { ...old, prompt, request, turn: receipt.turn_id ?? (newer ? old.turn : undefined), revision: old.revision + 1,
    running: newer ? old.running ?? true : !/^(completed|failed|cancelled|canceled|interrupted)$/i.test(receipt.status),
    ...(newer ? {} : { messages: [], error: '' }),
  });
  return id;
}

export function dismissApproval(key: string, request: string, epoch: number) {
  if (epoch !== current.epoch) return;
  const old = getThreadState(current, key);
  putThread(key, { ...old, approvals: old.approvals.filter(row => row.request_id !== request), dismissed: [...old.dismissed, request] });
}

export function syncTab() { update({ tab: locationTab() }); }
