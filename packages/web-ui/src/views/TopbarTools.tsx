import { language, t } from '../i18n';
import { useEffect, useRef, useState } from 'preact/hooks';
import { apiFetch, errorText } from '../api';
import { Check, ic } from '../icons';
import { useStore } from '../state';
import { commercial, presets, type Preset, type ThemeConfig } from '../types';
import { autoCheckUpdates } from '../updatePreferences';
import type { UpdateCheck } from './UpdateModal';
import './update.css';

const Inbox = ic('M4 13V6a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2ZM4 13h5l2 3h2l2-3h5');
const Update = ic('M20 10a8 8 0 1 0 0 5m0-10v5h-5M12 8v7m-3-3 3 3 3-3');
const Settings = ic('M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2M19 12a7 7 0 1 1-14 0 7 7 0 1 1 14 0M14.5 12a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0');

export interface SwitchProps {
  disabled: boolean;
  chooseTheme: (patch: Partial<ThemeConfig>) => void;
}

export function ThemePresets({ preset, disabled, chooseTheme }: SwitchProps & { preset: Preset }) {
  return <div class="theme-switch" role="group" aria-label={t('themePresets')}>
    {(Object.keys(presets) as Preset[]).map(id => <button key={id} type="button" class={'theme-dot ' + id}
      aria-label={t(presets[id].label)} title={t(presets[id].label)} aria-pressed={id === preset}
      disabled={disabled} onClick={() => chooseTheme({ preset: id })}>{preset === id && <Check size={10}/>}</button>)}
  </div>;
}

export function ThemeSwitches({ disabled, chooseTheme }: SwitchProps) {
  const theme = useStore(state => state.theme);
  const locale = language === 'en' ? 'zh-CN' : 'en';
  const portrait = theme.sprite_enabled ? t('switchToMinimal') : t('switchToSprites');
  const translate = locale === 'en' ? t('switchToEnglish') : t('switchToChinese');
  return <>
    {!commercial && <button type="button" class="chip" disabled={disabled} title={portrait} aria-label={portrait}
      onClick={() => chooseTheme({ sprite_enabled: !theme.sprite_enabled })}>
      {theme.sprite_enabled ? t('minimal') : t('sprites')}
    </button>}
    <button type="button" class="chip" disabled={disabled} title={translate} aria-label={translate}
      onClick={() => chooseTheme({ locale })}>{t('enShort')} / {t('zhShort')}</button>
  </>;
}

export function useTopbarTools({ preset, mobile, disabled, inSettings, openSettings, chooseTheme, setInbox }: SwitchProps & {
  preset: Preset; mobile: boolean; inSettings: boolean;
  openSettings: () => void; setInbox: (open: boolean) => void;
}) {
  const canCheck = useStore(state => state.mesh?.can_check_update === true && !state.switching);
  const demo = useStore(state => state.demo === true || state.mesh?.demo_mode === true);
  const inboxReady = useStore(state => Boolean(state.mesh) && !state.switching) && !demo;
  const [open, setOpen] = useState(false);
  const [badge, setBadge] = useState('');
  const [info, setInfo] = useState<UpdateCheck>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [inboxCount, setInboxCount] = useState(0);
  const request = useRef<AbortController>();

  async function check(force = false) {
    if (!canCheck || request.current) return;
    const abort = request.current = new AbortController();
    setBusy(true); setError('');
    try {
      const result = await apiFetch<UpdateCheck>('/api/system/update/check' + (force ? '?force=1' : ''), { signal: abort.signal });
      if (!abort.signal.aborted) {
        setInfo(result);
        setBadge(result.update_available ? result.latest_version ?? '' : '');
      }
    } catch (err) { if (!abort.signal.aborted) setError(errorText(err)); }
    finally { if (request.current === abort) { request.current = undefined; setBusy(false); } }
  }

  useEffect(() => {
    if (!canCheck) {
      setOpen(false); setBadge(''); setInfo(undefined); setBusy(false);
      return;
    }
    const available = (event: Event) => {
      const version = (event as CustomEvent).detail?.latest_version;
      if (typeof version === 'string' && version.length <= 80) setBadge(version);
    };
    window.addEventListener('system.update_available', available);
    if (autoCheckUpdates()) void check();
    return () => {
      window.removeEventListener('system.update_available', available);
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
    const loadCount = async () => {
      try {
        const res = await apiFetch<{ pending_count?: unknown }>('/api/inbox?status=pending&limit=1', { signal: abort.signal });
        if (!abort.signal.aborted && typeof res.pending_count === 'number' && Number.isFinite(res.pending_count))
          setInboxCount(Math.max(0, Math.trunc(res.pending_count)));
      } catch { /* Keep top bar quiet when offline; SSE or opening retries. */ }
    };
    const onUpdated = (event: Event) => {
      const count = (event as CustomEvent).detail?.pending_count;
      if (typeof count === 'number' && Number.isSafeInteger(count) && count >= 0) setInboxCount(count);
      else void loadCount();
    };
    window.addEventListener('inbox.updated', onUpdated);
    void loadCount();
    return () => {
      window.removeEventListener('inbox.updated', onUpdated);
      abort.abort();
    };
  }, [inboxReady]);

  const inboxTitle = inboxCount > 0 ? t('inboxPending', { count: inboxCount }) : t('inboxTitle');
  const buttons = <>
    <ThemePresets preset={preset} disabled={disabled} chooseTheme={chooseTheme}/>
    {!mobile && <ThemeSwitches disabled={disabled} chooseTheme={chooseTheme}/>}
    <button type="button" class="shell-settings shell-inbox" aria-haspopup="dialog"
      disabled={demo || disabled}
      title={inboxTitle} aria-label={inboxTitle} onClick={() => setInbox(true)}>
      <Inbox/>
      {!mobile && <span>{t('inbox')}</span>}
      {!demo && inboxCount > 0 && <span class="inbox-badge">{inboxCount > 99 ? '99+' : inboxCount}</span>}
    </button>
    {canCheck && <button type="button" class="shell-settings shell-update" aria-haspopup="dialog"
      title={badge ? t('newVersion', { version: badge }) : t('checkUpdates')} aria-label={badge ? t('updateAvailable') : t('checkUpdates')}
      onClick={() => { setOpen(true); void check(); }}>
      <Update/>
      {!mobile && <span>{t('update')}</span>}
      {badge && <i class="update-dot" aria-hidden="true"/>}
    </button>}
    <button type="button" class="shell-settings" title={t('settingsShortcut')} aria-label={t('settings')}
      aria-current={inSettings ? 'page' : undefined} onClick={openSettings}>
      <Settings/>
      {!mobile && <span>{t('settings')}</span>}
    </button>
  </>;
  return { buttons, inboxReady, setInboxCount, update: canCheck && open && {
    info, checking: busy, error, recheck: () => void check(true), close: () => setOpen(false),
  } };
}
