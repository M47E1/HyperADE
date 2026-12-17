import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import {
  addDropClip, clipBytes, copyDropText, deleteDropClip, dropDownloadPath, dropEndpointUnsupported,
  dropWriteAvailability, MAX_CLIP_BYTES, readDropClips, readDropOutbox, revokeDropShare, shareDropFile, withDropDeadline,
} from '../dropApi';
import type { DropClip, DropOutboxItem } from '../dropApi';
import { t as tx } from '../i18n/drop';
import { useLocale } from '../i18n';
import { beginWrite, getState } from '../state';
import { Notice } from '../ui';

const DropShareQrModal = lazy(() => import('./DropShareQrModal'));

async function dropWrite<T>(epoch: number, run: (signal: AbortSignal) => Promise<T>) {
  if (getState().demo) throw new Error(tx('drop.demoWritesDisabled'));
  const release = beginWrite(epoch);
  try { return await withDropDeadline(10_000, run); }
  finally { release(); }
}

export function useDropShares(node: string, epoch: number, online: boolean, demo: boolean, switching: boolean,
  refresh: number, autoShares: number) {
  const scope = JSON.stringify([epoch, node]);
  const [result, setResult] = useState<{ scope: string; items?: DropOutboxItem[]; issue?: 'unsupported' | 'failed' }>();
  const [activity, setActivity] = useState<{ scope: string; busy?: boolean; note?: 'shared' | 'revoked' | 'failed' }>();
  const [version, setVersion] = useState(0);
  const current = result?.scope === scope ? result : undefined;
  const action = activity?.scope === scope ? activity : undefined;
  const writable = dropWriteAvailability(demo, switching, online && Boolean(current?.items) && !current?.issue).outbox;

  useEffect(() => {
    if (!node || !online || switching) return;
    const abort = new AbortController();
    void withDropDeadline(10_000, signal => readDropOutbox(node, signal), abort.signal)
      .then(({ items }) => {
        if (!Array.isArray(items)) throw new TypeError();
        if (!abort.signal.aborted) setResult({ scope, items });
      })
      .catch(error => {
        if (abort.signal.aborted) return;
        setResult(old => {
          const previous = old?.scope === scope ? old : undefined;
          return dropEndpointUnsupported(error) || previous?.issue === 'unsupported'
            ? { scope, issue: 'unsupported' } : { scope, items: previous?.items, issue: 'failed' };
        });
      });
    return () => abort.abort();
  }, [scope, online, switching, refresh, version, autoShares]);

  async function change(kind: 'shared' | 'revoked', value: string) {
    if (!writable || activity?.busy || getState().dropNode !== node) return;
    setActivity({ scope, busy: true });
    try {
      if (kind === 'shared') {
        await dropWrite(epoch, signal => shareDropFile(node, { source: 'drop', name: value }, signal));
      } else {
        await dropWrite(epoch, signal => revokeDropShare(node, value, signal));
        setResult(old => old?.scope === scope ? { ...old, items: old.items?.filter(item => item.share_id !== value) } : old);
      }
      setActivity({ scope, note: kind });
    } catch { setActivity({ scope, note: 'failed' }); }
    finally { setVersion(value => value + 1); }
  }

  return {
    items: current?.items ?? [], loading: online && !current,
    failed: current?.issue === 'failed', unsupported: current?.issue === 'unsupported', writable,
    busy: Boolean(activity?.busy), note: action?.note,
    share: (name: string) => change('shared', name), revoke: (id: string) => change('revoked', id),
  };
}

type Shares = ReturnType<typeof useDropShares>;
export function DropShareFeedback({ shares }: { shares: Shares }) {
  return shares.note && <Notice error={shares.note === 'failed'}>{
    tx(shares.note === 'shared' ? 'drop.shareCreated' : shares.note === 'revoked' ? 'drop.shareRevoked' : 'drop.shareWriteFailed')
  }</Notice>;
}

