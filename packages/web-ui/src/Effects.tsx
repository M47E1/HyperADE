import {memo,useEffect,useLayoutEffect,useRef,useState,useMedia,type ReactNode,type CSSProperties,type PointerEvent,type MouseEvent} from './kit'
import {spriteFamily} from './types'
import {Art} from './Art'
import type {RippleCore,RippleGlyphField,RippleWaveField} from './rippleCore'

type ThemeTone='dark'|'light'|'geek'

export function useReducedMotion(){
 return useMedia('(prefers-reduced-motion: reduce)')
}

export function useThemeTone():ThemeTone{
 const read=():ThemeTone=>{
  const t=document.documentElement.dataset.theme
  return t==='light'||t==='geek'?t:'dark'
 }
 const [tone,setTone]=useState<ThemeTone>(read)
 useEffect(()=>{
  setTone(read())
  const obs=new MutationObserver(()=>setTone(read()))
  obs.observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']})
  return()=>obs.disconnect()
 },[])
 return tone
}

function mixHex(core:RippleCore,hexA:string,hexB:string,ratio:number):[number,number,number]{
 const a=core.parseCssColorToRgb(hexA)??[181,156,255]
 const b=core.parseCssColorToRgb(hexB)??[255,255,255]
 return [
  Math.round(a[0]+(b[0]-a[0])*ratio),
  Math.round(a[1]+(b[1]-a[1])*ratio),
  Math.round(a[2]+(b[2]-a[2])*ratio),
 ]
}

