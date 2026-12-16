import { useEffect, useRef, useState, type ReactNode } from './kit';
import { Send, ShieldCheck } from './icons';
import { ArrowUpRight, Cable, ChevronDown, Cpu, Monitor, Radio, Route, Smartphone, Terminal } from './IconsExtra';
import { OrbitRipple, Section, Topology, useThemeTone } from './Effects';
import { ExtensionHost, extensionSlots, getExtLinks, subscribeExtLinks } from './extensions';
import { ExtensionPlaceholder } from './ExtensionPlaceholder';
import { nodeIsOnline } from './state';
import { availability, cardId, type TopologyNode, type TopologyProps } from './topologyData';
import { AgentCard } from './UnitCards';
import { spriteFamily } from './types';
import { themeAsset } from './ui';

function HardwareTag({node}:{node:TopologyNode}) {
  return <div class="device-telemetry"><span class="hw-tag"><i class={'hw-dot'+(nodeIsOnline(node)?'':' idle')}/>{availability(node)}</span></div>;
}

function Device({node, local, icon, widget, children}:{node:TopologyNode;local:boolean;icon?:string;widget?:ReactNode;children?:ReactNode}) {
  const Glyph = local ? Cpu : Monitor;
  const src = themeAsset(icon ?? node.icon);
  const [failed,setFailed] = useState('');
  return <header class="device">
    <span class="device-icon">{src && failed !== src ? <img src={src} alt="" onError={() => setFailed(src)}/> : <Glyph size={24}/>}</span>
    <div class="device-name"><small>{local ? 'NODE A / COMPUTE HOST' : 'NODE B / FIELD TERMINAL'}</small><h2>{node.name}</h2>{children}</div>
    {widget ?? <HardwareTag node={node}/>}
  </header>;
}

