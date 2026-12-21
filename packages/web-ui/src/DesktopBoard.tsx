import { t } from './i18n';
import './board.css';

import { useEffect, useRef, useState, type ReactNode } from './kit';
import { Send, ShieldCheck } from './icons';
import { ArrowLeftRight, ArrowUpRight, Cable, ChevronDown, Cloud, Cpu, Monitor, Plus, Radio, Route, Smartphone, Terminal } from './IconsExtra';
import { OrbitRipple, Section, Topology, useThemeTone } from './Effects';
import { ExtensionHost, extensionSlots, getExtLinks, subscribeExtLinks } from './extensions';
import { agentDensityMode, fleetNodeSummary, formatTtl, isEphemeralNode, transportBadge } from './fleetSeats';
import { focusFleetNode, mobileIngress, mobileSnapshot, nodeIsOnline, pinFleetSeat, swapFleetSeats, useStore } from './state';
import { availableLocalAgents, countAvailableAgents } from './onboarding';
import { availability, cardId, type TopologyNode, type TopologyProps } from './topologyData';
import { AgentCard, MicroAgentCard } from './UnitCards';
import { spriteFamily } from './types';
import { themeAsset } from './uiCore';

const nodeLabel = (node: TopologyNode, local: boolean) => !local && node.name.trim().toLowerCase() === 'local node'
  ? node.name + ' · ' + (node.tailscale_ip || node.id) : node.name;
function HardwareTag({ node }: { node: TopologyNode }) {
  const ttl = formatTtl(node.ephemeral?.expires_at);
  return <div class="device-telemetry">
    <span class="hw-tag"><i class={'hw-dot' + (nodeIsOnline(node) ? '' : ' idle')}/>{node.online === false ? t('offline') : ttl || availability(node)}</span>
  </div>;
}

function Device({ node, local, icon, widget, label, children }: {
  node: TopologyNode; local: boolean; icon?: string; widget?: ReactNode; label?: string; children?: ReactNode;
}) {
  const cloud = isEphemeralNode(node);
  const Glyph = cloud ? Cloud : local ? Cpu : Monitor;
  const src = themeAsset(icon ?? node.icon);
  const [failed, setFailed] = useState('');
  const tag = label ?? (cloud ? t('ephemeral') : local ? t('computeHost') : t('fieldNode'));
  return <header class="device">
    <span class={'device-icon' + (cloud ? ' is-cloud' : '')}>
      {src && failed !== src ? <img src={src} alt="" onError={() => setFailed(src)}/> : <Glyph size={24}/>}
    </span>
    <div class="device-name"><small>{tag}</small><h2>{nodeLabel(node, local)}</h2>{children}</div>
    {widget ?? <HardwareTag node={node}/>}
  </header>;
}

function ComputeStage({ node, nodes, onColab, onCompute }: {
  node: TopologyNode; nodes: readonly TopologyNode[]; onColab: () => void; onCompute?: (id: string) => void;
}) {
  const c = node.compute;
  const proxyReady = node.online !== false && c?.openai_proxy_ready;
  const used = c?.vram_used_mb ?? 0;
  const total = c?.vram_total_mb ?? 0;
  const pct = total > 0 ? Math.min(100, Math.round((used / total) * 100)) : 0;
  const ttl = formatTtl(node.ephemeral?.expires_at);
  const consumers = (c?.bound_consumers ?? []).map(id => nodes.find(n => n.id === id)?.name ?? id);
  return <>
    <article class="compute-stage" data-node={'compute/' + node.id}>
      <div class="compute-head">
        <div>
          <small>{isEphemeralNode(node) ? t('tunnelTag') : t('endpointTag')} // {c?.gpu_name ?? t('gpuRuntime')}</small>
          <strong>{c?.model_id ?? t('runtime')}</strong>
        </div>
        {ttl && <span class="compute-ttl">{ttl}</span>}
      </div>
      {total > 0 && <div class="compute-bar" aria-label={t('vram', { pct })}><i style={{ width: pct + '%' }}/></div>}
      <div class="compute-meta">
        {total > 0 && <span>VRAM {(used / 1024).toFixed(1)} / {(total / 1024).toFixed(0)} GiB ({pct}%)</span>}
        {c?.tok_s != null && <span>{c.tok_s.toFixed(1)} tok/s</span>}
        <span>{node.online === false ? t('offline') : proxyReady ? t('proxyReady') : t('telemetryOnly')}</span>
      </div>
    </article>
    <div class="compute-sub">
      <div>
        <small>{t('consumers')}</small>
        <strong>{consumers.length ? t('serving', { names: consumers.join(' · ') }) : t('noConsumers')}</strong>
        <p>{proxyReady ? t('proxyHint') : t('proxyWait')}</p>
      </div>
      {node.kind === 'ephemeral' && node.capabilities?.compute && <button type="button" class="compute-pill"
        onClick={() => onCompute?.(node.id)}>{t('bind')}</button>}
    </div>
    <Section n="02" name={t('keepalive')} aside={t('lifetime')}/>
    <button type="button" class="peer-pair" onClick={onColab}>
      <Cloud size={16}/>{node.ephemeral?.auto_archive ? t('expiryHint') : t('manageCloud')}<ArrowUpRight size={14}/>
    </button>
  </>;
}

