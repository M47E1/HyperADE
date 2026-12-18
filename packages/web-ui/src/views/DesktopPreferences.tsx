import { t } from '../i18n';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { useStore } from '../state';
import { post } from '../native';
import { Notice } from '../ui';

type ShellPrefs = { autostart: boolean | null; shortcut: boolean | null; close_to_tray: boolean; error?: string };
const ComposerPreferences = lazy(() => import('./ComposerSuggest').then(m => ({ default: m.ComposerPreferences })));

export function DesktopPreferences() {
  const [prefs, setPrefs] = useState<ShellPrefs>();
  const local = useStore(s => s.mesh?.local_setup && !s.demo);
  const [editing, setEditing] = useState(false);
  useEffect(() => {
    const receive = (event: Event) => {
      const detail = (event as CustomEvent).detail;
      if (typeof detail?.close_to_tray === 'boolean') setPrefs(detail);
    };
    window.addEventListener('hyperade:shell-prefs', receive);
    post('get_shell_prefs');
    return () => window.removeEventListener('hyperade:shell-prefs', receive);
  }, []);
  return <section class="panel stack">
    <h2>{t('desktop')}</h2>
    <label class="row toggle-label"><input type="checkbox" checked={prefs?.shortcut === true}
      disabled={typeof prefs?.shortcut !== 'boolean'}
      onChange={event => post(event.currentTarget.checked ? 'set_shortcut:on' : 'set_shortcut:off')}/>{t('shortcut')}</label>
    <label class="row toggle-label"><input type="checkbox" checked={prefs?.autostart === true}
      disabled={typeof prefs?.autostart !== 'boolean'}
      onChange={event => post(event.currentTarget.checked ? 'set_autostart:on' : 'set_autostart:off')}/>{t('startLogin')}</label>
    <label class="field"><span>{t('onClose')}</span>
      <select disabled={!prefs} value={prefs?.close_to_tray !== false ? 'tray' : 'exit'}
        onChange={event => post(event.currentTarget.value === 'tray' ? 'set_close_action:tray' : 'set_close_action:exit')}>
        <option value="tray">{t('minimizeTray')}</option><option value="exit">{t('exit')}</option>
      </select>
    </label>
    {prefs?.error && <Notice error>{prefs.error}</Notice>}
    {local && <button type="button" aria-expanded={editing} onClick={() => setEditing(!editing)}>{t('composerSettings')}</button>}
    {local && editing && <Suspense fallback={null}><ComposerPreferences/></Suspense>}
  </section>;
}
