import './board.css';

import { useEffect, useRef, useState, type ReactNode } from './kit';
import { Send, ShieldCheck } from './icons';
import { ArrowLeftRight, ArrowUpRight, Cable, ChevronDown, Cloud, Cpu, Monitor, Plus, Radio, Route, Smartphone, Terminal } from './IconsExtra';
import { OrbitRipple, Section, Topology, useThemeTone } from './Effects';
import { ExtensionHost, extensionSlots, getExtLinks, subscribeExtLinks } from './extensions';
import { ExtensionPlaceholder } from './ExtensionPlaceholder';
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
      {total > 0 && <div class="compute-bar" aria-label={`显存 ${pct}%`}><i style={{ width: pct + '%' }}/></div>}
      <div class="compute-meta">
        {total > 0 && <span>VRAM {(used / 1024).toFixed(1)} / {(total / 1024).toFixed(0)} GiB ({pct}%)</span>}
        {c?.tok_s != null && <span>{c.tok_s.toFixed(1)} tok/s</span>}
        <span>{c?.openai_proxy_ready ? '受控代理就绪' : '仅遥测'}</span>
      </div>
    </article>
    <div class="compute-sub">
      <div>
        <small>BOUND CONSUMERS</small>
        <strong>{consumers.length ? `供血给：${consumers.join(' · ')}` : '尚无绑定消费节点'}</strong>
        <p>{c?.openai_proxy_ready ? '点击查看 /api/compute 受控代理凭据与消费节点绑定' : '完成代理就绪后可供团队节点调用'}</p>
      </div>
      <button type="button" class="compute-pill" onClick={() => onCompute?.(node.id)}>代理 / 绑定</button>
    </div>
    <Section n="02" name="KEEPALIVE & REJOIN" aside="生命周期"/>
    <button type="button" class="peer-pair" onClick={onColab}>
      <Cloud size={16}/>{node.ephemeral?.auto_archive ? '通知设置可开启到期提醒 · 管理 / 重新接入 Colab' : '管理临时云节点 / 生成新短码'}<ArrowUpRight size={14}/>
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
  const standbyTitle = standbyIconEntry?.[0] ? standbyIconEntry[0].replace(/^[a-z]/, c => c.toUpperCase()) : '待配对远端';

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
      {!node.adapters.length && <p class="empty-note">节点尚未报告代理。</p>}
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
            {seatPinned ? '已钉选' : '钉选'}
          </button>
          <button type="button" class="seat-btn" title="互换左右席" aria-label="互换左右席" onClick={swapFleetSeats}>
            <ArrowLeftRight size={11}/>
          </button>
        </div>}
      </Device>
      {density === 'compute-only' ? <>
        <Section n="01" name="CLOUD COMPUTE" aside={badge}/>
        {computeSlots.length > 0 && <ExtensionHost kind="fleet_compute_card" local={isLocal} nodeKind={kind} nodeId={node.id} extensions={data.extensions}/>}
        <ComputeStage node={node} nodes={data.nodes} onColab={onColab ?? onPair} onCompute={onCompute}/>
      </> : <>
        {isLocal && <>
          <Section n="01" name={beforeSlots.length ? 'LOCAL MODELS' : 'EXTENSION SLOTS'} aside={beforeSlots.length ? '算力槽位' : '算力 / 扩展槽'}/>
          {beforeSlots.length
            ? <ExtensionHost kind="topology_node_card" local nodeKind={kind} nodeId={node.id} position="before_agents" extensions={data.extensions}/>
            : ['01', '02', '03'].map(n => <ExtensionPlaceholder key={n} variant="card" title={'算力槽位 ' + n} sub={'MODEL / COMPUTE SLOT ' + n}/>)}
        </>}
        {!isLocal && beforeSlots.length > 0 && <ExtensionHost kind="topology_node_card" local={false} nodeKind={kind} nodeId={node.id} position="before_agents" extensions={data.extensions}/>}
        <Section n={isLocal ? '02' : '01'} name={isLocal ? 'LOCAL HARNESS' : 'REMOTE HARNESS'}
          aside={compact || density === 'heavy' ? `${node.adapters.length} 代理 · 自动双列` : isLocal ? '本地引擎' : '远端引擎'}/>
        {kind === 'host' && manage(node)}
        {renderAgents(node, side === 'left' ? 'A.' : 'B.', compact)}
        {density === 'minimal' && <ExtensionPlaceholder variant="card" title="借调算力 / 扩展代理槽" sub="UPSTREAM COMPUTE & AGENT SLOT"/>}
        {!isLocal && density === 'standard' && !beforeSlots.length && node.adapters.length < 4 &&
          <ExtensionPlaceholder variant="card" title="远端引擎扩展槽" sub="REMOTE AGENT SLOT"/>}
        <Section n={isLocal ? '03' : '02'} name={isLocal ? (afterSlots.length ? 'LOCAL MONITOR' : 'DEVICE EXTENSIONS') : (afterSlots.length ? 'REMOTE MONITOR' : 'REMOTE EXTENSIONS')}
          aside={afterSlots.length ? undefined : (isLocal ? '外设 / 遥测槽' : '扩展频道槽')}/>
        {afterSlots.length
          ? <ExtensionHost kind="topology_node_card" local={isLocal} nodeKind={kind} nodeId={node.id} position="after_agents" extensions={data.extensions}/>
          : isLocal
            ? <ExtensionPlaceholder variant="bar" title="外设 / 遥测扩展槽" sub="MONITOR / TELEMETRY SLOT"/>
            : <>
                <ExtensionPlaceholder variant="bar" title="远端外设扩展槽" sub="REMOTE MONITOR SLOT"/>
                <ExtensionPlaceholder variant="bar" title="快捷频道扩展槽" sub="QUICK CHANNEL SLOT"/>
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
      <Device node={node} local icon={data.icons?.[node.id]} widget={widget} label="LOCAL COMPUTE & IO"/>
      <Section n="01" name={beforeSlots.length || computeSlots.length ? 'LOCAL COMPUTE' : 'COMPUTE SLOTS'} aside="本地算力槽"/>
      {computeSlots.length > 0 && <ExtensionHost kind="fleet_compute_card" local nodeKind={kind} nodeId={node.id} extensions={data.extensions}/>}
      {beforeSlots.length
        ? <ExtensionHost kind="topology_node_card" local nodeKind={kind} nodeId={node.id} position="before_agents" extensions={data.extensions}/>
        : !computeSlots.length && ['01', '02', '03'].map(n => <ExtensionPlaceholder key={n} variant="card" title={'本地算力槽 ' + n} sub={'LOCAL COMPUTE SLOT ' + n}/>)}
      <Section n="02" name={afterSlots.length ? 'LOCAL MONITOR' : 'DEVICE EXTENSIONS'} aside="本机外设与遥测"/>
      {afterSlots.length
        ? <ExtensionHost kind="topology_node_card" local nodeKind={kind} nodeId={node.id} position="after_agents" extensions={data.extensions}/>
        : <ExtensionPlaceholder variant="bar" title="外设 / 遥测扩展槽" sub="MONITOR / TELEMETRY SLOT"/>}
    </section>;
  };

  const singleRight = (node: TopologyNode) => {
    const density = agentDensityMode(node);
    const activeNum = node.adapters.filter(a => data.running(node, a)).length;
    return <section class={'device-col peer' + (density === 'minimal' ? ' is-minimal' : '')}>
      <header class="device">
        <span class="device-icon"><Terminal size={22}/></span>
        <div class="device-name"><small>LOCAL HARNESS · 本机代理席</small><h2>Agent 集群</h2></div>
        <div class="device-telemetry"><span class="hw-tag"><i class={'hw-dot' + (activeNum ? '' : ' idle')}/>{activeNum ? `${activeNum} 路活跃` : `${node.adapters.length} 个代理`}</span></div>
      </header>
      <Section n="01" name="LOCAL AGENTS" aside={density === 'heavy' ? `${node.adapters.length} 代理 · 自动双列` : '活跃置顶'}/>
      {manage(node)}
      {renderAgents(node, 'A.')}
      <Section n="02" name="QUICK CHANNELS" aside="快捷扩展槽"/>
      <ExtensionPlaceholder variant="bar" title="挂载新 Agent / 简报 / 自定义插件" sub="EXTENSION SLOT"/>
    </section>;
  };

  const orbTitle = single ? 'LOCAL CORE'
    : data.pairHasEphemeral ? 'COLAB LINK'
    : rightNode && transportBadge(rightNode, false) === 'LAN' ? 'LAN Direct'
    : 'Tailscale';

  return <>
    {data.fleetMode && <div class="fleet-strip" role="region" aria-label="多机舰队条">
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
          {isLeft && <span class="f-tag f-seat">左席</span>}
          {isRight && <span class="f-tag f-seat">右席</span>}
          <span class="f-tag">{tag}</span>
          <small>{fleetNodeSummary(node)}</small>
        </button>;
      })}
      <button type="button" class="fleet-add" disabled={pairDisabled} onClick={onPair}><Plus size={11}/> 添加电脑 / Colab</button>
    </div>}

    <Topology links={links}>
      {single && local ? singleLeft(local)
        : leftNode ? column(leftNode, 'left')
        : <section class="device-col host"><p class="empty-note">等待本机节点接入</p></section>}

      <section ref={relayRef} className="relay lift-relay scheme-C" aria-label="PATCH BAY 中轴接驳">
        <div className="module-heading" data-open={pairOpen || undefined}>
          <div className="patch-caption"><Route size={16}/><span>{single ? 'LOCAL HUB' : 'PATCH BAY'}</span></div>
          <button type="button" className="signature" aria-haspopup="dialog" aria-expanded={pairOpen} disabled={pairDisabled} onClick={onPair}>
            <ShieldCheck size={14}/><span>{data.demo ? 'SIM · 已就绪' : single ? '单机模式' : data.remotes.length ? '签名已核验' : '配对节点'}</span>
            {pairOpen && <span className="port-rail">{data.online}/{data.nodes.length} ONLINE</span>}<ChevronDown size={13}/>
          </button>
        </div>

        <div className="lift">
          <button type="button" className={'leaf phone-hop' + (data.meshOnline ? ' on' : '')} data-node="mobile-ingress" title="点击生成移动端扫码接入二维码" onClick={onQr}>
            <span className="tile-glyph"><Smartphone size={22}/></span>
            <div className="leaf-text">
              <strong>移动端</strong>
              <span><i/>{data.meshOnline ? '就绪' : '待连'}</span>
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
                <b>{busy ? '活跃路由' : single ? '本机直连就绪' : data.meshOnline ? '空闲默认路由' : '等待链路'}</b>
                <em>{data.fleetMode && leftNode && rightNode ? `${leftNode.name} ⇄ ${rightNode.name}` : `${data.online}/${data.nodes.length} 节点在线`}</em>
              </div>
              <span className="chan-leds" aria-hidden="true"><i className={data.ready ? '' : 'off'}/><i className={data.meshOnline ? '' : 'off'}/><i className={busy ? '' : 'off'}/></span>
            </div>
            <div className="rail-tools classic-tools">
              {patchExtSlots.length > 0 ? <>
                <ExtensionHost kind="patch_bay_item" extensions={data.extensions}/>
                <a className="transit-node" href="#commander"><Terminal/><div><strong>{data.fleetMode ? `总指挥 (${data.nodes.length} 节点)` : '总指挥'}</strong><small>COMMANDER</small></div><ArrowUpRight size={14}/></a>
                <a className="transit-node" href="#drop"><Send/><div><strong>文件传输口</strong><small>{data.fleetMode && leftNode && rightNode ? `${leftNode.name} ⇄ ${rightNode.name}` : '流式直传'}</small></div><ArrowUpRight size={14}/></a>
              </> : <>
                <button type="button" className="transit-node" disabled={pairDisabled} onClick={onPair}>
                  <Radio/><div><strong>{single ? '+ 接入第 2 台电脑 / Colab' : '节点发现与短码配对'}</strong><small>{single ? 'TAILSCALE · LAN · COLAB' : 'DISCOVER / PAIR'}</small></div><ArrowUpRight size={14}/>
                </button>
                <a className="transit-node" href="#commander"><Terminal/><div><strong>{data.fleetMode ? `总指挥 (${data.nodes.length} 节点)` : '总指挥'}</strong><small>COMMANDER</small></div><ArrowUpRight size={14}/></a>
                <a className="transit-node" href="#drop"><Send/><div><strong>文件传输口</strong><small>{single ? '本机 / 手机直投' : data.fleetMode && leftNode && rightNode ? `${leftNode.name} ⇄ ${rightNode.name}` : '双机流式直传'}</small></div><ArrowUpRight size={14}/></a>
                <ExtensionPlaceholder variant="patch"/>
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
            : <div class="device-telemetry"><span class="hw-tag"><i class="hw-dot idle"/>等待配对</span></div>}
        </header>
        <Section n="01" name="REMOTE HARNESS" aside="远端引擎"/>
        <button type="button" class="peer-pair" disabled={pairDisabled} onClick={onPair}><Monitor size={20}/>配对远端节点 / 接入 Colab<ArrowUpRight size={14}/></button>
        <Section n="02" name={remoteAfterExt.length > 0 ? 'REMOTE MONITOR' : 'REMOTE EXTENSIONS'}
          aside={remoteAfterExt.length > 0 ? undefined : '远端外设 / 频道'}/>
        {remoteAfterExt.length > 0
          ? <ExtensionHost kind="topology_node_card" local={false} position="after_agents" extensions={data.extensions}/>
          : <ExtensionPlaceholder variant="bar" title="远端外设扩展槽" sub="REMOTE MONITOR SLOT"/>}
      </section>}
    </Topology>
  </>;
}
