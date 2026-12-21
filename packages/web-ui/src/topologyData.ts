import { t } from './i18n';
import { getState, getListRevision, nodeAvailability, nodeIsOnline, observedRunning, selectCommander, threadKey, useStore } from './state';
import { formatTtl, isEphemeralNode, transportBadge } from './fleetSeats';
import { nodeRtt } from './hud';
import type { AgentTarget, MeshAdapter } from './types';

export type TopologyNode = ReturnType<typeof getState>['nodes'][number];
export const cardId = (node: TopologyNode, agent: MeshAdapter) => threadKey({ node: node.id, adapter: agent.id }, '');
export function openCommander(target: AgentTarget) {
  const s = getState().selection;
  if (s.node !== target.node || s.adapter !== target.adapter)
    selectCommander({ ...target, workspace: '', thread: '' });
  location.hash = '#commander';
}
const canRun = (node: TopologyNode, agent: MeshAdapter) => node.online !== false && agent.online !== false;
export function useTopology(compact = false) {
  const state = useStore(s => s);
  const { demo, hubOffline } = state;
  const nodes = hubOffline ? state.nodes.map(n => ({ ...n, online: false, rtt_ms: undefined })) : state.nodes;
  const local = (demo ? undefined : nodes.find(n => n.id === state.mesh?.self?.id)) ?? nodes[0];
  const remotes = nodes.filter(n => n !== local);
  const online = nodes.filter(nodeIsOnline).length;
  const working = new Set<string>();
  const observed = new Set<string>();
  for (const key of new Set([...state.threads.keys(), ...state.runningLists.keys()])) {
    const running = observedRunning(state, key);
    if (running === undefined) continue;
    const [node, adapter] = JSON.parse(key) as [string, string];
    const id = threadKey({ node, adapter }, '');
    observed.add(id);
    const owner = nodes.find(n => n.id === node);
    const engine = owner?.adapters.find(a => a.id === adapter);
    if (running && owner && engine && canRun(owner, engine)) working.add(id);
  }
  const showcased = new Set<string>();
  if (demo && !working.size) {
    const pick = (node: TopologyNode | undefined, ids: readonly string[], limit: number) => {
      if (!node) return;
      let added = 0;
      const ordered = [
        ...ids.map(id => node.adapters.find(a => a.id === id)).filter((a): a is MeshAdapter => Boolean(a)),
        ...node.adapters.filter(a => !ids.includes(a.id)),
      ];
      for (const agent of ordered) {
        if (added >= limit) break;
        if (!canRun(node, agent)) continue;
        const id = cardId(node, agent);
        if (!observed.has(id) && !getListRevision(state, { node: node.id, adapter: agent.id })) {
          showcased.add(id);
          added++;
        }
      }
    };
    const peer = remotes[0];
    if (compact) {
      pick(local, ['codex', 'agy-acp'], 1);
      pick(peer, ['agy-acp', 'claude-code'], 1);
    } else {
      pick(local, ['codex', 'agy-acp'], 2);
      pick(peer, ['agy-acp', 'claude-code'], 2);
    }
  }
  const running = (n: TopologyNode, a: MeshAdapter) => canRun(n, a) && (working.has(cardId(n, a)) || showcased.has(cardId(n, a)));
  const simulated = (n: TopologyNode, a: MeshAdapter) => canRun(n, a) && showcased.has(cardId(n, a));
  const pairedOnline = remotes.filter(nodeIsOnline);
  const singleNode = !demo && nodes.length === 1;
  const fleetMode = nodes.length >= 3;
  const seatLeft = fleetMode ? (nodes.find(n => n.id === state.fleetSeats?.seats[0]) ?? local) : local;
  const seatRight = fleetMode ? (nodes.find(n => n.id === state.fleetSeats?.seats[1] && n.id !== seatLeft?.id) ?? remotes[0]) : remotes[0];
  const pairHasEphemeral = isEphemeralNode(seatLeft) || isEphemeralNode(seatRight);
  const ephemeralPeer = isEphemeralNode(seatRight) ? seatRight : isEphemeralNode(seatLeft) ? seatLeft : undefined;
  const tsLink = hubOffline ? t('offline') : demo ? 'P2P · SIM'
    : singleNode ? t('direct')
    : pairHasEphemeral ? (t('reverse') + (ephemeralPeer?.ephemeral?.expires_at ? ' · ' + formatTtl(ephemeralPeer.ephemeral.expires_at) : ''))
    : pairedOnline.length ? ((transportBadge(seatRight ?? pairedOnline[0], false) === 'LAN' ? 'LAN · ' : 'P2P · ') + nodeRtt((seatRight && nodeIsOnline(seatRight) ? seatRight : pairedOnline.find(n => nodeRtt(n.rtt_ms) !== '—'))?.rtt_ms))
    : remotes.length ? t('noOnline') : t('waitPair');
  return { nodes, local, remotes, online, demo, hubOffline, ready: !hubOffline && Boolean(state.mesh),
    localSetup: !hubOffline && state.mesh?.local_setup === true, extensions: state.extensions,
    icons: state.theme.node_icons, observedCount: working.size, tsLink, running, simulated,
    singleNode, fleetMode, fleetSeats: state.fleetSeats, seatLeft, seatRight, pairHasEphemeral,
    meshOnline: demo ? online > 1 : singleNode ? Boolean(local && nodeIsOnline(local)) : pairedOnline.length > 0 && Boolean(local && nodeIsOnline(local)) };
}
export type TopologyProps = { data: ReturnType<typeof useTopology>; onPair: () => void };
export const availability = (node: TopologyNode) => nodeAvailability(node) + ' · RTT ' + nodeRtt(node.rtt_ms);
