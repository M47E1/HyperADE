import type { Message } from './types';

export type StreamMessage = { id: string; text: string; replay?: string };

function overlap(snapshot: string, replay: string) {
  if (snapshot.includes(replay)) return replay.length;
  // Find the longest overlapping suffix in linear time, even for repeated text.
  const count = Math.min(snapshot.length, replay.length);
  const prefix = new Uint32Array(count);
  for (let i = 1, j = 0; i < count; i++) {
    while (j && replay[i] !== replay[j]) j = prefix[j - 1];
    prefix[i] = replay[i] === replay[j] ? ++j : j;
  }
  let matched = 0;
  for (let i = snapshot.length - count; i < snapshot.length; i++) {
    while (matched && snapshot[i] !== replay[matched]) matched = prefix[matched - 1];
    if (snapshot[i] === replay[matched]) matched++;
  }
  return matched;
}

export function visibleMessages(history: Message[] | undefined, prompt: string | undefined, messages: StreamMessage[]) {
  if (!prompt && !messages.length) return history ?? [];
  const rows = [...(history ?? [])];
  let lastUser = rows.length - 1;
  while (lastUser >= 0 && rows[lastUser].role !== 'user') lastUser--;
  const needsPrompt = Boolean(prompt && prompt !== rows[lastUser]?.text);
  if (needsPrompt && prompt) rows.push({ role: 'user', text: prompt });
  let from = needsPrompt ? rows.length : lastUser + 1;
  for (const { id, text, replay } of messages) {
    const index = rows.findIndex((row, i) => i >= from && row.role === 'assistant' && (row.id === id ||
      (row.text && (replay ? !row.id && overlap(row.text, replay) > 0 :
        row.text.startsWith(text) || text.startsWith(row.text)))));
    if (index < 0) { rows.push({ id, role: 'assistant', text: (replay ?? '') + text }); from = rows.length; }
    else {
      const snapshot = rows[index].text;
      const merged = replay ? snapshot + replay.slice(overlap(snapshot, replay)) + text :
        text.length > snapshot.length ? text : snapshot;
      if (merged !== snapshot) rows[index] = { ...rows[index], text: merged };
      from = index + 1;
    }
  }
  return rows;
}

function flow(code:string){
 const [header,...lines]=code.trim().split(/[;\n]+/).map(s=>s.trim())
 if(!/^(graph|flowchart)\s+(TD|TB|LR)$/.test(header))return
 const steps=new Map<string,string>()
 let last=''
 for(const line of lines){
  if(!line)continue
  const nodes=line.split('-->')
  if(nodes.length<2)return
  for(const [i,node] of nodes.entries()){
   const m=/^([\w\u3400-\u9fff-]+)(?:\[([^[\]<>{}]{1,80})\])?$/.exec(node.trim())
   if(!m)return
   const [,id,label]=m
   if(!i&&last){
    if(id!==last||label&&label!==steps.get(id))return
    continue
   }
   if(steps.has(id)||steps.size===12)return
   steps.set(id,label||id)
   last=id
  }
 }
 if(steps.size)return [...steps.values()]
}

type Block=string|{code:string;steps?:string[]}|{head:string[];rows:string[][]}
function cells(line:string){
 return line.trim().replace(/^\||\|$/g,'').split('|').map(s=>s.trim())
}
export function replyBlocks(text:string){
 const lines=text.split('\n'),blocks:Block[]=[]
 let i=0,start=0
 function flush(){if(i>start)blocks.push(lines.slice(start,i).join('\n'))}
 while(i<lines.length){
  const line=lines[i],fence=/^(`{3,}|~{3,})([^`]*)$/.exec(line.trim())
  if(fence&&i+1<lines.length){
   flush()
   const begin=++i
   while(i<lines.length){
    const end=lines[i].trim()
    if(end.startsWith(fence[1])&&/^(`+|~+)$/.test(end))break
    i++
   }
   const code=lines.slice(begin,i).join('\n')+(i<lines.length&&i>begin?'\n':'')
   blocks.push({code,steps:fence[2].trim()==='mermaid'?flow(code):undefined})
   if(i<lines.length)i++
   start=i
   continue
  }
  if(line.includes('|')&&lines[i+1]?.includes('---')){
   const head=cells(line),rule=cells(lines[i+1])
   if(head.length>1&&head.length===rule.length&&rule.every(s=>/^:?-{3,}:?$/.test(s))){
    flush()
    const rows:string[][]=[]
    i+=2
    while(i<lines.length&&lines[i].includes('|')){
     const row=cells(lines[i])
     if(row.length!==head.length)break
     rows.push(row)
     i++
    }
    blocks.push({head,rows})
    start=i
    continue
   }
  }
  i++
 }
 flush()
 return blocks
}
