import { useSyncExternalStore } from 'preact/compat';
import { useEffect, useRef, useState } from 'preact/hooks';
import { errorText, filesFromDrop, handoffDrop, MAX_MEDIA_SIZE, readRecent } from '../api';
import { queueHandoff } from '../handoff';
import { cancel, clearFinished, enqueue, getQueue, resume, stageLabel, subscribe } from '../drop';import { CheckIcon, CloseIcon, UploadIcon } from '../openIcons';
import { NodeIcon } from '../ui';
import { getState, nodeAvailability, selectCommander, selectDrop, useStore } from '../state';
import type { DropRecent } from '../types';
import { Notice } from '../ui';
import { useMedia } from '../kit';
import { Activity, Send } from '../icons';
import { ArrowLeftRight, ArrowUp, FolderOpen, RefreshCw, Files } from '../IconsExtra';
import { RefreshButton } from '../RefreshButton';
import { nodeRtt } from '../hud';
import '../ops.css';
import '../replyReader.css';

function formatSize(bytes: number) {
  return bytes >= 2 ** 30 ? `${(bytes / 2 ** 30).toFixed(2)} GiB` : bytes >= 2 ** 20 ? `${(bytes / 2 ** 20).toFixed(2)} MiB`
    : bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} KiB` : `${bytes} B`;
}

export function airlockLabel(name?: string) {
  const chars = Array.from(name?.trim() || '—');
  if (chars.length <= 14) return chars.join('');
  const words = chars.join('').split(/\s+/);
  let compact = '';
  for (const word of words) {
    const next = compact ? compact + ' ' + word : word;
    if (Array.from(next).length > 13) break;
    compact = next;
  }
  return (compact || chars.slice(0, 13).join('')) + '…';
}

function AirlockArt({source,target}:{source?:string;target?:string}){
 return <svg className="airlock-svg" width={310} height={172} viewBox="0 0 310 172" fill="none" aria-hidden="true">
  <path d="M28 24H268L284 40V148H44L28 132Z" stroke="var(--hair)" strokeWidth="1" opacity=".55"/>
  <path d="M22 38V20H40M290 134V152H272" stroke="var(--accent)" strokeWidth="1.6" opacity=".85"/>
  <path d="M56 154H254M76 150V158M116 151V157M155 148V160M194 151V157M234 150V158" stroke="var(--cad)" strokeWidth="1.1" opacity=".5"/>
  <g className="al-ring">
   <circle cx="155" cy="86" r="54" stroke="var(--cad)" strokeWidth="1.1" strokeDasharray="18 8 4 8" opacity=".65"/>
   <circle cx="155" cy="86" r="42" stroke="var(--accent)" strokeWidth="1.4" strokeDasharray="48 18 10 18" opacity=".8"/>
  </g>
  <path d="M125 56H179L189 66V116H135L125 106Z" fill="color-mix(in srgb,var(--accent) 13%,var(--panel))" stroke="var(--accent)" strokeWidth="1.4"/>
  <path d="M135 64H174L181 71V108H142L135 101Z" stroke="var(--second)" strokeWidth="1" opacity=".65"/>
  <g className="al-pulse">
   <path d="M155 62L169 76H160V98H150V76H141Z" fill="var(--accent)"/>
   <path d="M143 105H167" stroke="var(--in)" strokeWidth="2.2"/>
  </g>
  <path d="M46 86H106M204 86H264" stroke="var(--in)" strokeWidth="1.2" strokeDasharray="3 4" opacity=".72"/>
  <polygon points="106,82 110,86 106,90 102,86" fill="var(--accent)"/>
  <polygon points="204,82 208,86 204,90 200,86" fill="var(--in)"/>
  <text x="45" y="78" fill="var(--muted)" fontSize="8.5" fontFamily="var(--mono)" letterSpacing=".15">{airlockLabel(source)}</text>
  <text x="265" y="78" fill="var(--muted)" fontSize="8.5" fontFamily="var(--mono)" letterSpacing=".15" textAnchor="end">{airlockLabel(target)}</text>
 </svg>
}

function RateSpark({values}:{values:number[]}){
 const max=Math.max(1,...values)
 const step=120/Math.max(1,values.length-1)
 const pts=values.map((v,i)=>`${(i*step).toFixed(1)},${(38-(v/max)*32).toFixed(1)}`).join(' ')
 const area=`0,40 ${pts} 120,40`
 return <svg className="mini-rate" viewBox="0 0 120 40" preserveAspectRatio="none" aria-hidden="true">
  <polygon points={area} fill="color-mix(in srgb,var(--mint-ink) 16%,transparent)"/>
  <polyline points={pts} fill="none" stroke="var(--mint-ink)" strokeWidth="1.7" strokeLinejoin="round"/>
 </svg>
}

type RecordMode = 'sent' | 'directory';
type FileRecord = { id: string; name: string; size: number; time: number; node?: string };
export function dropRecordRows(mode: RecordMode, sent: FileRecord[], directory: FileRecord[], query: string) {
  const filter = query.trim().toLocaleLowerCase();
  return (mode === 'sent' ? sent : directory).filter(row => row.name.toLocaleLowerCase().includes(filter))
    .sort((a, b) => b.time - a.time);
}

export default function DropView() {
  const mobile = useMedia('(max-width:890px)');
  const nodes = useStore(state => state.nodes);
  const selected = useStore(state => state.dropNode);
  const epoch = useStore(state => state.epoch);
  const self = useStore(state => state.mesh?.self?.id);
  const icons = useStore(state => state.theme.node_icons);
  const demo = useStore(state => state.demo);
  const jobs = useSyncExternalStore(subscribe, getQueue);
  const source = (demo ? nodes[0] : nodes.find(row => row.id === self)) ?? nodes[0];
  const node = nodes.find(row => row.id === selected && row.drop_enabled);
  const canSend = Boolean(node && node.online !== false);
  const lastDone = jobs.reduce((max, row) => row.node === selected && row.receipt ? Math.max(max, row.id) : max, 0);
  const fileInput = useRef<HTMLInputElement>(null);
  const folderInput = useRef<HTMLInputElement>(null);
  const [error, setError] = useState('');
  const [drag, setDrag] = useState(false);
  const [loadedRecent, setRecent] = useState<{ node: string; data: DropRecent }>();
  const recent = loadedRecent?.node === selected ? loadedRecent?.data : undefined;
  const [recentError, setRecentError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [recordMode, setRecordMode] = useState<RecordMode>('sent');
  const [query, setQuery] = useState('');
  const [handoffTarget, setHandoffTarget] = useState('');
  const [handoffBusy, setHandoffBusy] = useState('');
  const [rates, setRates] = useState<number[]>([]);
  const sending = jobs.find(row => row.stage === 'sending');
  const speed = sending?.speed ?? 0;
  useEffect(() => { setRates([]); }, [epoch]);
  useEffect(() => { setRates(rows => [...rows.slice(-23), speed]); }, [sending?.id, sending?.sent, speed]);

  const delivered = jobs.flatMap(row => row.receipt ? [{ id: `receipt/${row.id}`, name: row.receipt.name,
    size: row.receipt.size, time: row.receipt.saved_at, node: row.nodeName, nodeId: row.node }] : []);
  const directory = (recent?.files ?? []).map(file => ({ ...file, id: `file/${selected}/${file.name}`, time: file.mtime, node: node?.name, nodeId: selected }));
  const receipts = dropRecordRows(recordMode, delivered, directory, query) as (typeof delivered[number])[];
  const agentNodes = nodes.filter(row => row.online !== false && row.adapters.some(a => a.online !== false && a.capabilities?.media !== false));
  const chosenTarget = agentNodes.find(row => row.id === handoffTarget) ?? agentNodes.find(row => row.id === selected) ?? agentNodes[0];
  const chosenAdapter = chosenTarget?.adapters.find(a => a.online !== false && a.capabilities?.media !== false);

  async function sendToCommander(row: typeof delivered[number]) {
    const srcId = row.nodeId || selected;
    if (!srcId || !chosenTarget || !chosenAdapter || handoffBusy) return;
    setHandoffBusy(row.id); setError('');
    try {
      const saved = await handoffDrop({ source_node_id: srcId, target_node_id: chosenTarget.id, filename: row.name });
      queueHandoff({ targetNode: saved.target_node_id, targetAdapter: chosenAdapter.id, media_id: saved.media_id, name: saved.name, size: saved.size, mime: saved.mime, mode: saved.mode });
      selectCommander({ node: chosenTarget.id, adapter: chosenAdapter.id, workspace: '', thread: '' });
      location.hash = '#commander';
    } catch (err) { setError(errorText(err)); }
    finally { setHandoffBusy(''); }
  }

  useEffect(() => {
    setRecent(undefined);
    setRecentError('');
    if (!selected || recordMode !== 'directory') return;
    const abort = new AbortController();
    void readRecent(selected, abort.signal).then(rows => { if (!abort.signal.aborted) setRecent({ node: selected, data: rows }); })
      .catch(error => { if (!abort.signal.aborted) setRecentError(errorText(error)); });
    return () => abort.abort();
  }, [recordMode, selected, lastDone, refresh]);

  function add(files: File[]) {
    if (!node || !canSend) throw new Error('请先选择可收件的在线节点。');
    const available = getState().nodes.some(row => row.id === node.id && row.online !== false && row.drop_enabled);
    if (!available) throw new Error('所选节点已不可收件。');
    enqueue(node.id, node.name, files, epoch);
  }

  function pickFiles(files: FileList | null) {
    setError('');
    try { add(Array.from(files ?? [])); } catch (error) { setError(errorText(error)); }
  }

  const route = demo ? 'SIM LINK' : source?.id === node?.id && node ? '本机'
    : node ? nodeAvailability(node) + ' · RTT ' + nodeRtt(node.rtt_ms) : '等待选定目标';
  const historySize = recent?.files.reduce((sum,file) => sum + file.size,0);
  return <section class={mobile ? 'freight mobile-drop-deck' : 'freight'} aria-label="文件传输口">
    {mobile && <header class="war-banner"><Send className="war-banner-art" size={32}/><div class="war-banner-copy"><small>DROP V2 / AIRLOCK</small><h2>文件传输口</h2></div></header>}
    <section class="readiness">
      <div class="read-link">
        <div class="read-device"><NodeIcon src={source && (icons?.[source.id] ?? source.icon)}/>
          <div><b>{source?.name ?? '当前终端'}</b><small>当前终端 / HUB</small></div></div>
        <div class="read-route"><b>{source?.id === node?.id && node ? 'LOCAL' : 'Tailscale'}</b>
          <div class="peer-line"><i/><ArrowLeftRight size={16}/><i/></div><small>{route}</small></div>
        <div class="read-device sink"><NodeIcon src={node && (icons?.[node.id] ?? node.icon)}/>
          <div><b>{node?.name ?? '—'}</b><small>目标节点</small></div></div>
      </div>
      <div class="read-meters">
        <div class="read-metric out"><small><ArrowUp size={13}/> 本次直投</small><strong>{formatSize(jobs.reduce((sum,job) => sum + job.sent,0))}</strong></div>
        <div class="read-metric in"><small><FolderOpen size={13}/> 接收目录</small><strong>{historySize === undefined ? '—' : formatSize(historySize)}</strong></div>
        <div class="read-metric instant"><div><small><Activity size={13}/> 当前速率</small><strong>{speed.toFixed(2)} <em>MiB/s</em></strong></div>
          <RateSpark values={rates.length ? rates : [0,0]}/></div>
      </div>
    </section>
    <div class="freight-work">
    <section class="shipment" aria-label="发送文件">
      <div class="freight-title"><h2>发送文件</h2><small>OUTBOX</small><i/>
        <button type="button" class="airlock-btn" disabled={!canSend} onClick={() => folderInput.current?.click()}><FolderOpen size={12}/>选文件夹</button>
      </div>
      <div class="send-deck">
      <div class="freight-target-bar row wrap" role="group" aria-label="接收节点">
        {nodes.filter(row => row.drop_enabled).map(row => <button key={row.id} type="button" aria-pressed={row.id === selected}
          onClick={() => { selectDrop(row.id); setError(''); }}>{row.name}{row.online === false ? '（离线）' : ''}</button>)}
        {!node && <small>暂无启用接收的节点</small>}
      </div>
      <input ref={fileInput} type="file" multiple hidden disabled={!canSend} onChange={event => {
        pickFiles(event.currentTarget.files); event.currentTarget.value = '';
      }}/>
      <input ref={folderInput} type="file" {...{ webkitdirectory: '' }} multiple hidden disabled={!canSend} onChange={event => {
        pickFiles(event.currentTarget.files); event.currentTarget.value = '';
      }}/>
      <button class={mobile ? 'drop-zone' : 'drop-pad'} type="button" disabled={!canSend}
        onClick={() => fileInput.current?.click()} data-drag={drag} onDragOver={event => {
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = canSend ? 'copy' : 'none';
        if (canSend) setDrag(true);
      }} onDragLeave={event => {
        if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) setDrag(false);
      }} onDrop={event => {
        event.preventDefault(); setDrag(false); setError('');
        if (!event.dataTransfer || !canSend) return;
        void filesFromDrop(event.dataTransfer).then(files => { if (!files.length) throw new Error('未找到可投递的文件。'); add(files); })
          .catch(error => setError(errorText(error)));
      }}>
        {!mobile && <><svg class="dash-cut" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true"><rect x=".5" y="1" width="99" height="98" fill="none" stroke="currentColor" strokeWidth="1.2" strokeDasharray="6 6" vectorEffect="non-scaling-stroke"/></svg><AirlockArt source={source?.name} target={node?.name}/></>}
        <strong>将文件或文件夹拖到这里</strong>
        <span class="drop-cap-pill"><b>流式传输</b> 单文件安全上限 100 GiB · 8 MiB 分块</span>
        <small class="muted">文件夹会递归读取；文件按名称平铺保存。</small>
        <b><UploadIcon/>选择文件</b>
      </button>
      {error && <Notice error>{error}</Notice>}
      <section class="job-bin stack" data-empty={!jobs.length}>
        <div class="jobs-head"><Activity size={14}/><strong>当前传输队列</strong><b>{jobs.length}</b>{jobs.some(row => !row.resumeSessionId && ['done', 'failed', 'cancelled'].includes(row.stage)) &&
          <button type="button" onClick={clearFinished}>清除已结束记录</button>}</div>
        {!jobs.length && <p class="empty">还没有传输任务。</p>}
        {!!jobs.length && <div class="job-stack stack" role="region" aria-label="传输任务" tabIndex={0}>
        {jobs.map(row => <article class="transit-job stack" key={row.id}>
          <div class="row spread"><Files size={15}/><strong class="file-name">{row.receipt?.name || row.name}</strong>
            <span class={`badge ${row.stage === 'failed' ? 'danger' : row.stage === 'done' ? 'good' : ''}`}>{row.stage === 'done' && <CheckIcon/>}{stageLabel[row.stage]}</span></div>
          <div class="row spread wrap"><small>{row.nodeName} · {formatSize(row.sent)} / {formatSize(row.size)}</small>
            {row.stage === 'sending' && <small>{row.speed.toFixed(2)} MiB/s</small>}</div>
          <progress aria-label={`${row.name} 的传输进度`} max={Math.max(1, row.size)} value={row.sent}/>
          {row.message && <small class="muted">{row.message}</small>}
          <div class="row wrap">
            {row.stage === 'failed' && row.resumeSessionId && <button type="button" class="primary"
              disabled={!nodes.some(node => node.id === row.node && node.online !== false && node.drop_enabled)} onClick={() => {
                try { resume(row, epoch); } catch (error) { setError(errorText(error)); }
              }}>继续传输</button>}
            {(row.stage === 'sending' || row.stage === 'queued' || (row.stage === 'failed' && row.resumeSessionId)) &&
              <button type="button" onClick={() => void cancel(row, epoch).catch(error => setError(errorText(error)))}><CloseIcon/>取消传输</button>}
          </div>
        </article>)}
        </div>}
      </section></div>
    </section>
      <section class="flight-log">
        <div class="freight-title"><h2>投递记录</h2><small>FLIGHT LOG</small><i/></div>
        <div class="log-box">
        <div class="log-tabs" role="group" aria-label="记录来源">
          {([['sent', '本次投递记录'], ['directory', '目标接收目录']] as const).map(([id, name]) =>
            <button type="button" key={id} aria-pressed={recordMode === id} onClick={() => setRecordMode(id)}>{name}</button>)}
          {recordMode === 'directory' && <RefreshButton disabled={!selected} onClick={() => setRefresh(value => value + 1)}><RefreshCw size={12}/>刷新目录</RefreshButton>}
        </div>
        <small>{recordMode === 'sent' ? '仅显示本页发起并收到成功回执的投递。' : `${node?.name ?? '未选择节点'} · 目录中的文件不代表本机接收记录。`}</small>
        <input type="search" value={query} onInput={event => setQuery(event.currentTarget.value)} aria-label="搜索文件名" placeholder="搜索文件名…"/>
        {recordMode === 'directory' && agentNodes.length > 1 && <label class="row"><span>交接目标代理节点</span>
          <select value={chosenTarget?.id ?? ''} onChange={e => setHandoffTarget(e.currentTarget.value)}>
            {agentNodes.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}
          </select></label>}
        {recordMode === 'directory' && selected && (recentError ? <Notice error>{recentError}</Notice> : !recent && <Notice>正在读取目标接收目录…</Notice>)}
        {!receipts.length && (recordMode === 'sent' || !selected || recent) && <p class="empty">没有匹配的记录。</p>}
        <div class="log-scroll">{receipts.map(row => <div class="log-row recent-row" key={row.id}>
          <span class="badge">{recordMode === 'sent' ? '已送达' : '文件'}</span>
          <div><strong class="file-name">{row.name}</strong><small>{row.node} · {formatSize(row.size)} · {new Date(row.time * 1000).toLocaleString()}</small></div>
          {recordMode === 'directory' && chosenTarget && row.size <= MAX_MEDIA_SIZE && <button type="button" disabled={Boolean(handoffBusy)}
            onClick={() => void sendToCommander(row)}>{handoffBusy === row.id ? '交接中…' : '送进总指挥'}</button>}
        </div>)}
        </div>
        {recordMode === 'directory' && recent?.truncated && <Notice>接收端只返回了部分最近记录。</Notice>}
      </div></section>
    </div>
  </section>;
}
