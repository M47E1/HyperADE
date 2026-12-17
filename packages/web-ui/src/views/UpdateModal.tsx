import { t as tx, useScope } from '../i18n/modals';
import { useEffect, useState } from 'preact/hooks';
import { native, post } from '../native';
import { Modal, Notice } from '../ui';

export interface UpdateCheck {
  status: 'ok' | 'offline' | 'error' | 'rate_limited';
  current_version: string;
  latest_version: string | null;
  update_available: boolean;
  deployment_mode: string;
  release_notes?: string;
  release_url?: string;
  sha256_status: string;
  asset: { name: string; size: number } | null;
}

const statusText = { offline: 'update.statusOffline', error: 'update.statusError', rate_limited: 'update.statusRateLimited' } as const;

export default function UpdateModal({ info, checking, error, recheck, close }: {
  info?: UpdateCheck; checking: boolean; error: string; recheck: () => void; close: () => void;
}) {
  useScope();
  const [applying, setApplying] = useState(false);
  const [progress, setProgress] = useState('');
  const [issue, setIssue] = useState('');
  useEffect(() => {
    if (!applying) return;
    function result(event: Event) {
      const detail = (event as CustomEvent).detail;
      if (detail?.status === 'error' || detail?.status === 'cancelled') {
        setApplying(false);
        setProgress('');
        if (detail.status === 'error') setIssue(detail.message || tx('update.installFailed'));
      } else if (detail?.status === 'working') setProgress(tx('update.downloadingVerifying'));
    }
    function report(event: Event) {
      const detail = (event as CustomEvent).detail;
      if (detail?.stage === 'downloading' && Number.isFinite(detail.percent))
        setProgress(tx('update.downloadingPercent', { percent: detail.percent }));
      if (detail?.stage === 'verifying') setProgress(tx('update.verifyingSha256'));
      if (detail?.stage === 'verified') setProgress(tx('update.verifiedDesktopChecking'));
    }
    window.addEventListener('hyperade:update-status', result);
    window.addEventListener('system.update_progress', report);
    const timer = setTimeout(() => {
      setProgress('');
      setApplying(false);
      setIssue(tx('update.desktopNoResult'));
    }, 290_000);
    try { post('apply_update:' + info?.latest_version); }
    catch { setApplying(false); setIssue(tx('update.desktopUnreachable')); }
    return () => {
      clearTimeout(timer);
      window.removeEventListener('hyperade:update-status', result);
      window.removeEventListener('system.update_progress', report);
    };
  }, [applying, info?.latest_version]);

  const source = info?.deployment_mode.startsWith('source');
  const update = info?.update_available;
  const applicable = native && update && !!info.asset && info.sha256_status === 'manifest_available' &&
    (info.deployment_mode === 'installer' || info.deployment_mode === 'portable');
  const safeRelease = info?.release_url && /^https:\/\/github\.com\/M47E1\/HyperADE\/releases\/tag\/[A-Za-z0-9.+%_-]+$/.test(info.release_url);
  return <Modal title={tx('update.title')} close={close} busy={applying}>
    <div class="stack">
      <div class="update-versions">
        <div class="update-tile"><small>{tx('update.currentVersion')}</small><strong>{info?.current_version ?? '—'}</strong></div>
        <div class="update-tile"><small>{tx('update.latestVersion')}</small><strong>{info?.latest_version ?? '—'}</strong></div>
      </div>
      {checking && <Notice>{tx('update.checkingReleases')}</Notice>}
      {info?.status === 'ok' && !update && <Notice>{tx('update.upToDate')}</Notice>}
      {info && info.status !== 'ok' && <Notice>{tx(statusText[info.status])}</Notice>}
      {(error || issue) && <Notice error>{issue || error}</Notice>}
      {update && info?.release_notes && <div class="update-notes update-tile">{info.release_notes}</div>}
      {update && <div class="update-tile row spread wrap"><span>SHA-256</span>
        <span>{progress || (info?.sha256_status === 'manifest_available' ? tx('update.manifestAvailable')
          : source ? tx('update.sourceModeNoBinary') : tx('update.missingAssetOrManifest'))}</span></div>}
      {update && source && <p class="muted">{info?.deployment_mode === 'source_dirty'
        ? tx('update.dirtyWorktree')
        : tx('update.sourceModeManualHint')}</p>}
      {update && info?.asset && !native && <p class="muted">{tx('update.windowsDesktopOnly')}</p>}
      <div class="row wrap">
        <button type="button" disabled={checking || applying} onClick={() => { setIssue(''); recheck(); }}>{tx('update.recheck')}</button>
        {applicable && <button type="button" class="primary" disabled={checking || applying} onClick={() => {
          setIssue(''); setProgress(tx('update.waitingDesktop')); setApplying(true);
        }}>{tx('update.oneClickUpdate')}</button>}
        {safeRelease && <a href={info.release_url} target="_blank" rel="noreferrer noopener">{tx('update.releasePage')}</a>}
      </div>
    </div>
  </Modal>;
}
