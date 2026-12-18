import { useEffect, useState } from 'preact/hooks';
import { apiFetch } from '../api';
import { language, t } from '../i18n';

const sections = [
  ['progress', 'digestProgress', 'good'],
  ['stuck', 'digestStuck', 'danger'],
  ['waiting', 'digestWaiting', 'warning'],
] as const;

interface DigestTask {
  id: number;
  node_id: string;
  adapter_id: string;
  thread_id: string;
  state: string;
  title: string;
  updated_at: number;
}

interface Digest {
  progress: DigestTask[];
  stuck: DigestTask[];
  waiting: DigestTask[];
  generated_at: number;
}

function validSection(rows: DigestTask[]) {
  return Array.isArray(rows) && rows.length <= 10 && rows.every(row => row && Number.isInteger(row.id)
    && [row.title, row.thread_id, row.node_id, row.adapter_id].every(value => typeof value === 'string'));
}

export function DigestSections({ digest }: { digest: Digest }) {
  return <div class="stack" style={{ overflowWrap: 'anywhere' }}>
    <small>{t('digestUpdated', { time: new Date(digest.generated_at * 1000).toLocaleTimeString(language) })}</small>
    {sections.map(([key, label, tone]) => <section key={key}>
      <div class="row"><strong>{t(label)}</strong><span class={'badge ' + tone}>{digest[key].length}</span></div>
      {!digest[key].length ? <small>{t('digestEmpty')}</small> : <ul>
        {digest[key].map(task => <li key={task.id}>
          {task.title && task.title !== 'N/A' ? task.title : task.thread_id}
          <small> · {task.node_id} / {task.adapter_id}</small>
          {task.state === 'DONE' && <span class="badge good">{t('digestDone')}</span>}
          {task.state === 'ABORTED' && <span class="badge danger">{t('digestAborted')}</span>}
        </li>)}
      </ul>}
    </section>)}
  </div>;
}

export default function TaskDigest() {
  const [digest, setDigest] = useState<Digest | null>();
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const abort = new AbortController();
    setDigest(undefined);
    void apiFetch<Digest>('/api/tasks/digest', { signal: abort.signal }).then(data => {
      if (!abort.signal.aborted) setDigest(Number.isFinite(data.generated_at)
        && sections.every(([key]) => validSection(data[key])) ? data : null);
    }).catch(() => { if (!abort.signal.aborted) setDigest(null); });
    return () => abort.abort();
  }, [revision]);

  if (digest === undefined) return <p role="status">{t('readingData')}</p>;
  return <>
    {digest ? <DigestSections digest={digest}/> : <p role="status">{t('digestFailed')}</p>}
    <button type="button" onClick={() => setRevision(n => n + 1)}>{t(digest ? 'refresh' : 'retry')}</button>
  </>;
}
