import { t } from '../i18n';
import { useEffect, useRef, useState } from 'preact/hooks';
import { installSessionRecovery, recoverSession, requestExtension } from '../api';
import { post } from '../native';
import type { extensionSlots } from '../extensions';
import { Activity, ChatIcon, FeedIcon } from '../icons';
import { Emblem } from '../hud';
import { getState, monitorHub, refreshExtensions, refreshMesh, refreshTheme, setHubStatus, useStore, type HubStatus } from '../state';
import './hubConnection.css';

function navSlotIcon(icon?: string) {
  if (icon === 'chat' || icon === 'desk' || icon === 'bot') return <ChatIcon/>;
  if (icon === 'feed' || icon === 'news' || icon === 'brief') return <FeedIcon/>;
  if (icon === 'ops' || icon === 'telemetry') return <Activity/>;
  return <Emblem/>;
}

// Keep optional Hub extension tabs and their background polling off the default path.
export function ExtensionTab({ item: { key, ext, slot }, compact, active }: {
  item: ReturnType<typeof extensionSlots>[number]; compact: boolean; active: boolean;
}) {
  return <button type="button" aria-current={active ? 'page' : undefined} onClick={() => { location.hash = '#' + key; }}>
    <span class="nav-ico">{navSlotIcon(slot.icon)}</span><span>{compact && slot.short_label || slot.label || ext.name}</span>
    {slot.badge_endpoint && <ExtensionTabBadge extId={ext.id} endpoint={slot.badge_endpoint}/>}
  </button>;
}

export function ExtensionTabBadge({ extId, endpoint }: { extId: string; endpoint: string }) {
  const [count, setCount] = useState(0);
  useEffect(() => {
    let alive = true;
    const poll = () => {
      if (getState().demo) return;
      void requestExtension<{ count?: number; unread?: number } | number>(extId, endpoint)
        .then(res => {
          if (!alive) return;
          const n = typeof res === 'number' ? res
            : res && typeof res === 'object' && !(res instanceof ArrayBuffer) ? (res.unread ?? res.count ?? 0) : 0;
          setCount(Number.isFinite(n) && n > 0 ? Math.floor(n) : 0);
        }).catch(() => {});
    };
    poll();
    const id = setInterval(poll, 25_000);
    const events = ['focus', 'online', 'hyperade-badge-refresh'];
    for (const event of events) window.addEventListener(event, poll);
    return () => {
      alive = false; clearInterval(id);
      for (const event of events) window.removeEventListener(event, poll);
    };
  }, [extId, endpoint]);
  return count > 0 ? <b class="nav-count" aria-label={t('unread', { count })}>{count}</b> : null;
}

type HubInfo = { managed: boolean; external_only?: boolean; detail?: string };

export function observeHubStream(active: () => boolean) {
  let closed = false;
  let disconnects = 0, renewing = false;
  const renew = async () => {
    if (renewing || closed || !active()) return;
    renewing = true;
    try { await recoverSession(); }
    catch { /* Leave retries to the stream's backoff. */ }
    finally { renewing = false; }
  };
  // The stream callback reports liveness only. Match the existing same-origin
  // request in WebView2; never open a second stream or intercept global fetch.
  let auth: PerformanceObserver | undefined;
  if (typeof window !== 'undefined' && typeof window.PerformanceObserver === 'function' && active()) {
    auth = new window.PerformanceObserver(batch => {
      if (closed || !active() || getState().connection === 'live') return;
      for (const entry of batch.getEntries() as PerformanceResourceTiming[]) {
        if (entry.initiatorType === 'fetch' && entry.responseStatus >= 400 && entry.name.split('?')[0] === location.origin + '/api/events') {
          disconnects = 0;
          if (entry.responseStatus === 401) void renew();
        }
      }
    });
    auth.observe({ entryTypes: ['resource'] });
  }
  return {
    report(live: boolean) {
      if (live) disconnects = 0;
      else if (++disconnects % 3 === 0) void renew();
    },
    close() { closed = true; auth?.disconnect(); },
  };
}

export default function HubConnection() {
  const text: Record<Exclude<HubStatus, 'connected'>, string> = {
    reconnecting: t('hubConnecting'),
    restarting: t('hubRestarting'),
    exited: t('hubExited'),
    error: t('hubLost'),
  };
  const status = useStore(state => state.hubStatus);
  const [info, setInfo] = useState<HubInfo>({ managed: false });
  const retry = useRef<() => void>();
  useEffect(() => {
    let lastRecovery = -Infinity;
    let pending: Promise<boolean> | undefined, complete: ((ok: boolean) => void) | undefined;
    let timeout: number | undefined;
    const finish = (ok: boolean) => {
      window.clearTimeout(timeout);
      complete?.(ok);
      complete = undefined; pending = undefined;
    };
    const receive = (event: Event) => {
      const data = (event as CustomEvent<HubInfo & { status: HubStatus }>).detail;
      if (!data || typeof data.managed !== 'boolean') return;
      const { status, managed, external_only, detail } = data;
      if (typeof status !== 'string' || (status !== 'connected' && !Object.hasOwn(text, status))) return;
      const reconnecting = !!pending || getState().hubStatus !== 'connected';
      setInfo({ managed, external_only, detail: typeof detail === 'string' && !/failed to fetch/i.test(detail) ? detail.trim() : '' });
      setHubStatus(status);
      if (status === 'connected' || status === 'exited' || status === 'error') finish(status === 'connected');
      if (status === 'connected' && reconnecting) {
        void refreshMesh();
        void refreshTheme();
        const { demo, extensionsError, extensions } = getState();
        if (!demo && (extensionsError || !extensions.length)) void refreshExtensions();
        window.dispatchEvent(new Event('online'));
      }
    };
    window.addEventListener('hyperade:hub-status', receive);
    const requestReconnect = (manual: boolean) => {
      if (pending) return pending;
      const { hubStatus: status } = getState();
      if (status === 'restarting' || (!manual && (status === 'exited' || performance.now() - lastRecovery < 3000)))
        return Promise.resolve(false);
      lastRecovery = performance.now();
      const result = pending = new Promise<boolean>(resolve => { complete = resolve; });
      setHubStatus('reconnecting');
      setInfo(previous => ({ ...previous, detail: '' }));
      const fail = () => {
        setHubStatus('error'); finish(false);
      };
      timeout = window.setTimeout(fail, 7000);
      try { post('reconnect_hub'); } catch { fail(); }
      return result;
    };
    retry.current = () => requestReconnect(true);
    const offRecovery = installSessionRecovery(() => requestReconnect(false));
    monitorHub(observeHubStream);
    post('get_hub_status');
    return () => {
      monitorHub(); offRecovery(); finish(false); window.removeEventListener('hyperade:hub-status', receive);
      setHubStatus('connected');
    };
  }, []);

  if (status === 'connected') return null;
  const stopped = status === 'exited' || status === 'error';
  return <div class="hub-connection row spread wrap" role="status">
    <span style={{ overflowWrap: 'anywhere' }}>{text[status]}
      {stopped && info.detail && <span class="dim"> {info.detail}</span>}
    </span>
    {stopped && <div class="row wrap">
      {!info.external_only && info.managed && status === 'exited' &&
        <button type="button" class="primary" onClick={() => post('restart_hub')}>{t('restartHub')}</button>}
      {!info.external_only && !info.managed && status === 'error' &&
        <button type="button" class="primary" onClick={() => post('start_managed_hub')}>{t('startManagedHub')}</button>}
      <button type="button" onClick={retry.current}>{t('retryLink')}</button>
    </div>}
  </div>;
}
