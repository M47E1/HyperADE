import { t } from './i18n';
import './board.css';

import { useEffect, useRef, useState, type ReactNode } from './kit';
import { Send, ShieldCheck } from './icons';
import { ArrowLeftRight, ArrowUpRight, Cable, ChevronDown, Cloud, Cpu, Monitor, Plus, Radio, Route, Smartphone, Terminal } from './IconsExtra';
import { OrbitRipple, Section, Topology, useThemeTone } from './Effects';
import { ExtensionHost, extensionSlots, getExtLinks, subscribeExtLinks } from './extensions';
import { agentDensityMode, fleetNodeSummary, formatTtl, isEphemeralNode, transportBadge } from './fleetSeats';
import { focusFleetNode, nodeIsOnline, pinFleetSeat, swapFleetSeats } from './state';
import { availability, cardId, type TopologyNode, type TopologyProps } from './topologyData';
import { AgentCard, MicroAgentCard } from './UnitCards';
import { spriteFamily } from './types';
import { themeAsset } from './ui';

function HardwareTag({ node }: { node: TopologyNode }) {
  const ttl = formatTtl(node.ephemeral?.expires_at);
  return <div class="device-telemetry">
    <span class="hw-tag"><i class={'hw-dot' + (nodeIsOnline(node) ? '' : ' idle')}/>{ttl || availability(node)}</span>
  </div>;
}

function Device({ node, local, icon, widget, label, children }: {
  node: TopologyNode; local: boolean; icon?: string; widget?: ReactNode; label?: string; children?: ReactNode;
}) {
  const cloud = isEphemeralNode(node);
  const Glyph = cloud ? Cloud : local ? Cpu : Monitor;
  const src = themeAsset(icon ?? node.icon);
  const [failed, setFailed] = useState('');
  const tag = label ?? (cloud ? 'EPHEMERAL CLOUD' : local ? 'NODE A / COMPUTE HOST' : 'NODE B / FIELD TERMINAL');
  return <header class="device">
    <span class={'device-icon' + (cloud ? ' is-cloud' : '')}>
      {src && failed !== src ? <img src={src} alt="" onError={() => setFailed(src)}/> : <Glyph size={24}/>}
    </span>
    <div class="device-name"><small>{tag}</small><h2>{node.name}</h2>{children}</div>
    {widget ?? <HardwareTag node={node}/>}
  </header>;
}

function ComputeStage({ node, nodes, onColab, onCompute }: {
  node: TopologyNode; nodes: readonly TopologyNode[]; onColab: () => void; onCompute?: (id: string) => void;
}) {
  const c = node.compute;
  const used = c?.vram_used_mb ?? 0;
  const total = c?.vram_total_mb ?? 0;
  const pct = total > 0 ? Math.min(100, Math.round((used / total) * 100)) : 0;
  const ttl = formatTtl(node.ephemeral?.expires_at);
  const consumers = (c?.bound_consumers ?? []).map(id => nodes.find(n => n.id === id)?.name ?? id);
  return <>
    <article class="compute-stage" data-node={'compute/' + node.id}>
      <div class="compute-head">
        <div>
          <small>{isEphemeralNode(node) ? 'REVERSE TUNNEL' : 'COMPUTE ENDPOINT'} // {c?.gpu_name ?? 'GPU RUNTIME'}</small>
          <strong>{c?.model_id ?? 'OpenAI-Compatible Runtime'}</strong>
        </div>
        {ttl && <span class="compute-ttl">{ttl}</span>}
      </div>
      {total > 0 && <div class="compute-bar" aria-label={t('board.vramAria', { pct })}><i style={{ width: pct + '%' }}/></div>}
      <div class="compute-meta">
        {total > 0 && <span>VRAM {(used / 1024).toFixed(1)} / {(total / 1024).toFixed(0)} GiB ({pct}%)</span>}
        {c?.tok_s != null && <span>{c.tok_s.toFixed(1)} tok/s</span>}
        <span>{c?.openai_proxy_ready ? t('board.proxyReady') : t('board.telemetryOnly')}</span>
      </div>
    </article>
    <div class="compute-sub">
      <div>
        <small>BOUND CONSUMERS</small>
        <strong>{consumers.length ? t('board.servingConsumers', { consumers: consumers.join(' · ') }) : t('board.noConsumers')}</strong>
        <p>{c?.openai_proxy_ready ? t('board.proxyReadyHint') : t('board.proxyPendingHint')}</p>
      </div>
      {node.kind === 'ephemeral' && node.capabilities?.compute && <button type="button" class="compute-pill"
        onClick={() => onCompute?.(node.id)}>{t('board.proxyBindBtn')}</button>}
    </div>
    <Section n="02" name="KEEPALIVE & REJOIN" aside={t('board.lifecycle')}/>
    <button type="button" class="peer-pair" onClick={onColab}>
      <Cloud size={16}/>{node.ephemeral?.auto_archive ? t('board.colabManageAutoArchive') : t('board.colabManageEphemeral')}<ArrowUpRight size={14}/>
    </button>
  </>;
}

