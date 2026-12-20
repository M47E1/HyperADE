import { useLayoutEffect, useRef, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import { downloadTaskMade, listThreadTasks, readTaskMade, type MadeArtifact, type TaskSummary } from '../commanderOpsApi';
import { language, t } from '../i18n';
import type { AgentTarget } from '../types';
import { Notice } from '../ui';

function madeError(error: unknown) {
  switch (error instanceof ApiError && error.code) {
    case 'artifact_changed': return t('madeChanged');
    case 'blind_phase_isolated': return t('madeBlind');
    case 'local_task_only': return t('madeLocalOnly');
    case 'workspace_unavailable': return t('madeWorkspaceUnavailable');
    case 'forbidden': return t('madeForbidden');
    case 'not_found': return t('madeNotFound');
    default: return errorText(error);
  }
}

export default function MadeArtifactsDrawer({ target, thread, close }: {
  target: AgentTarget; thread: string; close: () => void;
}) {
  const panel = useRef<HTMLDialogElement>(null);
  const active = useRef<AbortController>();
  const [tasks, setTasks] = useState<TaskSummary[]>([]);
  const [task, setTask] = useState<TaskSummary>();
  const [items, setItems] = useState<MadeArtifact[]>();
  const [error, setError] = useState('');
  const [downloading, setDownloading] = useState('');
  const loading = !items && !error;
  const matchesTarget = (row: TaskSummary | MadeArtifact) =>
    row.node_id === target.node && row.adapter_id === target.adapter;

  async function load(selected?: TaskSummary) {
    active.current?.abort();
    const { signal } = active.current = new AbortController();
    setError(''); setItems(undefined); setDownloading('');
    try {
      if (!selected) {
        const result = await listThreadTasks(target, signal);
        if (signal.aborted) return;
        const rows = result.tasks.filter(row => matchesTarget(row) && row.thread_id === thread)
          .sort((a, b) => b.created_at - a.created_at);
        setTasks(rows);
        selected = task?.id === tasks[0]?.id ? rows[0] : rows.find(row => row.id === task?.id) ?? rows[0];
      }
      setTask(selected);
      if (!selected) { setItems([]); return; }
      const result = await readTaskMade(selected.id, signal);
      if (!signal.aborted) setItems(result.items.filter(matchesTarget));
    } catch (err) { if (!signal.aborted) setError(madeError(err)); }
  }

  useLayoutEffect(() => {
    const dialog = panel.current;
    dialog?.showModal();
    void load();
    return () => { active.current?.abort(); dialog?.close(); };
  }, [target.node, target.adapter, thread]);

  async function download(item: MadeArtifact) {
    const signal = active.current?.signal;
    if (!task || downloading || !signal || signal.aborted) return;
    setError(''); setDownloading(item.artifact_id);
    try { await downloadTaskMade(task.id, item.artifact_id, item.rel_path, signal); }
    catch (err) { if (!signal.aborted) setError(madeError(err)); }
    finally { if (!signal.aborted) setDownloading(''); }
  }

  return <dialog ref={panel} aria-label={t('madeTitle')} onCancel={e => { e.preventDefault(); close(); }}
    style={{ margin: '0 0 0 auto', width: 'min(480px, 100vw)', height: '100dvh', maxHeight: '100dvh' }}>
    <div class="stack" style={{ height: '100%', display: 'flex', flexDirection: 'column' }}>
      <header class="row spread wrap">
        <h2>{t('madeTitle')}</h2>
        <div class="row">
          <button type="button" disabled={loading || !!downloading} onClick={() => void load()}>{t('madeRefresh')}</button>
          <button type="button" onClick={close}>{t('close')}</button>
        </div>
      </header>
      {task && <label class="field"><span>{t('madeTask')}</span>
        <select value={task.id} disabled={!!downloading || tasks.length < 2} onChange={e => {
          const id = e.currentTarget.value;
          void load(tasks.find(row => row.id === id));
        }}>
          {tasks.map(row => <option key={row.id} value={row.id}>{row.id} · {row.state}</option>)}
        </select>
      </label>}
      {error && <Notice error>{error}</Notice>}
      {loading && <p role="status">{t('readingData')}</p>}
      {!error && items?.length === 0 && <p class="muted" role="status">{t(task ? 'madeEmpty' : 'madeNoTasks')}</p>}
      <div class="stack" style={{ overflow: 'auto', minHeight: 0 }}>
        {items?.map(item => <article key={item.artifact_id} class="panel stack">
          <strong style={{ overflowWrap: 'anywhere' }}>{item.rel_path}</strong>
          <div class="row spread wrap">
            <small>{t('madeBytes', { size: item.size_bytes.toLocaleString(language) })} · <code title={item.sha256}>
              SHA-256 {item.sha256.slice(0, 12)}…
            </code></small>
            <button type="button" class="war-mini-btn" disabled={!!downloading} aria-busy={downloading === item.artifact_id}
              aria-label={t('downloadFile') + ' ' + item.rel_path} onClick={() => void download(item)}>
              {t('download')}{downloading === item.artifact_id && '…'}
            </button>
          </div>
        </article>)}
      </div>
    </div>
  </dialog>;
}
