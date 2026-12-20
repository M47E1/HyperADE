import { t } from './i18n';
import { memo, useState } from './kit';
import { X } from './icons';
import { ArrowDown, Radio, Terminal } from './IconsExtra';
import { useReducedMotion } from './Effects';
import { meshGraph } from './meshGraph';
import { availableLocalAgents } from './onboarding';
import { openCommander, type TopologyNode, type TopologyProps } from './topologyData';
import { ProbeButton } from './UnitCards';

const ambientDots:[number,number][]=([
 [22,42],[96,14],[184,14],[270,16],[342,64],[20,118],[336,162],[140,180],[262,178],[28,162]
])

export const MobileMesh = memo(function MobileMesh({data,onPair,visibleRoster}:TopologyProps & {visibleRoster:TopologyNode[]}) {
 const reduced=useReducedMotion(),[selected,setFocus]=useState<string|null>(null);
 const {nodes,edges,by}=meshGraph(data,true);
 const focus=selected&&by[selected]?selected:null;
 const linked=new Set(focus?[focus]:[]);
 if(focus)for(const e of edges)if(e.a===focus||e.b===focus){linked.add(e.a);linked.add(e.b)}
 const focusedNode=focus?by[focus]:null;
 const target=focusedNode?.agent;
 const canLocate=target&&availableLocalAgents(visibleRoster.find(n=>n.id===target.node)).some(a=>a.id===target.adapter);
 return <section className="mobile-mesh" aria-label={t('matrix')}>
  <div className="mesh-head">
   <h2>{t('matrix')}</h2>
   <div className="mesh-rings"><small>{data.online}/{data.nodes.length} {t('onlineTag')}</small></div>
  </div>
  <div className="mesh-canvas" onClick={e=>{if((e.target as Element).closest('[data-mesh-node],.mesh-float-pill')===null)setFocus(null)}}>
   <svg viewBox="0 0 360 192" role="img" aria-label={t('constellation')}>
    <g className="mesh-ambient">
     {ambientDots.map(([x,y],i)=>{
      const t=nodes[i%nodes.length]
      return <g key={i}><line x1={x} y1={y} x2={t.x} y2={t.y}/><circle cx={x} cy={y} r="1.2"/></g>
     })}
    </g>
    <g className="mesh-idle">
     {edges.filter(e=>!e.live).map((e,i)=>{
      const p1=by[e.a],p2=by[e.b],lit=!focus||(e.a===focus||e.b===focus)
      return <line key={i} x1={p1.x} y1={p1.y} x2={p2.x} y2={p2.y} opacity={focus?(lit?.85:.16):.58}/>
     })}
    </g>
    <g className="mesh-live" strokeLinecap="round">
     {edges.filter(e=>e.live).map((e,i)=>{
      const p1=by[e.a],p2=by[e.b],lit=!focus||(e.a===focus||e.b===focus)
      const d=`M ${p1.x} ${p1.y} L ${p2.x} ${p2.y}`
      return <g key={e.a+':'+e.b+':'+i} opacity={lit?1:.20}>
       <line x1={p1.x} y1={p1.y} x2={p2.x} y2={p2.y} stroke={e.color} strokeWidth="3.6" opacity=".11"/>
       <line x1={p1.x} y1={p1.y} x2={p2.x} y2={p2.y} stroke={e.color} strokeWidth="1.45" opacity=".78"/>
       {!reduced&&i%2===0&&<circle r="1.9" fill={e.color} opacity=".92"><animateMotion {...{path:d}} dur={(2.2+(i%5)*.28).toFixed(2)+'s'} repeatCount="indefinite"/></circle>}
      </g>
     })}
    </g>
    <g className="mesh-nodes">
     {nodes.map(n=>{
      const {live}=n,sel=focus===n.id,dim=focus&&!linked.has(n.id)
      const r=n.host?3.9:live?3.1:2.5
      const ly=n.y<22?n.y+11:n.y<28?n.y-7:n.y+11
      return <g key={n.id} data-mesh-node={n.id} className={'mesh-node'+(live?' is-live':'')+(sel?' is-sel':'')+(n.host?' is-host':'')}
       opacity={dim?.28:1} role="button" tabIndex={0} aria-label={n.label} onClick={()=>setFocus(sel?null:n.id)}
       onKeyDown={e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();setFocus(sel?null:n.id)}}}>
       {(live||sel||n.host)&&<circle className="mesh-halo" cx={n.x} cy={n.y} r={n.host?7.4:sel?6.8:5.8} stroke={n.color}/>}
       <circle className="mesh-dot" cx={n.x} cy={n.y} r={r} fill={live?n.color:'var(--bg)'} stroke={live||n.host?n.color:'var(--mesh-node-stroke)'}/>
       <circle className="mesh-hit" cx={n.x} cy={n.y} r="14"/>
       <text x={n.x} y={ly} textAnchor="middle">{n.label}</text>
      </g>
     })}
    </g>
   </svg>
   {focusedNode&&<div className="mesh-float-pill" role="region" aria-label={t('nodeActions')}>
    <div className="mesh-insp-copy">
     <strong>{focusedNode.label}</strong>
     <span>{focusedNode.sub}</span>
    </div>
    <div className="mesh-insp-act">
     {focusedNode.agent&&<><button type="button" onClick={()=>openCommander(focusedNode.agent!)}><Terminal size={12}/>{t('commander')}</button>
       {!data.demo && data.localSetup && <ProbeButton target={focusedNode.agent}/>}</>}
     {focusedNode.id==='ts'&&<button type="button" disabled={!data.ready||data.demo} onClick={onPair}><Radio size={12}/>{t('pair')}</button>}
     {focusedNode.cardId&&canLocate&&
      <button type="button" aria-label={t('locate')} onClick={()=>{
       document.querySelector(`.mobile-topology [data-node="${CSS.escape(focusedNode.cardId!)}"]`)
        ?.scrollIntoView({behavior:reduced?'auto':'smooth',block:'center'});
       setFocus(null)
      }}><ArrowDown size={12}/>{t('card')}</button>}
     <button type="button" className="mesh-pill-close" aria-label={t('closePopover')} onClick={()=>setFocus(null)}><X size={13}/></button>
    </div>
   </div>}
  </div>
 </section>
})