export function DesktopBoard({ data, onPair, onQr, onColab, onCompute, onManage, pairOpen }: TopologyProps & {
  onManage: (id: string) => void;
  pairOpen: boolean; onQr?: () => void; onColab?: () => void; onCompute?: (id: string) => void;
}) {
  const tone = useThemeTone();
  const [extLinks, setExtLinks] = useState(getExtLinks);
  useEffect(() => subscribeExtLinks(() => setExtLinks(getExtLinks())), []);
  const relayRef = useRef<HTMLElement>(null);
  const local = data.local;
  const pairDisabled = !data.ready || data.demo;
  const patchExtSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'patch_bay_item' }) : [];

  const leftNode = data.fleetMode ? data.seatLeft : local;
  const rightNode = data.fleetMode ? data.seatRight : data.remotes[0];
  const remoteHeaderExt = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_header_widget', local: false }) : [];
  const remoteAfterExt = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: false, position: 'after_agents' }) : [];
  const hasRemoteExt = remoteHeaderExt.length > 0 || remoteAfterExt.length > 0;
  const single = data.singleNode && Boolean(local) && !hasRemoteExt;
  const standbyIconEntry = Object.entries(data.icons ?? {}).find(([k, v]) => k !== local?.id && Boolean(v));
  const standbyIconSrc = themeAsset(standbyIconEntry?.[1]);
  const standbyTitle = standbyIconEntry?.[0] ? standbyIconEntry[0].replace(/^[a-z]/, c => c.toUpperCase()) : t('board.standbyRemote');

  const links = single && local ? [
    ...local.adapters.map((agent, idx) => ({
      from: 'ts', to: cardId(local, agent), color: spriteFamily(agent.id)[1],
      live: data.running(local, agent), offset: (idx - 1) * 5,
    })),
    ...(!data.demo ? extLinks : []),
  ] : [
    ...(leftNode ? leftNode.adapters.map((agent, idx) => ({
      from: cardId(leftNode, agent), to: 'ts', color: spriteFamily(agent.id)[1],
      live: data.running(leftNode, agent), offset: (idx - 1) * 5,
    })) : []),
    ...(rightNode ? rightNode.adapters.map((agent, idx) => ({
      from: 'ts', to: cardId(rightNode, agent), color: spriteFamily(agent.id)[1],
      live: data.running(rightNode, agent), offset: (idx - 1) * 5,
    })) : []),
    ...(!data.demo ? extLinks : []),
  ];
  const busy = links.some(l => l.live);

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
    const density = agentDensityMode(node);
    if (compact || density === 'heavy') {
      const activeList = node.adapters.filter(a => data.running(node, a));
      const promoted = density === 'heavy' ? activeList.slice(0, 2) : activeList;
      const promotedIds = new Set(promoted.map(a => a.id));
      const rest = node.adapters.filter(a => !promotedIds.has(a.id));
      return <>
        {promoted.map((agent, i) => <AgentCard key={cardId(node, agent)} node={node} agent={agent} demo={data.demo}
          active simulated={data.simulated(node, agent)} code={prefix + String(i + 1).padStart(2, '0') + ' / ' + agent.id.toUpperCase()}/>)}
        {rest.length > 0 && <div class="idle-grid-2">
          {rest.map(agent => <MicroAgentCard key={cardId(node, agent)} node={node} agent={agent} demo={data.demo} active={data.running(node, agent)}/>)}
        </div>}
      </>;
    }
    return <>
      {node.adapters.map((agent, i) => <AgentCard key={cardId(node, agent)} node={node} agent={agent} demo={data.demo}
        active={data.running(node, agent)} simulated={data.simulated(node, agent)}
        code={prefix + String(i + 1).padStart(2, '0') + ' / ' + agent.id.toUpperCase()}/>)}
      {!node.adapters.length && <p class="empty-note">{t('board.noAgents')}</p>}
    </>;
  };
  const manage = (node: TopologyNode) => !data.demo && node.online !== false &&
    <button class="chip" type="button" onClick={() => onManage(node.id)}>+ Agent</button>;

  const column = (node: TopologyNode, side: 'left' | 'right') => {
    const isLocal = node === local;
    const kind = node.kind ?? 'host';
    const density = agentDensityMode(node);
    const headerSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_header_widget', local: isLocal, nodeKind: kind }) : [];
    const beforeSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: isLocal, nodeKind: kind, position: 'before_agents' }) : [];
    const compact = isLocal && beforeSlots.length > 0 && node.adapters.length >= 3;
    const computeSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'fleet_compute_card', local: isLocal, nodeKind: kind }) : [];
    const afterSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: isLocal, nodeKind: kind, position: 'after_agents' }) : [];
    const widget = headerSlots.length ? <ExtensionHost kind="topology_header_widget" local={isLocal} nodeKind={kind} nodeId={node.id} extensions={data.extensions}/> : undefined;
    const badge = transportBadge(node, isLocal);
    const seatPinned = data.fleetMode ? Boolean(data.fleetSeats?.pinned[side]) : false;
    const seatLabel = data.fleetMode
      ? `${side === 'left' ? 'LEFT SEAT' : 'RIGHT SEAT'}${seatPinned ? ' (PINNED)' : ''} · ${badge}`
      : isLocal ? 'NODE A / COMPUTE HOST' : isEphemeralNode(node) ? 'EPHEMERAL CLOUD' : 'NODE B / FIELD TERMINAL';

    return <section class={'device-col ' + (side === 'left' ? 'host' : 'peer') + (density === 'minimal' ? ' is-minimal' : '')}>
      <Device node={node} local={isLocal} icon={data.icons?.[node.id]} widget={widget} label={seatLabel}>
        {data.fleetMode && <div class="seat-tools">
          <button type="button" class="seat-btn" aria-pressed={seatPinned} onClick={() => pinFleetSeat(side)}>
            {seatPinned ? t('board.pinned') : t('board.pin')}
          </button>
          <button type="button" class="seat-btn" title={t('board.swapSeats')} aria-label={t('board.swapSeats')} onClick={swapFleetSeats}>
            <ArrowLeftRight size={11}/>
          </button>
        </div>}
      </Device>
      {density === 'compute-only' ? <>
        <Section n="01" name="CLOUD COMPUTE" aside={badge}/>
        {computeSlots.length > 0 && <ExtensionHost kind="fleet_compute_card" local={isLocal} nodeKind={kind} nodeId={node.id} extensions={data.extensions}/>}
        <ComputeStage node={node} nodes={data.nodes} onColab={onColab ?? onPair} onCompute={onCompute}/>
      </> : <>
        {(beforeSlots.length > 0 || computeSlots.length > 0) && <>
          <Section n="01" name={isLocal ? 'LOCAL COMPUTE' : 'REMOTE COMPUTE'} aside={t('board.computeSlot')}/>
          {computeSlots.length > 0 && <ExtensionHost kind="fleet_compute_card" local={isLocal} nodeKind={kind} nodeId={node.id} extensions={data.extensions}/>}
          {beforeSlots.length > 0 && <ExtensionHost kind="topology_node_card" local={isLocal} nodeKind={kind} nodeId={node.id} position="before_agents" extensions={data.extensions}/>}
        </>}
        <Section n={beforeSlots.length || computeSlots.length ? '02' : '01'} name={isLocal ? 'LOCAL HARNESS' : 'REMOTE HARNESS'}
          aside={compact || density === 'heavy' ? t('board.agentsAutoDual', { count: node.adapters.length }) : isLocal ? t('board.localEngine') : t('board.remoteEngine')}/>
        {kind === 'host' && manage(node)}
        {renderAgents(node, side === 'left' ? 'A.' : 'B.', compact)}
        {afterSlots.length > 0 && <>
          <Section n={beforeSlots.length || computeSlots.length ? '03' : '02'} name={isLocal ? 'LOCAL MONITOR' : 'REMOTE MONITOR'}/>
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
      <Device node={node} local icon={data.icons?.[node.id]} widget={widget} label="LOCAL HOST">
        <small>{t('board.agentCount', { count: node.adapters.length })}</small>
      </Device>
      {(computeSlots.length > 0 || beforeSlots.length > 0) && <>
        <Section n="01" name="LOCAL COMPUTE" aside={t('board.localComputeSlot')}/>
        {computeSlots.length > 0 && <ExtensionHost kind="fleet_compute_card" local nodeKind={kind} nodeId={node.id} extensions={data.extensions}/>}
        {beforeSlots.length > 0 && <ExtensionHost kind="topology_node_card" local nodeKind={kind} nodeId={node.id} position="before_agents" extensions={data.extensions}/>}
      </>}
      {afterSlots.length > 0 && <>
        <Section n={computeSlots.length || beforeSlots.length ? '02' : '01'} name="LOCAL MONITOR" aside={t('board.localMonitorAside')}/>
        <ExtensionHost kind="topology_node_card" local nodeKind={kind} nodeId={node.id} position="after_agents" extensions={data.extensions}/>
      </>}
    </section>;
  };

  const singleRight = (node: TopologyNode) => {
    const density = agentDensityMode(node);
    const activeNum = node.adapters.filter(a => data.running(node, a)).length;
    return <section class={'device-col peer' + (density === 'minimal' ? ' is-minimal' : '')}>
      <header class="device">
        <span class="device-icon"><Terminal size={22}/></span>
        <div class="device-name"><small>{t('board.localHarnessSub')}</small><h2>{t('board.agentCluster')}</h2></div>
        <div class="device-telemetry"><span class="hw-tag"><i class={'hw-dot' + (activeNum ? '' : ' idle')}/>{activeNum ? t('board.activeCount', { count: activeNum }) : t('board.adapterCount', { count: node.adapters.length })}</span></div>
      </header>
      <Section n="01" name="LOCAL AGENTS" aside={density === 'heavy' ? t('board.agentsAutoDual', { count: node.adapters.length }) : t('board.activePinned')}/>
      {manage(node)}
      {renderAgents(node, 'A.')}
    </section>;
  };

  const orbTitle = single ? 'LOCAL CORE'
    : data.pairHasEphemeral ? 'COLAB LINK'
    : rightNode && transportBadge(rightNode, false) === 'LAN' ? 'LAN Direct'
    : 'Tailscale';

  return <>
    {data.fleetMode && <div class="fleet-strip" role="region" aria-label={t('board.fleetStripAria')}>
      <span class="fleet-label">FLEET // {data.online}/{data.nodes.length} ONLINE</span>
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
          <strong>{node.name}</strong>
          {isLeft && <span class="f-tag f-seat">{t('board.seatLeft')}</span>}
          {isRight && <span class="f-tag f-seat">{t('board.seatRight')}</span>}
          <span class="f-tag">{tag}</span>
          <small>{fleetNodeSummary(node)}</small>
        </button>;
      })}
      <button type="button" class="fleet-add" disabled={pairDisabled} onClick={onPair}><Plus size={11}/>{t('board.addMachineColab')}</button>
    </div>}

    <Topology links={links}>
      {single && local ? singleLeft(local)
        : leftNode ? column(leftNode, 'left')
        : <section class="device-col host"><p class="empty-note">{t('board.waitingLocalHost')}</p></section>}

      <section ref={relayRef} className="relay lift-relay scheme-C" aria-label={t('board.patchBayAria')}>
        <div className="module-heading" data-open={pairOpen || undefined}>
          <div className="patch-caption"><Route size={16}/><span>{single ? 'LOCAL HUB' : 'PATCH BAY'}</span></div>
          <button type="button" className="signature" aria-haspopup="dialog" aria-expanded={pairOpen} disabled={pairDisabled} onClick={onPair}>
            <ShieldCheck size={14}/><span>{data.demo ? t('board.simReady') : single ? t('board.singleMode') : data.remotes.length ? t('board.sigVerified') : t('board.pairNode')}</span>
            {pairOpen && <span className="port-rail">{data.online}/{data.nodes.length} ONLINE</span>}<ChevronDown size={13}/>
          </button>
        </div>

        <div className="lift">
          <button type="button" className={'leaf phone-hop' + (data.meshOnline ? ' on' : '')} data-node="mobile-ingress" title={t('board.mobileQrTitle')} onClick={onQr}>
            <span className="tile-glyph"><Smartphone size={22}/></span>
            <div className="leaf-text">
              <strong>{t('board.mobile')}</strong>
              <span><i/>{data.meshOnline ? t('board.ready') : t('board.standbyConnect')}</span>
            </div>
          </button>
          <div className="thin-stem" aria-hidden="true"/>
        </div>

        <div className="ts-node orbit-zone" data-busy={busy} data-ephemeral={data.pairHasEphemeral || undefined} data-node="ts" title={data.tsLink}>
          {busy && <OrbitRipple tone={tone}/>}
          <div className="orb" aria-hidden="true">
            <div className="orb-axes"><i/><i/><i/><i/></div>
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
                <small>{single ? 'LOCAL CORE' : data.fleetMode ? 'SEAT LINK' : 'MESH RELAY'}</small>
                <b>{busy ? t('board.routeActive') : single ? t('board.routeLocalDirect') : data.meshOnline ? t('board.routeIdleDefault') : t('board.routeWaiting')}</b>
                <em>{data.fleetMode && leftNode && rightNode ? `${leftNode.name} ⇄ ${rightNode.name}` : t('board.nodesOnline', { online: data.online, total: data.nodes.length })}</em>
              </div>
              <span className="chan-leds" aria-hidden="true"><i className={data.ready ? '' : 'off'}/><i className={data.meshOnline ? '' : 'off'}/><i className={busy ? '' : 'off'}/></span>
            </div>
            <div className="rail-tools classic-tools">
              {patchExtSlots.length > 0 ? <>
                <ExtensionHost kind="patch_bay_item" extensions={data.extensions}/>
                <a className="transit-node" href="#commander"><Terminal/><div><strong>{data.fleetMode ? t('board.commanderNodes', { count: data.nodes.length }) : t('nav.commanderShort')}</strong><small>COMMANDER</small></div><ArrowUpRight size={14}/></a>
                <a className="transit-node" href="#drop"><Send/><div><strong>{t('nav.drop')}</strong><small>{data.fleetMode && leftNode && rightNode ? `${leftNode.name} ⇄ ${rightNode.name}` : t('board.dropStream')}</small></div><ArrowUpRight size={14}/></a>
              </> : <>
                <button type="button" className="transit-node" disabled={pairDisabled} onClick={onPair}>
                  <Radio/><div><strong>{single ? t('board.connectSecondNode') : t('board.discoverPair')}</strong><small>{single ? 'TAILSCALE · LAN · COLAB' : 'DISCOVER / PAIR'}</small></div><ArrowUpRight size={14}/>
                </button>
                <a className="transit-node" href="#commander"><Terminal/><div><strong>{data.fleetMode ? t('board.commanderNodes', { count: data.nodes.length }) : t('nav.commanderShort')}</strong><small>COMMANDER</small></div><ArrowUpRight size={14}/></a>
                <a className="transit-node" href="#drop"><Send/><div><strong>{t('nav.drop')}</strong><small>{single ? t('board.dropLocalMobile') : data.fleetMode && leftNode && rightNode ? `${leftNode.name} ⇄ ${rightNode.name}` : t('board.dropDualStream')}</small></div><ArrowUpRight size={14}/></a>
              </>}
            </div>
            <div className="module-foot">
              <div className="barcode"/>
              <small>BUS // 001 · {patchExtSlots.length ? 'PRIVATE' : 'OPEN CORE'}</small>
            </div>
          </div>
        </div>
      </section>

      {single && local ? singleRight(local) : rightNode ? column(rightNode, 'right') : <section class="device-col peer is-standby">
        <header class="device">
          <span class="device-icon">{standbyIconSrc ? <img src={standbyIconSrc} alt=""/> : <Monitor size={24}/>}</span>
          <div class="device-name"><small>NODE B / FIELD TERMINAL</small><h2>{standbyTitle}</h2></div>
          {remoteHeaderExt.length > 0
            ? <ExtensionHost kind="topology_header_widget" local={false} extensions={data.extensions}/>
            : <div class="device-telemetry"><span class="hw-tag"><i class="hw-dot idle"/>{t('state.awaitingPair')}</span></div>}
        </header>
        <Section n="01" name="REMOTE HARNESS" aside={t('board.remoteEngine')}/>
        <button type="button" class="peer-pair" disabled={pairDisabled} onClick={onPair}><Monitor size={20}/>{t('board.pairRemoteColab')}<ArrowUpRight size={14}/></button>
        {remoteAfterExt.length > 0 && <>
          <Section n="02" name="REMOTE MONITOR"/>
          <ExtensionHost kind="topology_node_card" local={false} position="after_agents" extensions={data.extensions}/>
        </>}
      </section>}
    </Topology>
  </>;
}
