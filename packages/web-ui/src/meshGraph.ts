
import { nodeIsOnline } from './state';
import { agentDisplay, spriteFamily, type AgentTarget } from './types';
import { availability, cardId, type TopologyProps } from './topologyData';

type GraphNode = { id: string; x: number; y: number; label: string; sub: string; color: string; live: boolean;
  host?: boolean; agent?: AgentTarget; info?: string; cardId?: string };
type Edge = { a: string; b: string; live: boolean; color: string };
const compactNames = new Map([['agy-acp','Agy'], ['claude-code','Claude'], ['codex','Codex']]);
export function meshGraph(data: TopologyProps['data'], mobile: boolean) {
  const nodes: GraphNode[] = [
    { id: 'ts', x: mobile ? 180 : 480, y: mobile ? 92 : 202, label: 'Tailscale',
      sub: data.tsLink, color: 'var(--agy-inner)', live: data.meshOnline },
    { id: 'ingress', x: mobile ? 180 : 480, y: mobile ? 38 : 92, label: '移动端入口',
      sub: 'NODE MATRIX', color: 'var(--second)', live: false },
  ];
  const edges: Edge[] = [{ a: 'ingress', b: 'ts', live: false, color: 'var(--second)' }];
  const trim = (title: string, n: number) => [...title].length > n ? [...title].slice(0,n-1).join('') + '…' : title;
  const roster = [...(data.local ? [data.local] : []), ...data.remotes];
  for (const node of roster) {
    const local = node === data.local;
    const peerIndex = data.remotes.indexOf(node);
    const color = local ? 'var(--accent)' : '#99d1ec';
    const linked = nodeIsOnline(node);
    const x = mobile ? (local ? 72 : 284) : (local ? 173 : 786);
    const band = mobile ? 134 : 276;
    const row = local ? 0 : peerIndex;
    const bands = local ? 1 : Math.max(1, data.remotes.length);
    const step = band / bands;
    const rowTop = (mobile ? 25 : 104) + step * row;
    const y = rowTop + (mobile ? 0 : Math.min(68, step * .44));
    const id = 'host/' + node.id;
    nodes.push({ id, x, y, label: trim(node.name, mobile ? 11 : 18), sub: availability(node), color, live: linked, host: true });
    edges.push({ a: id, b: 'ts', live: data.meshOnline && linked, color });
    const columns = mobile ? 2 : 3;
    const rows = Math.max(1, Math.ceil(node.adapters.length / columns));
    for (const [j, agent] of node.adapters.entries()) {
      const name = agentDisplay(agent.id, agent.display_name);
      const live = data.running(node, agent);
      const card = cardId(node, agent);
      const dot = j % columns - (Math.min(columns,node.adapters.length - Math.floor(j/columns)*columns)-1)/2;
      const agentColor = spriteFamily(agent.id)[1];
      nodes.push({ id: card, x: x + dot * (mobile ? 59 : 95),
        y: y + (mobile ? step : rowTop + step - y) * (Math.floor(j/columns)+1) / (rows+1),
        label: (mobile ? compactNames.get(agent.id) : undefined) ?? trim(name, mobile ? 10 : 14),
        sub: name + ' · ' + (live ? (data.simulated(node,agent) ? '演示运行' : '已观测运行') : availability(node)),
        color: agentColor, live, agent: { node: node.id, adapter: agent.id }, cardId: card });
      edges.push({ a: id, b: card, live, color: agentColor });
      if (live) edges.push({ a: card, b: 'ts', live, color: agentColor });
    }
  }
  const by = Object.fromEntries(nodes.map(n => [n.id,n]));
  return { nodes, edges, by };
}