function mountPortraitRipple(canvas:HTMLCanvasElement,tone:ThemeTone,accent:string,core:RippleCore){
  const surface=canvas?.parentElement
  const card=surface?.closest<HTMLElement>('.unit.stage')
  if(!canvas||!surface||!card)return
  const {cellWidth,cellHeight,changeRate}=core.RIPPLE
  const unitHex=accent||'#b59cff'
  canvas.style.maskImage=tone==='light'
   ?'linear-gradient(106deg,rgba(0,0,0,.02) 0%,rgba(0,0,0,.08) 25%,rgba(0,0,0,.48) 42%,rgba(0,0,0,.90) 58%,rgba(0,0,0,.85) 86%,rgba(0,0,0,.28) 100%)'
   :'linear-gradient(106deg,rgba(0,0,0,.05) 0%,rgba(0,0,0,.14) 24%,rgba(0,0,0,.58) 40%,rgba(0,0,0,.96) 56%,rgba(0,0,0,.92) 86%,rgba(0,0,0,.35) 100%)'
  const reduced=window.matchMedia('(prefers-reduced-motion: reduce)')
  const palette={
   dark:tone!=='light',
   fontFamily:'"Cascadia Mono", ui-monospace, Consolas, monospace',
   ink:tone==='light'
    ?mixHex(core,unitHex,'#7e708c',.72)
    :tone==='geek'
     ?mixHex(core,unitHex,'#729bb5',.62)
     :mixHex(core,unitHex,'#b8abd6',.52),
   wave:tone==='light'
    ?mixHex(core,unitHex,'#341d52',.36)
    :mixHex(core,unitHex,'#ffffff',.34),
  }
  let columns=0,rows=0,dpr=0,waves:RippleWaveField|null=null,field:RippleGlyphField|null=null
  let previous=0,timer=0,frame=0,disposed=false
  let lastMove=0,lastX=-1,lastY=-1,introTimer=0
  function stop(){
   clearTimeout(timer);clearTimeout(introTimer);cancelAnimationFrame(frame)
   timer=frame=introTimer=0
  }
  function wake(){
   if(disposed||document.hidden||frame||!field)return
   clearTimeout(timer)
   frame=requestAnimationFrame(draw)
  }
  function draw(now:number){
   frame=0
   if(disposed||document.hidden||!field||!waves)return
   if(dpr!==Math.min(window.devicePixelRatio||1,2)){layout();return}
   const still=reduced.matches
   waves.advance(still?0:Math.max(0,now-previous)/1000)
   previous=now
   if(field.needsDraw(now,still))field.draw(now,palette,still)
   if(still)return
   if(field.busy())wake()
   else{
    const period=1000/changeRate
    timer=window.setTimeout(wake,period-(now%period)+1)
   }
  }
  function layout(reset=false){
   if(disposed||!canvas||!surface)return
   const w=surface.clientWidth,h=surface.clientHeight
   const ratio=Math.min(window.devicePixelRatio||1,2)
   const cols=Math.ceil(w/cellWidth),lines=Math.ceil(h/cellHeight)
   if(!reset&&cols===columns&&lines===rows&&ratio===dpr)return
   stop()
   field?.dispose();field=null;waves=null
   columns=cols;rows=lines;dpr=ratio
   if(!cols||!lines)return
   canvas.width=Math.round(cols*cellWidth*dpr)
   canvas.height=Math.round(lines*cellHeight*dpr)
   canvas.style.width=cols*cellWidth+'px'
   canvas.style.height=lines*cellHeight+'px'
   waves=core.createWaveField(cols,lines)
   field=core.createGlyphField(canvas,cols,lines,waves)
   previous=performance.now()
   draw(previous)
  }
  function disturb(x:number,y:number){
   if(!waves||disposed||reduced.matches||document.hidden)return
   previous=performance.now()
   waves.disturb(x*columns,y*rows)
   wake()
  }
  function press(event:globalThis.PointerEvent){
   if(event.button!==0||(event.target instanceof Element&&event.target.closest('button,a,input,select,textarea,[role=button]')))return
   const rect=canvas!.getBoundingClientRect()
   if(!rect.width||!rect.height)return
   disturb((event.clientX-rect.left)/rect.width,(event.clientY-rect.top)/rect.height)
  }
  function glide(event:globalThis.PointerEvent){
   if(event.pointerType==='touch')return
   const now=performance.now()
   if(now-lastMove<120)return
   const rect=canvas!.getBoundingClientRect()
   if(!rect.width||!rect.height)return
   const nx=(event.clientX-rect.left)/rect.width,ny=(event.clientY-rect.top)/rect.height
   if(Math.hypot((nx-lastX)*rect.width,(ny-lastY)*rect.height)<20)return
   lastMove=now;lastX=nx;lastY=ny
   disturb(nx,ny)
  }
  function enter(event:globalThis.PointerEvent){
   if(event.pointerType==='touch')return
   const rect=canvas!.getBoundingClientRect()
   if(!rect.width||!rect.height)return
   lastMove=performance.now()
   lastX=(event.clientX-rect.left)/rect.width
   lastY=(event.clientY-rect.top)/rect.height
   disturb(lastX,lastY)
  }
  function visibility(){stop();if(!document.hidden){previous=performance.now();wake()}}
  function reset(){layout(true)}
  const observer=new ResizeObserver(()=>layout())
  observer.observe(surface)
  layout()
  introTimer=window.setTimeout(()=>disturb(.58,.50),260)
  card.addEventListener('pointerdown',press,{passive:true})
  card.addEventListener('pointerenter',enter,{passive:true})
  card.addEventListener('pointermove',glide,{passive:true})
  document.addEventListener('visibilitychange',visibility)
  reduced.addEventListener('change',reset)
  return()=>{
   disposed=true
   observer.disconnect();stop()
   card.removeEventListener('pointerdown',press)
   card.removeEventListener('pointerenter',enter)
   card.removeEventListener('pointermove',glide)
   document.removeEventListener('visibilitychange',visibility)
   reduced.removeEventListener('change',reset)
   field?.dispose();field=null;waves=null
  }
}

export const PortraitRipple=memo(function PortraitRipple({tone,accent}:{tone:ThemeTone;accent:string}){
 const ref=useRef<HTMLCanvasElement>(null)
 useEffect(()=>{
  let disposed=false
  let dispose:(()=>void)|undefined
  void import('./rippleCore').then(({default:core})=>{
   if(!disposed&&ref.current)dispose=mountPortraitRipple(ref.current,tone,accent,core)
  }).catch(()=>{}) // A failed optional effect must not take down the card.
  return()=>{disposed=true;dispose?.()}
 },[tone,accent])
 return <canvas className="activity-field" aria-hidden="true" ref={ref}/>
})

