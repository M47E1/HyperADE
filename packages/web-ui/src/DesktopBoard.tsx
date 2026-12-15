
import { useEffect, useRef, useState, type ReactNode } from './kit';
import { Send, ShieldCheck } from './icons';
import { ArrowUpRight, Cable, ChevronDown, Cpu, Monitor, Radio, Route, Smartphone, Terminal } from './IconsExtra';
import { OrbitRipple, Section, Topology, useThemeTone } from './Effects';
import { ExtensionHost, extensionSlots } from './extensions';
import { ExtensionPlaceholder } from './ExtensionPlaceholder';
import { nodeIsOnline } from './state';
import { availability, cardId, type TopologyNode, type TopologyProps } from './topologyData';
import { AgentCard } from './UnitCards';
import { spriteFamily } from './types';
import { themeAsset } from './ui';

type HostHw = Partial<Record<'vram_pct'|'ram_pct'|'gpu_temp_c'|'gpu_power_w'|'cpu_freq_ghz'|'cpu_temp_c'|'cpu_power_w'|'gpu_util_pct'|'vram_used_mb'|'vram_total_mb'|'ram_used_mb'|'ram_total_mb'|'cpu_util_pct', number | null>>;
function HardwareTag({node}:{node:TopologyNode}) {
  return <div class="device-telemetry"><span class="hw-tag"><i class={'hw-dot'+(nodeIsOnline(node)?'':' idle')}/>{availability(node)}</span></div>;
}
function fmtGb(usedMb:number|null,totalMb:number|null){
 if(usedMb==null||totalMb==null||totalMb<=0)return '—'
 return `${(usedMb/1024).toFixed(1)}/${(totalMb/1024).toFixed(0)}G`
}

function HostTelemetry({hw,node}:{hw?:HostHw|null;node:TopologyNode}){
 const [open,setOpen]=useState(false)
 const hasVram=hw?.vram_pct!=null&&Number.isFinite(hw.vram_pct)
 const hasRam=hw?.ram_pct!=null&&Number.isFinite(hw.ram_pct)
 if(!hw || !Object.values(hw).some(v=>typeof v==='number'&&Number.isFinite(v)))return <HardwareTag node={node}/>
 const vramPct=hasVram?Math.round(hw!.vram_pct!):null
 const ramPct=hasRam?Math.round(hw!.ram_pct!):null
 const hasGpuSub=hw?.gpu_temp_c!=null||hw?.gpu_power_w!=null
 const hasCpuSub=hw?.cpu_freq_ghz!=null||hw?.cpu_temp_c!=null||hw?.cpu_power_w!=null
 return <div className="device-telemetry" data-open={open} onMouseLeave={()=>setOpen(false)}>
  <button type="button" className="hw-trigger" aria-expanded={open} title="悬停或点击查看 GPU / CPU 负载与热力学详情" onClick={()=>setOpen(v=>!v)}>
   {vramPct!=null&&<span className="hw-tag">VRAM<span className="vram-cells">{Array.from({length:6},(_,k)=><i key={k} className={k<Math.round(vramPct/16.7)?(vramPct>=85?'hot':'on'):''}/>)}</span><b>{vramPct}%</b></span>}
   {!hasVram&&!hasRam&&<span className="hw-tag">GPU / CPU</span>}
   {ramPct!=null&&<span className="hw-tag">RAM<span className="vram-cells">{Array.from({length:6},(_,k)=><i key={k} className={k<Math.round(ramPct/16.7)?'ram':''}/>)}</span><b>{ramPct}%</b></span>}
  </button>
  <div className="hw-popover" role="region" aria-label=" 硬件遥测详情">
   <div className="hw-pop-head">
    <span>THERMAL // POWER</span>
    {hw?.gpu_power_w!=null&&<b>GPU {Math.round(hw.gpu_power_w)} W</b>}
   </div>
   <div className="hw-pop-grid">
    <div className="hw-pop-block">
     <small>GPU · <em>{hw?.gpu_util_pct!=null?Math.round(hw.gpu_util_pct)+'%':'—'}</em></small>
     <div className="hw-pop-row"><span>VRAM</span>{fmtGb(hw?.vram_used_mb??null,hw?.vram_total_mb??null)}</div>
     <div className="hw-pop-bar">{Array.from({length:10},(_,k)=><i key={k} className={vramPct!=null&&k<Math.round(vramPct/10)?'gpu':''}/>)}</div>
     {hasGpuSub&&<div className="hw-pop-sub"><span>{hw?.gpu_temp_c!=null?`${Math.round(hw.gpu_temp_c)}°C`:'温度 —'}</span>{hw?.gpu_power_w!=null?`${hw.gpu_power_w.toFixed(0)} W`:''}</div>}
    </div>
    <div className="hw-pop-block">
     <small>CPU · HOST<em>{hw?.cpu_util_pct!=null?Math.round(hw.cpu_util_pct)+'%':'—'}</em></small>
     <div className="hw-pop-row"><span>RAM</span>{fmtGb(hw?.ram_used_mb??null,hw?.ram_total_mb??null)}</div>
     <div className="hw-pop-bar">{Array.from({length:10},(_,k)=><i key={k} className={ramPct!=null&&k<Math.round(ramPct/10)?'cpu':''}/>)}</div>
     {hasCpuSub&&<div className="hw-pop-sub">
      <span>{hw?.cpu_temp_c!=null?`${Math.round(hw.cpu_temp_c)}°C`:hw?.cpu_freq_ghz!=null?`${hw.cpu_freq_ghz.toFixed(1)} GHz`:''}</span>
      {hw?.cpu_power_w!=null?`${hw.cpu_power_w.toFixed(0)} W`:''}
     </div>}
    </div>
   </div>
  </div>
 </div>
}


