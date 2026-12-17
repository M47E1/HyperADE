import { lazy, Suspense } from 'preact/compat';
import { useEffect, useRef, useState } from 'preact/hooks';
import { apiFetch, errorText } from '../api';
import { Check } from '../icons';
import { useStore } from '../state';
import { presets, type Preset } from '../types';
import { autoCheckUpdates } from '../updatePreferences';
import type { UpdateCheck } from './UpdateModal';
import './update.css';

const UpdateModal = lazy(() => import('./UpdateModal'));

export default function TopbarTools({ preset, mobile, disabled, inSettings, openSettings, chooseTheme }: {
  preset: Preset; mobile: boolean; disabled: boolean; inSettings: boolean;
  openSettings: () => void; chooseTheme: (preset: Preset) => void;
}) {
  const canCheck = useStore(state => state.mesh?.can_check_update === true && !state.switching);
  const [open, setOpen] = useState(false);
  const [badge, setBadge] = useState('');
  const [info, setInfo] = useState<UpdateCheck>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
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

  return <>
    <div class="theme-switch" role="group" aria-label="主题预设">
      {(Object.keys(presets) as Preset[]).map(id => <button key={id} type="button" class={'theme-dot ' + id}
        aria-label={presets[id].label} title={presets[id].label} aria-pressed={id === preset}
        disabled={disabled} onClick={() => chooseTheme(id)}>{preset === id && <Check size={10}/>}</button>)}
    </div>
    {canCheck && <button type="button" class="shell-settings shell-update" aria-haspopup="dialog"
      title={badge ? '发现新版本 ' + badge : '检查更新'} aria-label={badge ? '检查更新（有新版本）' : '检查更新'}
      onClick={() => { setOpen(true); void check(); }}>
      <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true">
        <path d="M20 10a8 8 0 1 0 0 5m0-10v5h-5M12 8v7m-3-3 3 3 3-3"/>
      </svg>
      {!mobile && <span>更新</span>}
      {badge && <i class="update-dot" aria-hidden="true"/>}
    </button>}
    <button type="button" class="shell-settings" title="设置 (Ctrl+, / ⌘,)" aria-label="设置"
      aria-current={inSettings ? 'page' : undefined} onClick={openSettings}>
      <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true">
        <path d="M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2"/>
        <circle cx="12" cy="12" r="7"/><circle cx="12" cy="12" r="2.5"/>
      </svg>
      {!mobile && <span>设置</span>}
    </button>
    {canCheck && open && <Suspense fallback={null}><UpdateModal info={info} checking={busy}
      error={error} recheck={() => void check(true)} close={() => setOpen(false)}/></Suspense>}
  </>;
}
