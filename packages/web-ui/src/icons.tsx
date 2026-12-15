import type {SVGProps} from './kit'

type IconProps={active?:boolean}
type SvgProps=SVGProps<SVGSVGElement>&{size?:number}

export function ic(d:string){
 return function I({size=16,fill='none',stroke='currentColor',strokeWidth=2,...rest}:SvgProps){
  return <svg width={size} height={size} viewBox="0 0 24 24" fill={fill} stroke={stroke} strokeWidth={strokeWidth} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" {...rest}><path d={d}/></svg>
 }
}

export function TopoIcon({active}:IconProps){
 return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={active?1.75:1.6} strokeLinecap="round" aria-hidden="true">
  <line x1="6.5" y1="7.5" x2="17.5" y2="6.5" opacity={active?1:.55}/>
  <line x1="6.5" y1="7.5" x2="12" y2="17.5" opacity={active?1:.55}/>
  <line x1="17.5" y1="6.5" x2="12" y2="17.5" opacity={active?1:.55}/>
  <circle cx="6.5" cy="7.5" r={active?2.4:2.2} fill={active?'currentColor':'var(--bg)'}/>
  <circle cx="17.5" cy="6.5" r={active?2.4:2.2} fill="var(--bg)"/>
  <circle cx="12" cy="17.5" r={active?2.4:2.2} fill={active?'currentColor':'var(--bg)'}/>
  <circle cx="12" cy="11" r={active?1.5:1.2} fill="currentColor" stroke="none"/>
 </svg>
}

export function CmdIcon({active}:IconProps){
 return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={active?1.75:1.6} strokeLinecap="round" aria-hidden="true">
  <circle cx="12" cy="12" r="8" fill={active?'currentColor':'none'} fillOpacity={active?.14:0} opacity={active?1:.48}/>
  <circle cx="12" cy="12" r={active?3.3:3.1} fill={active?'currentColor':'none'}/>
  <line x1="12" y1="2.5" x2="12" y2="5.5"/><line x1="12" y1="18.5" x2="12" y2="21.5"/>
  <line x1="2.5" y1="12" x2="5.5" y2="12"/><line x1="18.5" y1="12" x2="21.5" y2="12"/>
 </svg>
}

/* Minimal shell-only icons (all page-specific icons live in IconsExtra.tsx) */
export const Activity=ic('M22 12h-2.5l-2.5 7-4-14-3 7H2')
export const ChatIcon=ic('M12 6V2H8M8 18l-4 4V8a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2ZM9 11v2M15 11v2')
export const Check=ic('M20 6 9 17l-5-5')
export const Copy=ic('M8 8h12a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H10a2 2 0 0 1-2-2V10a2 2 0 0 1 2-2M4 16a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2')
export const FeedIcon=ic('M4 22h16a2 2 0 0 0 2-2V4a2 2 0 0 0-2-2H8a2 2 0 0 0-2 2v16a2 2 0 0 1-2 2Zm0 0a2 2 0 0 1-2-2v-9h4M10 7h8M10 11h8M10 15h5')
export const LayoutGrid=ic('M3 3h7v7H3ZM14 3h7v7h-7ZM14 14h7v7h-7ZM3 14h7v7H3Z')
export const Minus=ic('M5 12h14')
export const Send=ic('M22 2 11 13M22 2l-7 20-4-9-9-4Z')
export const ShieldCheck=ic('M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10ZM9 12l2 2 4-4')
export const Sparkles=ic('M12 3l1.9 5.8L20 11l-6.1 2.2L12 19l-1.9-5.8L4 11l6.1-2.2ZM5 3v4M3 5h4M19 17v4M17 19h4')
export const Square=ic('M4 4h16v16H4Z')
export const X=ic('M18 6 6 18M6 6l12 12')
