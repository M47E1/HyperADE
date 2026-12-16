import './cloud.css';

import { memo, useState } from './kit';
import { X, Send } from './icons';
import { Radio, Terminal } from './IconsExtra';
import { useReducedMotion } from './Effects';
import { meshGraph, type GraphEdge, type GraphNode } from './meshGraph';
import { openCommander, type TopologyProps } from './topologyData';
import { ProbeButton } from './UnitCards';

const ambientDots: [number, number][] = [
  [68, 148], [186, 44], [332, 146], [436, 52], [546, 54], [644, 158], [776, 52], [896, 178],
  [84, 358], [236, 392], [348, 374], [614, 376], [888, 358], [482, 42],
];

const edgePath = (e: GraphEdge, p1: GraphNode, p2: GraphNode) => {
  if (!e.arc) return `M ${p1.x} ${p1.y} L ${p2.x} ${p2.y}`;
  const mx = (p1.x + p2.x) / 2;
  const my = (p1.y + p2.y) / 2 + 44;
  return `M ${p1.x} ${p1.y} Q ${mx.toFixed(1)} ${my.toFixed(1)} ${p2.x} ${p2.y}`;
};

export const DesktopCloud = memo(function DesktopCloud({ data, onPair, onSelectHost }: TopologyProps & { onSelectHost?: (id: string) => void }) {
  const [hover, setHover] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const { nodes, edges, by, polar } = meshGraph(data, false);
  const reduced = useReducedMotion(), tsLink = data.tsLink;
  const isLive = (id: string) => by[id]?.live;
  const activeFocus = hover ?? selected;
  const linked = new Set(activeFocus ? [activeFocus] : []);
  if (activeFocus) for (const e of edges) if (e.a === activeFocus || e.b === activeFocus) { linked.add(e.a); linked.add(e.b); }
  const selectedNode = selected ? by[selected] : null;
  const clickNode = (n: GraphNode) => setSelected(prev => prev === n.id ? null : n.id);
  return <section className="desktop-cloud" aria-label="云状点阵拓扑图">
    <div className="cloud-stage" onClick={e => { if ((e.target as Element).closest('[data-cloud-node],.cloud-popover') === null) setSelected(null); }}>
      <svg viewBox="0 0 960 432" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Hyper ADE 多节点点阵星云拓扑">
        <g className="cloud-frame" aria-hidden="true">
          {polar ? <>
            <circle className="cloud-sector-rule" cx="480" cy="212" r="96" fill="none"/>
            <circle className="cloud-sector-rule" cx="480" cy="212" r="188" fill="none"/>
            <text className="cloud-sector-lbl" x="480" y="24" textAnchor="middle">360° POLAR FLEET // {data.online}/{data.nodes.length} ONLINE</text>
          </> : <>
            <line className="cloud-sector-rule" x1="352" y1="24" x2="352" y2="408"/>
            <line className="cloud-sector-rule" x1="608" y1="24" x2="608" y2="408"/>
            <text className="cloud-sector-lbl" x="24" y="416">SECTOR A // {data.local?.name ?? 'LOCAL'}</text>
            <text className="cloud-sector-lbl" x="480" y="28" textAnchor="middle">BACKBONE // {data.singleNode ? 'LOCAL CORE' : 'TAILSCALE'}</text>
            <text className="cloud-sector-lbl" x="936" y="416" textAnchor="end">SECTOR B // {data.remotes[0]?.name ?? 'REMOTE'}</text>
          </>}
        </g>
        <g className="mesh-ambient">
          {ambientDots.map(([x, y], i) => {
            const t = nodes[i % nodes.length];
            return <g key={i}><line x1={x} y1={y} x2={t.x} y2={t.y}/><circle cx={x} cy={y} r="1.8"/></g>;
          })}
        </g>
        <g className="mesh-idle">
          {edges.filter(e => !e.live).map((e, i) => {
            const p1 = by[e.a], p2 = by[e.b], lit = !activeFocus || (e.a === activeFocus || e.b === activeFocus);
            if (!p1 || !p2) return null;
            return e.arc
              ? <path key={i} d={edgePath(e, p1, p2)} fill="none" stroke={e.color} strokeDasharray="5 4" opacity={activeFocus ? (lit ? .85 : .16) : .5}/>
              : <line key={i} x1={p1.x} y1={p1.y} x2={p2.x} y2={p2.y} opacity={activeFocus ? (lit ? .85 : .16) : .56}/>;
          })}
        </g>
        <g className="mesh-live" strokeLinecap="round">
          {edges.filter(e => e.live).map((e, i) => {
            const p1 = by[e.a], p2 = by[e.b], lit = !activeFocus || (e.a === activeFocus || e.b === activeFocus);
            if (!p1 || !p2) return null;
            const d = edgePath(e, p1, p2);
            const dash = e.dashed ? '6 4' : undefined;
            return <g key={e.a + ':' + e.b + ':' + i} opacity={lit ? 1 : .20}>
              <path d={d} fill="none" stroke={e.color} strokeWidth="5.4" opacity=".11"/>
              <path d={d} fill="none" stroke={e.color} strokeWidth="1.9" strokeDasharray={dash} opacity=".82"/>
              {!reduced && i % 2 === 0 && <circle r="2.8" fill={e.color} opacity=".92"><animateMotion {...{ path: d }} dur={(2.3 + (i % 5) * .32).toFixed(2) + 's'} repeatCount="indefinite"/></circle>}
            </g>;
          })}
        </g>
        <g className="mesh-nodes">
          {nodes.map(n => {
            const live = isLive(n.id), sel = activeFocus === n.id, dim = activeFocus && !linked.has(n.id);
            const r = n.host ? 6.6 : n.agent ? 5.4 : n.slot ? 3.8 : live ? 4.8 : 4.0;
            const above = n.y < 88;
            const ly = above ? n.y - 13 : n.y + 19;
            return <g key={n.id} data-cloud-node={n.id} className={'mesh-node cloud-node' + (live ? ' is-live' : '') + (sel ? ' is-sel' : '') + (n.host ? ' is-host' : '') + (n.agent ? ' is-agent' : '') + (n.slot ? ' is-slot' : '') + (n.ephemeral ? ' is-ephemeral' : '')}
              role="button" tabIndex={0} aria-label={n.label + ' · ' + n.sub}
              opacity={dim ? .26 : 1} onPointerEnter={() => setHover(n.id)} onPointerLeave={() => setHover(null)} onClick={() => clickNode(n)}
              onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); clickNode(n); } }}>
              {(live || sel || n.host || n.agent) && <circle className="mesh-halo" cx={n.x} cy={n.y} r={n.host ? 13 : n.agent ? 11 : 9.5} stroke={n.color} strokeDasharray={n.ephemeral ? '3 3' : undefined}/>}
              <circle className="mesh-dot" cx={n.x} cy={n.y} r={r} fill={live ? n.color : 'var(--bg)'} stroke={live || n.agent || n.host ? n.color : 'var(--mesh-node-stroke)'}/>
              <circle className="mesh-hit" cx={n.x} cy={n.y} r="22"/>
              {n.host && <polygon className="hub-plate" points={`${n.x - 54},${ly - 11} ${n.x + 48},${ly - 11} ${n.x + 54},${ly - 5} ${n.x + 54},${ly + 18} ${n.x - 48},${ly + 18} ${n.x - 54},${ly + 12}`}/>}
              <text x={n.x} y={ly} textAnchor="middle">{n.label}</text>
              {n.info && <text className="mesh-info" x={n.x} y={above ? ly - 14 : ly + 13} textAnchor="middle">{n.info}</text>}
            </g>;
          })}
        </g>
      </svg>
      <div className="net-cue">
        <span className="net-label"><i/><strong>{polar ? 'Fleet Mesh' : data.singleNode ? 'Local Core' : 'Tailscale'}</strong> {tsLink}</span>
        <span>{polar ? '点击节点送入板状席位 · 点击代理直达总指挥' : '选择代理节点进行实测或进入总指挥'}</span>
      </div>
      {selectedNode && <div className="cloud-popover" role="region" aria-label="节点详情">
        <div><strong>{selectedNode.label}</strong><span>{selectedNode.sub}</span></div>
        <div className="cloud-pop-act">
          {selectedNode.hostId && onSelectHost && <button type="button" onClick={() => onSelectHost(selectedNode.hostId!)}>送入板状席位</button>}
          {selectedNode.agent && <><ProbeButton target={selectedNode.agent}/><button type="button" onClick={() => openCommander(selectedNode.agent!)}><Terminal size={12}/>总指挥</button></>}
          {selectedNode.slot && <a className="chip" href="#theme">配置扩展</a>}
          {selectedNode.id === 'ts' && <button type="button" disabled={!data.ready || data.demo} onClick={onPair}><Radio size={12}/>配对</button>}
          <button type="button" aria-label="关闭节点详情" onClick={() => setSelected(null)}><X size={13}/></button>
        </div>
      </div>}
    </div>

    <footer className="cloud-dock" aria-label="PATCH BAY 快捷操作">
      <div className="cloud-models">
        <a className="cloud-slot is-slot" href="#theme"><div className="cloud-slot-info"><strong>+ 算力槽位 01</strong><small>MODEL / COMPUTE SLOT</small></div></a>
        <a className="cloud-slot is-slot" href="#theme"><div className="cloud-slot-info"><strong>+ 算力槽位 02</strong><small>MODEL / COMPUTE SLOT</small></div></a>
        <a className="cloud-slot is-slot" href="#theme"><div className="cloud-slot-info"><strong>+ 算力槽位 03</strong><small>MODEL / COMPUTE SLOT</small></div></a>
      </div>
      <div className="cloud-dock-right">
        <button type="button" className="chip" disabled={!data.ready || data.demo} onClick={onPair}><Radio size={12}/>发现与配对</button>
        <a className="chip" href="#commander"><Terminal size={12}/>总指挥</a>
        <a className="chip" href="#drop"><Send size={12}/>文件传输口</a>
      </div>
    </footer>
  </section>;
});
