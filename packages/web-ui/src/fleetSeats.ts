import { t } from './i18n';
import { countAvailableAgents } from './onboarding';
import type { MeshAdapter, MeshNode } from './types';

export type FleetNodeLike = Pick<MeshNode, 'id' | 'name' | 'kind' | 'transport' | 'capabilities' | 'online' | 'rtt_ms' | 'compute' | 'ephemeral' | 'drop_enabled'> & {
  adapters: MeshAdapter[];
};

export interface FleetSeatsState {
  seats: [string, string];
  mru: string[];
  pinned: { left?: boolean; right?: boolean };
}

export type DensityMode = 'compute-only' | 'minimal' | 'standard' | 'heavy';

const STORAGE_KEY = 'hyperade-fleet-seats';

export function loadFleetSeats(): FleetSeatsState {
  try {
    const raw = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? 'null');
    if (raw && Array.isArray(raw.seats) && raw.seats.length === 2 &&
        typeof raw.seats[0] === 'string' && typeof raw.seats[1] === 'string') {
      const mru = Array.isArray(raw.mru) ? raw.mru.filter((x: unknown): x is string => typeof x === 'string') : [];
      const pinned = raw.pinned && typeof raw.pinned === 'object'
        ? { left: Boolean(raw.pinned.left), right: Boolean(raw.pinned.right) } : {};
      return { seats: [raw.seats[0], raw.seats[1]], mru, pinned };
    }
  } catch { /* Storage can be unavailable. */ }
  return { seats: ['', ''], mru: [], pinned: {} };
}

export function saveFleetSeats(state: FleetSeatsState) {
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(state)); }
  catch { /* Storage can be unavailable. */ }
}

const pickFallback = (nodes: readonly FleetNodeLike[], exclude: Set<string>) =>
  nodes.find(n => !exclude.has(n.id) && n.online === true)?.id
  ?? nodes.find(n => !exclude.has(n.id) && n.online !== false)?.id
  ?? nodes.find(n => !exclude.has(n.id))?.id ?? '';

export function reconcileFleetSeats(
  nodes: readonly FleetNodeLike[],
  localId: string,
  prev: FleetSeatsState,
): FleetSeatsState {
  const ids = new Set(nodes.map(n => n.id));
  const mru = prev.mru.filter(id => ids.has(id));
  if (nodes.length <= 2) {
    const left = (ids.has(localId) ? localId : nodes[0]?.id) ?? '';
    const right = nodes.find(n => n.id !== left)?.id ?? '';
    const nextMru = [left, right, ...mru].filter((id, i, arr) => id && arr.indexOf(id) === i);
    return { seats: [left, right], mru: nextMru, pinned: {} };
  }
  let left = ids.has(prev.seats[0]) ? prev.seats[0] : '';
  let right = ids.has(prev.seats[1]) && prev.seats[1] !== left ? prev.seats[1] : '';
  const pinned = { left: Boolean(prev.pinned.left && left), right: Boolean(prev.pinned.right && right) };
  if (!left) {
    left = ids.has(localId) && localId !== right ? localId : pickFallback(nodes, new Set([right]));
    pinned.left = false;
  }
  if (!right) {
    const preferred = mru.find(id => id !== left);
    right = preferred || pickFallback(nodes, new Set([left]));
    pinned.right = false;
  }
  const nextMru = [...mru, left, right].filter((id, i, arr) => id && arr.indexOf(id) === i);
  return { seats: [left, right], mru: nextMru, pinned };
}

