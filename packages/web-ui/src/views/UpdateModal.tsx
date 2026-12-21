import { t } from '../i18n';
import { useEffect, useRef, useState } from 'preact/hooks';
import { apiFetch, errorText } from '../api';
import { native, post } from '../native';
import { Modal, Notice } from '../ui';
import './updateModal.css';

export interface UpdateCheck {
  status: 'ok' | 'offline' | 'error' | 'rate_limited';
  current_version: string;
  latest_version: string | null;
  update_available: boolean;
  timed_out?: boolean;
  deployment_mode: string;
  release_notes?: string;
  release_url?: string;
  sha256_status: string;
  asset: { name: string; size: number } | null;
}

export default function UpdateModal({ info: propInfo, checking: parentChecking, error, preparedVersion, recheck, close }: {
  info?: UpdateCheck; checking: boolean; error: string; preparedVersion?: string; recheck: () => void; close: () => void;
}) {
  const [version, setVersion] = useState('');
  const [localInfo, setLocalInfo] = useState<UpdateCheck>();
  const [notice, setNotice] = useState('');
  // undefined follows the parent; after cancelling, only local requests drive this modal.
  const [local, setLocal] = useState<AbortController | null>();
  const checking = local === undefined ? parentChecking : !!local;
  const frozenInfo = useRef(propInfo);
  if (local === undefined) frozenInfo.current = propInfo;
  const info = localInfo ?? frozenInfo.current;
  useEffect(() => {
    if (info?.current_version) return;
    const controller = new AbortController();
    const { signal } = controller;
    void apiFetch<{ version?: string }>('/api/health', { signal })
      .then(data => { if (!signal.aborted && data.version) setVersion(data.version); }, () => {});
    return () => controller.abort();
  }, [info?.current_version]);

  function stop(message: string) {
    local?.abort();
    setLocal(null);
    setNotice(message);
  }
  useEffect(() => {
    if (!checking) return;
    const timer = setTimeout(() => stop(t('updateTimeout')), 22_000);
    if (local) {
      const { signal } = local;
      void apiFetch<UpdateCheck>('/api/system/update/check?force=1', { signal }).then(result => {
        if (!signal.aborted) { setLocalInfo(result); setLocal(null); }
      }, err => { if (!signal.aborted) stop(errorText(err)); });
    }
    return () => { clearTimeout(timer); local?.abort(); };
  }, [checking, local]);

  const statusText = { offline: t('githubOffline'), error: t('githubError'), rate_limited: t('rateLimited') };
  const [applying, setApplying] = useState<'install' | 'apply' | false>(false);
  const [progress, setProgress] = useState('');
  const [issue, setIssue] = useState('');
  const source = info?.deployment_mode.startsWith('source');
  const update = info?.update_available;
  const applicable = native && update && !!info.asset && info.sha256_status === 'manifest_available' &&
    (info.deployment_mode === 'installer' || info.deployment_mode === 'portable');
  const prepared = !!preparedVersion && preparedVersion === info?.latest_version && applicable;
  useEffect(() => {
    if (!applying) return;
    function result(event: Event) {
      const detail = (event as CustomEvent).detail;
      if (detail?.status === 'error' || detail?.status === 'cancelled') {
        setApplying(false);
        setProgress('');
        if (detail.status === 'error') setIssue(detail.message || t('installFailed'));
      } else if (detail?.status === 'working') setProgress(t('downloading'));
    }
    function report(event: Event) {
      const detail = (event as CustomEvent).detail;
      if (detail?.stage === 'downloading' && Number.isFinite(detail.percent))
        setProgress(t('downloadPct', { percent: detail.percent }));
      if (detail?.stage === 'verifying') setProgress(t('hashing'));
      if (detail?.stage === 'verified') setProgress(t('verifying'));
    }
    window.addEventListener('hyperade:update-status', result);
    window.addEventListener('system.update_progress', report);
    const timer = setTimeout(() => {
      setProgress('');
      setApplying(false);
      setIssue(t('desktopTimeout'));
    }, 290_000);
    try {
      if (applying === 'install') post('install_prepared_update:' + info?.latest_version);
      else post('apply_update:' + info?.latest_version);
    }
    catch { setApplying(false); setIssue(t('desktopLost')); }
    return () => {
      clearTimeout(timer);
      window.removeEventListener('hyperade:update-status', result);
      window.removeEventListener('system.update_progress', report);
    };
  }, [applying, info?.latest_version]);

  const safeRelease = info?.release_url && /^https:\/\/github\.com\/M47E1\/HyperADE\/releases\/tag\/[A-Za-z0-9.+%_-]+$/.test(info.release_url);
  return <Modal title={t('checkUpdates')} close={close} busy={Boolean(applying)}>
    <div class="stack">
      <div class="update-versions">
        <div class="update-tile"><small>{t('currentVersion')}</small><strong>{info?.current_version || version || '—'}</strong></div>
        <div class="update-tile"><small>{t('latestVersion')}</small><strong>{info?.latest_version ?? '—'}</strong></div>
      </div>
      {checking ? <Notice>{t('checkingGit')}</Notice> : notice ? <Notice>{notice}</Notice> :
        info?.timed_out ? <Notice>{t('updateTimeout')}</Notice> :
        info?.status === 'ok' ? !update && <Notice>{t('upToDate')}</Notice> :
        info && <Notice>{statusText[info.status]}</Notice>}
      {(issue || (local === undefined && error)) && <Notice error>{issue || error}</Notice>}
      {update && info?.release_notes && <div class="update-notes update-tile">{info.release_notes}</div>}
      {update && <div class="update-tile row spread wrap"><span>SHA-256</span>
        <span>{progress || (prepared ? t('updatePreparedReady')
          : info?.sha256_status === 'manifest_available' ? t('manifestReady')
          : source ? t('sourceMode') : t('noAsset'))}</span></div>}
      {update && source && <p class="muted">{info?.deployment_mode === 'source_dirty'
        ? t('dirty')
        : t('manualUpdate')}</p>}
      {update && info?.asset && !native && <p class="muted">{t('desktopInstall')}</p>}
      <div class="row wrap">
        {checking && <button type="button" onClick={() => stop(t('updateCancelled'))}>{t('updateCancelCheck')}</button>}
        <button type="button" disabled={checking || Boolean(applying)} onClick={() => {
          setIssue(''); setNotice('');
          if (local === undefined && !parentChecking) recheck();
          else setLocal(new AbortController());
        }}>{t('checkAgain')}</button>
        {applicable && !notice && <button type="button" class="primary" disabled={checking || Boolean(applying)} onClick={() => {
          setIssue(''); setProgress(t('desktopWaiting')); setApplying(prepared ? 'install' : 'apply');
        }}>{prepared ? t('restartToUpdate') : t('installUpdate')}</button>}
        {safeRelease && <a class="update-release" href={info.release_url} target="_blank" rel="noreferrer noopener">{t('releases')}</a>}
      </div>
    </div>
  </Modal>;
}
