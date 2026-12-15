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
