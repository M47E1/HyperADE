import { t } from '../i18n';
import { useEffect, useState } from 'preact/hooks';
import { installSessionRecovery } from '../api';
import { post } from '../native';
import { refreshMesh, refreshTheme } from '../state';
import './hubConnection.css';

type HubStatus = 'connected' | 'reconnecting' | 'restarting' | 'exited' | 'error';
export default function HubConnection() {
  const text: Record<Exclude<HubStatus, 'connected'>, string> = {
    reconnecting: t('hubConnecting'),
    restarting: t('hubRestarting'),
    exited: t('hubExited'),
    error: t('hubLost'),
  };
  const [state, setState] = useState<{ status: HubStatus; managed: boolean }>({ status: 'connected', managed: false });
  useEffect(() => {
    let status: HubStatus = 'connected', lastRecovery = -Infinity;
    let pending: Promise<boolean> | undefined, complete: ((ok: boolean) => void) | undefined;
    let timeout: number | undefined;
    const finish = (ok: boolean) => {
      window.clearTimeout(timeout);
      complete?.(ok);
      complete = undefined; pending = undefined;
    };
    const receive = (event: Event) => {
      const detail = (event as CustomEvent).detail;
      if (!detail || typeof detail.managed !== 'boolean' ||
          (detail.status !== 'connected' && !Object.hasOwn(text, detail.status))) return;
      const reconnecting = !!pending || status !== 'connected';
      status = detail.status; setState(detail);
      if (status === 'connected' || status === 'exited' || status === 'error') finish(status === 'connected');
      if (status === 'connected' && reconnecting) {
        void refreshMesh();
        void refreshTheme();
        window.dispatchEvent(new Event('online'));
      }
    };
    window.addEventListener('hyperade:hub-status', receive);
    const offRecovery = installSessionRecovery(() => {
      if (pending) return pending;
      if (status === 'exited' || status === 'restarting' || performance.now() - lastRecovery < 3000) return Promise.resolve(false);
      lastRecovery = performance.now();
      const result = pending = new Promise<boolean>(resolve => { complete = resolve; });
      timeout = window.setTimeout(() => {
        status = 'error'; setState(previous => ({ ...previous, status })); finish(false);
      }, 7000);
      try { post('reconnect_hub'); } catch { finish(false); }
      return result;
    });
    post('get_hub_status');
    return () => { offRecovery(); finish(false); window.removeEventListener('hyperade:hub-status', receive); };
  }, []);

  if (state.status === 'connected') return null;
  return <div class="hub-connection row spread wrap" role="status">
    <span>{text[state.status]}</span>
    {(state.status === 'exited' || state.status === 'error') && <div class="row wrap">
      {state.managed && state.status === 'exited' && <button type="button" class="primary" onClick={() => post('restart_hub')}>{t('restartHub')}</button>}
      <button type="button" onClick={() => post('reconnect_hub')}>{t('retryLink')}</button>
    </div>}
  </div>;
}
