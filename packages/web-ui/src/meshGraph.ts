import { nodeIsOnline } from './state';
import { agentDisplay, spriteFamily, type AgentTarget } from './types';
import { availability, cardId, type TopologyProps } from './topologyData';

type GraphNode = { id: string; x: number; y: number; label: string; sub: string; color: string; live: boolean;
  host?: boolean; slot?: boolean; agent?: AgentTarget; info?: string; cardId?: string };
type Edge = { a: string; b: string; live: boolean; color: string };
const compactNames = new Map([['agy-acp','Agy'], ['claude-code','Claude'], ['codex','Codex']]);
const pts = { ml: [[312,34],[246,62],[42,82]], mp: [[54,124],[228,146],[94,152],[306,124]],
  dl: [[106,276],[234,304],[326,266]], dp: [[676,82],[826,108],[666,304],[838,286]] } as const;
const SLOT_C = 'var(--mesh-node-stroke)', SLOT_SUB = '未接入 · 点击配置扩展';

export function meshGraph(data: TopologyProps['data'], mobile: boolean) {
  const meshLive = data.meshOnline;
  const nodes: GraphNode[] = [
    { id: 'ts', x: mobile ? 178 : 480, y: mobile ? 86 : 204, label: 'Tailscale',
      sub: data.tsLink, color: 'var(--agy-inner)', live: meshLive },
    { id: 'ingress', x: mobile ? 180 : 480, y: mobile ? 154 : 380, label: mobile ? '移动端' : '移动端入口',
      sub: 'NODE MATRIX', color: 'var(--second)', live: false },
    { id: 'drop', x: mobile ? 292 : 552, y: mobile ? 154 : 310, label: mobile ? '传文件' : '文件传输口',
      sub: 'DROP V2', color: 'var(--agy-inner)', live: meshLive },
  ];
  const edges: Edge[] = [
    { a: 'ingress', b: 'ts', live: false, color: 'var(--second)' },
    { a: 'ts', b: 'drop', live: meshLive, color: 'var(--agy-inner)' },
  ];
  const addSlot = (id: string, x: number, y: number, label: string, parent: string) => {
    nodes.push({ id, x, y, label, sub: SLOT_SUB, color: SLOT_C, live: false, slot: true });
    edges.push({ a: parent, b: id, live: false, color: SLOT_C });
  };
  if (mobile) {
    addSlot('ext-a', 316, 86, '扩展槽', 'ts');
  } else {
    nodes.push({ id: 'cmd', x: 408, y: 310, label: '总指挥', sub: 'COMMANDER', color: 'var(--codex-inner)', live: meshLive });
    edges.push({ a: 'ts', b: 'cmd', live: meshLive, color: 'var(--codex-inner)' });
    addSlot('ext-tab-1', 434, 96, '扩展频道 01', 'ts');
    addSlot('ext-tab-2', 544, 108, '扩展频道 02', 'ts');
  }
  const trim = (title: string, n: number) => [...title].length > n ? [...title].slice(0,n-1).join('') + '…' : title;
  const roster = [...(data.local ? [data.local] : []), ...data.remotes];
  for (const node of roster) {
    const local = node === data.local, peerIndex = data.remotes.indexOf(node);
    const color = local ? 'var(--accent)' : '#99d1ec', linked = nodeIsOnline(node);
    const x = mobile ? (local ? 112 : 136) : (local ? 224 : 734);
    const y = mobile ? (local ? 54 : 118 + peerIndex * 18)
      : (local ? 178 : data.remotes.length > 1 ? 162 + peerIndex * (20 / Math.max(1, data.remotes.length - 1)) : 178);
    const id = 'host/' + node.id;
    nodes.push({ id, x, y, label: trim(node.name, mobile ? 11 : 18), sub: availability(node), color, live: linked, host: true });
    edges.push({ a: id, b: 'ts', live: meshLive && linked, color });
    const anchors = mobile ? (local ? pts.ml : pts.mp) : (local ? pts.dl : pts.dp);
    for (const [j, agent] of node.adapters.entries()) {
      const name = agentDisplay(agent.id, agent.display_name), live = data.running(node, agent), card = cardId(node, agent);
      const agentColor = spriteFamily(agent.id)[1], demoWire = data.demo && linked && local && agent.id === 'codex';
      const base = anchors[j];
      const shiftX = !local && peerIndex > 0 ? (peerIndex % 2 ? -24 : 24) : 0;
      const shiftY = !local && peerIndex > 0 ? peerIndex * (mobile ? 10 : 18) : 0;
      const rawX = (base ? base[0] : x + (j - 1) * (mobile ? 46 : 74)) + shiftX;
      const rawY = (base ? base[1] : y + (mobile ? 26 : 86)) + shiftY;
      const ax = Math.max(mobile ? 28 : 54, Math.min(mobile ? 332 : 906, rawX));
      const ay = Math.max(mobile ? 18 : 34, Math.min(mobile ? 158 : 386, rawY));
      nodes.push({ id: card, x: ax, y: ay,
        label: (mobile ? compactNames.get(agent.id) : undefined) ?? trim(name, mobile ? 10 : 14),
        sub: name + ' · ' + (live ? (data.simulated(node,agent) ? '演示运行' : '已观测运行') : availability(node)),
        color: agentColor, live, agent: { node: node.id, adapter: agent.id }, cardId: card });
      edges.push({ a: id, b: card, live: live || demoWire, color: agentColor });
      if (live || demoWire) edges.push({ a: card, b: 'ts', live: true, color: agentColor });
    }
    if (local) {
      for (const [sid, sx, sy, slabel] of (mobile
        ? [['slot-1',52,24,'槽位 01'],['slot-2',142,18,'槽位 02'],['slot-3',232,20,'槽位 03']]
        : [['slot-1',132,78,'算力槽位 01'],['slot-2',246,58,'算力槽位 02'],['slot-3',338,82,'算力槽位 03'],['ext-dev-a',166,376,'外设 / 遥测槽']]) as [string,number,number,string][]) {
        addSlot(sid, sx, sy, slabel, id);
      }
      edges.push({ a: 'slot-1', b: 'ts', live: false, color: SLOT_C });
    } else if (peerIndex === 0) {
      if (node.adapters.length < 4) addSlot('ext-b', mobile ? 306 : 838, mobile ? 124 : 286, mobile ? '远端槽' : '远端引擎槽', id);
      if (!mobile) addSlot('ext-dev-b', 770, 376, '远端外设槽', id);
    }
  }
  return { nodes, edges, by: Object.fromEntries(nodes.map(n => [n.id,n])) };
}