export const OrbitRipple=memo(function OrbitRipple({tone}:{tone:ThemeTone}){
 const ref=useRef<HTMLCanvasElement>(null)
 useEffect(()=>{
  const canvas=ref.current
  const zone=canvas?.parentElement
  const ctx=canvas?.getContext('2d')
  if(!canvas||!zone||!ctx)return
  const reduced=window.matchMedia('(prefers-reduced-motion: reduce)')
  const isLight=tone==='light'
  const fill=tone==='light'?'#7b4d78':tone==='geek'?'#8edcff':'#e5c8ff'
  let w=0,h=0,raf=0,lastT=-1e3,px=0,py=0
  let pts:[number,number,number][]=[],waves:{x:number;y:number;t:number;power:number}[]=[]
  const wake=()=>{if(!raf&&!document.hidden)raf=requestAnimationFrame(draw)}
  function draw(now:number){
   raf=0
   if(!ctx)return
   ctx.clearRect(0,0,w,h)
   waves=waves.filter(v=>now-v.t<1500)
   const active=now-lastT<900
   ctx.fillStyle=fill
   for(const [x,y,base] of pts){
    let lift=0,dx=0,dy=0
    for(const v of waves){
     const age=(now-v.t)/1000,dist=Math.hypot(x-v.x,y-v.y)
     const front=age*125,band=Math.exp(-((dist-front)*(dist-front))/460),fade=Math.exp(-age*2.1)*v.power
     const wave=Math.sin((dist-front)*.14)*band*fade
     lift+=wave;if(dist>.5){dx+=((x-v.x)/dist)*wave*2.2;dy+=((y-v.y)/dist)*wave*4.2}
    }
    const u=Math.tanh(lift),r=Math.max(.54,1+.55*u)
    ctx.globalAlpha=Math.min(.56,Math.max(.032,base*(isLight?.87:1)*(1+1.23*u)))
    ctx.beginPath();ctx.arc(x+4*Math.tanh(dx/4),y+8.6*Math.tanh(dy/8.6),r,0,Math.PI*2);ctx.fill()
   }
   ctx.globalAlpha=1
   if((waves.length||active)&&!reduced.matches)raf=requestAnimationFrame(draw)
  }
  function layout(){
   if(!canvas||!ctx)return
   const dpr=Math.min(2,window.devicePixelRatio||1)
   w=canvas.clientWidth;h=canvas.clientHeight
   canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr)
   ctx.setTransform(dpr,0,0,dpr,0,0)
   pts=[]
   const step=8.5
   for(let x=(w%step)/2+step/2;x<w;x+=step){
    for(let y=(h%step)/2+step/2;y<h;y+=step){
     const nx=x/Math.max(1,w),radial=Math.min(1,Math.abs(nx-.5)*3.25+.05)
     const edge=Math.min(1,(Math.min(y,h-y)+3)/16)
     pts.push([x,y,(.055+.183*radial)*edge])
    }
   }
   wake()
  }
  function add(x:number,y:number,power=1,t=performance.now()){
   if(reduced.matches)return
   px=x;py=y;lastT=t;waves.push({x,y,t,power});if(waves.length>7)waves.shift();wake()
  }
  function onPointer(e:globalThis.PointerEvent){
   if(reduced.matches||e.pointerType==='touch')return
   const r=canvas!.getBoundingClientRect(),x=e.clientX-r.left,y=e.clientY-r.top,now=performance.now()
   if(e.type==='pointerenter'||e.type==='pointerdown')add(x,y,1.2,now)
   else if(now-lastT>66&&(Math.abs(px-x)+Math.abs(py-y)>4||now-lastT>230))add(x,y,.95,now)
  }
  function onLeave(){lastT=-1e3;waves=[];wake()}
  function onReset(){waves=[];lastT=-1e3;if(raf)cancelAnimationFrame(raf);raf=0;wake()}
  const ro=new ResizeObserver(layout)
  ro.observe(canvas);layout()
  zone.addEventListener('pointerleave',onLeave,{passive:true})
  zone.addEventListener('pointermove',onPointer,{passive:true})
  zone.addEventListener('pointerenter',onPointer,{passive:true})
  zone.addEventListener('pointerdown',onPointer,{passive:true})
  document.addEventListener('visibilitychange',onReset)
  reduced.addEventListener('change',onReset)
  return()=>{
   ro.disconnect();if(raf)cancelAnimationFrame(raf)
   zone.removeEventListener('pointerleave',onLeave)
   zone.removeEventListener('pointermove',onPointer)
   zone.removeEventListener('pointerenter',onPointer)
   zone.removeEventListener('pointerdown',onPointer)
   document.removeEventListener('visibilitychange',onReset)
   reduced.removeEventListener('change',onReset)
  }
 },[tone])
 return <canvas className="activity-field" aria-hidden="true" ref={ref}/>
})

