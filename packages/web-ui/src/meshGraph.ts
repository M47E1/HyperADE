import { isEphemeralNode, transportBadge } from './fleetSeats';
import { nodeIsOnline } from './state';
import { agentDisplay, spriteFamily, type AgentTarget } from './types';
import { availability, cardId, type TopologyProps } from './topologyData';

export type GraphNode = {
  id: string; x: number; y: number; label: string; sub: string; color: string; live: boolean;
  host?: boolean; hostId?: string; ephemeral?: boolean; slot?: boolean; agent?: AgentTarget; info?: string; cardId?: string;
};
export type GraphEdge = { a: string; b: string; live: boolean; color: string; dashed?: boolean; arc?: boolean };
const compactNames = new Map([['agy-acp', 'Agy'], ['claude-code', 'Claude'], ['codex', 'Codex']]);
const pts = {
  ml: [[306, 38], [246, 70], [46, 88]], mp: [[56, 134], [224, 154], [302, 136], [96, 170]],
  dl: [[108, 280], [246, 308], [336, 266]], dp: [[682, 84], [826, 108], [670, 304], [836, 290]],
} as const;
const SLOT_C = 'var(--mesh-node-stroke)', SLOT_SUB = '未接入 · 点击配置扩展';

export function meshGraph(data: TopologyProps['data'], mobile: boolean) {
  const roster = [...(data.local ? [data.local] : []), ...data.remotes];
  const polar = !mobile && roster.length >= 3;
  const meshLive = data.meshOnline;
  const cx = mobile ? 178 : 480;
  const cy = mobile ? 94 : polar ? 212 : 184;
  const nodes: GraphNode[] = [
    {
      id: 'ts', x: cx, y: cy, label: polar ? 'MESH HUB' : 'Tailscale',
      info: data.tsLink, sub: data.tsLink, color: 'var(--agy-inner)', live: meshLive, host: true,
    },
  ];
  const edges: GraphEdge[] = [];
  const addSlot = (id: string, x: number, y: number, label: string, parent: string) => {
    nodes.push({ id, x, y, label, sub: SLOT_SUB, color: SLOT_C, live: false, slot: true });
    edges.push({ a: parent, b: id, live: false, color: SLOT_C });
  };
  const trim = (title: string, n: number) => [...title].length > n ? [...title].slice(0, n - 1).join('') + '…' : title;

  if (polar) {
    const count = roster.length;
    const rx = 258, ry = 128;
    const hostPos = new Map<string, { x: number; y: number; angle: number }>();
    roster.forEach((node, idx) => {
      const local = node === data.local;
      const cloud = isEphemeralNode(node);
      const angle = -Math.PI + (idx / count) * Math.PI * 2 + (count % 2 === 0 ? Math.PI / count : 0);
      const x = Math.round(cx + Math.cos(angle) * rx);
      const y = Math.round(cy + Math.sin(angle) * ry);
      const id = 'host/' + node.id;
      const linked = nodeIsOnline(node);
      const color = cloud ? '#ffba6b' : local ? 'var(--accent)' : idx % 2 ? '#5cd2ff' : '#34e0b8';
      const tag = transportBadge(node, local);
      const avail = `${tag} · ${availability(node)}`;
      hostPos.set(node.id, { x, y, angle });
      nodes.push({ id, x, y, label: trim(node.name, 16), info: linked ? avail : '待核实', sub: avail, color, live: linked, host: true, hostId: node.id, ephemeral: cloud });
      edges.push({ a: id, b: 'ts', live: linked, color, dashed: cloud });
      const leaves = node.adapters.slice(0, 4);
      const spread = leaves.length > 1 ? Math.min(1.55, 0.48 * (leaves.length - 1)) : 0;
      leaves.forEach((agent, j) => {
        const aAngle = angle + (leaves.length > 1 ? (j / (leaves.length - 1) - 0.5) * spread : 0);
        const radiusBoost = leaves.length >= 3 && j % 2 === 1 ? 1.18 : 1;
        const ax = Math.max(68, Math.min(892, Math.round(x + Math.cos(aAngle) * 124 * radiusBoost)));
        const ay = Math.max(66, Math.min(394, Math.round(y + Math.sin(aAngle) * 84 * radiusBoost)));
        const name = agentDisplay(agent.id, agent.display_name);
        const live = data.running(node, agent);
        const card = cardId(node, agent);
        const agentColor = spriteFamily(agent.id)[1];
        nodes.push({
          id: card, x: ax, y: ay, label: trim(name, 12),
          sub: name + ' · ' + (live ? (data.simulated(node, agent) ? '演示运行' : '已观测运行') : avail),
          color: agentColor, live, agent: { node: node.id, adapter: agent.id }, cardId: card,
        });
        edges.push({ a: id, b: card, live, color: agentColor });
      });
      if (!leaves.length && node.compute) {
        const ax = Math.max(66, Math.min(894, Math.round(x + Math.cos(angle) * 96)));
        const ay = Math.max(36, Math.min(396, Math.round(y + Math.sin(angle) * 56)));
        const cid = 'compute/' + node.id;
        nodes.push({
          id: cid, x: ax, y: ay,
          label: trim(node.compute.gpu_name?.replace(/^NVIDIA\s+/i, '') || 'GPU API', 14),
          sub: node.compute.model_id || 'OpenAI-Compatible', color: '#ffba6b', live: linked, ephemeral: cloud,
        });
        edges.push({ a: id, b: cid, live: linked, color: '#ffba6b', dashed: cloud });
      }
    });
    for (const node of roster) {
      const consumers = node.compute?.bound_consumers ?? [];
      for (const consumerId of consumers) {
        if (hostPos.has(node.id) && hostPos.has(consumerId)) {
          edges.push({ a: 'host/' + consumerId, b: 'host/' + node.id, live: nodeIsOnline(node), color: '#ffba6b', dashed: true, arc: true });
        }
      }
    }
    addSlot('ext-slot-polar', cx, 96, '+ 接入新节点 / 扩展槽', 'ts');
    return { nodes, edges, by: Object.fromEntries(nodes.map(n => [n.id, n])), polar };
  }

  nodes.push(
    { id: 'ingress', x: mobile ? 184 : 480, y: mobile ? 174 : 380, label: mobile ? '移动端' : '移动端入口', sub: 'NODE MATRIX', color: 'var(--accent)', live: false },
    { id: 'drop', x: mobile ? 294 : 552, y: mobile ? 172 : 310, label: mobile ? '传文件' : '文件传输口', sub: 'DROP V2', color: 'var(--agy-inner)', live: meshLive },
  );
  edges.push(
    { a: 'ingress', b: 'ts', live: false, color: 'var(--accent)' },
    { a: 'ts', b: 'drop', live: meshLive, color: 'var(--agy-inner)' },
  );
  if (mobile) {
    addSlot('ext-a', 316, 94, '扩展槽', 'ts');
  } else {
    nodes.push({ id: 'cmd', x: 408, y: 310, label: '总指挥', sub: 'COMMANDER', color: 'var(--codex-inner)', live: meshLive });
    edges.push({ a: 'ts', b: 'cmd', live: meshLive, color: 'var(--codex-inner)' });
    addSlot('ext-tab-1', 434, 96, '扩展频道 01', 'ts');
    addSlot('ext-tab-2', 544, 108, '扩展频道 02', 'ts');
  }
  for (const node of roster) {
    const local = node === data.local, peerIndex = data.remotes.indexOf(node);
    const cloud = isEphemeralNode(node);
    const color = cloud ? '#ffba6b' : local ? 'var(--accent)' : '#99d1ec', linked = nodeIsOnline(node);
    const x = mobile ? (local ? 114 : 138) : (local ? 224 : 734);
    const y = mobile ? (local ? 60 : 128 + peerIndex * 16)
      : (local ? 178 : data.remotes.length > 1 ? 162 + peerIndex * (20 / Math.max(1, data.remotes.length - 1)) : 178);
    const id = 'host/' + node.id;
    const avail = availability(node);
    nodes.push({ id, x, y, label: trim(node.name, mobile ? 11 : 18), info: linked ? avail : '待核实', sub: avail, color, live: linked, host: true, hostId: node.id, ephemeral: cloud });
    edges.push({ a: id, b: 'ts', live: meshLive && linked, color, dashed: cloud });
    const anchors = mobile ? (local ? pts.ml : pts.mp) : (local ? pts.dl : pts.dp);
    for (const [j, agent] of node.adapters.entries()) {
      const name = agentDisplay(agent.id, agent.display_name), live = data.running(node, agent), card = cardId(node, agent);
      const agentColor = spriteFamily(agent.id)[1];
      const base = anchors[j];
      const shiftX = !local && peerIndex > 0 ? (peerIndex % 2 ? -24 : 24) : 0;
      const shiftY = !local && peerIndex > 0 ? peerIndex * (mobile ? 10 : 18) : 0;
      const rawX = (base ? base[0] : x + (j - 1) * (mobile ? 46 : 74)) + shiftX;
      const rawY = (base ? base[1] : y + (mobile ? 26 : 86)) + shiftY;
      const ax = Math.max(mobile ? 30 : 54, Math.min(mobile ? 330 : 906, rawX));
      const ay = Math.max(mobile ? 22 : 34, Math.min(mobile ? 174 : 386, rawY));
      nodes.push({
        id: card, x: ax, y: ay,
        label: (mobile ? compactNames.get(agent.id) : undefined) ?? trim(name, mobile ? 10 : 14),
        sub: name + ' · ' + (live ? (data.simulated(node, agent) ? '演示运行' : '已观测运行') : avail),
        color: agentColor, live, agent: { node: node.id, adapter: agent.id }, cardId: card,
      });
      edges.push({ a: id, b: card, live, color: agentColor });
      if (live) edges.push({ a: card, b: 'ts', live: true, color: agentColor });
    }
    if (local) {
      for (const [sid, sx, sy, slabel] of (mobile
        ? [['slot-1', 54, 26, '槽位 01'], ['slot-2', 144, 20, '槽位 02'], ['slot-3', 232, 24, '槽位 03']]
        : [['slot-1', 132, 78, '算力槽位 01'], ['slot-2', 246, 58, '算力槽位 02'], ['slot-3', 338, 82, '算力槽位 03'], ['ext-dev-a', 166, 376, '外设 / 遥测槽']]) as [string, number, number, string][]) {
        addSlot(sid, sx, sy, slabel, id);
      }
      edges.push({ a: 'slot-1', b: 'ts', live: false, color: SLOT_C });
    } else if (peerIndex === 0) {
      if (node.adapters.length < 4) addSlot('ext-b', mobile ? 96 : 836, mobile ? 170 : 290, mobile ? '远端槽' : '远端引擎槽', id);
      if (!mobile) addSlot('ext-dev-b', 770, 376, '远端外设槽', id);
    }
  }
  return { nodes, edges, by: Object.fromEntries(nodes.map(n => [n.id, n])), polar };
}
