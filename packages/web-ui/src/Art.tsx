import {useState,type ReactNode} from './kit'
import {useStore} from './state'
import {spriteFamily,spriteUrl,type Expression} from './types'

type Props={family:string;expression?:Expression;className?:string}
export function Emblem({family,className}:{family:string;className:string}){
 const code=family.replace(/[-_]/g,'').slice(0,4).toUpperCase()
 return <svg aria-hidden="true" className={className+' emblem'} viewBox="0 0 180 180" data-emblem={family}>
 <g fill="none" stroke="currentColor">
 <path opacity=".35" d="M5 48V30l22-22h24m78 0h24l19 19v24M8 129v22l22 21h21m78 0h21l22-22v-21"/>
 <g className="core-dial"><circle cx="90" cy="90" r="74" strokeDasharray="1 5.46" strokeWidth="5"/><circle cx="90" cy="90" r="65" strokeDasharray="57 13 8 24" strokeWidth="2"/></g>
 <path className="strip-trace" d="M0 94h32l12-12h20l10 10h32l8-8h21l12 12h33" strokeDasharray="12 180" strokeWidth="2"/><path opacity=".5" d="M90 26l55 32v64l-55 32-55-32V58zM14 90h29m94 0h29M90 14v19m0 114v19"/>
 <path d="M90 37l38 34-38 53-38-53z" fill="currentColor" fillOpacity=".12"/><path d="M90 47l26 26-26 36-26-36zM64 73h52M90 47v62"/>
 <path d="m90 59 12 14-12 19-12-19z" fill="currentColor" fillOpacity=".55"/><path d="m90 63 7 10-7 12-7-12z" fill="currentColor"/>
 <path d="M71 124h38l9 10-9 10H71l-9-10z" fill="currentColor" fillOpacity=".18"/>
 </g><text x="90" y="138" textAnchor="middle" fill="currentColor" fontSize="13" fontWeight="800" fontFamily="monospace" letterSpacing="1">{code}</text>
 </svg>
}
export function Art(props:Props){
 const {family,expression,className='character'}=props
 const {sprite_enabled,sprite_mood}=useStore(s=>s.theme)
 const builtin=spriteUrl(sprite_enabled,family,expression??(sprite_mood==='idle'?'smile':sprite_mood))
 const emblem=<Emblem family={spriteFamily(family)[0]} className={className}/>
 return builtin?<Picture key={builtin} src={builtin} className={className} fallback={emblem}/>:emblem
}
function Picture({src,className,fallback}:{src:string;className:string;fallback:ReactNode}){
 const [failed,fail]=useState(false)
 return failed?fallback:<img className={className} src={src} alt="" onError={()=>fail(true)}/>
}