export const Ticker=memo(function Ticker({n}:{n:number|null}){
 const ref=useRef<HTMLSpanElement>(null),last=useRef(0),reduce=useReducedMotion()
 useEffect(()=>{
  if(!ref.current)return
  if(n===null){ref.current.textContent='—';last.current=0;return}
  const format=(v:number)=>{last.current=v;if(ref.current)ref.current.textContent=Math.round(v).toLocaleString('en-US')}
  if(reduce){format(n);return}
  const from=last.current,delta=n-from
  if(Math.abs(delta)<1){format(n);return}
  let raf=0
  const start=performance.now(),dur=360
  const step=(now:number)=>{
   const t=Math.min(1,(now-start)/dur),eased=1-(1-t)*(1-t)*(1-t)
   format(from+delta*eased)
   if(t<1)raf=requestAnimationFrame(step)
  }
  raf=requestAnimationFrame(step)
  return()=>cancelAnimationFrame(raf)
 },[n,reduce])
 return <span ref={ref} aria-label={n===null?'待核实':String(n)}>—</span>
})

export const Card=memo(function Card({id,family,title,code,sub,active,status,phase,children,extra,meta,onOpen}:{id:string;family:string;title:string;code:string;sub:string;active:boolean;status:string;phase?:string;children?:ReactNode;extra?:ReactNode;meta?:ReactNode;onOpen?:()=>void}){
 const reduce=useReducedMotion(),isMobile=useMedia('(max-width: 890px)'),tone=useThemeTone()
 const rect=useRef<DOMRect|null>(null),raf=useRef(0),pos=useRef<{x:number;y:number;w:number;h:number}|null>(null)
 const [hovered,setHovered]=useState(false)
 const [artFamily,color]=spriteFamily(family)
 useLayoutEffect(()=>{window.dispatchEvent(new Event('hud-layout'))},[active])
 useEffect(()=>()=>{if(raf.current)cancelAnimationFrame(raf.current)},[])
 function enter(e:PointerEvent<HTMLElement>){if(e.pointerType!=='touch')setHovered(true);if(!reduce)rect.current=e.currentTarget.getBoundingClientRect()}
 function move(e:PointerEvent<HTMLElement>){
  if(reduce)return
  const el=e.currentTarget,r=rect.current??el.getBoundingClientRect()
  rect.current=r
  pos.current={x:e.clientX-r.left,y:e.clientY-r.top,w:r.width||1,h:r.height||1}
  if(!raf.current){
   raf.current=requestAnimationFrame(()=>{
    raf.current=0
    const p=pos.current;if(!p)return
    el.style.setProperty('--x',p.x+'px')
    el.style.setProperty('--y',p.y+'px')
    el.style.setProperty('--dx',((p.x/p.w-.5)*6)+'px')
    el.style.setProperty('--dy',((p.y/p.h-.5)*3)+'px')
   })
  }
 }
 function handleClick(e:MouseEvent<HTMLElement>){
  if(!onOpen)return
  if((e.target as Element).closest('button,a,input,select'))return
  onOpen()
 }
 const expr=active?'full':hovered?'happy':phase==='working'?'focus':phase==='pass'?'happy':undefined
 return <article data-node={id} data-family={artFamily}
  onPointerEnter={enter} onPointerLeave={()=>{setHovered(false);rect.current=null}} onPointerMove={move} onClick={handleClick}
  className={'unit '+(active?'stage':'strip')+(onOpen?' is-clickable':'')+(hovered?' is-hovered':'')}
  style={{'--unit':color} as CSSProperties}
  title={onOpen?'点击立绘或卡片直接进入 '+title+' 线程对话':undefined}>
  <div className="unit-surface" aria-hidden="true">
   {active&&!isMobile&&<PortraitRipple tone={tone} accent={color}/>}
   <div className="spot"/>
   <div className="unit-reticle"/>
   {active&&!isMobile&&<svg className="stage-halo" viewBox="0 0 180 180" fill="none" stroke="currentColor">
    <g className="halo-spin">
     <circle cx="90" cy="90" r="72" strokeWidth="1" strokeDasharray="28 10 6 10"/>
     <circle cx="90" cy="90" r="58" strokeWidth=".7" strokeDasharray="2 6" opacity=".75"/>
    </g>
    <path d="M90 8v10M90 162v10M8 90h10M162 90h10" strokeWidth="1.1" opacity=".85"/>
   </svg>}
  </div>
  <Art family={family} expression={expr} className={'character'+(hovered?' is-happy':'')}/>
  <div className="unit-copy"><div className="unit-meta"><div className="unit-code"><i/>{code}</div>{meta}</div><div className="name-line"><h3>{title}</h3>{extra}</div><p title={sub}>{sub}</p>
  {children}</div><span className={'unit-status '+(active?'is-on':'')}><i/>{status}</span>
 </article>
})

