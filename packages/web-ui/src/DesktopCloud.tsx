import { t } from './i18n';
import './cloud.css';

import { memo, useState } from './kit';
import { X, Send } from './icons';
import { Radio, Terminal } from './IconsExtra';
import { useReducedMotion } from './Effects';
import { meshGraph, type GraphEdge, type GraphNode } from './meshGraph';
import { openCommander, type TopologyProps } from './topologyData';
import { ProbeButton } from './UnitCards';

const edgePath = (e: GraphEdge, p1: GraphNode, p2: GraphNode) => {
  if (!e.arc) return `M ${p1.x} ${p1.y} L ${p2.x} ${p2.y}`;
  const mx = (p1.x + p2.x) / 2;
  const my = (p1.y + p2.y) / 2 + 44;
  return `M ${p1.x} ${p1.y} Q ${mx.toFixed(1)} ${my.toFixed(1)} ${p2.x} ${p2.y}`;
};

// Use viewBox units for both text lines and reserve the node dots before placing labels.
export function cloudLabels(nodes: GraphNode[]) {
  const boxes = nodes.map(({ x, y }) => ({ x, y, w: 9, h: 9 }));
  const width = (s: string) => s.replace(/[^\x00-\x7f]/g, 'xx').length * 3.6 + 4;
  return nodes.map(n => {
    const w = Math.max(width(n.label), n.host ? 56 : 0, n.info ? width(n.info) : 0);
    const h = n.host ? 16 : 10;
    for (let d = h + 10; d < 432; d += 10) {
      for (const dx of [0, -d, d]) {
        const x = Math.max(w, Math.min(960 - w, n.x + dx));
        for (const y of [n.y + d, n.y - d]) {
          if (y < 34 + h || y > 401 - h) continue;
          if (boxes.some(b => Math.abs(x - b.x) < w + b.w && Math.abs(y - b.y) < h + b.h)) continue;
          boxes.push({ x, y, w, h });
          return { x, y: y + (n.host ? -3 : 4) };
        }
      }
    }
  });
}

