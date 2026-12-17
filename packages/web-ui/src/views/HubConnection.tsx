import { t as tx, useScope } from '../i18n/modals';
import { useEffect, useState } from 'preact/hooks';
import { installSessionRecovery } from '../api';
import { post } from '../native';
import { refreshMesh, refreshTheme } from '../state';
import './hubConnection.css';

type HubStatus = 'connected' | 'reconnecting' | 'restarting' | 'exited' | 'error';
const text = {
  reconnecting: 'hub.reconnecting',
  restarting: 'hub.restarting',
  exited: 'hub.exited',
  error: 'hub.error',
} as const;

export default function HubConnection() {
  useScope();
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
      const previous = status;
      status = detail.status; setState(detail);
      if (status === 'connected' || status === 'exited' || status === 'error') finish(status === 'connected');
      if (status === 'connected' && previous !== 'connected') {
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
    <span>{tx(text[state.status])}</span>
    {(state.status === 'exited' || state.status === 'error') && <div class="row wrap">
      {state.managed && state.status === 'exited' && <button type="button" class="primary" onClick={() => post('restart_hub')}>{tx('hub.restart')}</button>}
      <button type="button" onClick={() => post('reconnect_hub')}>{tx('hub.retry')}</button>
    </div>}
  </div>;
}
