import { useSyncExternalStore } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { cancelDrop, DROP_CANCEL, DropInterrupted, errorText, filesFromDrop, readRecent, uploadInChunks } from '../api';
import { CheckIcon, CloseIcon, UploadIcon } from '../icons';
import { NodeIcon } from '../ui';
import { beginWrite, getState, selectDrop, subscribeState, useStore } from '../state';
import type { DropRecent, DropReceipt } from '../types';
import { Notice, PageHeading } from '../ui';

type Stage = 'queued' | 'sending' | 'stopping' | 'done' | 'cancelled' | 'failed';
interface Job {
  id: number;
  node: string;
  nodeName: string;
  name: string;
  size: number;
  sent: number;
  speed: number;
  stage: Stage;
  message?: string;
  receipt?: DropReceipt;
  resumeSessionId?: string;
  file?: File;
}
type UploadTask = { id: number; node: string; file: File; resumeSessionId?: string; abort: AbortController; release: () => void };
const stageLabel: Record<Stage, string> = { queued: '排队', sending: '传输中', stopping: '取消中', done: '已送达', cancelled: '已请求取消', failed: '未完成' };
const queueListeners = new Set<() => void>();
const waiting: UploadTask[] = [];
let queue: Job[] = [];
let active: UploadTask | undefined;
let id = 0;
let queueEpoch = getState().epoch;

function publish(rows: Job[]) { queue = rows; queueListeners.forEach(listener => listener()); }
function patch(id: number, value: Partial<Job>) { publish(queue.map(row => row.id === id ? { ...row, ...value } : row)); }
function subscribe(listener: () => void) { queueListeners.add(listener); return () => { queueListeners.delete(listener); }; }

subscribeState(() => {
  if (queueEpoch === getState().epoch) return;
  queueEpoch = getState().epoch;
  active?.abort.abort();
  const removed = waiting.splice(0);
  publish([]);
  for (const task of removed) task.release();
});

async function drain() {
  if (active) return;
  const task = waiting.shift();
  if (!task) return;
  active = task;
  const start = performance.now();
  let initial: number | undefined;
  patch(task.id, { stage: 'sending' });
  try {
    const receipt = await uploadInChunks(task.node, task.file, task.abort.signal, sent => {
      initial ??= sent;
      patch(task.id, { sent, speed: (sent - initial) / 2 ** 20 / Math.max((performance.now() - start) / 1000, 0.05) });
    }, task.resumeSessionId);
    patch(task.id, { stage: 'done', receipt, file: undefined, resumeSessionId: undefined });
  } catch (error) {
    patch(task.id, task.abort.signal.aborted
      ? { stage: 'cancelled', file: undefined, resumeSessionId: undefined, message: '已停止本地上传；如已发出完成请求，请以接收端记录为准。' }
      : { stage: 'failed', message: errorText(error), ...(error instanceof DropInterrupted
        ? { resumeSessionId: error.resumeSessionId, file: task.file } : { resumeSessionId: undefined, file: undefined }) });
  } finally {
    active = undefined;
    task.release();
    void drain();
  }
}

function enqueue(node: string, nodeName: string, files: File[], epoch: number) {
  if (!files.length) return;
  const rows: Job[] = [];
  for (const file of files) {
    const release = beginWrite(epoch);
    const next = ++id;
    rows.push({ id: next, node, nodeName, name: file.name, size: file.size, sent: 0, speed: 0, stage: 'queued' });
    waiting.push({ id: next, node, file, abort: new AbortController(), release });
  }
  publish([...queue, ...rows]);
  void drain();
}

function resume(row: Job, epoch: number) {
  if (!row.file || !row.resumeSessionId || queue.find(job => job.id === row.id)?.stage !== 'failed') return;
  const release = beginWrite(epoch);
  waiting.push({ id: row.id, node: row.node, file: row.file, resumeSessionId: row.resumeSessionId, abort: new AbortController(), release });
  patch(row.id, { stage: 'queued', message: undefined, speed: 0 });
  void drain();
}

async function cancel(row: Job, epoch: number) {
  const { id } = row;
  const index = waiting.findIndex(task => task.id === id);
  if (index >= 0) {
    const [task] = waiting.splice(index, 1);
    task.release();
    if (!row.resumeSessionId) patch(id, { stage: 'cancelled', message: '尚未开始传输。' });
  } else if (active?.id === id) {
    patch(id, { stage: 'stopping' });
    active.abort.abort(DROP_CANCEL);
    return;
  }
  if (row.resumeSessionId) {
    const release = beginWrite(epoch);
    patch(id, { stage: 'stopping' });
    try {
      await cancelDrop(row.node, row.resumeSessionId);
      patch(id, { stage: 'cancelled', message: '接收端已确认取消。', file: undefined, resumeSessionId: undefined });
    } catch (error) { patch(id, { stage: 'failed', message: `未确认取消：${errorText(error)}` }); }
    finally { release(); }
  }
}