export const DesktopCloud = memo(function DesktopCloud({ data, onPair, onSelectHost }: TopologyProps & { onSelectHost?: (id: string) => void }) {
  const [hover, setHover] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const { nodes, edges, by, polar } = meshGraph(data, false);
  const labels = cloudLabels(nodes);
  const reduced = useReducedMotion(), tsLink = data.tsLink;
  const activeFocus = hover ?? selected;
  const linked = new Set(activeFocus ? [activeFocus] : []);
  if (activeFocus) for (const e of edges) if (e.a === activeFocus || e.b === activeFocus) { linked.add(e.a); linked.add(e.b); }
  const selectedNode = selected ? by[selected] : null;
  const clickNode = (n: GraphNode) => setSelected(prev => prev === n.id ? null : n.id);
  return <section className="desktop-cloud" aria-label={t('cloudMap')}>
    <div className="cloud-stage" onClick={e => { if ((e.target as Element).closest('[data-cloud-node],.cloud-popover') === null) setSelected(null); }}>
      <svg viewBox="0 0 960 432" preserveAspectRatio="xMidYMid meet" role="img" aria-label={t('cloudTitle')}>
        <g className="cloud-frame" aria-hidden="true">
          {polar ? <>
            <circle className="cloud-sector-rule" cx="480" cy="212" r="96" fill="none"/>
            <circle className="cloud-sector-rule" cx="480" cy="212" r="188" fill="none"/>
            <text className="cloud-sector-lbl" x="480" y="24" textAnchor="middle">{t('polar')} {data.online}/{data.nodes.length} {t('onlineTag')}</text>
          </> : <>
            <line className="cloud-sector-rule" x1="352" y1="24" x2="352" y2="408"/>
            <line className="cloud-sector-rule" x1="608" y1="24" x2="608" y2="408"/>
            <text className="cloud-sector-lbl" x="24" y="416">{t('sectorA')} {data.local?.name ?? t('localTag')}</text>
            <text className="cloud-sector-lbl" x="480" y="28" textAnchor="middle">{t('backbone')} {by.ts.label}</text>
            <text className="cloud-sector-lbl" x="936" y="416" textAnchor="end">{t('sectorB')} {data.remotes[0]?.name ?? t('remoteTag')}</text>
          </>}
        </g>
        <g className="mesh-idle">
          {edges.filter(e => !e.live).map((e, i) => {
            const p1 = by[e.a], p2 = by[e.b], lit = !activeFocus || (e.a === activeFocus || e.b === activeFocus);
            if (!p1 || !p2) return null;
            return <path key={i} d={edgePath(e, p1, p2)} fill="none" opacity={lit ? .8 : 'var(--cloud-dim-edge,.2)'}/>;
          })}
        </g>
        <g className="mesh-live" strokeLinecap="round">
          {edges.filter(e => e.live).map((e, i) => {
            const p1 = by[e.a], p2 = by[e.b], lit = !activeFocus || (e.a === activeFocus || e.b === activeFocus);
            if (!p1 || !p2) return null;
            const d = edgePath(e, p1, p2);
            const dash = e.dashed ? '6 4' : undefined;
            return <g key={e.a + ':' + e.b + ':' + i} opacity={lit ? 1 : 'var(--cloud-dim-edge,.2)'}>
              <path d={d} fill="none" stroke={e.color} strokeWidth="5.4" opacity=".11"/>
              <path d={d} fill="none" stroke={e.color} strokeWidth="1.9" strokeDasharray={dash} opacity=".82"/>
              {!reduced && i % 2 === 0 && <circle r="2.8" fill={e.color} opacity=".92"><animateMotion {...{ path: d }} dur={(2.3 + (i % 5) * .32).toFixed(2) + 's'} repeatCount="indefinite"/></circle>}
            </g>;
          })}
        </g>
        <g className="mesh-nodes">
          {nodes.map((n, i) => {
            const live = n.live, sel = activeFocus === n.id, dim = activeFocus && !linked.has(n.id);
            const r = n.host ? 6.6 : n.agent ? 5.4 : live ? 4.8 : 4.0;
            const label = labels[i];
            return <g key={n.id} data-cloud-node={n.id} className={'mesh-node cloud-node' + (live ? ' is-live' : '') + (sel ? ' is-sel' : '') + (n.host ? ' is-host' : '') + (n.agent ? ' is-agent' : '') + (n.ephemeral ? ' is-ephemeral' : '')}
              role="button" tabIndex={0} aria-label={n.label + ' · ' + n.sub}
              opacity={dim ? 'var(--cloud-dim-node,.4)' : 1} onPointerEnter={() => setHover(n.id)} onPointerLeave={() => setHover(null)} onClick={() => clickNode(n)}
              onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); clickNode(n); } }}>
              {(live || sel || n.host || n.agent) && <circle className="mesh-halo" cx={n.x} cy={n.y} r={n.host ? 13 : n.agent ? 11 : 9.5} stroke={n.color} strokeDasharray={n.ephemeral ? '3 3' : undefined}/>}
              <circle className="mesh-dot" cx={n.x} cy={n.y} r={r} fill={live ? n.color : 'var(--bg)'} stroke={live || n.agent || n.host ? n.color : 'var(--mesh-node-stroke)'}/>
              <circle className="mesh-hit" cx={n.x} cy={n.y} r="22"/>
              {label && <g transform={`translate(${label.x} ${label.y})`} textAnchor="middle">
                {n.host && <polygon className="hub-plate" points="-54,-11 48,-11 54,-5 54,18 -48,18 -54,12"/>}
                <text>{n.label}</text>
                {n.info && <text className="mesh-info" y="13">{n.info}</text>}
              </g>}
            </g>;
          })}
        </g>
      </svg>
      <div className="net-cue">
        <span className="net-label">{data.meshOnline && <i/>}<strong>{polar ? t('fleetMesh') : by.ts.label}</strong> {tsLink}</span>
        <span>{polar ? t('cloudHint') : t('selectAgent')}</span>
      </div>
      {selectedNode && <div className="cloud-popover" role="region" aria-label={t('nodeInfo')}>
        <div><strong>{selectedNode.label}</strong><span>{selectedNode.sub}</span></div>
        <div className="cloud-pop-act">
          {selectedNode.hostId && onSelectHost && <button type="button" onClick={() => onSelectHost(selectedNode.hostId!)}>{t('seatNode')}</button>}
          {selectedNode.agent && <>
            {!data.demo && data.localSetup && <ProbeButton target={selectedNode.agent}/>}
            <button type="button" onClick={() => openCommander(selectedNode.agent!)}><Terminal size={12}/>{t('commander')}</button>
          </>}
          {selectedNode.id === 'ts' && <button type="button" disabled={!data.ready || data.demo} onClick={onPair}><Radio size={12}/>{t('pair')}</button>}
          <button type="button" aria-label={t('closeNode')} onClick={() => setSelected(null)}><X size={13}/></button>
        </div>
      </div>}
    </div>

    <footer className="cloud-dock" aria-label={t('patchActions')}>
      <div className="cloud-dock-right">
        <button type="button" className="chip" disabled={!data.ready || data.demo} onClick={onPair}><Radio size={12}/>{t('discover')}</button>
        <a className="chip" href="#commander"><Terminal size={12}/>{t('commander')}</a>
        <a className="chip" href="#drop"><Send size={12}/>{t('drop')}</a>
      </div>
    </footer>
  </section>;
});
