import { t } from './i18n';
import {Component,options,type ComponentChildren,type ComponentType,type JSX} from 'preact'
import {useEffect,useLayoutEffect,useMemo,useRef,useState} from 'preact/hooks'
export {Component,useEffect,useLayoutEffect,useMemo,useRef,useState}
export type {ComponentChildren as ReactNode,JSX} from 'preact'

// Match React DOM semantics for boolean data-*/aria-* and camelCase SVG presentation attrs (zero compat bundle cost).
const SVG_ATTR=/^(?:stroke|fill|text|font|letter)[A-Z]/
const prevVnode=options.vnode
options.vnode=v=>{
 if(typeof v.type==='string'&&v.props){
  const p=v.props as Record<string,unknown>
  for(const k of Object.keys(p)){
   const val=p[k]
   if(typeof val==='boolean'&&(k.startsWith('data-')||k.startsWith('aria-')))p[k]=String(val)
   else if(SVG_ATTR.test(k)){
    p[k.replace(/[A-Z]/g,m=>'-'+m.toLowerCase())]=val
    delete p[k]
   }
  }
 }
 prevVnode?.(v)
}

export type CSSProperties=JSX.CSSProperties
export type MouseEvent<T extends EventTarget=HTMLElement>=JSX.TargetedMouseEvent<T>
export type PointerEvent<T extends EventTarget=HTMLElement>=JSX.TargetedPointerEvent<T>
export type FormEvent<T extends EventTarget=HTMLFormElement>=JSX.TargetedSubmitEvent<T>
export type SVGProps<T extends EventTarget=SVGSVGElement>=JSX.SVGAttributes<T>

export function memo<P>(Comp:ComponentType<P>):ComponentType<P>{return Comp}

export function useMedia(query:string){
 const mq=window.matchMedia(query)
 const [on,set]=useState(()=>mq.matches)
 useEffect(()=>{
  const cb=()=>set(mq.matches)
  set(mq.matches)
  mq.addEventListener('change',cb)
  return()=>mq.removeEventListener('change',cb)
 },[query])
 return on
}

export function useSyncExternalStore<T>(subscribe:(notify:()=>void)=>()=>void,getSnapshot:()=>T):T{
 const value=getSnapshot()
 const [,redraw]=useState(0)
 const check=()=>{if(!Object.is(value,getSnapshot()))redraw(n=>n+1)}
 // Inline selectors can change without replacing the subscription.
 const latest=useRef(check)
 latest.current=check
 useLayoutEffect(()=>{
  const unsubscribe=subscribe(()=>latest.current())
  latest.current()
  return unsubscribe
 },[subscribe])
 return value
}

type Fallback<P>=(props:P)=>ComponentChildren

// Vite remembers stylesheet URLs even after an error, including prefetches and
// dependencies shared by different views. Only retry failed app stylesheets.
const failedStyles=new Map<HTMLLinkElement,Promise<void>|null>()
globalThis.document?.addEventListener('error',({target})=>{
 if(target instanceof HTMLLinkElement&&target.rel==='stylesheet'&&target.href.startsWith(location.origin+'/assets/')){
  failedStyles.set(target,null)
 }
},true)

function retryStyle(link:HTMLLinkElement){
 const next=link.cloneNode() as HTMLLinkElement
 const ready=new Promise<void>((resolve,reject)=>{
  next.onload=()=>{failedStyles.delete(next);resolve()}
  next.onerror=reject
 })
 failedStyles.delete(link)
 failedStyles.set(next,ready)
 link.replaceWith(next)
 return ready
}

export function lazy<P extends object>(loader:()=>Promise<{default:ComponentType<P>}>,fallback?:Fallback<P>){
 return lazyView(()=>loader().then(m=>m.default),fallback)
}

export function lazyView<P extends object>(loader:()=>Promise<ComponentType<P>>,fallback?:Fallback<P>):ComponentType<P>{
 let loaded:ComponentType<P>|null=null
 let pending:Promise<ComponentType<P>>|null=null
 return function Lazy(props:P){
  const [Comp,setComp]=useState<ComponentType<P>|null>(()=>loaded)
  const [failed,setFailed]=useState(false)
  const [attempt,retry]=useState(0)
  useEffect(()=>{
   if(loaded){if(Comp!==loaded)setComp(()=>loaded);return}
   let alive=true
   setFailed(false)
   if(!pending)pending=loader().then(async c=>{
    if(failedStyles.size)await Promise.all([...failedStyles].map(([link,ready])=>ready??retryStyle(link)))
    loaded=c
    return c
   }).catch(err=>{pending=null;throw err})
   void pending.then(c=>{if(alive){setFailed(false);setComp(()=>c)}},()=>{if(alive)setFailed(true)})
   return()=>{alive=false}
  },[attempt])
  if(Comp)return <Comp {...props}/>
  if(failed)return <div className="empty-note" role="alert">{t('moduleError')} <button type="button" onClick={()=>retry(n=>n+1)}>{t('retry')}</button></div>
  return fallback?.(props)??null
 }
}