export function DropOutbox({ node, shares, online, demo, query, formatSize }: {
  node: string; shares: Shares; online: boolean; demo: boolean; query: string; formatSize: (bytes: number) => string;
}) {
  const [qr, setQr] = useState('');
  const [now, setNow] = useState(Date.now);
  const locale = useLocale();
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const active = shares.items.filter(item => item.expires_at * 1000 > now);
  const selected = active.find(item => item.share_id === qr);
  const rows = active.filter(item => item.name.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()))
    .sort((a, b) => b.created_at - a.created_at);
  return <div class="drop-exchange-stack drop-outbox">
    {!online ? <Notice>{tx('drop.shareNeedsNode')}</Notice>
      : shares.loading ? <Notice>{tx('drop.outboxLoading')}</Notice>
      : shares.unsupported ? <Notice>{tx('drop.outboxUnsupported')}</Notice>
      : shares.failed ? <Notice error>{tx('drop.outboxUnavailable')}</Notice> : null}
    {!rows.length && online && !shares.loading && !shares.failed && !shares.unsupported && <Notice>{tx('drop.outboxEmpty')}</Notice>}
    {!!rows.length && <p class="muted">{tx(demo ? 'drop.demoWritesDisabled' : 'drop.pushUnavailable')}</p>}
    {!!rows.length && <ul class="drop-exchange-stack">
      {rows.map(item => {
        const expiry = new Date(item.expires_at * 1000);
        return <li key={item.share_id} class="drop-exchange-card stack">
          <strong>{item.name}</strong>
          <div class="row wrap">
            <small class="badge">{formatSize(item.size)}</small>
            <time class="muted" dateTime={expiry.toISOString()}>{tx('drop.shareExpires', { time: expiry.toLocaleString(locale) })}</time>
          </div>
          <div class="drop-exchange-actions row wrap">
            <a class="drop-download" href={dropDownloadPath(node, item.share_id)} download={item.name}
              referrerPolicy="no-referrer">{tx('drop.download')}</a>
            <button type="button" onClick={() => setQr(item.share_id)}>{tx('drop.openQr')}</button>
            <button type="button" disabled title={tx(demo ? 'drop.demoWritesDisabled' : 'drop.pushUnavailable')}>{tx('drop.pushPhone')}</button>
            <button type="button" disabled={!shares.writable || shares.busy}
              onClick={() => void shares.revoke(item.share_id)}>{tx('drop.revokeShare')}</button>
          </div>
        </li>;
      })}
    </ul>}
    {selected && <Suspense fallback={<Notice>{tx('drop.qrLoading')}</Notice>}>
      <DropShareQrModal node={node} item={selected} close={() => setQr('')}/>
    </Suspense>}
  </div>;
}

