import { useEffect, useId, useMemo, useRef, useState } from 'preact/hooks';
import {
  deleteExtension, extErrorText, extractFindings, extractTrustPrompt, fetchExtensionCatalog,
  flattenExtensionState, getPendingExtensionInstalls, hasPendingExtensionRefresh, installExtension,
  isExtensionEnabled, isManageableExtension, isValidExtensionScan, isValidSha256, reloadExtensions,
  scanExtension, scheduleExtensionsRefresh, subscribePendingExtensionInstalls, toggleExtension,
  watchPendingExtensionInstall,
  type CatalogModule, type ExtensionScanResponse, type ScaffoldExtensionResponse,
} from '../extensionsApi';
import '../extensionsHub.css';
import { t, type Key } from '../i18n';
import { RefreshCw } from '../openIcons';
import { RefreshButton } from '../RefreshButton';
import { getState, refreshExtensions, subscribeState, useStore } from '../state';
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

interface TrustPromptState {
  ext: ExtensionEntry;
  expectedSha256?: string;
  scan?: ExtensionScanResponse;
  scanLoading: boolean;
  scanError: string;
  scanErrorFindings?: ExtensionFinding[];
}

function statusBadge(ext: ExtensionEntry): { cls: string; label: string } {
  if (ext.status === 'error') return { cls: 'badge danger', label: t('loadFailed') };
  if (ext.status === 'untrusted') return { cls: 'badge warning', label: t('extStatusUntrusted') };
  if (ext.status === 'disabled' || ext.enabled !== true) return { cls: 'badge', label: t('extStatusDisabled') };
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
  const [pendingInstalls, setPendingInstalls] = useState<string[]>(() => getPendingExtensionInstalls(epoch));

  const mountedRef = useRef(true);
  const catalogAbortRef = useRef<AbortController>();
  const catalogSeqRef = useRef(0);
  const mutAbortRef = useRef<AbortController>();
  const mutKeyRef = useRef('');
  const mutSeqRef = useRef(0);
  const scanAbortRef = useRef<AbortController>();
  const scanSeqRef = useRef(0);
  const prevStoreRef = useRef(storeExtensions);
  const storeDirtyRef = useRef(false);

  const canManage = ready && localSetup && !demo;
  const mutating = Boolean(busyKey);
  const extensions = localList?.epoch === epoch ? localList.rows : storeExtensions;
  const catalog = catalogState?.epoch === epoch ? catalogState.modules : undefined;
  const catalogError = catalogErrorState?.epoch === epoch ? catalogErrorState.message : '';
  const installedIds = useMemo(() => new Set(extensions.map(ext => ext.id)), [extensions]);

  const canManageRef = useRef(canManage);
  canManageRef.current = canManage;
  const readyRef = useRef(ready);
  readyRef.current = ready;
  const demoRef = useRef(demo);
  demoRef.current = demo;
  const epochRef = useRef(epoch);
  epochRef.current = epoch;
  const tabRef = useRef(tab);
  tabRef.current = tab;
  const catalogLoadedRef = useRef(false);
  catalogLoadedRef.current = catalogState?.epoch === epoch;

  function abortCatalog() {
    catalogAbortRef.current?.abort();
    catalogAbortRef.current = undefined;
    catalogSeqRef.current++;
    setCatalogLoading(false);
  }

  function closeTrustModal() {
    scanAbortRef.current?.abort();
    scanAbortRef.current = undefined;
    scanSeqRef.current++;
    setTrustTarget(undefined);
    setTrustChecked(false);
  }

  function abortMutation(reconcile: boolean) {
    const hadActive = Boolean(mutAbortRef.current);
    const activeKey = mutKeyRef.current;
    mutAbortRef.current?.abort();
    mutAbortRef.current = undefined;
    mutKeyRef.current = '';
    mutSeqRef.current++;
    if (hadActive && mountedRef.current) setBusyKey('');
    if (reconcile && hadActive && readyRef.current && !demoRef.current) {
      if (activeKey.startsWith('install:')) {
        watchPendingExtensionInstall(
          epochRef.current, activeKey.slice('install:'.length), getState, refreshExtensions, subscribeState,
        );
      } else {
        scheduleExtensionsRefresh(epochRef.current, getState, refreshExtensions, subscribeState);
      }
    }
  }

  useEffect(() => {
    setPendingInstalls(getPendingExtensionInstalls(epoch));
    return subscribePendingExtensionInstalls(() => {
      if (mountedRef.current) setPendingInstalls(getPendingExtensionInstalls(epoch));
    });
  }, [epoch]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      catalogAbortRef.current?.abort();
      catalogAbortRef.current = undefined;
      catalogSeqRef.current++;
      abortMutation(true);
      scanAbortRef.current?.abort();
      scanAbortRef.current = undefined;
      scanSeqRef.current++;
    };
  }, []);

  useEffect(() => {
    abortCatalog();
    abortMutation(false);
    closeTrustModal();
    storeDirtyRef.current = false;
    setLocalList(undefined);
    setBusyKey('');
    setNotice(undefined);
    setError('');
    setConfigTarget(undefined);
    setRemoveTarget(undefined);
    setCatalogState(undefined);
    setCatalogErrorState(undefined);
    setInstallFindings([]);
    setCopyStatus('');
    setCopyFallback('');
  }, [epoch, demo, localSetup, canManage]);

  function isLive(startEpoch: number, requireManage = true): boolean {
    const state = getState();
    return mountedRef.current && state.epoch === startEpoch && !state.demo &&
      (!requireManage || state.mesh?.local_setup === true);
  }

  async function syncStoreExtensions(snapshot?: ExtensionEntry[], clearFirst = false) {
    const startEpoch = epochRef.current;
    if (snapshot) setLocalList({ epoch: startEpoch, rows: snapshot });
    else if (clearFirst) setLocalList(undefined);
    if (!readyRef.current || demoRef.current) return;
    const before = getState().extensions;
    const pending = scheduleExtensionsRefresh(startEpoch, getState, refreshExtensions, subscribeState);
    if (!pending) return;
    await pending;
    if (isLive(startEpoch, false) && !getState().extensionsLoading && !getState().extensionsError &&
      !hasPendingExtensionRefresh() && getState().extensions !== before) {
      storeDirtyRef.current = false;
      setLocalList(undefined);
    }
  }

  useEffect(() => {
    if (prevStoreRef.current !== storeExtensions) {
      prevStoreRef.current = storeExtensions;
      storeDirtyRef.current = true;
    }
    if (storeDirtyRef.current && !extensionsLoading && !extensionsError && !hasPendingExtensionRefresh()) {
      storeDirtyRef.current = false;
      setLocalList(undefined);
    }
  }, [storeExtensions, extensionsLoading, extensionsError]);

  function loadCatalog() {
    if (!canManageRef.current) return;
    catalogAbortRef.current?.abort();
    const abort = new AbortController();
    catalogAbortRef.current = abort;
    const seq = ++catalogSeqRef.current;
    const startEpoch = epochRef.current;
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

  function selectTab(nextTab: HubTab) {
    const prevTab = tabRef.current;
    if (nextTab === prevTab) return;
    if (prevTab === 'catalog') abortCatalog();
    abortMutation(true);
    closeTrustModal();
    tabRef.current = nextTab;
    setTab(nextTab);
    if (nextTab === 'catalog' && canManageRef.current && !catalogLoadedRef.current) {
      loadCatalog();
    }
  }

  function openTrustModal(ext: ExtensionEntry, expectedSha?: string) {
    if (!canManageRef.current || !isManageableExtension(ext)) return;
    scanAbortRef.current?.abort();
    scanAbortRef.current = undefined;
    const seq = ++scanSeqRef.current;
    setTrustChecked(false);
    if (expectedSha !== undefined && expectedSha !== '' && !isValidSha256(expectedSha)) {
      setTrustTarget({ ext, scanLoading: false, scanError: t('extErrUnsafeTree') });
      return;
    }
    const expected = expectedSha || undefined;
    const abort = new AbortController();
    scanAbortRef.current = abort;
    const startEpoch = epochRef.current;
    setTrustTarget({ ext, expectedSha256: expected, scanLoading: true, scanError: '' });
    void scanExtension(ext.id, abort.signal)
      .then(res => {
        if (abort.signal.aborted || scanSeqRef.current !== seq || !isLive(startEpoch)) return;
        if (!isValidExtensionScan(res, ext.id)) {
          setTrustTarget(cur => cur && cur.ext.id === ext.id
            ? { ...cur, scan: undefined, scanLoading: false, scanError: t('extErrUnsafeTree') }
            : cur);
          return;
        }
        setTrustTarget(cur => cur && cur.ext.id === ext.id
          ? { ...cur, scan: res, scanLoading: false, scanError: '' }
          : cur);
      })
      .catch(err => {
        if (abort.signal.aborted || scanSeqRef.current !== seq || !isLive(startEpoch)) return;
        setTrustTarget(cur => cur && cur.ext.id === ext.id
          ? { ...cur, scan: undefined, scanLoading: false, scanError: extErrorText(err) }
          : cur);
      })
      .finally(() => {
        if (scanAbortRef.current === abort) scanAbortRef.current = undefined;
      });
  }

  async function runMutation<T>(
    key: string,
    op: (signal: AbortSignal) => Promise<T>,
    onSuccess: (res: T) => void,
    onError?: (err: unknown) => boolean | void,
  ) {
    if (!canManageRef.current || mutAbortRef.current) return;
    const startEpoch = epochRef.current;
    const abort = new AbortController();
    mutAbortRef.current = abort;
    mutKeyRef.current = key;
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
      if (mutAbortRef.current === abort) {
        mutAbortRef.current = undefined;
        mutKeyRef.current = '';
      }
      if (mountedRef.current && mutSeqRef.current === seq) setBusyKey('');
    }
  }

  function runToggle(ext: ExtensionEntry, enabled: boolean, confirmSha?: string, acceptWarnings = false) {
    if (!isManageableExtension(ext)) return;
    void runMutation(
      `toggle:${ext.id}`,
      signal => toggleExtension(ext.id, {
        enabled,
        ...(confirmSha !== undefined ? { confirm_trust_sha256: confirmSha } : {}),
        ...(acceptWarnings ? { accept_warnings: true } : {}),
      }, signal),
      res => {
        closeTrustModal();
        setNotice({ text: enabled ? t('extActionEnabled', { name: ext.name }) : t('extActionDisabled', { name: ext.name }) });
        void syncStoreExtensions(flattenExtensionState(res));
      },
      err => {
        const prompt = enabled ? extractTrustPrompt(err) : null;
        if (prompt) {
          openTrustModal(ext, prompt.sha256 || undefined);
          return true;
        }
        const findings = enabled ? extractFindings(err) : [];
        if (confirmSha !== undefined) {
          scanAbortRef.current?.abort();
          scanAbortRef.current = undefined;
          scanSeqRef.current++;
          setTrustChecked(false);
          setTrustTarget(cur => cur && cur.ext.id === ext.id
            ? { ...cur, scan: undefined, scanLoading: false, scanError: extErrorText(err), scanErrorFindings: findings }
            : cur);
          return true;
        }
        if (findings.length) {
          setTrustChecked(false);
          setTrustTarget({ ext, scanLoading: false, scanError: extErrorText(err), scanErrorFindings: findings });
          return true;
        }
        return false;
      },
    );
  }

  function handleToggleClick(ext: ExtensionEntry) {
    if (!canManageRef.current || mutAbortRef.current || !isManageableExtension(ext)) return;
    const enabled = isExtensionEnabled(ext);
    if (enabled) {
      runToggle(ext, false);
      return;
    }
    if (ext.needs_trust_confirmation || ext.trusted !== true) {
      openTrustModal(ext, ext.sha256);
      return;
    }
    runToggle(ext, true);
  }

  function handleReload() {
    void runMutation(
      'reload',
      signal => reloadExtensions(signal),
      res => {
        // Also invalidate the module URL when the shared event stream is reconnecting.
        globalThis.window?.dispatchEvent(new CustomEvent('extensions.updated', {
          detail: { reason: 'ui.reload', version: (res && 'version' in res ? res.version : undefined) ?? 'reload-' + Date.now() },
        }));
        setNotice({ text: t('extHubReloaded') });
        void syncStoreExtensions(flattenExtensionState(res));
      },
    );
  }

  const canRemove = canManage && !mutating && removeTarget && extensions.some(ext =>
    ext.id === removeTarget.id && ext.sha256 === removeTarget.sha256 && ext.version === removeTarget.version &&
    ext.managed === true && isManageableExtension(ext));

  function handleConfirmRemove(ext: ExtensionEntry) {
    if (!canRemove || !isLive(epoch) || !isManageableExtension(ext) || ext.managed !== true) return;
    void runMutation(
      `delete:${ext.id}`,
      signal => deleteExtension(ext.id, signal),
      res => {
        setRemoveTarget(undefined);
        setNotice({ text: t('extActionRemoved', { name: ext.name }) });
        void syncStoreExtensions(flattenExtensionState(res));
      },
    );
  }

  function handleInstall(mod: CatalogModule) {
    void runMutation(
      `install:${mod.id}`,
      signal => installExtension(mod.id, { expected_version: mod.version, sha256: mod.sha256, trust: false }, signal),
      res => {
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
    selectTab(HUB_TABS[next][0]);
    document.getElementById(`${uid}-tab-${HUB_TABS[next][0]}`)?.focus();
  }

  const trustScan = trustTarget?.scan;
  const trustDisplayName = trustTarget ? (trustScan?.name || trustTarget.ext.id) : '';
  const trustVersion = trustScan?.version ?? '';
  const trustHasError = Boolean(trustScan && (!trustScan.ok || trustScan.findings.some(f => f.severity === 'error')));
  const trustHasWarning = Boolean(trustScan && trustScan.findings.some(f => f.severity === 'warning'));
  const trustShaMismatch = Boolean(trustTarget?.expectedSha256 && trustScan && trustScan.sha256 !== trustTarget.expectedSha256);
  const trustConfirmDisabled = !trustTarget || !canManage || mutating ||
    trustTarget.scanLoading || Boolean(trustTarget.scanError) || !trustScan ||
    !isValidSha256(trustScan.sha256) || !Array.isArray(trustScan.files) || !Array.isArray(trustScan.findings) ||
    trustShaMismatch || trustHasError || (trustHasWarning && !trustChecked);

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
          onClick={() => selectTab(id)} onKeyDown={e => onTabKeyDown(e, index)}>
          {t(label)}
        </button>)}
      </div>
      {error && <Notice error>{error}</Notice>}
      {notice && <Notice>
        <span class="row spread wrap">
          <span>{notice.text}</span>
          {notice.showInstalled && tab !== 'installed' && <button type="button" onClick={() => selectTab('installed')}>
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
            const manageable = isManageableExtension(ext);
            const enabled = isExtensionEnabled(ext);
            const slots = ext.ui?.slots ?? [];
            const rowBusy = busyKey === `toggle:${ext.id}` || busyKey === `delete:${ext.id}`;
            const hasConfig = Array.isArray(ext.config_schema) && ext.config_schema.length > 0;
            return <article class="ext-card" key={`${ext.id}/${ext.status ?? ''}/${ext.error ?? ''}/${index}`}>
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
              {(ext.status === 'error' || ext.error === 'duplicate_id') && ext.error && <div class="ext-meta">
                <code>{ext.error}</code>
                {ext.error === 'duplicate_id' && <span> · {t('extErrDuplicateId')}</span>}
              </div>}
              {canManage && manageable && <div class="ext-actions">
                <button type="button" role="switch" aria-checked={enabled} disabled={mutating}
                  onClick={() => handleToggleClick(ext)}>
                  {rowBusy && busyKey.startsWith('toggle:') ? t('extActionUpdating')
                    : enabled ? t('extActionDisable') : t('extActionEnable')}
                </button>
                {hasConfig && <button type="button" disabled={mutating}
                  onClick={() => { if (isManageableExtension(ext)) setConfigTarget(ext); }}>
                  {t('extActionConfigure')}
                </button>}
                {ext.managed === true && <button type="button" class="ext-danger-btn" disabled={mutating}
                  onClick={() => { if (isManageableExtension(ext) && ext.managed === true) setRemoveTarget(ext); }}>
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
          : !catalog ? (!catalogError && <div class="row wrap">
            <p class="muted">{t('extCatNotLoaded')}</p>
            <button type="button" disabled={!canManage || mutating} onClick={loadCatalog}>{t('extCatLoad')}</button>
          </div>)
          : catalog.length ? <div class="ext-grid">
            {catalog.map(mod => {
              const installed = installedIds.has(mod.id);
              const installing = busyKey === `install:${mod.id}`;
              const verifying = !installed && pendingInstalls.includes(mod.id);
              return <article class="ext-card" key={mod.id}>
                <div class="ext-card-head">
                  <div class="ext-card-title">
                    <strong>{mod.name}</strong>
                    <span class="ext-meta">
                      {mod.id} · v{mod.version}
                      {mod.author ? ` · ${t('extCatBy', { author: mod.author })}` : ''}
                    </span>
                  </div>
                  {installed ? <span class="badge good">{t('extCatInstalledBadge')}</span>
                    : verifying ? <span class="badge">{t('extCatVerifying')}</span> : null}
                </div>
                {mod.description && <p class="ext-desc">{mod.description}</p>}
                {mod.slots && mod.slots.length > 0 && <div class="ext-slots">
                  {mod.slots.map((kind, i) => <span class="ext-slot-tag" key={`${kind}:${i}`}>{kind}</span>)}
                </div>}
                <div class="ext-actions">
                  <button type="button" class="primary" disabled={installed || verifying || mutating || !canManage}
                    onClick={() => handleInstall(mod)}>
                    {installing ? t('extCatInstalling') : verifying ? t('extCatVerifying') : installed ? t('extCatInstalledBadge') : t('extCatInstall')}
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

    {trustTarget && <Modal title={t('extTrustTitle', { name: trustDisplayName })}
      close={() => { if (!mutating) closeTrustModal(); }}
      busy={busyKey === `toggle:${trustTarget.ext.id}`}>
      <div class="stack">
        <Notice>{t('extTrustWarning')}</Notice>
        <p class="ext-meta">
          {trustScan?.name ? <>{trustScan.name} (<code>{trustTarget.ext.id}</code>)</> : <code>{trustTarget.ext.id}</code>}
          {trustVersion ? ` · ${trustVersion}` : ''}
        </p>
        {trustTarget.scanLoading ? <p class="muted" role="status">{t('extTrustScanning')}</p>
          : trustTarget.scanError ? <div class="stack">
            <Notice error>{trustTarget.scanError}</Notice>
            {trustTarget.scanErrorFindings && <FindingsList findings={trustTarget.scanErrorFindings} alert/>}
            <div class="row wrap">
              <button type="button" disabled={!canManage || mutating}
                onClick={() => openTrustModal(trustTarget.ext, trustTarget.expectedSha256)}>
                {t('extTrustRescan')}
              </button>
            </div>
          </div>
          : trustScan ? <>
            {trustShaMismatch && <div class="stack">
              <Notice error>{t('extTrustVersionChanged')}</Notice>
              <div class="row wrap">
                <button type="button" disabled={mutating} onClick={() => {
                  setTrustChecked(false);
                  setTrustTarget(cur => cur?.scan ? { ...cur, expectedSha256: cur.scan.sha256 } : cur);
                }}>{t('extTrustReviewNew')}</button>
                <button type="button" disabled={!canManage || mutating}
                  onClick={() => openTrustModal(trustTarget.ext, trustTarget.expectedSha256)}>
                  {t('extTrustRescan')}
                </button>
              </div>
            </div>}
            <div class="field">
              <span>{t('extTrustSha')}</span>
              <code class="ext-sha">{trustScan.sha256}</code>
            </div>
            {trustScan.permissions_note && <div class="field">
              <span>{t('extTrustPermissions')}</span>
              <p class="ext-note">{trustScan.permissions_note}</p>
            </div>}
            <div class="field">
              <span>{t('extTrustFiles', { count: trustScan.files.length })}</span>
              {trustScan.files.length > 0 && <ul class="ext-files">
                {trustScan.files.map(file => <li key={file}>{file}</li>)}
              </ul>}
            </div>
            <FindingsList findings={trustScan.findings}/>
            {trustHasError && <Notice error>{t('extTrustScanError')}</Notice>}
            {trustHasWarning && !trustHasError && <label class="row toggle-label">
              <input type="checkbox" checked={trustChecked} disabled={mutating}
                onChange={e => setTrustChecked(e.currentTarget.checked)}/>
              <span>{t('extTrustAckWarn')}</span>
            </label>}
          </> : null}
        <div class="row wrap">
          <button type="button" class="primary" disabled={trustConfirmDisabled}
            onClick={() => {
              if (trustScan && !trustConfirmDisabled) {
                runToggle(trustTarget.ext, true, trustScan.sha256, trustHasWarning && trustChecked);
              }
            }}>
            {busyKey === `toggle:${trustTarget.ext.id}` ? t('extActionUpdating') : t('extTrustConfirm')}
          </button>
          <button type="button" disabled={mutating} onClick={closeTrustModal}>
            {t('cancel')}
          </button>
        </div>
      </div>
    </Modal>}

    {configTarget && <ExtensionConfigForm key={`${configTarget.id}:${epoch}`}
      ext={configTarget} epoch={epoch} localSetup={localSetup} demo={demo}
      close={() => setConfigTarget(undefined)}
      onSaved={result => {
        const name = configTarget.name;
        setConfigTarget(undefined);
        setNotice({ text: t(result?.clearedSecrets?.length ? 'extCfgSavedSecretsCleared' : 'extCfgSaved', { name }) });
        void syncStoreExtensions();
      }}/>}

    {removeTarget && <Modal title={t('extRemoveTitle', { name: removeTarget.name })}
      close={() => { if (!mutating) setRemoveTarget(undefined); }}
      busy={busyKey === `delete:${removeTarget.id}`}>
      <div class="stack">
        <p>{t('extRemoveBody', { id: removeTarget.id })}</p>
        {!mutating && !canRemove && <Notice error>{t('extRemoveChanged')}</Notice>}
        <div class="row wrap">
          <button type="button" disabled={mutating} onClick={() => setRemoveTarget(undefined)}>
            {t('cancel')}
          </button>
          <button type="button" class="ext-danger-btn" disabled={!canRemove}
            onClick={() => handleConfirmRemove(removeTarget)}>
            {busyKey === `delete:${removeTarget.id}` ? t('extActionRemoving') : t('extRemoveConfirm')}
          </button>
        </div>
      </div>
    </Modal>}
  </section>;
}

export default ExtensionsHub;
