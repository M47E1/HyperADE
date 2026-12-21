import { language, t } from '../i18n';
import { useEffect, useRef, useState } from 'preact/hooks';
import { apiFetch, errorText } from '../api';
import { Check, ic } from '../icons';
import { native, post } from '../native';
import * as store from '../state';
import { commercial, presets, type Preset, type ThemeConfig } from '../types';
import { autoCheckUpdates } from '../updatePreferences';
import type { UpdateCheck } from './UpdateModal';
import './update.css';

const Inbox = ic('M4 13V6a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2ZM4 13h5l2 3h2l2-3h5');
const Settings = ic('M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2M19 12a7 7 0 1 1-14 0 7 7 0 1 1 14 0M14.5 12a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0');

export interface SwitchProps {
  disabled: boolean;
  chooseTheme: (patch: Partial<ThemeConfig>) => void;
}

export function ThemePresets({ preset, disabled, chooseTheme, onPick }: SwitchProps & {
  preset: Preset;
  onPick?: (id: Preset) => void;
}) {
  return <div class="theme-switch" role="group" aria-label={t('themePresets')}>
    {(Object.keys(presets) as Preset[]).map(id => <button key={id} type="button" class={'theme-dot ' + id}
      aria-label={t(presets[id].label)} title={t(presets[id].label)} aria-pressed={id === preset}
      disabled={disabled} onClick={() => { chooseTheme({ preset: id }); onPick?.(id); }}>{preset === id && <Check size={10}/>}</button>)}
  </div>;
}

export function ThemeSwitches({ disabled, chooseTheme }: SwitchProps) {
  const theme = store.useStore(state => state.theme);
  const locale = language === 'en' ? 'zh-CN' : 'en';
  const portrait = theme.sprite_enabled ? t('switchToMinimal') : t('switchToSprites');
  const translate = locale === 'en' ? t('switchToEnglish') : t('switchToChinese');
  return <>
    {!commercial && <button type="button" class="chip" disabled={disabled} title={portrait} aria-label={portrait}
      onClick={() => chooseTheme({ sprite_enabled: !theme.sprite_enabled })}>
      {theme.sprite_enabled ? t('minimal') : t('sprites')}
    </button>}
    <button type="button" class="chip" disabled={disabled} title={translate} aria-label={translate}
      onClick={() => chooseTheme({ locale })}>{locale === 'en' ? t('enShort') : t('zhShort')}</button>
  </>;
}

function canAutoPrepare(result: UpdateCheck) {
  return native && result.update_available && !!result.latest_version && !!result.asset &&
    result.sha256_status === 'manifest_available' &&
    (result.deployment_mode === 'installer' || result.deployment_mode === 'portable');
}

function hasActiveTurns() {
  const state = store.getState();
  return store.telemetry(state).running > 0 || state.commanderBusy.size > 0 ||
    state.pendingApprovals > 0 || state.inboxCount > 0;
}