type Link={from:string;to:string;color:string;live:boolean;rail?:boolean}
const touches=(l:Link,id:string|null)=>id===l.from||id===l.to
const nodeAt=(el:EventTarget|null)=>el instanceof Element?el.closest<HTMLElement>('[data-node]')?.dataset.node??null:null

export function Topology({links,children}:{links:Link[];children:ReactNode}){
 const root=useRef<HTMLDivElement>(null),[hoveredNode,hover]=useState<string|null>(null),[keyboardNode,focus]=useState<string|null>(null)
 const focusedNode=hoveredNode??keyboardNode
 useLayoutEffect(()=>{
   const lit=new Set([focusedNode])
   for(const l of links)if(touches(l,focusedNode)){lit.add(l.from);lit.add(l.to)}
   root.current?.querySelectorAll<HTMLElement>('[data-node]').forEach(el=>el.toggleAttribute('data-linked',lit.has(el.dataset.node!)))
 },[links,focusedNode])
 return <div ref={root} className="topology is-revised" data-focus={focusedNode??undefined}
   onPointerOver={e=>{if(e.pointerType!=='touch'){focus(null);hover(nodeAt(e.target))}}} onPointerLeave={()=>hover(null)}
   onFocusIn={e=>{if(e.target instanceof Element&&e.target.matches(':focus-visible')){hover(null);focus(nodeAt(e.target))}}} onFocusOut={()=>focus(null)}>
   <Beams links={links} focusedNode={focusedNode}/>{children}
 </div>
}

// 45° PCB / mecha bus routing echoing the chamfered cards.
export function beamGeo(l:Link,a:DOMRect,z:DOMRect,b:DOMRect,stacked:boolean){
 const outside=l.rail&&stacked,forward=a.left<z.left
 const x=(outside||forward?a.right:a.left)-b.left,tx=(outside||!forward?z.right:z.left)-b.left
 let y=a.top-b.top+a.height/2,ty=z.top-b.top+z.height/2
 if(l.to==='ts')y=Math.max(a.top-b.top+10,Math.min(a.bottom-b.top-10,ty))
 if(l.from==='ts')ty=Math.max(z.top-b.top+10,Math.min(z.bottom-b.top-10,y))
 const mid=outside?Math.max(x,tx)+8:(x+tx)/2
 let d:string
 if(l.rail){
  const r=Math.min(8,Math.abs(mid-x),Math.abs(tx-mid),Math.abs(ty-y)/2)
  const dx=Math.sign(mid-x)*r,dy=Math.sign(ty-y)*r,exit=Math.sign(tx-mid)*r
  d=`M ${x} ${y} H ${mid-dx} L ${mid} ${y+dy} V ${ty-dy} L ${mid+exit} ${ty} H ${tx}`
 }else{
  const adx=Math.abs(tx-x),ady=Math.abs(ty-y),dir=Math.sign(tx-x)||1,sdy=Math.sign(ty-y)||1
  if(ady<2)d=`M ${x} ${y} H ${tx}`
  else if(ady<=adx-12){
   const half=ady/2
   d=`M ${x} ${y} H ${(mid-dir*half).toFixed(1)} L ${(mid+dir*half).toFixed(1)} ${ty} H ${tx}`
  }else{
   const step=Math.max(4,Math.min(10,adx*.245))
   d=`M ${x} ${y} H ${(mid-dir*step).toFixed(1)} L ${mid.toFixed(1)} ${(y+sdy*step).toFixed(1)} V ${(ty-sdy*step).toFixed(1)} L ${(mid+dir*step).toFixed(1)} ${ty} H ${tx}`
  }
 }
 return {d,x,y,tx,ty}
}

function diamond(cx:number,cy:number,r=3.1){
 return `${cx.toFixed(1)},${(cy-r).toFixed(1)} ${(cx+r).toFixed(1)},${cy.toFixed(1)} ${cx.toFixed(1)},${(cy+r).toFixed(1)} ${(cx-r).toFixed(1)},${cy.toFixed(1)}`
}

