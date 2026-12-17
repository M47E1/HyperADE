import { t } from './i18n';
import './mobileFleet.css';

import { useRef, useState } from './kit';
import { Send } from './icons';
import { Cable, Network, Radio, Smartphone, Terminal } from './IconsExtra';
import { Section, useDotMatrixHost } from './Effects';
import { MobileMesh } from './MobileMesh';
import { ExtensionHost, extensionSlots } from './extensions';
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
  const showLocalExt = localBefore.length > 0 && (!focusedId || focusedId === data.local?.id);
  const hasPatchExt = !data.demo && extensionSlots(data.extensions, { kind: 'patch_bay_item' }).length > 0;
  const jumpMobileCard = (id: string) => {
    const el = [...document.querySelectorAll<HTMLElement>('.mobile-topology [data-node]')].find(row => row.dataset.node === id);
    el?.scrollIntoView({ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block: 'center' });
  };
  return <div ref={root} className="mobile-topology">
    <MobileMesh data={data} onPair={onPair} onJumpCard={jumpMobileCard}/>
    {data.fleetMode && <div className="mobile-fleet-strip" role="group" aria-label={t('mobile.fleetStripAria')}>
      <button type="button" className="mobile-fleet-pill" aria-pressed={!focusedId} onClick={() => setFocusedId('')}>{t('mobile.allNodes', { count: orderedRoster.length })}</button>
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
    {showLocalExt && data.local && <section className="mobile-section mobile-slots">
      <Section n="01" name="LOCAL COMPUTE" aside={t('mobile.computeExtAside')}/>
      <ExtensionHost kind="topology_node_card" nodeId={data.local.id} local nodeKind={data.local.kind ?? 'host'} position="before_agents" extensions={data.extensions}/>
    </section>}
    {visibleRoster.map((node, i) => {
      const local = node === data.local;
      const kind = node.kind ?? 'host';
      const density = agentDensityMode(node);
      const secNo = String(i + (showLocalExt ? 2 : 1)).padStart(2, '0');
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
            formatTtl(node.ephemeral?.expires_at)].filter(Boolean).join(' · ') || t('mobile.managedComputeNode')}</span>
        </div> : <>
          {node.adapters.map((agent, j) => <AgentCard key={cardId(node, agent)} node={node} agent={agent} demo={data.demo} code={String(j + 1).padStart(2, '0') + ' / ' + agent.id.toUpperCase()}
            active={data.running(node, agent)} simulated={data.simulated(node, agent)}/>)}
          {!node.adapters.length && <p className="empty-note">{t('board.noAgents')}</p>}
        </>}
        <ExtensionHost kind="topology_node_card" nodeId={node.id} local={local} nodeKind={kind} position="after_agents" extensions={data.extensions}/>
      </section>;
    })}
    <section className="mobile-section"><Section n={String(visibleRoster.length + (showLocalExt ? 2 : 1)).padStart(2, '0')} name="PATCH BAY" aside={t('mobile.privateTunnel')}/>
      <div className="mobile-patch" data-node="ts">
        <div className="mobile-patch-head">
          <div className="mobile-patch-title"><Network size={16}/><div><strong>{data.singleNode ? 'LOCAL CORE' : 'Tailscale'}</strong><small>{data.tsLink}</small></div></div>
        </div>
        <div className="mobile-patch-route"><Cable size={13}/><span>MESH RELAY</span><b>{data.online}/{data.nodes.length}{t('state.online')}</b></div>
        <div className="mobile-patch-grid">
          <button type="button" className="mobile-transit" disabled={!data.ready || data.demo} onClick={onPair}><Radio size={15}/><div><strong>{t('cloud.discoverAndPair')}</strong><small>DISCOVERY</small></div></button>
          <a className="mobile-transit" href="#commander"><Terminal size={15}/><div><strong>{t('nav.commanderShort')}</strong><small>COMMANDER</small></div></a>
          <a className="mobile-transit" href="#drop"><Send size={15}/><div><strong>{t('nav.drop')}</strong><small>{t('mobile.streamDrop')}</small></div></a>
          {hasPatchExt && <ExtensionHost kind="patch_bay_item" extensions={data.extensions}/>}
        </div>
      </div>
      <section className="ios-node mobile-ios-card" data-node="mobile-ingress">
        <small>NODE C / MOBILE INGRESS</small>
        <div className="ios-heading"><Smartphone size={17} aria-hidden="true"/><h2>{t('mobile.ingressTitle')}</h2>
          <span className="ios-status">{data.demo ? 'SIM' : 'NODE MATRIX'}</span></div>
        <p>{t('mobile.viewHint')}</p>
      </section>
    </section>
  </div>;
}
