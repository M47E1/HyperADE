import { t as tx } from '../i18n/settings';
import { useEffect, useState } from 'preact/hooks';
import { post } from '../native';
import { Notice } from '../ui';

type ShellPrefs = { autostart: boolean | null; shortcut: boolean | null; close_to_tray: boolean; error?: string };

export function DesktopPreferences() {
  const [prefs, setPrefs] = useState<ShellPrefs>();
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
    <h2>{tx('pref.title')}</h2>
    <label class="row toggle-label"><input type="checkbox" checked={prefs?.shortcut === true}
      disabled={typeof prefs?.shortcut !== 'boolean'}
      onChange={event => post(event.currentTarget.checked ? 'set_shortcut:on' : 'set_shortcut:off')}/>{tx('pref.desktopShortcut')}</label>
    <label class="row toggle-label"><input type="checkbox" checked={prefs?.autostart === true}
      disabled={typeof prefs?.autostart !== 'boolean'}
      onChange={event => post(event.currentTarget.checked ? 'set_autostart:on' : 'set_autostart:off')}/>{tx('pref.autostartWindows')}</label>
    <label class="field"><span>{tx('pref.closeAction')}</span>
      <select disabled={!prefs} value={prefs?.close_to_tray !== false ? 'tray' : 'exit'}
        onChange={event => post(event.currentTarget.value === 'tray' ? 'set_close_action:tray' : 'set_close_action:exit')}>
        <option value="tray">{tx('pref.closeTray')}</option><option value="exit">{tx('pref.closeExit')}</option>
      </select>
    </label>
    {prefs?.error && <Notice error>{prefs.error}</Notice>}
  </section>;
}