export const Beams=memo(function Beams({links,focusedNode}:{links:Link[];focusedNode:string|null}){
 const svg=useRef<SVGSVGElement>(null),[paths,setPaths]=useState<(Link&{d:string;x:number;y:number;tx:number;ty:number})[]>([])
 const reduced=useReducedMotion()
 useLayoutEffect(()=>{const box=svg.current?.parentElement;if(!box)return; let raf=0,follow=0
 const nodes=new Map(Array.from(box.querySelectorAll<HTMLElement>('[data-node]'),el=>[el.dataset.node,el]))
 const stacked=window.matchMedia('(max-width:890px)')
 function draw(){if(!box)return;const b=box.getBoundingClientRect();const result=links.flatMap(l=>{
   const pick=(id:string)=>id==='ts'?nodes.get(id)?.querySelector<HTMLElement>('.orb')??nodes.get(id):nodes.get(id)
   const a=pick(l.from),z=pick(l.to)
   return a&&z?[{...l,...beamGeo(l,a.getBoundingClientRect(),z.getBoundingClientRect(),b,stacked.matches)}]:[]
 });setPaths(prev=>prev.length===result.length&&prev.every((p,i)=>p.d===result[i].d&&p.from===result[i].from&&p.to===result[i].to&&p.live===result[i].live&&p.color===result[i].color)?prev:result)}
 function schedule(){
  if(raf)return
  raf=requestAnimationFrame(()=>{raf=0;draw();if(follow)clearTimeout(follow);follow=window.setTimeout(draw,90)})
 }
 const ro=new ResizeObserver(schedule);ro.observe(box);box.querySelectorAll('[data-node]').forEach(n=>ro.observe(n))
 window.addEventListener('hud-layout',schedule);window.addEventListener('resize',schedule);draw()
 return()=>{ro.disconnect();cancelAnimationFrame(raf);if(follow)clearTimeout(follow);window.removeEventListener('hud-layout',schedule);window.removeEventListener('resize',schedule)}},[links])
 return <svg className="beams" ref={svg} aria-hidden="true">{paths.map((l,i)=>{
   const relay=l.to==='ts'||l.from==='ts'
   const connected=touches(l,focusedNode)
   if(!l.live&&!connected)return null
   return <g key={l.from+':'+l.to} data-from={l.from} data-to={l.to} data-live={l.live} className={l.rail?'ingress-rail':undefined}
     opacity={focusedNode && !connected ? 0.14 : 1} fill="none" stroke={l.color} strokeLinejoin="miter" strokeLinecap="square">
     {l.live&&<path className="beam-halo" d={l.d} strokeWidth={5.5} opacity={.16}/>}
     <path className="beam-core" d={l.d} strokeWidth={l.live?1.85:1.35} strokeDasharray={l.live?undefined:'4 4'}/>
     {l.live&&relay
      ?<g className="relay-mark">
        <polygon points={diamond(l.from==='ts'?l.tx:l.x,l.from==='ts'?l.ty:l.y,4.6)} fill={l.color} strokeWidth={.9}/>
        <path transform={`translate(${((l.x+l.tx)/2-6).toFixed(1)},${((l.y+l.ty)/2).toFixed(1)})`} d="M0 -4L4 0 0 4M7 -4L11 0 7 4" strokeWidth={2} strokeLinecap="square"/>
      </g>
      :<>
        <polygon className="beam-pad" points={diamond(l.x,l.y,l.live?3.2:2.6)} fill={l.live?l.color:'var(--bg)'} stroke={l.color} strokeWidth={1.2}/>
        <polygon className="beam-pad" points={diamond(l.tx,l.ty,l.live?3.2:2.6)} fill={l.live?l.color:'var(--bg)'} stroke={l.color} strokeWidth={1.2}/>
        {l.live&&!reduced&&<circle r="2.7" fill={l.color} stroke="none"><animateMotion {...{path:l.d}} dur={(1.9+i*.21)+'s'} repeatCount="indefinite"/></circle>}
      </>}
   </g>
 })}</svg>
})

export const Section=memo(function Section({n,name,aside}:{n:string;name:string;aside?:string}){return <div className="section-label"><b>{n}</b><span>/ {name}</span><i/>{aside&&<small>{aside}</small>}</div>})