function formatSize(bytes: number) {
  return bytes >= 2 ** 30 ? `${(bytes / 2 ** 30).toFixed(2)} GiB` : bytes >= 2 ** 20 ? `${(bytes / 2 ** 20).toFixed(2)} MiB`
    : bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} KiB` : `${bytes} B`;
}

function RateSpark({ values }: { values: number[] }) {
  const max = Math.max(1, ...values);
  const points = values.map((value, index) => `${index * 112 / Math.max(1, values.length - 1)},${30 - value * 28 / max}`);
  return <svg class="rate-spark" viewBox="0 0 112 32" aria-hidden="true">
    <path d="M0 12h112M0 22h112M0 31h112" class="spark-grid"/>
    <polyline points={points.length > 1 ? points.join(' ') : '0,30 112,30'}/>
  </svg>;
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

function AirlockLabel({ name, x }: { name?: string; x: number }) {
  const label = airlockLabel(name);
  const wide = Array.from(label).reduce((width, glyph) => width + (/^[\x00-\x7f]$/.test(glyph) ? 5.5 : 9), 0) > 94;
  return <g class="al-node-label">
    <path d={`M${x - 53} 49h100l6 6v20h-100l-6-6z`}/>
    <text x={x} y="65" text-anchor="middle" textLength={wide ? 94 : undefined} lengthAdjust={wide ? 'spacingAndGlyphs' : undefined}>{label}</text>
  </g>;
}

function AirlockArt({ source, target }: { source?: string; target?: string }) {
  return <svg class="airlock-svg" viewBox="0 0 320 128" aria-hidden="true" fill="none">
    <path d="M8 32h65l25 26h124l25-26h65M8 90h65l25-26h124l25 26h65" class="al-rail"/>
    <path d="M10 10h300v100H10zM17 17h286v86H17z" stroke="currentColor" opacity=".24" stroke-dasharray="4 5"/>
    <circle cx="160" cy="61" r="38" class="al-ring" stroke-dasharray="2 5" stroke="currentColor"/>
    <path d="m160 34 27 27-27 27-27-27zM144 61h32m-10-10 10 10-10 10" stroke="currentColor" stroke-width="2"/>
    <AirlockLabel x={70} name={source}/>
    <AirlockLabel x={250} name={target}/>
  </svg>;
}

type RecordMode = 'sent' | 'directory';
type FileRecord = { id: string; name: string; size: number; time: number; node?: string };
export function dropRecordRows(mode: RecordMode, sent: FileRecord[], directory: FileRecord[], query: string) {
  const filter = query.trim().toLocaleLowerCase();
  return (mode === 'sent' ? sent : directory).filter(row => row.name.toLocaleLowerCase().includes(filter))
    .sort((a, b) => b.time - a.time);
}

export default function DropView() {
  const nodes = useStore(state => state.nodes);
  const selected = useStore(state => state.dropNode);
  const epoch = useStore(state => state.epoch);
  const self = useStore(state => state.mesh?.self?.id);
  const icons = useStore(state => state.theme.node_icons);
  const demo = useStore(state => state.demo);
  const jobs = useSyncExternalStore(subscribe, () => queue);
  const source = (demo ? nodes[0] : nodes.find(row => row.id === self)) ?? nodes[0];
  const node = nodes.find(row => row.id === selected && row.drop_enabled);
  const canSend = Boolean(node && node.online !== false);
  const lastDone = jobs.reduce((max, row) => row.node === selected && row.receipt ? Math.max(max, row.id) : max, 0);
  const [error, setError] = useState('');
  const [drag, setDrag] = useState(false);
  const [loadedRecent, setRecent] = useState<{ node: string; data: DropRecent }>();
  const recent = loadedRecent?.node === selected ? loadedRecent?.data : undefined;
  const [recentError, setRecentError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [recordMode, setRecordMode] = useState<RecordMode>('sent');
  const [query, setQuery] = useState('');
  const [rates, setRates] = useState<number[]>([]);
  const sending = jobs.find(row => row.stage === 'sending');
  const speed = sending?.speed ?? 0;
  useEffect(() => { setRates([]); }, [epoch]);
  useEffect(() => { setRates(rows => [...rows.slice(-23), speed]); }, [sending?.id, sending?.sent, speed]);

  const delivered = jobs.flatMap(row => row.receipt ? [{ id: `receipt/${row.id}`, name: row.receipt.name,
    size: row.receipt.size, time: row.receipt.saved_at, node: row.nodeName }] : []);
  const directory = (recent?.files ?? []).map(file => ({ ...file, id: `file/${selected}/${file.name}`, time: file.mtime, node: node?.name }));
  const receipts = dropRecordRows(recordMode, delivered, directory, query);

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

  return <section class="page freight stack">
    <PageHeading index="DROP V2 / TACTICAL AIRLOCK" title="文件投递">连续分块 · 可恢复传输 · 接收回执</PageHeading>
    <section class="readiness">
      <div class="airlock-link panel">
        <div><NodeIcon src={source && (icons?.[source.id] ?? source.icon)}/><small>源节点</small><strong>{source?.name ?? '—'}</strong></div>
        <span class="airlock-route"><i/>{demo ? 'SIM LINK' : source?.id === node?.id && node ? '本机' : 'TAILSCALE'}<i/></span>
        <div><NodeIcon src={node && (icons?.[node.id] ?? node.icon)}/><small>目标节点</small><strong>{node?.name ?? '—'}</strong></div>
      </div>
      <div class="airlock-meters">
        <div><small>本次直投</small><b>{formatSize(jobs.reduce((sum, job) => sum + job.sent, 0))}</b></div>
        <div><small>接收目录</small><b title="由节点配置">由目标节点配置</b></div>
        <div><small>当前速率</small><b>{speed.toFixed(2)} MiB/s</b><RateSpark values={rates}/></div>
      </div>
    </section>
    <div class="freight-work">
    <section class="panel shipment stack">
      <div class="freight-title row spread wrap"><h2>直投气闸</h2><span class="eyebrow">OUTBOX // 01</span></div>
      <div class="freight-target-bar row wrap" role="group" aria-label="接收节点">
        {nodes.filter(row => row.drop_enabled).map(row => <button key={row.id} type="button" aria-pressed={row.id === selected}
          onClick={() => { selectDrop(row.id); setError(''); }}>{row.name}{row.online === false ? '（离线）' : ''}</button>)}
        {!node && <small>暂无启用接收的节点</small>}
      </div>
      <div class="drop-pad" data-drag={drag} onDragOver={event => {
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
        <AirlockArt source={source?.name} target={node?.name}/>
        <strong>将文件或文件夹拖到这里</strong>
        <span class="muted">单文件安全上限 100 GiB · 8 MiB 分块</span>
        <small class="muted">文件夹会递归读取；文件按名称平铺保存。</small>
        <div class="row wrap">
        <label class={`file-button ${canSend ? 'primary' : 'file-disabled'}`}>
          <UploadIcon/>选择文件
          <input type="file" multiple disabled={!canSend} onChange={event => {
            const input = event.currentTarget;
            pickFiles(input.files);
            input.value = '';
          }}/>
        </label>
        <label class={`file-button ${canSend ? '' : 'file-disabled'}`}>选择文件夹
          <input type="file" {...{ webkitdirectory: '' }} multiple disabled={!canSend} onChange={event => {
            pickFiles(event.currentTarget.files); event.currentTarget.value = '';
          }}/>
        </label>
        </div>
      </div>
      {error && <Notice error>{error}</Notice>}
      <section class="stack transfer-queue">
        <div class="row spread wrap"><h2>传输队列</h2>{jobs.some(row => !row.resumeSessionId && ['done', 'failed', 'cancelled'].includes(row.stage)) &&
          <button type="button" onClick={() => publish(queue.filter(row => row.resumeSessionId || ['queued', 'sending', 'stopping'].includes(row.stage)))}>清除已结束记录</button>}</div>
        {!jobs.length && <p class="empty">还没有传输任务。</p>}
        {jobs.map(row => <article class="queue-row stack" key={row.id}>
          <div class="row spread"><strong class="file-name">{row.receipt?.name || row.name}</strong>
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
      </section>
    </section>
      <section class="panel flight-log stack">
        <div class="freight-title row spread wrap"><h2>投递记录</h2><span class="eyebrow">FLIGHT LOG</span></div>
        <div class="row wrap" role="group" aria-label="记录来源">
          {([['sent', '本次投递记录'], ['directory', '目标接收目录']] as const).map(([id, name]) =>
            <button type="button" key={id} aria-pressed={recordMode === id} onClick={() => setRecordMode(id)}>{name}</button>)}
          {recordMode === 'directory' && <button type="button" disabled={!selected} onClick={() => setRefresh(value => value + 1)}>刷新目录</button>}
        </div>
        <small>{recordMode === 'sent' ? '仅显示本页发起并收到成功回执的投递。' : `${node?.name ?? '未选择节点'} · 目录中的文件不代表本机接收记录。`}</small>
        <input type="search" value={query} onInput={event => setQuery(event.currentTarget.value)} aria-label="搜索文件名" placeholder="搜索文件名…"/>
        {recordMode === 'directory' && selected && (recentError ? <Notice error>{recentError}</Notice> : !recent && <Notice>正在读取目标接收目录…</Notice>)}
        {!receipts.length && (recordMode === 'sent' || !selected || recent) && <p class="empty">没有匹配的记录。</p>}
        {receipts.map(row => <div class="recent-row" key={row.id}>
          <span class="badge">{recordMode === 'sent' ? '已送达' : '文件'}</span>
          <div><strong class="file-name">{row.name}</strong><small>{row.node} · {formatSize(row.size)} · {new Date(row.time * 1000).toLocaleString()}</small></div>
        </div>)}
        {recordMode === 'directory' && recent?.truncated && <Notice>接收端只返回了部分最近记录。</Notice>}
      </section>
    </div>
  </section>;
}
