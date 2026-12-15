import { useSyncExternalStore } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { cancelDrop, DROP_CANCEL, DropInterrupted, errorText, filesFromDrop, readRecent, uploadInChunks } from '../api';
import { CheckIcon, CloseIcon, UploadIcon } from '../icons';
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

export default function DropView() {
  const nodes = useStore(state => state.nodes);
  const selected = useStore(state => state.dropNode);
  const epoch = useStore(state => state.epoch);
  const jobs = useSyncExternalStore(subscribe, () => queue);
  const node = nodes.find(row => row.id === selected && row.drop_enabled);
  const canSend = Boolean(node && node.online !== false);
  const lastDone = jobs.reduce((max, row) => row.node === selected && row.receipt ? Math.max(max, row.id) : max, 0);
  const [error, setError] = useState('');
  const [drag, setDrag] = useState(false);
  const [recent, setRecent] = useState<DropRecent>();
  const [recentError, setRecentError] = useState('');
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    setRecent(undefined);
    setRecentError('');
    if (!selected) return;
    const abort = new AbortController();
    void readRecent(selected, abort.signal).then(rows => { if (!abort.signal.aborted) setRecent(rows); })
      .catch(error => { if (!abort.signal.aborted) setRecentError(errorText(error)); });
    return () => abort.abort();
  }, [selected, lastDone, refresh]);

  function add(files: File[]) {
    if (!node || !canSend) throw new Error('请先选择可收件的在线节点。');
    const available = getState().nodes.some(row => row.id === node.id && row.online !== false && row.drop_enabled);
    if (!available) throw new Error('所选节点已不可收件。');
    enqueue(node.id, node.name, files, epoch);
  }

  return <section class="page stack">
    <PageHeading index="02 · DROP V2" title="文件投递">单文件最高 100 GiB。每次发送 8 MiB 分块，不把整份文件读入内存。</PageHeading>
    <section class="panel stack">
      <label class="field target-picker"><span>接收节点</span>
        <select value={selected} onChange={event => { selectDrop(event.currentTarget.value); setError(''); }}>
          {!nodes.some(row => row.drop_enabled) && <option value="">暂无启用接收的节点</option>}
          {nodes.filter(row => row.drop_enabled).map(row => <option key={row.id} value={row.id}>{row.name}{row.online === false ? '（离线）' : ''}</option>)}
        </select>
      </label>
      <div class={`drop-zone ${drag ? 'dragging' : ''}`} onDragOver={event => {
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
        <span class="large-icon"><UploadIcon/></span>
        <strong>将文件或文件夹拖到这里</strong>
        <span class="muted">文件夹会递归读取；接收端按文件名平铺保存。</span>
        <label class={`file-button ${canSend ? 'primary' : 'file-disabled'}`}>
          选择文件
          <input type="file" multiple disabled={!canSend} onChange={event => {
            const input = event.currentTarget;
            setError('');
            try { add(Array.from(input.files ?? [])); } catch (error) { setError(errorText(error)); }
            input.value = '';
          }}/>
        </label>
      </div>
      {error && <Notice error>{error}</Notice>}
    </section>
    <div class="split-grid">
      <section class="panel stack">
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
      <section class="panel stack">
        <div class="row spread wrap"><h2>最近接收</h2><button type="button" disabled={!selected} onClick={() => setRefresh(value => value + 1)}>刷新</button></div>
        {!selected ? <p class="empty">选择接收节点后查看。</p> : recentError ? <Notice error>{recentError}</Notice>
          : !recent ? <Notice>正在读取接收记录…</Notice> : !recent.files.length ? <p class="empty">尚无接收记录。</p>
            : recent.files.map(file => <div class="recent-row" key={file.name}>
              <strong class="file-name">{file.name}</strong><small>{formatSize(file.size)} · {new Date(file.mtime * 1000).toLocaleString()}</small>
            </div>)}
        {recent?.truncated && <Notice>接收端只返回了部分最近记录。</Notice>}
      </section>
    </div>
  </section>;
}