export function DropClips({ epoch, demo, switching }: { epoch: number; demo: boolean; switching: boolean }) {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<DropClip[]>();
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [loadStatus, setLoadStatus] = useState<'loading' | 'ready' | 'failed' | 'unsupported'>('loading');
  const [writeError, setWriteError] = useState(false);
  const [version, setVersion] = useState(0);
  const [copied, setCopied] = useState<{ id: string; ok: boolean }>();
  const size = clipBytes(draft);
  const allowed = dropWriteAvailability(demo, switching, false).clips && !busy && loadStatus !== 'unsupported';
  const valid = size <= MAX_CLIP_BYTES && Boolean(draft.trim());
  const canSend = allowed && loadStatus !== 'loading' && valid;
  useEffect(() => {
    if (!open || switching) return;
    const abort = new AbortController();
    void withDropDeadline(10_000, readDropClips, abort.signal)
      .then(({ items }) => {
        if (!Array.isArray(items)) throw new TypeError();
        if (!abort.signal.aborted) { setItems(items); setLoadStatus('ready'); }
      })
      .catch(error => {
        if (abort.signal.aborted) return;
        if (dropEndpointUnsupported(error)) { setItems(undefined); setLoadStatus('unsupported'); }
        else setLoadStatus(old => old === 'unsupported' ? old : 'failed');
      });
    return () => abort.abort();
  }, [epoch, open, switching, version]);

  async function write(id?: string) {
    if (!allowed || (id === undefined && !canSend)) return;
    setBusy(true); setWriteError(false);
    try {
      if (id !== undefined) {
        await dropWrite(epoch, signal => deleteDropClip(id, signal));
        setItems(old => old?.filter(item => item.id !== id));
      } else {
        const item = await dropWrite(epoch, signal => addDropClip({ text: draft }, signal));
        setItems(old => [item, ...(old ?? []).filter(row => row.id !== item.id)]);
        setDraft('');
      }
    } catch { setWriteError(true); }
    finally { setBusy(false); setVersion(value => value + 1); }
  }

  const now = Date.now() / 1000;
  const rows = items?.filter(item => item.expires_at > now).sort((a, b) => b.created_at - a.created_at) ?? [];
  const nextExpiry = rows.reduce((earliest, item) => Math.min(earliest, item.expires_at), Infinity);
  function removeExpired() {
    const now = Date.now() / 1000;
    setItems(old => old?.filter(item => item.expires_at > now));
  }
  useEffect(() => {
    if (!open || !Number.isFinite(nextExpiry)) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    function schedule() {
      const delay = Math.ceil((nextExpiry - Date.now() / 1000) * 1000);
      if (delay > 0) timer = setTimeout(schedule, Math.min(delay, 2 ** 31 - 1));
      else removeExpired();
    }
    schedule();
    return () => clearTimeout(timer);
  }, [open, nextExpiry]);

  async function copy(item: DropClip) {
    const unexpired = () => item.expires_at > Date.now() / 1000;
    if (!unexpired()) { removeExpired(); return; }
    const ok = await copyDropText(item.text, unexpired);
    if (unexpired()) setCopied({ id: item.id, ok });
    else removeExpired();
  }

  return <details class="drop-exchange-card drop-clips" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{tx('drop.clipsTitle')}</summary>
    {open && <div class="drop-exchange-stack">
      {demo && <Notice>{tx('drop.demoWritesDisabled')}</Notice>}
      <form class="drop-exchange-stack" onSubmit={event => { event.preventDefault(); void write(); }}>
        <textarea rows={2} value={draft} disabled={!allowed}
          aria-label={tx('drop.clipLabel')} placeholder={tx('drop.clipLabel')} aria-invalid={size > MAX_CLIP_BYTES}
          onInput={event => setDraft(event.currentTarget.value)}/>
        <div class="row spread wrap">
          <small class="muted">{tx('drop.clipBytes', { size, limit: MAX_CLIP_BYTES })}</small>
          <button type="submit" class="primary" disabled={!canSend}>{tx('drop.clipSend')}</button>
        </div>
        {size > MAX_CLIP_BYTES && <Notice error>{tx('drop.clipSizeError')}</Notice>}
      </form>
      {writeError && <Notice error>{tx('drop.clipWriteFailed')}</Notice>}
      {loadStatus === 'unsupported' && <Notice>{tx('drop.clipsUnsupported')}</Notice>}
      {loadStatus === 'failed' && <Notice error>{tx('drop.clipLoadFailed')}</Notice>}
      {loadStatus === 'loading' && <Notice>{tx('drop.clipLoading')}</Notice>}
      {loadStatus === 'ready' && !rows.length && <p class="muted">{tx('drop.clipEmpty')}</p>}
      {!!rows.length && <ul class="drop-exchange-stack drop-clip-list">
        {rows.map(item => <li key={item.id} class="drop-exchange-card stack">
          <pre dir="auto">{item.text}</pre>
          <div class="drop-exchange-actions row wrap">
            <button type="button" onClick={() => void copy(item)}>{tx('drop.copyClip')}</button>
            <button type="button" disabled={!allowed} onClick={() => void write(item.id)}>{tx('drop.deleteClip')}</button>
          </div>
          {copied?.id === item.id && <Notice>{tx(copied.ok ? 'drop.copied' : 'drop.manualCopy')}</Notice>}
        </li>)}
      </ul>}
    </div>}
  </details>;
}