export function DesktopBoard({data,onPair,onQr,pairOpen}:TopologyProps & {pairOpen:boolean;onQr?:()=>void}) {
  const tone = useThemeTone();
  const [selected, select] = useState('');
  const [extLinks, setExtLinks] = useState(getExtLinks);
  useEffect(() => subscribeExtLinks(() => setExtLinks(getExtLinks())), []);
  const peer = data.remotes.find(n => n.id === selected) ?? data.remotes[0];
  const relayRef = useRef<HTMLElement>(null);
  const local = data.local;
  const pairDisabled = !data.ready || data.demo;
  const patchExtSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'patch_bay_item' }) : [];
  const links = [
    ...(local ? local.adapters.map((agent, idx) => ({
      from: cardId(local, agent), to: 'ts', color: spriteFamily(agent.id)[1],
      live: data.running(local, agent), offset: (idx - 1) * 5,
    })) : []),
    ...(peer ? peer.adapters.map((agent, idx) => ({
      from: 'ts', to: cardId(peer, agent), color: spriteFamily(agent.id)[1],
      live: data.running(peer, agent), offset: (idx - 1) * 5,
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
      const stages = [...root.querySelectorAll('.unit.stage')].map(el => el.getBoundingClientRect());
      const center = stages.length ? stages.reduce((sum,r) => sum + r.top + r.height/2,0)/stages.length - bearing.top : 0;
      const minimum = (phone ? phone.bottom - bearing.top : 80) + (ring?.height ?? 80)/2 + 26;
      const cy = Math.max(minimum, bearing.height * .269, Math.min(center, bearing.height * .40));
      const value = cy.toFixed(2) + 'px';
      if (relay.style.getPropertyValue('--cy') !== value) {
        relay.style.setProperty('--cy', value);
        window.dispatchEvent(new Event('hud-layout'));
      }
    };
    const ro = new ResizeObserver(measure);
    [relay, ...root.querySelectorAll('.unit,.device-col')].forEach(el => ro.observe(el));
    measure();
    return () => ro.disconnect();
  }, [local, peer, busy, data.extensions]);

  const column = (node:TopologyNode, isLocal:boolean) => {
    const headerSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_header_widget', local: isLocal }) : [];
    const beforeSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: isLocal, position: 'before_agents' }) : [];
    const afterSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: isLocal, position: 'after_agents' }) : [];
    const widget = headerSlots.length ? <ExtensionHost kind="topology_header_widget" local={isLocal} nodeId={node.id} extensions={data.extensions}/> : undefined;
    return <section class={'device-col '+(isLocal?'host':'peer')}>
      <Device node={node} local={isLocal} icon={data.icons?.[node.id]} widget={widget}>
        {!isLocal && data.remotes.length > 1 && <select class="peer-switch" aria-label="切换远端节点" value={node.id}
          onChange={e => select(e.currentTarget.value)}>{data.remotes.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}</select>}
      </Device>
      {isLocal && <>
        <Section n="01" name={beforeSlots.length ? 'LOCAL MODELS' : 'EXTENSION SLOTS'} aside={beforeSlots.length ? '算力槽位' : '算力 / 扩展槽'}/>
        {beforeSlots.length
          ? <ExtensionHost kind="topology_node_card" local nodeId={node.id} position="before_agents" extensions={data.extensions}/>
          : ['01','02','03'].map(n => <ExtensionPlaceholder key={n} variant="card" title={'算力槽位 ' + n} sub={'MODEL / COMPUTE SLOT ' + n}/>)}
      </>}
      {!isLocal && beforeSlots.length > 0 && <ExtensionHost kind="topology_node_card" local={false} nodeId={node.id} position="before_agents" extensions={data.extensions}/>}
      <Section n={isLocal ? '02' : '01'} name={isLocal ? 'LOCAL HARNESS' : 'REMOTE HARNESS'} aside={isLocal ? '本地引擎' : '远端引擎'}/>
      {node.adapters.map((agent,i) => <AgentCard key={cardId(node,agent)} node={node} agent={agent} demo={data.demo}
        active={data.running(node,agent)} simulated={data.simulated(node,agent)} code={(isLocal?'A.':'B.')+String(i+1).padStart(2,'0')+' / '+agent.id.toUpperCase()}/>)}
      {!node.adapters.length && <p class="empty-note">节点尚未报告代理。</p>}
      {!isLocal && !beforeSlots.length && node.adapters.length < 4 &&
        <ExtensionPlaceholder variant="card" title="远端引擎扩展槽" sub="REMOTE AGENT SLOT"/>}
      <Section n={isLocal ? '03' : '02'} name={isLocal ? (afterSlots.length ? 'LOCAL MONITOR' : 'DEVICE EXTENSIONS') : (afterSlots.length ? 'REMOTE MONITOR' : 'REMOTE EXTENSIONS')}
        aside={afterSlots.length ? undefined : (isLocal ? '外设 / 遥测槽' : '扩展频道槽')}/>
      {afterSlots.length
        ? <ExtensionHost kind="topology_node_card" local={isLocal} nodeId={node.id} position="after_agents" extensions={data.extensions}/>
        : isLocal
          ? <ExtensionPlaceholder variant="bar" title="外设 / 遥测扩展槽" sub="MONITOR / TELEMETRY SLOT"/>
          : <>
              <ExtensionPlaceholder variant="bar" title="远端外设扩展槽" sub="REMOTE MONITOR SLOT"/>
              <ExtensionPlaceholder variant="bar" title="快捷频道扩展槽" sub="QUICK CHANNEL SLOT"/>
            </>}
    </section>;
  };

  return <Topology links={links}>
    {local ? column(local,true) : <section class="device-col host"><p class="empty-note">等待本机节点接入</p></section>}
    <section ref={relayRef} className="relay lift-relay scheme-C" aria-label="PATCH BAY 中轴接驳">
     <div className="module-heading" data-open={pairOpen || undefined}>
      <div className="patch-caption"><Route size={16}/><span>PATCH BAY</span></div>
      <button type="button" className="signature" aria-haspopup="dialog" aria-expanded={pairOpen} disabled={pairDisabled} onClick={onPair}>
        <ShieldCheck size={14}/><span>{data.demo ? 'SIM · 已就绪' : data.remotes.length ? '签名已核验' : '配对节点'}</span>
        {pairOpen && <span className="port-rail">{data.online}/{data.nodes.length} ONLINE</span>}<ChevronDown size={13}/>
      </button>
     </div>

     <div className="lift">
      <button type="button" className={'leaf phone-hop'+(data.meshOnline?' on':'')} data-node="mobile-ingress" title="点击生成移动端扫码接入二维码" onClick={onQr}>
       <span className="tile-glyph"><Smartphone size={22}/></span>
       <div className="leaf-text">
        <strong>移动端</strong>
        <span><i/>{data.meshOnline ? '就绪' : '待连'}</span>
       </div>
      </button>
      <div className="thin-stem" aria-hidden="true"/>
     </div>

     <div className="ts-node orbit-zone" data-busy={busy} data-node="ts" title={data.tsLink}>
      {busy && <OrbitRipple tone={tone}/>}
      <div className="orb" aria-hidden="true">
       <div className="orb-axes"><i/><i/><i/><i/></div>
       <div className="tickring"/>
       <div className="orb-sweep"/>
       <div className="arcface">
        <span className="dots-nine">{Array.from({length:9},(_,i)=><i key={i}/>)}</span>
       </div>
      </div>
      <div className="metric">
       <b>Tailscale</b>
       <small><i/>{data.tsLink}</small>
      </div>
     </div>

     <div className="underpass">
      <div className="socket-stem" aria-hidden="true"><i/></div>
      <div className="module">
       <div className={'route-note power-hop'+(busy?' on':'')}>
        <Cable size={14}/>
        <div><small>MESH RELAY</small><b>{busy ? '活跃路由' : data.meshOnline ? '空闲默认路由' : '等待链路'}</b>
          <em>{data.online}/{data.nodes.length} 节点在线</em></div>
        <span className="chan-leds" aria-hidden="true"><i className={data.ready?'':'off'}/><i className={data.meshOnline?'':'off'}/><i className={busy?'':'off'}/></span>
       </div>
       <div className="rail-tools classic-tools">
        {patchExtSlots.length > 0 ? <>
          <ExtensionHost kind="patch_bay_item" extensions={data.extensions}/>
          <a className="transit-node" href="#commander"><Terminal/><div><strong>总指挥</strong><small>COMMANDER</small></div><ArrowUpRight size={14}/></a>
          <a className="transit-node" href="#drop"><Send/><div><strong>文件传输口</strong><small>双机流式直传</small></div><ArrowUpRight size={14}/></a>
        </> : <>
          <button type="button" className="transit-node" disabled={pairDisabled} onClick={onPair}><Radio/><div><strong>Tailscale 发现与配对</strong><small>DISCOVER / PAIR</small></div><ArrowUpRight size={14}/></button>
          <a className="transit-node" href="#commander"><Terminal/><div><strong>总指挥</strong><small>COMMANDER</small></div><ArrowUpRight size={14}/></a>
          <a className="transit-node" href="#drop"><Send/><div><strong>文件传输口</strong><small>双机流式直传</small></div><ArrowUpRight size={14}/></a>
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

    {peer ? column(peer,false) : <section class="device-col peer">
      <header class="device">
        <span class="device-icon"><Monitor size={24}/></span>
        <div class="device-name"><small>NODE B / FIELD TERMINAL</small><h2>待配对远端</h2></div>
        {!data.demo && extensionSlots(data.extensions, { kind: 'topology_header_widget', local: false }).length > 0
          ? <ExtensionHost kind="topology_header_widget" local={false} extensions={data.extensions}/>
          : <div class="device-telemetry"><span class="hw-tag"><i class="hw-dot idle"/>等待配对</span></div>}
      </header>
      <Section n="01" name="REMOTE HARNESS" aside="远端引擎"/>
      <button type="button" class="peer-pair" disabled={pairDisabled} onClick={onPair}><Monitor size={20}/>配对远端节点<ArrowUpRight size={14}/></button>
      <Section n="02" name={!data.demo && extensionSlots(data.extensions, { kind: 'topology_node_card', local: false, position: 'after_agents' }).length > 0 ? 'REMOTE MONITOR' : 'REMOTE EXTENSIONS'}
        aside={!data.demo && extensionSlots(data.extensions, { kind: 'topology_node_card', local: false, position: 'after_agents' }).length > 0 ? undefined : '远端外设 / 频道'}/>
      {!data.demo && extensionSlots(data.extensions, { kind: 'topology_node_card', local: false, position: 'after_agents' }).length > 0
        ? <ExtensionHost kind="topology_node_card" local={false} position="after_agents" extensions={data.extensions}/>
        : <ExtensionPlaceholder variant="bar" title="远端外设扩展槽" sub="REMOTE MONITOR SLOT"/>}
    </section>}
  </Topology>;
}