function Device({node, local, icon, children}:{node:TopologyNode;local:boolean;icon?:string;children?:ReactNode}) {
  const Glyph = local ? Cpu : Monitor;
  const src = themeAsset(icon ?? node.icon);
  const [failed,setFailed] = useState('');
  const reported = (node as TopologyNode & { telemetry?: HostHw }).telemetry;
  const hw = reported && typeof reported === 'object'
    ? Object.fromEntries(Object.entries(reported).filter(([,v]) => typeof v === 'number' && Number.isFinite(v))) as HostHw : undefined;
  return <header class="device">
    <span class="device-icon">{src && failed !== src ? <img src={src} alt="" onError={() => setFailed(src)}/> : <Glyph size={24}/>}</span>
    <div class="device-name"><small>{local ? 'NODE A / LOCAL HOST' : 'NODE B / REMOTE PEER'}</small><h2>{node.name}</h2>{children}</div>
    {local ? <HostTelemetry node={node} hw={hw}/> : <HardwareTag node={node}/>}
  </header>;
}
export function DesktopBoard({data,onPair,pairOpen}:TopologyProps & {pairOpen:boolean}) {
  const tone = useThemeTone();
  const [selected, select] = useState('');
  const peer = data.remotes.find(n => n.id === selected) ?? data.remotes[0];
  const relayRef = useRef<HTMLElement>(null);
  const local = data.local;
  const pairDisabled = !data.ready || data.demo;
  const links = [
    ...(local ? local.adapters.map(agent => ({
      from: cardId(local, agent), to: 'ts', color: spriteFamily(agent.id)[1], live: data.running(local, agent),
    })) : []),
    ...(peer ? peer.adapters.map(agent => ({
      from: 'ts', to: cardId(peer, agent), color: spriteFamily(agent.id)[1], live: data.running(peer, agent),
    })) : []),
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
    const beforeSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: isLocal, position: 'before_agents' }) : [];
    const afterSlots = !data.demo ? extensionSlots(data.extensions, { kind: 'topology_node_card', local: isLocal, position: 'after_agents' }) : [];
    return <section class={'device-col '+(isLocal?'host':'peer')}>
      <Device node={node} local={isLocal} icon={data.icons?.[node.id]}>
        {!isLocal && data.remotes.length > 1 && <select class="peer-switch" aria-label="切换远端节点" value={node.id}
          onChange={e => select(e.currentTarget.value)}>{data.remotes.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}</select>}
      </Device>
      <ExtensionHost kind="topology_header_widget" local={isLocal} nodeId={node.id} extensions={data.extensions}/>
      {isLocal && <>
        <Section n="01" name="EXTENSION SLOTS" aside="算力 / 扩展槽"/>
        {beforeSlots.length
          ? <ExtensionHost kind="topology_node_card" local nodeId={node.id} position="before_agents" extensions={data.extensions}/>
          : <ExtensionPlaceholder variant="card" title="可扩展卡槽" sub="MODEL / COMPUTE EXTENSION SLOT"/>}
      </>}
      {!isLocal && beforeSlots.length > 0 && <ExtensionHost kind="topology_node_card" local={false} nodeId={node.id} position="before_agents" extensions={data.extensions}/>}
      <Section n={isLocal ? '02' : '01'} name={isLocal?'LOCAL HARNESS':'REMOTE HARNESS'} aside={isLocal?'本地引擎':'远端引擎'}/>
      {node.adapters.map((agent,i) => <AgentCard key={cardId(node,agent)} node={node} agent={agent} demo={data.demo}
        active={data.running(node,agent)} simulated={data.simulated(node,agent)} code={(isLocal?'A.':'B.')+String(i+1).padStart(2,'0')+' / '+agent.id.toUpperCase()}/>)}
      {!node.adapters.length && <p class="empty-note">节点尚未报告代理。</p>}
      <Section n={isLocal ? '03' : '02'} name={isLocal ? 'DEVICE EXTENSIONS' : 'REMOTE EXTENSIONS'} aside={isLocal ? '外设 / 遥测槽' : '扩展频道槽'}/>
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
      <ShieldCheck size={14}/><span>{data.demo ? 'SIM' : data.remotes.length + ' 已配对'}</span>
      {pairOpen && <span className="port-rail">{data.online}/{data.nodes.length} ONLINE</span>}<ChevronDown size={13}/>
    </button>
   </div>

   <div className="lift">
    <div className="leaf phone-hop" data-node="mobile-ingress">
     <span className="tile-glyph"><Smartphone size={22}/></span>
     <div className="leaf-text">
      <strong>移动端</strong>
      <span><i/>{data.meshOnline ? '就绪' : '待连'}</span>
     </div>
    </div>
    <div className="thin-stem" aria-hidden="true"/>
   </div>

   <div className="ts-node orbit-zone" data-busy={busy} data-node="ts" title={data.tsLink}>
    <OrbitRipple tone={tone}/>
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
      <div><small>MESH RELAY</small><b>{data.demo ? '模拟路由' : data.meshOnline ? '对端在线' : '等待链路'}</b>
        <em>{data.online}/{data.nodes.length} 节点在线</em></div>
      <span className="chan-leds" aria-hidden="true"><i className={data.ready?'':'off'}/><i className={data.meshOnline?'':'off'}/><i className={busy?'':'off'}/></span>
     </div>
     <div className="rail-tools classic-tools">
      <button type="button" className="transit-node" disabled={pairDisabled} onClick={onPair}><Radio/><div><strong>Tailscale 发现与配对</strong><small>DISCOVER / PAIR</small></div><ArrowUpRight size={14}/></button>
      <a className="transit-node" href="#commander"><Terminal/><div><strong>总指挥</strong><small>COMMANDER</small></div><ArrowUpRight size={14}/></a>
      <a className="transit-node" href="#drop"><Send/><div><strong>文件传输口</strong><small>DROP V2</small></div><ArrowUpRight size={14}/></a>
      {!data.demo && extensionSlots(data.extensions, { kind: 'patch_bay_item' }).length
        ? <ExtensionHost kind="patch_bay_item" extensions={data.extensions}/>
        : <ExtensionPlaceholder variant="patch"/>}
     </div>
     <div className="module-foot">
      <div className="barcode"/>
      <small>BUS // 001 · OPEN CORE</small>
     </div>
    </div>
   </div>
  </section>


    {peer ? column(peer,false) : <section class="device-col peer"><Section n="01" name="REMOTE HARNESS" aside="远端引擎"/>
      <button type="button" class="peer-pair" disabled={pairDisabled} onClick={onPair}><Monitor size={20}/>配对远端节点<ArrowUpRight size={14}/></button></section>}
  </Topology>;
}