export function DesktopBoard({ data, onPair, onQr, onColab, onCompute, onManage, pairOpen, qrOpen }: TopologyProps & {
  onManage?: (id: string) => void;
  pairOpen: boolean; qrOpen?: boolean; onQr?: () => void; onColab?: () => void; onCompute?: (id: string) => void;
}) {
  const tone = useThemeTone();
  const [extLinks, setExtLinks] = useState(getExtLinks);
  useEffect(() => subscribeExtLinks(() => setExtLinks(getExtLinks())), []);
  const relayRef = useRef<HTMLElement>(null);
  const local = data.local;
  const snapshot = useStore(mobileSnapshot);
  const [phone, setPhone] = useState<Awaited<ReturnType<typeof mobileIngress>>>('unknown');
  useEffect(() => {
    setPhone('unknown');
    if (!snapshot || qrOpen) return;
    const abort = new AbortController();
    void mobileIngress(abort.signal).catch(() => 'unknown' as const).then(status => {
      if (!abort.signal.aborted) setPhone(status);
    });
    return () => abort.abort();
  }, [snapshot, qrOpen]);
  const ingress = data.hubOffline ? 'offline' : snapshot && !qrOpen ? phone : 'unknown';
  const pairDisabled = !data.ready || data.demo;
  const patchExtSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'patch_bay_item' }) : [];

  const leftNode = data.fleetMode ? data.seatLeft : local;
  const rightNode = data.fleetMode ? data.seatRight : data.remotes[0];
  const route = data.fleetMode && leftNode && rightNode && `${nodeLabel(leftNode, leftNode === local)} ⇄ ${nodeLabel(rightNode, rightNode === local)}`;
  const remoteHeaderExt = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_header_widget', local: false }) : [];
  const remoteAfterExt = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: false, position: 'after_agents' }) : [];
  const hasRemoteExt = remoteHeaderExt.length > 0 || remoteAfterExt.length > 0;
  const single = data.singleNode && Boolean(local) && !hasRemoteExt;
  const standbyIconEntry = Object.entries(data.icons ?? {}).find(([k, v]) => k !== local?.id && Boolean(v));
  const standbyIconSrc = themeAsset(standbyIconEntry?.[1]);
  const standbyTitle = standbyIconEntry?.[0] ? standbyIconEntry[0].replace(/^[a-z]/, c => c.toUpperCase()) : t('noPeer');

  const links = single && local ? [
    ...availableLocalAgents(local).map((agent, idx) => ({
      from: 'ts', to: cardId(local, agent), color: spriteFamily(agent.id)[1],
      live: data.running(local, agent), offset: (idx - 1) * 5,
    })),
    ...(!data.demo ? extLinks : []),
  ] : [
    ...(leftNode ? availableLocalAgents(leftNode).map((agent, idx) => ({
      from: cardId(leftNode, agent), to: 'ts', color: spriteFamily(agent.id)[1],
      live: data.running(leftNode, agent), offset: (idx - 1) * 5,
    })) : []),
    ...(rightNode ? availableLocalAgents(rightNode).map((agent, idx) => ({
      from: 'ts', to: cardId(rightNode, agent), color: spriteFamily(agent.id)[1],
      live: data.running(rightNode, agent), offset: (idx - 1) * 5,
    })) : []),
    ...(!data.demo ? extLinks : []),
  ];
  const busy = !data.hubOffline && links.some(l => l.live);

  useEffect(() => {
    const relay = relayRef.current;
    const root = relay?.parentElement;
    if (!relay || !root) return;
    const measure = () => {
      const bearing = relay.getBoundingClientRect();
      const phone = relay.querySelector('.phone-hop')?.getBoundingClientRect();
      const ring = relay.querySelector('.tickring')?.getBoundingClientRect();
      const stages = [...root.querySelectorAll('.unit.stage,.compute-stage')].map(el => el.getBoundingClientRect());
      const center = stages.length ? stages.reduce((sum, r) => sum + r.top + r.height / 2, 0) / stages.length - bearing.top : 0;
      const minimum = (phone ? phone.bottom - bearing.top : 80) + (ring?.height ?? 80) / 2 + 14;
      const cy = Math.max(minimum, bearing.height * .269, Math.min(center, bearing.height * .31));
      const value = cy.toFixed(2) + 'px';
      if (relay.style.getPropertyValue('--cy') !== value) {
        relay.style.setProperty('--cy', value);
        window.dispatchEvent(new Event('hud-layout'));
      }
    };
    const ro = new ResizeObserver(measure);
    [relay, ...root.querySelectorAll('.unit,.device-col,.compute-stage')].forEach(el => ro.observe(el));
    measure();
    return () => ro.disconnect();
  }, [leftNode, rightNode, single, busy, data.extensions]);

  const renderAgents = (node: TopologyNode, prefix: string, compact = false) => {
    const agents = availableLocalAgents(node);
    if (!agents.length) return <p class="empty-note">{t('noAgents')}</p>;
    const density = agentDensityMode(node);
    if (compact || density === 'heavy') {
      const activeList = agents.filter(a => data.running(node, a));
      const promoted = density === 'heavy' ? activeList.slice(0, 2) : activeList;
      const promotedIds = new Set(promoted.map(a => a.id));
      const rest = agents.filter(a => !promotedIds.has(a.id));
      return <>
        {promoted.map((agent, i) => <AgentCard key={cardId(node, agent)} node={node} agent={agent} demo={data.demo} canProbe={data.localSetup}
          active simulated={data.simulated(node, agent)} code={prefix + String(i + 1).padStart(2, '0') + ' / ' + agent.id.toUpperCase()}/>)}
        {rest.length > 0 && <div class="idle-grid-2">
          {rest.map(agent => <MicroAgentCard key={cardId(node, agent)} node={node} agent={agent} demo={data.demo} canProbe={data.localSetup} active={data.running(node, agent)}/>)}
        </div>}
      </>;
    }
    return <>
      {agents.map((agent, i) => <AgentCard key={cardId(node, agent)} node={node} agent={agent} demo={data.demo} canProbe={data.localSetup}
        active={data.running(node, agent)} simulated={data.simulated(node, agent)}
        code={prefix + String(i + 1).padStart(2, '0') + ' / ' + agent.id.toUpperCase()}/>)}
    </>;
  };
  const manage = (node: TopologyNode) => data.localSetup && !data.demo && onManage && node.online !== false &&
    <button class="chip" type="button" onClick={() => onManage(node.id)}>{t('addAgent')}</button>;

  const column = (node: TopologyNode, side: 'left' | 'right') => {
    const isLocal = node === local;
    const kind = node.kind ?? 'host';
    const density = agentDensityMode(node);
    const headerSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_header_widget', local: isLocal, nodeKind: kind }) : [];
    const beforeSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: isLocal, nodeKind: kind, position: 'before_agents' }) : [];
    const count = countAvailableAgents(node);
    const compact = isLocal && beforeSlots.length > 0 && count >= 3;
    const computeSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'fleet_compute_card', local: isLocal, nodeKind: kind }) : [];
    const afterSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: isLocal, nodeKind: kind, position: 'after_agents' }) : [];
    const widget = headerSlots.length ? <ExtensionHost kind="topology_header_widget" local={isLocal} nodeKind={kind} nodeId={node.id} extensions={data.extensions}/> : undefined;
    const badge = transportBadge(node, isLocal);
    const seatPinned = data.fleetMode ? Boolean(data.fleetSeats?.pinned[side]) : false;
    const seatLabel = data.fleetMode
      ? `${side === 'left' ? t('leftSeat') : t('rightSeat')}${seatPinned ? t('seatPin') : ''} · ${badge}`
      : isLocal ? t('computeHost') : isEphemeralNode(node) ? t('ephemeral') : t('fieldNode');

    return <section class={'device-col ' + (side === 'left' ? 'host' : 'peer') + (density === 'minimal' ? ' is-minimal' : '')}>
      <Device node={node} local={isLocal} icon={data.icons?.[node.id]} widget={widget} label={seatLabel}>
        {data.fleetMode && <div class="seat-tools">
          <button type="button" class="seat-btn" aria-pressed={seatPinned} onClick={() => pinFleetSeat(side)}>
            {seatPinned ? t('pinned') : t('pin')}
          </button>
          <button type="button" class="seat-btn" title={t('swap')} aria-label={t('swap')} onClick={swapFleetSeats}>
            <ArrowLeftRight size={11}/>
          </button>
        </div>}
      </Device>
      {density === 'compute-only' ? <>
        <Section n="01" name={t('cloudCompute')} aside={badge}/>
        {computeSlots.length > 0 && <ExtensionHost kind="fleet_compute_card" local={isLocal} nodeKind={kind} nodeId={node.id} extensions={data.extensions}/>}
        <ComputeStage node={node} nodes={data.nodes} onColab={onColab ?? onPair} onCompute={onCompute}/>
      </> : <>
        {(beforeSlots.length > 0 || computeSlots.length > 0) && <>
          <Section n="01" name={isLocal ? t('localCompute') : t('remoteCompute')} aside={t('computeSlots')}/>
          {computeSlots.length > 0 && <ExtensionHost kind="fleet_compute_card" local={isLocal} nodeKind={kind} nodeId={node.id} extensions={data.extensions}/>}
          {beforeSlots.length > 0 && <ExtensionHost kind="topology_node_card" local={isLocal} nodeKind={kind} nodeId={node.id} position="before_agents" extensions={data.extensions}/>}
        </>}
        <Section n={beforeSlots.length || computeSlots.length ? '02' : '01'} name={isLocal ? t('localHarness') : t('remoteHarness')}
          aside={(compact || density === 'heavy') && count ? t('autoGrid', { count }) : isLocal ? t('localEngines') : t('remoteEngines')}/>
        {kind === 'host' && manage(node)}
        {renderAgents(node, side === 'left' ? 'A.' : 'B.', compact)}
        {afterSlots.length > 0 && <>
          <Section n={beforeSlots.length || computeSlots.length ? '03' : '02'} name={isLocal ? t('localMonitor') : t('remoteMonitor')}/>
          <ExtensionHost kind="topology_node_card" local={isLocal} nodeKind={kind} nodeId={node.id} position="after_agents" extensions={data.extensions}/>
        </>}
      </>}
    </section>;
  };

  const singleLeft = (node: TopologyNode) => {
    const kind = node.kind ?? 'host';
    const headerSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_header_widget', local: true, nodeKind: kind }) : [];
    const beforeSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: true, nodeKind: kind, position: 'before_agents' }) : [];
    const computeSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'fleet_compute_card', local: true, nodeKind: kind }) : [];
    const afterSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: true, nodeKind: kind, position: 'after_agents' }) : [];
    const widget = headerSlots.length ? <ExtensionHost kind="topology_header_widget" local nodeKind={kind} nodeId={node.id} extensions={data.extensions}/> : undefined;
    return <section class="device-col host">
      <Device node={node} local icon={data.icons?.[node.id]} widget={widget} label={t('localHost')}>
        <small>{t('agentTotal', { count: countAvailableAgents(node) })}</small>
      </Device>
      {(computeSlots.length > 0 || beforeSlots.length > 0) && <>
        <Section n="01" name={t('localCompute')} aside={t('localSlot')}/>
        {computeSlots.length > 0 && <ExtensionHost kind="fleet_compute_card" local nodeKind={kind} nodeId={node.id} extensions={data.extensions}/>}
        {beforeSlots.length > 0 && <ExtensionHost kind="topology_node_card" local nodeKind={kind} nodeId={node.id} position="before_agents" extensions={data.extensions}/>}
      </>}
      {afterSlots.length > 0 && <>
        <Section n={computeSlots.length || beforeSlots.length ? '02' : '01'} name={t('localMonitor')} aside={t('peripherals')}/>
        <ExtensionHost kind="topology_node_card" local nodeKind={kind} nodeId={node.id} position="after_agents" extensions={data.extensions}/>
      </>}
    </section>;
  };

  const singleRight = (node: TopologyNode) => {
    const density = agentDensityMode(node);
    const agents = availableLocalAgents(node);
    const count = agents.length;
    const activeNum = agents.filter(a => data.running(node, a)).length;
    return <section class={'device-col peer' + (density === 'minimal' ? ' is-minimal' : '')}>
      <header class="device">
        <span class="device-icon"><Terminal size={22}/></span>
        <div class="device-name"><small>{t('agentSeat')}</small><h2>{t('cluster')}</h2></div>
        <div class="device-telemetry"><span class="hw-tag"><i class={'hw-dot' + (activeNum ? '' : ' idle')}/>{activeNum ? t('activeCount', { count: activeNum }) : t('agentCount', { count })}</span></div>
      </header>
      <Section n="01" name={t('agents')} aside={count && density === 'heavy' ? t('autoGrid', { count }) : t('activeFirst')}/>
      {manage(node)}
      {renderAgents(node, 'A.')}
    </section>;
  };

  const orbTitle = data.singleNode ? t('coreTag')
    : data.pairHasEphemeral ? t('colabLink')
    : rightNode && transportBadge(rightNode, false) === 'LAN' ? t('lanDirect')
    : !data.demo && rightNode?.transport === 'tailscale' && nodeIsOnline(rightNode) ? 'Tailscale' : t('mesh');

  return <>
    {data.fleetMode && <div class="fleet-strip" role="region" aria-label={t('fleet')}>
      <span class="fleet-label">{t('fleetLabel')} {data.online}/{data.nodes.length} {t('onlineTag')}</span>
      {data.nodes.map(node => {
        const isLeft = leftNode?.id === node.id;
        const isRight = rightNode?.id === node.id;
        const cloud = isEphemeralNode(node);
        const online = nodeIsOnline(node);
        const tag = transportBadge(node, node === local);
        return <button key={node.id} type="button"
          class={'fleet-pill' + (isLeft ? ' is-left' : isRight ? ' is-right' : '')}
          aria-pressed={isLeft || isRight}
          onClick={() => focusFleetNode(node.id)}>
          <i class={'f-dot' + (!online ? ' off' : cloud ? ' cloud' : '')}/>
          <strong>{nodeLabel(node, node === local)}</strong>
          {isLeft && <span class="f-tag f-seat">{t('left')}</span>}
          {isRight && <span class="f-tag f-seat">{t('right')}</span>}
          <span class="f-tag">{tag}</span>
          <small>{fleetNodeSummary(node)}</small>
        </button>;
      })}
      <button type="button" class="fleet-add" disabled={pairDisabled} onClick={onPair}><Plus size={11}/> {t('addHost')}</button>
    </div>}

    <Topology links={links}>
      {single && local ? singleLeft(local)
        : leftNode ? column(leftNode, 'left')
        : <section class="device-col host"><p class="empty-note">{t('waitLocal')}</p></section>}

      <section ref={relayRef} className="relay lift-relay scheme-C" aria-label={t('patchRelay')}>
        <div className="module-heading" data-open={pairOpen || undefined}>
          <div className="patch-caption"><Route size={16}/><span>{single ? t('hubTag') : t('patchBay')}</span></div>
          <button type="button" className="signature" aria-haspopup="dialog" aria-expanded={pairOpen} disabled={pairDisabled} onClick={onPair}>
            <ShieldCheck size={14}/><span>{data.hubOffline ? t('offline') : data.demo ? t('simReady') : single ? t('solo') : data.remotes.length ? t('verified') : t('pairNode')}</span>
            {pairOpen && <span className="port-rail">{data.online}/{data.nodes.length} {t('onlineTag')}</span>}<ChevronDown size={13}/>
          </button>
        </div>

        <div className="lift">
          <button type="button" className={'leaf phone-hop' + (ingress === 'ready' ? ' on' : '')} data-node="mobile-ingress" title={t('createQr')} onClick={onQr}>
            <span className="tile-glyph"><Smartphone size={22}/></span>
            <div className="leaf-text">
              <strong>{t('mobile')}</strong>
              <span><i/>{data.demo ? 'SIM' : t(ingress)}</span>
            </div>
          </button>
          <div className="thin-stem" aria-hidden="true"/>
        </div>

        <div className="ts-node orbit-zone" data-busy={busy} data-ephemeral={data.pairHasEphemeral || undefined} data-node="ts" title={data.tsLink}>
          {busy && <OrbitRipple tone={tone}/>}
          <div className="orb" aria-hidden="true">
            <div className="tickring"/>
            <div className="orb-sweep"/>
            <div className="arcface">
              <span className="dots-nine">{Array.from({ length: 9 }, (_, i) => <i key={i}/>)}</span>
            </div>
          </div>
          <div className="metric">
            <b>{orbTitle}</b>
            <small><i/>{data.tsLink}</small>
          </div>
        </div>

        <div className="underpass">
          <div className="socket-stem" aria-hidden="true"><i/></div>
          <div className="module">
            <div className={'route-note power-hop' + (busy ? ' on' : '')}>
              <Cable size={14}/>
              <div>
                <small>{single ? t('coreTag') : data.fleetMode ? t('seatLink') : t('relay')}</small>
                <b>{data.hubOffline ? t('offline') : busy ? t('liveRoute') : data.meshOnline ? t(single ? 'directReady' : 'idleRoute') : t('waitLink')}</b>
                <em>{route || t('nodesOnline', { online: data.online, total: data.nodes.length })}</em>
              </div>
              <span className="chan-leds" aria-hidden="true"><i className={data.ready ? '' : 'off'}/><i className={data.meshOnline ? '' : 'off'}/><i className={busy ? '' : 'off'}/></span>
            </div>
            <div className="rail-tools classic-tools">
              {patchExtSlots.length > 0 ? <>
                <ExtensionHost kind="patch_bay_item" extensions={data.extensions}/>
                <a className="transit-node" href="#commander"><Terminal/><div><strong>{data.fleetMode ? t('cmdNodes', { count: data.nodes.length }) : t('commander')}</strong><small>{t('commanderTag')}</small></div><ArrowUpRight size={14}/></a>
                <a className="transit-node" href="#drop"><Send/><div><strong>{t('drop')}</strong><small>{route || t('stream')}</small></div><ArrowUpRight size={14}/></a>
              </> : <>
                <button type="button" className="transit-node" disabled={pairDisabled} onClick={onPair}>
                  <Radio/><div><strong>{single ? t('addSecond') : t('discoveryHint')}</strong><small>{single ? t('channels') : t('pairTag')}</small></div><ArrowUpRight size={14}/>
                </button>
                <a className="transit-node" href="#commander"><Terminal/><div><strong>{data.fleetMode ? t('cmdNodes', { count: data.nodes.length }) : t('commander')}</strong><small>{t('commanderTag')}</small></div><ArrowUpRight size={14}/></a>
                <a className="transit-node" href="#drop"><Send/><div><strong>{t('drop')}</strong><small>{single ? t('localDrop') : route || t('peerDrop')}</small></div><ArrowUpRight size={14}/></a>
              </>}
            </div>
            <div className="module-foot">
              <div className="barcode"/>
              <small>{t('bus')} {patchExtSlots.length ? t('privateTag') : t('openCore')}</small>
            </div>
          </div>
        </div>
      </section>

      {single && local ? singleRight(local) : rightNode ? column(rightNode, 'right') : <section class="device-col peer is-standby">
        <header class="device">
          <span class="device-icon">{standbyIconSrc ? <img src={standbyIconSrc} alt=""/> : <Monitor size={24}/>}</span>
          <div class="device-name"><small>{t('fieldNode')}</small><h2>{standbyTitle}</h2></div>
          {remoteHeaderExt.length > 0
            ? <ExtensionHost kind="topology_header_widget" local={false} extensions={data.extensions}/>
            : <div class="device-telemetry"><span class="hw-tag"><i class="hw-dot idle"/>{t('waitPair')}</span></div>}
        </header>
        <Section n="01" name={t('remoteHarness')} aside={t('remoteEngines')}/>
        <button type="button" class="peer-pair" disabled={pairDisabled} onClick={onPair}><Monitor size={20}/>{t('pairCloud')}<ArrowUpRight size={14}/></button>
        {remoteAfterExt.length > 0 && <>
          <Section n="02" name={t('remoteMonitor')}/>
          <ExtensionHost kind="topology_node_card" local={false} position="after_agents" extensions={data.extensions}/>
        </>}
      </section>}
    </Topology>
  </>;
}
