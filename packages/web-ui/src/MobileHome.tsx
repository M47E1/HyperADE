import { t, withScope } from './i18n';
import './mobileFleet.css';

import { lazyView, useRef, useState } from './kit';
import { Send } from './icons';
import { Cable, Network, Radio, Smartphone, Terminal } from './IconsExtra';
import { Section, useDotMatrixHost } from './Effects';
import { MobileMesh } from './MobileMesh';
import { hubLabel } from './meshGraph';
import { ExtensionHost, extensionSlots } from './extensions';
import { agentDensityMode, formatTtl, isEphemeralNode, transportBadge } from './fleetSeats';
import { nodeIsOnline, useStore } from './state';
import { availableLocalAgents } from './onboarding';
import { cardId, type TopologyNode, type TopologyProps } from './topologyData';
import { AgentCard } from './UnitCards';

const MobileTriageCard = lazyView(() => withScope('modals', import('./views/MobileTriageCard')).then(m => m.MobileTriageCard));

export function MobileHome({ data, onPair }: TopologyProps) {
  const pending = useStore(s => s.inboxCount || s.pendingApprovals);
  const root = useRef<HTMLDivElement>(null);
  useDotMatrixHost(root);
  const { local: host, extensions, fleetMode } = data;
  const orderedRoster = host ? [host, ...data.remotes] : [];
  const active = (n: TopologyNode) => availableLocalAgents(n).filter(a => data.running(n, a)).length;
  const rank = (n: TopologyNode) => (active(n) ? 2 : 0) + Number(nodeIsOnline(n));
  if (fleetMode) orderedRoster.sort((a, b) => rank(b) - rank(a));
  const [focusedId, setFocusedId] = useState('');
  const focused = fleetMode && orderedRoster.find(n => n.id === focusedId);
  const visibleRoster = focused ? [focused] : orderedRoster;
  const before = { kind: 'topology_node_card', local: true, nodeKind: host?.kind ?? 'host', position: 'before_agents' } as const;
  const showLocalExt = host && !data.demo && (!focused || focused === host) && extensionSlots(extensions, before).length > 0;
  const section = (i: number) => String(i + (showLocalExt ? 2 : 1)).padStart(2, '0');
  return <div ref={root} className="mobile-topology">
    {!data.demo && pending > 0 && <MobileTriageCard localSetup={data.localSetup}/>}
    <MobileMesh data={data} onPair={onPair} visibleRoster={visibleRoster}/>
    {fleetMode && <div className="mobile-fleet-strip" role="group" aria-label={t('quickNodes')}>
      <button type="button" className="mobile-fleet-pill" aria-pressed={!focused} onClick={() => setFocusedId('')}>
        {t('allNodes', { count: orderedRoster.length })}
      </button>
      {orderedRoster.map(node => {
        const cloud = isEphemeralNode(node);
        const online = nodeIsOnline(node);
        const activeN = active(node);
        return <button key={node.id} type="button"
          className={'mobile-fleet-pill' + (cloud ? ' is-cloud' : '')}
          aria-pressed={focused === node}
          onClick={() => setFocusedId(focused === node ? '' : node.id)}>
          <i className={!online ? 'off' : cloud ? 'cloud' : ''}/>
          {node.name}{activeN > 0 ? ` (${activeN})` : cloud ? ' · GPU' : ''}
        </button>;
      })}
    </div>}
    {showLocalExt && <section className="mobile-section mobile-slots">
      <Section n="01" name={t('localCompute')} aside={t('computeExt')}/>
      <ExtensionHost {...before} nodeId={host.id} extensions={extensions}/>
    </section>}
    {visibleRoster.map((node, i) => {
      const local = node === host;
      const slot = { nodeId: node.id, local, nodeKind: node.kind ?? 'host', extensions };
      const computeOnly = agentDensityMode(node) === 'compute-only';
      const agents = availableLocalAgents(node);
      return <section key={node.id} className="mobile-section">
        <Section n={section(i)} name={t(computeOnly ? 'cloudCompute' : local ? 'localHarness' : 'remoteHarness')}
          aside={`${node.name} · ${transportBadge(node, local)}`}/>
        <ExtensionHost kind="topology_header_widget" {...slot}/>
        {!local && <ExtensionHost kind="topology_node_card" position="before_agents" {...slot}/>}
        {computeOnly ? <div className="mobile-compute-card">
          <small>{t(isEphemeralNode(node) ? 'tempGpu' : 'computeTag')} // {node.compute?.gpu_name ?? 'GPU'}</small>
          <strong>{node.compute?.model_id ?? t('runtime')}</strong>
          <span>{[node.compute?.vram_total_mb && `VRAM ${Math.round(((node.compute.vram_used_mb ?? 0) / node.compute.vram_total_mb) * 100)}%`,
            node.compute?.tok_s != null && `${node.compute.tok_s.toFixed(1)} tok/s`,
            formatTtl(node.ephemeral?.expires_at)].filter(Boolean).join(' · ') || t('managedCompute')}</span>
        </div> : agents.length
          ? agents.map((agent, j) => <AgentCard key={cardId(node, agent)} node={node} agent={agent} demo={data.demo} canProbe={data.localSetup}
            code={String(j + 1).padStart(2, '0') + ' / ' + agent.id.toUpperCase()}
            active={data.running(node, agent)} simulated={data.simulated(node, agent)}/>)
          : <p className="empty-note">{t('noAgents')}</p>}
        <ExtensionHost kind="topology_node_card" position="after_agents" {...slot}/>
      </section>;
    })}
    <section className="mobile-section"><Section n={section(visibleRoster.length)} name={t('patchBay')} aside={t('privateLink')}/>
      <div className="mobile-patch" data-node="ts">
        <div className="mobile-patch-head">
          <div className="mobile-patch-title"><Network size={16}/><div><strong>{hubLabel(data)}</strong><small>{data.tsLink}</small></div></div>
        </div>
        <div className="mobile-patch-route"><Cable size={13}/><span>{t('relay')}</span><b>{data.online}/{data.nodes.length} {t('online')}</b></div>
        <div className="mobile-patch-grid">
          <button type="button" className="mobile-transit" disabled={!data.ready || data.demo} onClick={onPair}><Radio size={15}/><div><strong>{t('discover')}</strong><small>{t('discovery')}</small></div></button>
          <a className="mobile-transit" href="#commander"><Terminal size={15}/><div><strong>{t('commander')}</strong><small>{t('commanderTag')}</small></div></a>
          <a className="mobile-transit" href="#drop"><Send size={15}/><div><strong>{t('drop')}</strong><small>{t('deliver')}</small></div></a>
          <ExtensionHost kind="patch_bay_item" extensions={extensions}/>
        </div>
      </div>
      <section className="ios-node mobile-ios-card" data-node="mobile-ingress">
        <small>{t('mobileNode')}</small>
        <div className="ios-heading"><Smartphone size={17} aria-hidden="true"/><h2>{t('mobileAccess')}</h2>
          <span className="ios-status">{data.demo ? 'SIM' : t('matrix')}</span></div>
        <p>{t('mobileHint')}</p>
      </section>
    </section>
  </div>;
}