export function pickFleetSeat(
  state: FleetSeatsState,
  nodeId: string,
  nodes: readonly FleetNodeLike[],
): FleetSeatsState {
  if (!nodes.some(n => n.id === nodeId)) return state;
  const [left, right] = state.seats;
  const nextMru = [nodeId, ...state.mru.filter(id => id !== nodeId)];
  if (nodeId === left || nodeId === right) {
    return { ...state, mru: nextMru };
  }
  const pinL = Boolean(state.pinned.left);
  const pinR = Boolean(state.pinned.right);
  let replaceLeft: boolean;
  if (pinL && !pinR) replaceLeft = false;
  else if (pinR && !pinL) replaceLeft = true;
  else {
    const idxL = state.mru.indexOf(left);
    const idxR = state.mru.indexOf(right);
    const ageL = idxL < 0 ? Number.POSITIVE_INFINITY : idxL;
    const ageR = idxR < 0 ? Number.POSITIVE_INFINITY : idxR;
    replaceLeft = ageL > ageR;
  }
  const seats: [string, string] = replaceLeft ? [nodeId, right] : [left, nodeId];
  return { seats, mru: nextMru, pinned: { ...state.pinned } };
}

export function swapFleetSeatsState(state: FleetSeatsState): FleetSeatsState {
  const [left, right] = state.seats;
  if (!left || !right) return state;
  return {
    seats: [right, left],
    mru: state.mru,
    pinned: { left: Boolean(state.pinned.right), right: Boolean(state.pinned.left) },
  };
}

export function togglePinSeatState(state: FleetSeatsState, side: 'left' | 'right'): FleetSeatsState {
  return { ...state, pinned: { ...state.pinned, [side]: !state.pinned[side] } };
}

export function isEphemeralNode(node?: Pick<FleetNodeLike, 'kind' | 'transport' | 'ephemeral'>): boolean {
  return Boolean(node && (node.kind === 'ephemeral' || node.transport === 'reverse_tunnel' || node.ephemeral));
}

export function transportBadge(node: Pick<FleetNodeLike, 'kind' | 'transport' | 'ephemeral'>, isLocal: boolean): 'LOCAL' | 'LAN' | 'TS' | 'COLAB' | 'SSH' {
  if (isEphemeralNode(node)) return 'COLAB';
  if (node.transport === 'loopback' || (!node.transport && isLocal)) return 'LOCAL';
  if (node.transport === 'lan') return 'LAN';
  if (node.transport === 'ssh') return 'SSH';
  return 'TS';
}

export function formatTtl(expiresAt?: string, nowMs = Date.now()): string {
  if (!expiresAt) return '';
  const diffS = Math.floor((Date.parse(expiresAt) - nowMs) / 1000);
  if (!Number.isFinite(diffS)) return '';
  if (diffS <= 0) return t('expired');
  const h = Math.floor(diffS / 3600);
  const m = Math.floor((diffS % 3600) / 60);
  if (h > 0) return t('hoursLeft', { h, m: String(m).padStart(2, '0') });
  return m > 0 ? t('minutesLeft', { m }) : t('underMinute');
}

export function agentDensityMode(node: Pick<FleetNodeLike, 'adapters' | 'capabilities' | 'compute' | 'kind' | 'transport' | 'ephemeral'>): DensityMode {
  const count = countAvailableAgents(node);
  if (count === 0 && (node.capabilities?.compute || Boolean(node.compute) || isEphemeralNode(node) || node.kind === 'endpoint')) {
    return 'compute-only';
  }
  if (count >= 5) return 'heavy';
  if (count >= 1 && count <= 2) return 'minimal';
  return 'standard';
}

export function fleetNodeSummary(node: FleetNodeLike): string {
  const c = node.compute;
  const count = countAvailableAgents(node);
  const agents = t('agentTotal', { count });
  if (count === 0 && c) {
    if (c.vram_total_mb) return `${agents} · ${Math.round(c.vram_total_mb / 1024)}G GPU`;
    if (c.gpu_name) return `${agents} · ${c.gpu_name}`;
  }
  const vram = c?.vram_total_mb && c.vram_used_mb != null
    ? ` · ${Math.round((c.vram_used_mb / c.vram_total_mb) * 100)}% VRAM` : '';
  return agents + vram;
}