export function useTopbarTools({ preset, mobile, disabled, inSettings, openSettings, chooseTheme, setInbox }: SwitchProps & {
  preset: Preset; mobile: boolean; inSettings: boolean;
  openSettings: () => void; setInbox: (open: boolean) => void;
}) {
  const setInboxCount = store.setInboxPending;
  const spriteEnabled = store.useStore(state => state.theme.sprite_enabled);
  const canCheck = store.useStore(state => state.mesh?.can_check_update === true && !state.switching);
  const demo = store.useStore(state => state.demo === true || state.mesh?.demo_mode === true);
  const inboxReady = store.useStore(state => Boolean(state.mesh) && !state.switching) && !demo;
  const [open, setOpen] = useState(false);
  const [badge, setBadge] = useState('');
  const [preparedVersion, setPreparedVersion] = useState('');
  const [info, setInfo] = useState<UpdateCheck>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [showSpritePill, setShowSpritePill] = useState(false);
  const inboxCount = store.useStore(state => state.inboxCount);
  const request = useRef<AbortController>();
  const preparedRef = useRef('');
  const directInstallRef = useRef(false);
  const openRef = useRef(false);
  openRef.current = open;
  const spriteTimer = useRef<ReturnType<typeof setTimeout>>();

  function revealSpritePill() {
    if (commercial || mobile) return;
    setShowSpritePill(true);
    if (spriteTimer.current) clearTimeout(spriteTimer.current);
    spriteTimer.current = setTimeout(() => {
      spriteTimer.current = undefined;
      setShowSpritePill(false);
    }, 10_000);
  }

  useEffect(() => {
    if (!mobile) return;
    setShowSpritePill(false);
    if (spriteTimer.current) {
      clearTimeout(spriteTimer.current);
      spriteTimer.current = undefined;
    }
  }, [mobile]);

  useEffect(() => () => {
    if (spriteTimer.current) clearTimeout(spriteTimer.current);
  }, []);

  async function check(force = false) {
    if (!canCheck || request.current) return;
    const abort = request.current = new AbortController();
    setBusy(true); setError('');
    try {
      const result = await apiFetch<UpdateCheck>('/api/system/update/check' + (force ? '?force=1' : ''), { signal: abort.signal });
      if (!abort.signal.aborted) {
        setInfo(result);
        const nextBadge = result.update_available ? result.latest_version ?? '' : '';
        setBadge(nextBadge);
        if (!nextBadge) {
          setPreparedVersion('');
          preparedRef.current = '';
        } else if (canAutoPrepare(result) && preparedRef.current !== nextBadge) {
          preparedRef.current = nextBadge;
          try { post('prepare_update:' + nextBadge); } catch { preparedRef.current = ''; }
        }
      }
    } catch (err) { if (!abort.signal.aborted) setError(errorText(err)); }
    finally { if (request.current === abort) { request.current = undefined; setBusy(false); } }
  }

  useEffect(() => {
    if (!canCheck) {
      setOpen(false); setBadge(''); setPreparedVersion(''); preparedRef.current = ''; directInstallRef.current = false; setInfo(undefined); setBusy(false);
      return;
    }
    const available = (event: Event) => {
      const version = (event as CustomEvent).detail?.latest_version;
      if (typeof version === 'string' && version.length <= 80) setBadge(version);
    };
    const updateStatus = (event: Event) => {
      const detail = (event as CustomEvent).detail;
      if (detail?.status === 'ready' && typeof detail.version === 'string' && detail.version.length <= 80) {
        setPreparedVersion(detail.version);
      } else if (detail?.status === 'prepare_failed') {
        setPreparedVersion('');
        preparedRef.current = '';
      } else if (detail?.status === 'prepare_skipped') {
        preparedRef.current = '';
      } else if (detail?.status === 'cancelled') {
        directInstallRef.current = false;
      } else if (detail?.status === 'error') {
        setPreparedVersion('');
        preparedRef.current = '';
        if (directInstallRef.current && !openRef.current) {
          directInstallRef.current = false;
          setError(typeof detail.message === 'string' && detail.message ? detail.message : t('installFailed'));
          setOpen(true);
        } else {
          directInstallRef.current = false;
        }
      }
    };
    const openUpdate = () => { setOpen(true); void check(); };
    window.addEventListener('system.update_available', available);
    window.addEventListener('hyperade:update-status', updateStatus);
    window.addEventListener('hyperade:open-update', openUpdate);
    if (autoCheckUpdates()) void check();
    return () => {
      window.removeEventListener('system.update_available', available);
      window.removeEventListener('hyperade:update-status', updateStatus);
      window.removeEventListener('hyperade:open-update', openUpdate);
      request.current?.abort();
      request.current = undefined;
    };
  }, [canCheck]);

  useEffect(() => {
    if (!inboxReady) {
      setInbox(false);
      setInboxCount(0);
      return;
    }
    const abort = new AbortController();
    const { signal } = abort;
    let revision = 0;
    const loadCount = async (event?: Event) => {
      const request = ++revision;
      if (event && setInboxCount((event as CustomEvent).detail?.pending_count)) return;
      const data = await apiFetch<{ pending_count: number }>('/api/inbox?status=pending&limit=1', { signal }).catch(() => null);
      if (data && !signal.aborted && request === revision) setInboxCount(data.pending_count);
    };
    window.addEventListener('inbox.updated', loadCount, { signal });
    void loadCount();
    return () => abort.abort();
  }, [inboxReady]);

  const inboxTitle = inboxCount > 0 ? t('inboxPending', { count: inboxCount }) : t('inboxTitle');
  const spriteTitle = spriteEnabled ? t('switchToMinimal') : t('switchToSprites');
  const readyToRestart = !!preparedVersion && preparedVersion === badge;
  const updatePillLabel = badge
    ? (readyToRestart ? t('restartUpdatePill', { version: badge }) : t('newVersionPill', { version: badge }))
    : '';
  const buttons = <>
    <ThemePresets preset={preset} disabled={disabled} chooseTheme={chooseTheme} onPick={revealSpritePill}/>
    {!commercial && !mobile && showSpritePill && <button type="button" class="chip sprite-quick-pill" disabled={disabled}
      title={spriteTitle} aria-label={spriteTitle}
      onClick={() => { chooseTheme({ sprite_enabled: !spriteEnabled }); revealSpritePill(); }}>
      {spriteEnabled ? t('minimal') : t('sprites')}
    </button>}
    {!demo && inboxCount > 0 && <button type="button" class="shell-settings shell-inbox" aria-haspopup="dialog"
      disabled={demo || disabled} title={inboxTitle} aria-label={inboxTitle} onClick={() => setInbox(true)}>
      <Inbox/>
      <span class="inbox-badge">{inboxCount > 99 ? '99+' : inboxCount}</span>
    </button>}
    {canCheck && badge && <button type="button" class={'shell-update-pill' + (readyToRestart ? ' is-ready' : '')}
      aria-haspopup="dialog" title={updatePillLabel} aria-label={updatePillLabel}
      onClick={() => {
        if (readyToRestart && !hasActiveTurns()) {
          directInstallRef.current = true;
          try { post('install_prepared_update:' + preparedVersion); return; }
          catch { directInstallRef.current = false; /* Fall back to modal */ }
        }
        directInstallRef.current = false;
        setOpen(true);
        void check();
      }}>
      {updatePillLabel}
    </button>}
    <button type="button" class="shell-settings" title={t('settingsShortcut')} aria-label={t('settings')}
      aria-current={inSettings ? 'page' : undefined} onClick={openSettings}>
      <Settings/>
    </button>
  </>;
  return { buttons, inboxReady, setInboxCount, update: canCheck && open && {
    info, checking: busy, error, preparedVersion, recheck: () => void check(true), close: () => setOpen(false),
  } };
}
