import { useEffect, useId, useMemo, useRef, useState } from 'preact/hooks';
import {
  deleteExtension, extErrorText, extractFindings, extractTrustPrompt, fetchExtensionCatalog,
  flattenExtensionState, installExtension, isExtensionEnabled, isValidSha256, reloadExtensions,
  toggleExtension, type CatalogModule, type ScaffoldExtensionResponse,
} from '../extensionsApi';
import '../extensionsHub.css';
import { t, type Key } from '../i18n';
import { RefreshCw } from '../IconsExtra';
import { RefreshButton } from '../RefreshButton';
import { getState, refreshExtensions, useStore } from '../state';
import type { ExtensionEntry, ExtensionFinding } from '../types';
import { Modal, Notice } from '../ui';
import { BuildWithAgentModal } from './BuildWithAgentModal';
import { ExtensionConfigForm } from './ExtensionConfigForm';

type HubTab = 'installed' | 'catalog' | 'build';
const HUB_TABS: readonly (readonly [HubTab, Key])[] = [
  ['installed', 'extHubTabInstalled'],
  ['catalog', 'extHubTabCatalog'],
  ['build', 'extHubTabBuild'],
];

interface ScanCacheEntry {
  sha256?: string;
  findings?: ExtensionFinding[];
  files?: string[];
}

interface TrustPromptState {
  ext: ExtensionEntry;
  sha256: string;
  findings: ExtensionFinding[];
  files: string[];
}

function statusBadge(ext: ExtensionEntry): { cls: string; label: string } {
  if (ext.status === 'error') return { cls: 'badge danger', label: t('loadFailed') };
  if (ext.status === 'untrusted') return { cls: 'badge warning', label: t('extStatusUntrusted') };
  if (ext.status === 'disabled' || ext.enabled === false) return { cls: 'badge', label: t('extStatusDisabled') };
  return { cls: 'badge good', label: t('enabled') };
}

function FindingsList({ findings, alert = false }: { findings: readonly ExtensionFinding[]; alert?: boolean }) {
  if (!findings.length) return null;
  return <div class="ext-findings" role={alert ? 'alert' : undefined}>
    <strong>{t('extTrustFindings', { count: findings.length })}</strong>
    {findings.map((finding, index) => {
      const loc = finding.line != null && finding.path ? `${finding.path}:${finding.line}` : finding.path;
      const cls = finding.severity === 'error' ? 'badge danger' : finding.severity === 'warning' ? 'badge warning' : 'badge';
      return <div class="ext-finding" key={`${finding.code}:${finding.path}:${finding.line ?? ''}:${index}`}>
        <div class="ext-finding-head">
          <span class={cls}>{finding.severity}</span>
          <code>{finding.code}</code>
          {loc && <small class="ext-meta">{loc}</small>}
        </div>
        <span>{finding.message}</span>
      </div>;
    })}
  </div>;
}

export interface ExtensionsHubProps {
  ready: boolean;
  localSetup: boolean;
  demo: boolean;
  epoch: number;
}

