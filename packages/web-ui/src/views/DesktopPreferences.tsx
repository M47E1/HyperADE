import { t } from '../i18n';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useRef, useState } from 'preact/hooks';
import { post } from '../native';
import { Notice } from '../ui';

type ShellPrefs = { autostart: boolean | null; shortcut: boolean | null; close_to_tray: boolean; error?: string };
const ComposerPreferences = lazy(() => import('./ComposerSuggest').then(m => ({ default: m.ComposerPreferences })));

export function ComposerSettings() {
  const [editing, setEditing] = useState(false);
  return <section class="panel stack">
    <button type="button" aria-expanded={editing} onClick={() => setEditing(!editing)}>{t('composerSettings')}</button>
    {editing && <Suspense fallback={<Notice>{t('readingData')}</Notice>}><ComposerPreferences/></Suspense>}
  </section>;
}

const commands = {
  shortcut: ['set_shortcut:off', 'set_shortcut:on'],
  autostart: ['set_autostart:off', 'set_autostart:on'],
  close_to_tray: ['set_close_action:exit', 'set_close_action:tray'],
} as const;
type Preference = keyof typeof commands;

export function DesktopPreferences() {
  const [prefs, setPrefs] = useState<ShellPrefs>();
  const [status, setStatus] = useState<'savingSettings' | 'savedSettings' | 'settingsSaveFailed'>();
  const pending = useRef<{ field: Preference; value: boolean }>();
  const saving = status === 'savingSettings';

  function save(field: Preference, value: boolean) {
    if (pending.current) return;
    pending.current = { field, value };
    setStatus('savingSettings');
    try { post(commands[field][value ? 1 : 0]); }
    catch { pending.current = undefined; setStatus('settingsSaveFailed'); }
  }

  useEffect(() => {
    if (!saving) return;
    const timer = setTimeout(() => {
      pending.current = undefined;
      setStatus('settingsSaveFailed');
    }, 10_000);
    return () => clearTimeout(timer);
  }, [saving]);

  useEffect(() => {
    const receive = (event: Event) => {
      const { detail } = event as CustomEvent<ShellPrefs>;
      if (typeof detail?.close_to_tray !== 'boolean') return;
      setPrefs(detail);
      const request = pending.current;
      if (!request && !detail.error) return;
      pending.current = undefined;
      setStatus(request && !detail.error && detail[request.field] === request.value
        ? 'savedSettings' : 'settingsSaveFailed');
    };
    window.addEventListener('hyperade:shell-prefs', receive);
    post('get_shell_prefs');
    return () => window.removeEventListener('hyperade:shell-prefs', receive);
  }, []);
  return <section class="panel stack">
    <h2>{t('desktop')}</h2>
    <label class="row toggle-label"><input type="checkbox" checked={prefs?.shortcut === true}
      disabled={saving || typeof prefs?.shortcut !== 'boolean'}
      onChange={event => save('shortcut', event.currentTarget.checked)}/>{t('shortcut')}</label>
    <label class="row toggle-label"><input type="checkbox" checked={prefs?.autostart === true}
      disabled={saving || typeof prefs?.autostart !== 'boolean'}
      onChange={event => save('autostart', event.currentTarget.checked)}/>{t('startLogin')}</label>
    <label class="field"><span>{t('onClose')}</span>
      <select disabled={!prefs || saving} value={prefs?.close_to_tray !== false ? 'tray' : 'exit'}
        onChange={event => save('close_to_tray', event.currentTarget.value === 'tray')}>
        <option value="tray">{t('minimizeTray')}</option><option value="exit">{t('exit')}</option>
      </select>
    </label>
    {status && <Notice error={status === 'settingsSaveFailed'}>{t(status)} {status === 'settingsSaveFailed' && prefs?.error}</Notice>}
  </section>;
}
