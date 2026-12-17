import { t as tx, useScope } from './i18n/commander';
import type { ComponentChildren } from 'preact';

import {Component,useMemo,useState} from './kit';
import {ArtifactItem, artifactKind} from './ReplyArtifacts';
import {replyBlocks} from './replyText';

type MediaProps={node:string;preview:(url:string,label:string)=>void};
function safeExternal(url: string) {
  if (!/^https?:\/\//i.test(url) || /[\x00-\x20\x7f\\]/.test(url)) return undefined;
  try {
    const parsed = new URL(url);
    return parsed.origin !== location.origin && !parsed.username && !parsed.password ? parsed.href : undefined;
  } catch { return undefined; }
}


const inline = /\*\*([^*\n]+)\*\*|`([^`\n]+)`|(!?)\[([^\]\n]{0,400})\]\(([^\s()]{1,2048})\)/g;
function formatInline(text: string, node: string, preview: (url: string, label: string) => void): ComponentChildren[] {
  const out: ComponentChildren[] = [];
  let end = 0;
  for (const match of text.matchAll(inline)) {
    const offset = match.index;
    if (offset > end) out.push(text.slice(end, offset));
    end = offset + match[0].length;
    const [, bold, code, image, label, url] = match;
    if (bold) out.push(<strong key={offset}>{bold}</strong>);
    else if (code) out.push(<code key={offset}>{code}</code>);
    else if (artifactKind(url, node)) out.push(<ArtifactItem key={offset} url={url} label={label || tx('reply.generatedArtifact')} node={node} preview={preview}/>);
    else {
      const href = image ? undefined : safeExternal(url);
      out.push(href ? <a key={offset} href={href} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">{label || tx('reply.externalLink')}</a> : label || match[0]);
    }
  }
  out.push(text.slice(end));
  return out;
}


function Code({code,steps}:{code:string;steps?:string[]}){
 const [wrap,setWrap]=useState(true),[showCode,setShowCode]=useState(!steps)
 useScope()
 const [status,setStatus]=useState<'copying' | 'copied' | 'failed'>()
 async function copy(){
  setStatus('copying')
  try{await navigator.clipboard.writeText(code);setStatus('copied')}
  catch{setShowCode(true);setStatus('failed')}
 }
 return <>
  <div className="cmd-viewbar">
   {steps&&<button type="button" onClick={()=>setShowCode(!showCode)}>{showCode?tx('reply.viewFlowchart'):tx('reply.viewCode')}</button>}
   {showCode&&<button type="button" aria-pressed={wrap} onClick={()=>setWrap(!wrap)}>{tx('reply.wordWrap')}</button>}
   <button type="button" disabled={status==='copying'} onClick={copy}>{tx('reply.copyCode')}</button>
   <small role="status">{status && tx(status === 'failed' ? 'reply.copyFailed' : status === 'copied' ? 'reply.copied' : 'reply.copying')}</small>
  </div>
  {steps&&!showCode?<ol aria-label={tx('reply.flowchart')}>{steps.map((step,i)=><li key={i}><span>{step}</span></li>)}</ol>
   :<pre data-wrap={wrap} tabIndex={wrap?undefined:0}><code>{code}</code></pre>}
 </>
}

export function ReplyBody({text,node,preview,streaming=false}:MediaProps&{text:string;streaming?:boolean}){
 const scopeReady = useScope()
 const content=(s:string)=>streaming?s:formatInline(s,node,preview)
 return useMemo(()=>replyBlocks(text).map((b,i)=>{
  if(typeof b==='string')return <div className="reply-prose" key={i}>{content(b)}</div>
  if('code' in b)return streaming?<pre key={i}><code>{b.code}</code></pre>:<Code key={i} {...b}/>
  return <div className="reply-table" key={i} tabIndex={0} role="region" aria-label={tx('reply.scrollableTable')}>
   <table>
    <thead><tr>{b.head.map((s,k)=><th key={k} scope="col">{content(s)}</th>)}</tr></thead>
    <tbody>{b.rows.map((row,j)=><tr key={j}>{row.map((s,k)=><td key={k}>{content(s)}</td>)}</tr>)}</tbody>
   </table>
  </div>
 }),[text,node,preview,streaming,scopeReady])
}

class Reading extends Component<MediaProps&{text:string},{expanded:boolean;raw:boolean}>{
 state={expanded:false,raw:false}
 static getDerivedStateFromError(){return {raw:true}}
 render(){
  const {text,...media}=this.props,{expanded,raw}=this.state
  const long=text.length>2400||text.split('\n',61).length>60
  const folded=long&&!expanded
  return <div className="cmd-message reply-reader">
   <div className="cmd-viewbar">
    {long&&<button type="button" aria-expanded={expanded} onClick={()=>this.setState({expanded:!expanded})}>{expanded?tx('reply.collapseLong'):tx('reply.expandAll')}</button>}
    {!folded&&<button type="button" onClick={()=>this.setState({raw:!raw})}>{raw?tx('reply.viewFormatted'):tx('reply.viewRaw')}</button>}
   </div>
   {folded?<><ReplyBody text={text.slice(0,600).split('\n',12).join('\n')} {...media} streaming/>…</>
    :raw?<p>{text}</p>:<ReplyBody text={text} {...media}/>}
  </div>
 }
}

// Mount instead of the selected, completed assistant body. Do not pass a thread or attachments.
export function ReplyReader({text,streaming,...media}:MediaProps&{text:string;streaming?:boolean}){
 return streaming?<div className="cmd-message reply-reader"><ReplyBody text={text} streaming {...media}/></div>
  :<Reading text={text} {...media}/>;
}