export function ExtensionsHub({ ready, localSetup, demo, epoch }: ExtensionsHubProps) {
  const uid = useId();
  const storeExtensions = useStore(state => state.extensions);
  const extensionsError = useStore(state => state.extensionsError);
  const extensionsLoading = useStore(state => state.extensionsLoading);

  const [tab, setTab] = useState<HubTab>('installed');
  const [localList, setLocalList] = useState<{ epoch: number; rows: ExtensionEntry[] }>();
  const [scanCache, setScanCache] = useState<Record<string, ScanCacheEntry>>({});
  const [busyKey, setBusyKey] = useState('');
  const [notice, setNotice] = useState<{ text: string; showInstalled?: boolean }>();
  const [error, setError] = useState('');
  const [trustTarget, setTrustTarget] = useState<TrustPromptState>();
  const [trustChecked, setTrustChecked] = useState(false);
  const [configTarget, setConfigTarget] = useState<ExtensionEntry>();
  const [removeTarget, setRemoveTarget] = useState<ExtensionEntry>();

  const [catalogState, setCatalogState] = useState<{ epoch: number; modules: CatalogModule[] }>();
  const [catalogLoading, setCatalogLoading] = useState(false);
  const [catalogErrorState, setCatalogErrorState] = useState<{ epoch: number; message: string }>();
  const [installFindings, setInstallFindings] = useState<ExtensionFinding[]>([]);
  const [copyStatus, setCopyStatus] = useState('');
  const [copyFallback, setCopyFallback] = useState('');

  const mountedRef = useRef(true);
  const catalogAbortRef = useRef<AbortController>();
  const catalogSeqRef = useRef(0);
  const mutAbortRef = useRef<AbortController>();
  const mutSeqRef = useRef(0);
  const wantRefreshRef = useRef(false);
  const prevStoreRef = useRef(storeExtensions);

  const canManage = ready && localSetup && !demo;
  const mutating = Boolean(busyKey);
  const extensions = localList?.epoch === epoch ? localList.rows : storeExtensions;
  const catalog = catalogState?.epoch === epoch ? catalogState.modules : undefined;
  const catalogError = catalogErrorState?.epoch === epoch ? catalogErrorState.message : '';
  const installedIds = useMemo(() => new Set(extensions.map(ext => ext.id)), [extensions]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      catalogAbortRef.current?.abort();
      mutAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    catalogAbortRef.current?.abort();
    catalogAbortRef.current = undefined;
    catalogSeqRef.current++;
    mutAbortRef.current?.abort();
    mutAbortRef.current = undefined;
    mutSeqRef.current++;
    wantRefreshRef.current = false;
    setLocalList(undefined);
    setScanCache({});
    setBusyKey('');
    setNotice(undefined);
    setError('');
    setTrustTarget(undefined);
    setTrustChecked(false);
    setConfigTarget(undefined);
    setRemoveTarget(undefined);
    setCatalogState(undefined);
    setCatalogLoading(false);
    setCatalogErrorState(undefined);
    setInstallFindings([]);
    setCopyStatus('');
    setCopyFallback('');
  }, [epoch, demo, localSetup]);

  function isLive(startEpoch: number, requireManage = true): boolean {
    const state = getState();
    return mountedRef.current && state.epoch === startEpoch && !state.demo &&
      (!requireManage || state.mesh?.local_setup === true);
  }

  async function syncStoreExtensions(snapshot?: ExtensionEntry[], clearFirst = false) {
    if (snapshot) setLocalList({ epoch, rows: snapshot });
    else if (clearFirst) setLocalList(undefined);
    if (!ready || demo) return;
    if (getState().extensionsLoading) {
      wantRefreshRef.current = true;
      return;
    }
    const startEpoch = epoch;
    const before = getState().extensions;
    await refreshExtensions();
    if (isLive(startEpoch, false) && !getState().extensionsLoading && !getState().extensionsError &&
      !wantRefreshRef.current && getState().extensions !== before) {
      setLocalList(undefined);
    }
  }

  useEffect(() => {
    if (prevStoreRef.current !== storeExtensions) {
      prevStoreRef.current = storeExtensions;
      if (!wantRefreshRef.current) setLocalList(undefined);
    }
  }, [storeExtensions]);

  useEffect(() => {
    if (!extensionsLoading && wantRefreshRef.current && ready && !demo) {
      wantRefreshRef.current = false;
      void syncStoreExtensions();
    }
  }, [extensionsLoading, ready, demo, epoch]);

  function loadCatalog() {
    if (!canManage) return;
    catalogAbortRef.current?.abort();
    const abort = new AbortController();
    catalogAbortRef.current = abort;
    const seq = ++catalogSeqRef.current;
    const startEpoch = epoch;
    setCatalogLoading(true);
    setCatalogErrorState(undefined);
    setInstallFindings([]);
    void fetchExtensionCatalog(abort.signal)
      .then(res => {
        if (abort.signal.aborted || catalogSeqRef.current !== seq || !isLive(startEpoch)) return;
        setCatalogState({ epoch: startEpoch, modules: res.modules });
      })
      .catch(err => {
        if (abort.signal.aborted || catalogSeqRef.current !== seq || !isLive(startEpoch)) return;
        setCatalogErrorState({ epoch: startEpoch, message: extErrorText(err) });
      })
      .finally(() => {
        if (catalogAbortRef.current === abort) catalogAbortRef.current = undefined;
        if (mountedRef.current && catalogSeqRef.current === seq) setCatalogLoading(false);
      });
  }

  useEffect(() => {
    if (tab !== 'catalog' || !canManage) {
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = undefined;
      catalogSeqRef.current++;
      setCatalogLoading(false);
      return;
    }
    if (catalog === undefined && !catalogError) {
      loadCatalog();
    }
    return () => {
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = undefined;
      catalogSeqRef.current++;
    };
  }, [tab, canManage, epoch]);

  function openTrustModal(ext: ExtensionEntry, sha256: string) {
    const cached = scanCache[ext.id];
    const cacheMatches = cached && (!sha256 || !cached.sha256 || cached.sha256 === sha256);
    setTrustChecked(false);
    setTrustTarget({
      ext,
      sha256,
      findings: ext.findings ?? (cacheMatches ? cached.findings : undefined) ?? [],
      files: ext.files ?? (cacheMatches ? cached.files : undefined) ?? [],
    });
  }

  async function runMutation<T>(
    key: string,
    op: (signal: AbortSignal) => Promise<T>,
    onSuccess: (res: T) => void,
    onError?: (err: unknown) => boolean | void,
  ) {
    if (!canManage || mutating) return;
    const startEpoch = epoch;
    const abort = new AbortController();
    mutAbortRef.current?.abort();
    mutAbortRef.current = abort;
    const seq = ++mutSeqRef.current;
    setBusyKey(key);
    setError('');
    setNotice(undefined);
    setInstallFindings([]);
    try {
      const res = await op(abort.signal);
      if (abort.signal.aborted || mutSeqRef.current !== seq || !isLive(startEpoch)) return;
      onSuccess(res);
    } catch (err) {
      if (abort.signal.aborted || mutSeqRef.current !== seq || !isLive(startEpoch, false)) return;
      if (!onError || !onError(err)) setError(extErrorText(err));
    } finally {
      if (mutAbortRef.current === abort) mutAbortRef.current = undefined;
      if (mountedRef.current && mutSeqRef.current === seq) setBusyKey('');
    }
  }

  function runToggle(ext: ExtensionEntry, enabled: boolean, confirmSha?: string) {
    void runMutation(
      `toggle:${ext.id}`,
      signal => toggleExtension(ext.id, confirmSha !== undefined
        ? { enabled, confirm_trust_sha256: confirmSha }
        : { enabled }, signal),
      res => {
        setTrustTarget(undefined);
        setTrustChecked(false);
        setNotice({ text: enabled ? t('extActionEnabled', { name: ext.name }) : t('extActionDisabled', { name: ext.name }) });
        void syncStoreExtensions(flattenExtensionState(res));
      },
      err => {
        const prompt = enabled ? extractTrustPrompt(err) : null;
        if (prompt) {
          openTrustModal(ext, prompt.sha256);
          return true;
        }
        return false;
      },
    );
  }

  function handleToggleClick(ext: ExtensionEntry) {
    if (!canManage || mutating) return;
    const enabled = isExtensionEnabled(ext);
    if (enabled) {
      runToggle(ext, false);
      return;
    }
    if (ext.needs_trust_confirmation || ext.trusted !== true) {
      openTrustModal(ext, ext.sha256 ?? '');
      return;
    }
    runToggle(ext, true);
  }

  function handleReload() {
    void runMutation(
      'reload',
      signal => reloadExtensions(signal),
      res => {
        setNotice({ text: t('extHubReloaded') });
        void syncStoreExtensions(flattenExtensionState(res));
      },
    );
  }

  function handleConfirmRemove(ext: ExtensionEntry) {
    void runMutation(
      `delete:${ext.id}`,
      signal => deleteExtension(ext.id, signal),
      res => {
        setRemoveTarget(undefined);
        setScanCache(prev => {
          if (!prev[ext.id]) return prev;
          const next = { ...prev };
          delete next[ext.id];
          return next;
        });
        setNotice({ text: t('extActionRemoved', { name: ext.name }) });
        void syncStoreExtensions(flattenExtensionState(res));
      },
    );
  }

  function handleInstall(mod: CatalogModule) {
    void runMutation(
      `install:${mod.id}`,
      signal => installExtension(mod.id, { version: mod.version, trust: false }, signal),
      res => {
        if (res.sha256 || res.findings?.length) {
          setScanCache(prev => ({ ...prev, [mod.id]: { sha256: res.sha256, findings: res.findings } }));
        }
        setNotice({ text: t('extCatInstalled', { name: mod.name }), showInstalled: true });
        void syncStoreExtensions(flattenExtensionState(res.extensions));
      },
      err => {
        const findings = extractFindings(err);
        if (findings.length) setInstallFindings(findings);
        return false;
      },
    );
  }

  function handleScaffolded(res: ScaffoldExtensionResponse) {
    if (res?.id && res.files?.length) {
      setScanCache(prev => ({ ...prev, [res.id]: { ...prev[res.id], files: res.files } }));
    }
    void syncStoreExtensions(flattenExtensionState(res?.extensions));
  }

  async function copyCli(id: string) {
    const cmd = `hyperade ext install ${id}`;
    try {
      await navigator.clipboard.writeText(cmd);
      if (mountedRef.current) { setCopyFallback(''); setCopyStatus(t('extCatCopiedCli')); }
    } catch {
      if (mountedRef.current) { setCopyFallback(cmd); setCopyStatus(t('manualCmd')); }
    }
  }

  function onTabKeyDown(event: KeyboardEvent, index: number) {
    if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft') return;
    event.preventDefault();
    const next = (index + (event.key === 'ArrowRight' ? 1 : -1) + HUB_TABS.length) % HUB_TABS.length;
    setTab(HUB_TABS[next][0]);
    document.getElementById(`${uid}-tab-${HUB_TABS[next][0]}`)?.focus();
  }

  const trustHasError = Boolean(trustTarget?.findings.some(f => f.severity === 'error'));
  const trustHasWarning = Boolean(trustTarget?.findings.some(f => f.severity === 'warning'));
  const trustShaValid = Boolean(trustTarget && isValidSha256(trustTarget.sha256));
  const trustConfirmDisabled = !trustTarget || !canManage || mutating || !trustShaValid ||
    trustHasError || (trustHasWarning && !trustChecked);

  return <section class="panel ext-hub" aria-label={t('extHubTitle')}>
    <header class="row spread wrap">
      <h2>{t('extHubTitle')}</h2>
    </header>
    {demo ? <Notice>{t('demoExtensions')}</Notice> : <>
      {!localSetup && <Notice>{t('extHubLocalOnly')}</Notice>}
      <div class="ext-tabs" role="tablist" aria-label={t('extHubTabs')}>
        {HUB_TABS.map(([id, label], index) => <button key={id} type="button" role="tab"
          id={`${uid}-tab-${id}`} aria-selected={tab === id} aria-controls={`${uid}-panel-${id}`}
          tabIndex={tab === id ? 0 : -1}
          onClick={() => setTab(id)} onKeyDown={e => onTabKeyDown(e, index)}>
          {t(label)}
        </button>)}
      </div>
      {error && <Notice error>{error}</Notice>}
      {notice && <Notice>
        <span class="row spread wrap">
          <span>{notice.text}</span>
          {notice.showInstalled && tab !== 'installed' && <button type="button" onClick={() => setTab('installed')}>
            {t('extHubReviewEnable')}
          </button>}
        </span>
      </Notice>}

      {tab === 'installed' && <div class="stack" role="tabpanel" id={`${uid}-panel-installed`} aria-labelledby={`${uid}-tab-installed`}>
        <div class="row wrap">
          <RefreshButton disabled={extensionsLoading || !ready || mutating}
            onClick={() => void syncStoreExtensions(undefined, true)}>
            <RefreshCw size={13}/>{extensionsLoading ? t('readingData') : t('extHubRefresh')}
          </RefreshButton>
          {localSetup && <button type="button" disabled={!canManage || mutating} onClick={handleReload}>
            {busyKey === 'reload' ? t('extHubReloading') : t('extHubReload')}
          </button>}
        </div>
        {extensionsError && <Notice error>{extensionsError}</Notice>}
        {extensions.length ? <div class="ext-list">
          {extensions.map((ext, index) => {
            const badge = statusBadge(ext);
            const enabled = isExtensionEnabled(ext);
            const slots = ext.ui?.slots ?? [];
            const rowBusy = busyKey === `toggle:${ext.id}` || busyKey === `delete:${ext.id}`;
            const hasConfig = Array.isArray(ext.config_schema) && ext.config_schema.length > 0;
            return <article class="ext-card" key={`${ext.id}/${index}`}>
              <div class="ext-card-head">
                <div class="ext-card-title">
                  <strong>{ext.name}</strong>
                  <span class="ext-meta">
                    {ext.id} · {ext.version || '—'} · {ext.target}
                    {ext.author ? ` · ${ext.author}` : ''}
                    {ext.managed === true ? ` · ${t('extHubManaged')}` : ''}
                  </span>
                </div>
                <span class={badge.cls}>{badge.label}</span>
              </div>
              {ext.description && <p class="ext-desc">{ext.description}</p>}
              {ext.permissions_note && <p class="ext-note">{ext.permissions_note}</p>}
              <div class="ext-slots">
                <span class="ext-slot-tag">{t('extHubSlotsCount', { count: slots.length })}</span>
                {slots.map((slot, i) => <span class="ext-slot-tag" key={`${slot.kind}:${slot.id ?? i}`}>
                  {slot.label || slot.short_label || slot.kind}
                </span>)}
                {ext.context_provider?.trigger && <span class="ext-slot-tag">
                  {t('extHubContextTag', { trigger: ext.context_provider.trigger })}
                </span>}
              </div>
              {ext.status === 'error' && ext.error && <code class="ext-meta">{ext.error}</code>}
              {canManage && <div class="ext-actions">
                <button type="button" role="switch" aria-checked={enabled} disabled={mutating}
                  onClick={() => handleToggleClick(ext)}>
                  {rowBusy && busyKey.startsWith('toggle:') ? t('extActionUpdating')
                    : enabled ? t('extActionDisable') : t('extActionEnable')}
                </button>
                {hasConfig && <button type="button" disabled={mutating}
                  onClick={() => setConfigTarget(ext)}>
                  {t('extActionConfigure')}
                </button>}
                {ext.managed === true && <button type="button" class="ext-danger-btn" disabled={mutating}
                  onClick={() => setRemoveTarget(ext)}>
                  {rowBusy && busyKey.startsWith('delete:') ? t('extActionRemoving') : t('remove')}
                </button>}
              </div>}
            </article>;
          })}
        </div> : !extensionsLoading && !extensionsError && <p class="muted">{t('noExtensions')}</p>}
      </div>}

      {tab === 'catalog' && <div class="stack" role="tabpanel" id={`${uid}-panel-catalog`} aria-labelledby={`${uid}-tab-catalog`}>
        <div class="row spread wrap">
          <p class="ext-note">{t('extCatHint')}</p>
          <RefreshButton disabled={catalogLoading || !canManage || mutating} onClick={loadCatalog}>
            <RefreshCw size={13}/>{catalogLoading ? t('extCatLoading') : t('extHubRefresh')}
          </RefreshButton>
        </div>
        {copyStatus && <p class="ext-note" role="status">
          {copyStatus}
          {copyFallback && <code class="ext-copy-fallback">{copyFallback}</code>}
        </p>}
        {catalogError && <Notice error>{catalogError}</Notice>}
        <FindingsList findings={installFindings} alert/>
        {!localSetup ? null : catalogLoading && !catalog ? <p class="muted" role="status">{t('extCatLoading')}</p>
          : catalog && catalog.length ? <div class="ext-grid">
            {catalog.map(mod => {
              const installed = installedIds.has(mod.id);
              const installing = busyKey === `install:${mod.id}`;
              return <article class="ext-card" key={mod.id}>
                <div class="ext-card-head">
                  <div class="ext-card-title">
                    <strong>{mod.name}</strong>
                    <span class="ext-meta">
                      {mod.id} · v{mod.version}
                      {mod.author ? ` · ${t('extCatBy', { author: mod.author })}` : ''}
                    </span>
                  </div>
                  {installed && <span class="badge good">{t('extCatInstalledBadge')}</span>}
                </div>
                {mod.description && <p class="ext-desc">{mod.description}</p>}
                {mod.slots && mod.slots.length > 0 && <div class="ext-slots">
                  {mod.slots.map((kind, i) => <span class="ext-slot-tag" key={`${kind}:${i}`}>{kind}</span>)}
                </div>}
                <div class="ext-actions">
                  <button type="button" class="primary" disabled={installed || mutating || !canManage}
                    onClick={() => handleInstall(mod)}>
                    {installing ? t('extCatInstalling') : installed ? t('extCatInstalledBadge') : t('extCatInstall')}
                  </button>
                  <button type="button" onClick={() => void copyCli(mod.id)}>{t('extCatCopyCli')}</button>
                </div>
              </article>;
            })}
          </div> : !catalogError && !catalogLoading && <p class="muted">{t('extCatEmpty')}</p>}
      </div>}

      {tab === 'build' && <div class="stack" role="tabpanel" id={`${uid}-panel-build`} aria-labelledby={`${uid}-tab-build`}>
        <BuildWithAgentModal inline ready={ready} localSetup={localSetup} demo={demo} epoch={epoch}
          onScaffolded={handleScaffolded}/>
      </div>}
    </>}

    {trustTarget && <Modal title={t('extTrustTitle', { name: trustTarget.ext.name })}
      close={() => { if (!mutating) { setTrustTarget(undefined); setTrustChecked(false); } }}
      busy={busyKey === `toggle:${trustTarget.ext.id}`}>
      <div class="stack">
        <Notice>{t('extTrustWarning')}</Notice>
        <p class="ext-meta">{trustTarget.ext.name} (<code>{trustTarget.ext.id}</code>)</p>
        <div class="field">
          <span>{t('extTrustSha')}</span>
          {trustShaValid
            ? <code class="ext-sha">{trustTarget.sha256}</code>
            : <Notice error>{t('extErrUnsafeTree')}</Notice>}
        </div>
        {trustTarget.ext.permissions_note && <div class="field">
          <span>{t('extTrustPermissions')}</span>
          <p class="ext-note">{trustTarget.ext.permissions_note}</p>
        </div>}
        {trustTarget.files.length > 0 && <div class="field">
          <span>{t('extTrustFiles', { count: trustTarget.files.length })}</span>
          <ul class="ext-files">
            {trustTarget.files.map(file => <li key={file}>{file}</li>)}
          </ul>
        </div>}
        <FindingsList findings={trustTarget.findings}/>
        {trustHasError && <Notice error>{t('extTrustScanError')}</Notice>}
        {trustHasWarning && !trustHasError && <label class="row toggle-label">
          <input type="checkbox" checked={trustChecked} disabled={mutating}
            onChange={e => setTrustChecked(e.currentTarget.checked)}/>
          <span>{t('extTrustAckWarn')}</span>
        </label>}
        <div class="row wrap">
          <button type="button" class="primary" disabled={trustConfirmDisabled}
            onClick={() => runToggle(trustTarget.ext, true, trustTarget.sha256)}>
            {busyKey === `toggle:${trustTarget.ext.id}` ? t('extActionUpdating') : t('extTrustConfirm')}
          </button>
          <button type="button" disabled={mutating}
            onClick={() => { setTrustTarget(undefined); setTrustChecked(false); }}>
            {t('cancel')}
          </button>
        </div>
      </div>
    </Modal>}

    {configTarget && <ExtensionConfigForm key={`${configTarget.id}:${epoch}`}
      ext={configTarget} epoch={epoch} localSetup={localSetup} demo={demo}
      close={() => setConfigTarget(undefined)}
      onSaved={() => {
        const name = configTarget.name;
        setConfigTarget(undefined);
        setNotice({ text: t('extCfgSaved', { name }) });
        void syncStoreExtensions();
      }}/>}

    {removeTarget && <Modal title={t('extRemoveTitle', { name: removeTarget.name })}
      close={() => { if (!mutating) setRemoveTarget(undefined); }}
      busy={busyKey === `delete:${removeTarget.id}`}>
      <div class="stack">
        <p>{t('extRemoveBody', { id: removeTarget.id })}</p>
        <div class="row wrap">
          <button type="button" class="primary" disabled={mutating}
            onClick={() => handleConfirmRemove(removeTarget)}>
            {busyKey === `delete:${removeTarget.id}` ? t('extActionRemoving') : t('extRemoveConfirm')}
          </button>
          <button type="button" disabled={mutating} onClick={() => setRemoveTarget(undefined)}>
            {t('cancel')}
          </button>
        </div>
      </div>
    </Modal>}
  </section>;
}

export default ExtensionsHub;
