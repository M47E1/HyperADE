import './mobileFleet.css';

import { useRef, useState } from './kit';
import { Send } from './icons';
import { Cable, Network, Radio, Smartphone, Terminal } from './IconsExtra';
import { Section, useDotMatrixHost } from './Effects';
import { MobileMesh } from './MobileMesh';
import { ExtensionHost, extensionSlots } from './extensions';
import { ExtensionPlaceholder } from './ExtensionPlaceholder';
import { agentDensityMode, formatTtl, isEphemeralNode, transportBadge } from './fleetSeats';
import { nodeIsOnline } from './state';
import { cardId, type TopologyProps } from './topologyData';
import { AgentCard } from './UnitCards';

export function MobileHome({ data, onPair }: TopologyProps) {
  const root = useRef<HTMLDivElement>(null);
  useDotMatrixHost(root);
  const rawRoster = [...(data.local ? [data.local] : []), ...data.remotes];
  const orderedRoster = data.fleetMode
    ? [...rawRoster].sort((a, b) => {
        const aAct = a.adapters.some(ag => data.running(a, ag)) ? 1 : 0;
        const bAct = b.adapters.some(ag => data.running(b, ag)) ? 1 : 0;
        if (aAct !== bAct) return bAct - aAct;
        return Number(nodeIsOnline(b)) - Number(nodeIsOnline(a));
      })
    : rawRoster;
  const [focusedId, setFocusedId] = useState<string>('');
  const visibleRoster = data.fleetMode && focusedId && orderedRoster.some(n => n.id === focusedId)
    ? orderedRoster.filter(n => n.id === focusedId)
    : orderedRoster;
  const localBefore = !data.demo && data.local ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: true, nodeKind: data.local.kind ?? 'host', position: 'before_agents' }) : [];
  const hasPatchExt = !data.demo && extensionSlots(data.extensions, { kind: 'patch_bay_item' }).length > 0;
  const jumpMobileCard = (id: string) => {
    const el = [...document.querySelectorAll<HTMLElement>('.mobile-topology [data-node]')].find(row => row.dataset.node === id);
    el?.scrollIntoView({ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block: 'center' });
  };
  return <div ref={root} className="mobile-topology">
    <MobileMesh data={data} onPair={onPair} onJumpCard={jumpMobileCard}/>
    {data.fleetMode && <div className="mobile-fleet-strip" role="group" aria-label="舰队节点快切">
      <button type="button" className="mobile-fleet-pill" aria-pressed={!focusedId} onClick={() => setFocusedId('')}>
        全部 ({orderedRoster.length})
      </button>
      {orderedRoster.map(node => {
        const cloud = isEphemeralNode(node);
        const online = nodeIsOnline(node);
        const activeN = node.adapters.filter(a => data.running(node, a)).length;
        return <button key={node.id} type="button"
          className={'mobile-fleet-pill' + (cloud ? ' is-cloud' : '')}
          aria-pressed={focusedId === node.id}
          onClick={() => setFocusedId(prev => prev === node.id ? '' : node.id)}>
          <i className={!online ? 'off' : cloud ? 'cloud' : ''}/>
          {node.name}{activeN > 0 ? ` (${activeN})` : cloud ? ' · GPU' : ''}
        </button>;
      })}
    </div>}
    {data.local && (!focusedId || focusedId === data.local.id) && <section className="mobile-section mobile-slots">
      <Section n="01" name="EXTENSION SLOTS" aside="算力 / 扩展槽"/>
      {localBefore.length
        ? <ExtensionHost kind="topology_node_card" nodeId={data.local.id} local nodeKind={data.local.kind ?? 'host'} position="before_agents" extensions={data.extensions}/>
        : <div className="mobile-slot-row">{['01', '02', '03'].map(n => <ExtensionPlaceholder key={n} variant="mini" title={'槽位 ' + n}/>)}</div>}
    </section>}
    {visibleRoster.map((node, i) => {
      const local = node === data.local;
      const kind = node.kind ?? 'host';
      const density = agentDensityMode(node);
      const secNo = String(i + (data.local ? 2 : 1)).padStart(2, '0');
      return <section key={node.id} className="mobile-section">
        <Section n={secNo} name={density === 'compute-only' ? 'CLOUD COMPUTE' : local ? 'LOCAL HARNESS' : 'REMOTE HARNESS'}
          aside={`${node.name} · ${transportBadge(node, local)}`}/>
        <ExtensionHost kind="topology_header_widget" nodeId={node.id} local={local} nodeKind={kind} extensions={data.extensions}/>
        {!local && <ExtensionHost kind="topology_node_card" nodeId={node.id} local={false} nodeKind={kind} position="before_agents" extensions={data.extensions}/>}
        {density === 'compute-only' ? <div className="mobile-compute-card">
          <small>{isEphemeralNode(node) ? 'EPHEMERAL GPU' : 'COMPUTE'} // {node.compute?.gpu_name ?? 'GPU'}</small>
          <strong>{node.compute?.model_id ?? 'OpenAI-Compatible Runtime'}</strong>
          <span>{[node.compute?.vram_total_mb && `VRAM ${Math.round(((node.compute.vram_used_mb ?? 0) / node.compute.vram_total_mb) * 100)}%`,
            node.compute?.tok_s != null && `${node.compute.tok_s.toFixed(1)} tok/s`,
            formatTtl(node.ephemeral?.expires_at)].filter(Boolean).join(' · ') || '受控算力节点'}</span>
        </div> : <>
          {node.adapters.map((agent, j) => <AgentCard key={cardId(node, agent)} node={node} agent={agent} demo={data.demo} code={String(j + 1).padStart(2, '0') + ' / ' + agent.id.toUpperCase()}
            active={data.running(node, agent)} simulated={data.simulated(node, agent)}/>)}
          {!node.adapters.length && <p className="empty-note">节点尚未报告代理。</p>}
        </>}
        <ExtensionHost kind="topology_node_card" nodeId={node.id} local={local} nodeKind={kind} position="after_agents" extensions={data.extensions}/>
      </section>;
    })}
    <section className="mobile-section"><Section n={String(visibleRoster.length + (data.local ? 2 : 1)).padStart(2, '0')} name="PATCH BAY" aside="私网通道"/>
      <div className="mobile-patch" data-node="ts">
        <div className="mobile-patch-head">
          <div className="mobile-patch-title"><Network size={16}/><div><strong>{data.singleNode ? 'LOCAL CORE' : 'Tailscale'}</strong><small>{data.tsLink}</small></div></div>
        </div>
        <div className="mobile-patch-route"><Cable size={13}/><span>MESH RELAY</span><b>{data.online}/{data.nodes.length} 在线</b></div>
        <div className="mobile-patch-grid">
          <button type="button" className="mobile-transit" disabled={!data.ready || data.demo} onClick={onPair}><Radio size={15}/><div><strong>发现与配对</strong><small>DISCOVERY</small></div></button>
          <a className="mobile-transit" href="#commander"><Terminal size={15}/><div><strong>总指挥</strong><small>COMMANDER</small></div></a>
          <a className="mobile-transit" href="#drop"><Send size={15}/><div><strong>文件传输口</strong><small>流式投递</small></div></a>
          {hasPatchExt ? <ExtensionHost kind="patch_bay_item" extensions={data.extensions}/>
            : <ExtensionPlaceholder variant="patch" title="扩展通道槽" sub="EXT SLOT"/>}
        </div>
      </div>
      <section className="ios-node mobile-ios-card" data-node="mobile-ingress">
        <small>NODE C / MOBILE INGRESS</small>
        <div className="ios-heading"><Smartphone size={17} aria-hidden="true"/><h2>移动端入口</h2>
          <span className="ios-status">{data.demo ? 'SIM' : 'NODE MATRIX'}</span></div>
        <p>当前移动视图 · 选择节点查看状态</p>
      </section>
    </section>
  </div>;
}
