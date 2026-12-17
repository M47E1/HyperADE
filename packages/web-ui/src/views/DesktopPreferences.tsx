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
    <h2>桌面客户端</h2>
    <label class="row toggle-label"><input type="checkbox" checked={prefs?.shortcut === true}
      disabled={typeof prefs?.shortcut !== 'boolean'}
      onChange={event => post(event.currentTarget.checked ? 'set_shortcut:on' : 'set_shortcut:off')}/>桌面快捷方式</label>
    <label class="row toggle-label"><input type="checkbox" checked={prefs?.autostart === true}
      disabled={typeof prefs?.autostart !== 'boolean'}
      onChange={event => post(event.currentTarget.checked ? 'set_autostart:on' : 'set_autostart:off')}/>登录 Windows 后静默启动</label>
    <label class="field"><span>关闭行为</span>
      <select disabled={!prefs} value={prefs?.close_to_tray !== false ? 'tray' : 'exit'}
        onChange={event => post(event.currentTarget.value === 'tray' ? 'set_close_action:tray' : 'set_close_action:exit')}>
        <option value="tray">最小化到托盘</option><option value="exit">直接退出</option>
      </select>
    </label>
    {prefs?.error && <Notice error>{prefs.error}</Notice>}
  </section>;
}
