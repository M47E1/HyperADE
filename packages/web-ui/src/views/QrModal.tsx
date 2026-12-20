import { t, type Key } from '../i18n';
import { useEffect, useState } from 'preact/hooks';
import { errorText } from '../api';
import { readOnboardingQr } from '../routeApi';
import { Copy, RefreshCw } from '../openIcons';
import type { OnboardingQrResponse } from '../types';
import { Modal, Notice } from '../ui';
import {
  changeMobileAccess, exitDemo, readCloudflare, rescanCloudflare, saveCloudflare, setupError, toggleCloudflare,
} from './setupApi';
import type { CloudflareState } from './setupApi';

export default function QrModal({ close }: { close: () => void }) {
  const [tab, setTab] = useState<'cloudflare' | 'tailscale'>('cloudflare');
  const [busy, setBusy] = useState(false);
  const local = ['localhost', '[::1]'].includes(location.hostname) || /^127(?:\.\d{1,3}){3}$/.test(location.hostname);
  return <Modal title={t('qrTitle')} close={close} busy={busy}>
    <div class="stack">
      <div class="row wrap" role="group" aria-label={t('mobileMethod')}>
        <button type="button" class={tab === 'cloudflare' ? 'primary' : ''} aria-pressed={tab === 'cloudflare'}
          disabled={busy} onClick={() => setTab('cloudflare')}>{t('publicAccess')}</button>
        <button type="button" class={tab === 'tailscale' ? 'primary' : ''} aria-pressed={tab === 'tailscale'}
          disabled={busy} onClick={() => setTab('tailscale')}>{t('privateAccess')}</button>
      </div>
      {tab === 'cloudflare' ? <CloudflarePanel local={local} onBusy={setBusy}/>
        : <TailscalePanel local={local} onBusy={setBusy}/>}
    </div>
  </Modal>;
}

function DemoAccess({ message, onBusy, reload }: { message: string; onBusy: (busy: boolean) => void; reload: () => void }) {
  const [pending] = useState({ current: false });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function switchMode() {
    if (pending.current) return;
    pending.current = true;
    setBusy(true); onBusy(true); setError('');
    try { await exitDemo(); reload(); }
    catch (err) { setError(setupError(err)); }
    finally { pending.current = false; setBusy(false); onBusy(false); }
  }
  return <>
    <div class="row spread wrap">
      <Notice>{message}</Notice>
      <button type="button" class="primary" disabled={busy} aria-busy={busy} onClick={() => void switchMode()}>
        {busy ? t('processing') : t('qrExitDemo')}
      </button>
    </div>
    {error && <Notice error>{error}</Notice>}
  </>;
}

function TailscalePanel({ local, onBusy }: { local: boolean; onBusy: (busy: boolean) => void }) {
  const [host, setHost] = useState('');
  const [req, setReq] = useState({ host: '', tick: 0 });
  const [qr, setQr] = useState<OnboardingQrResponse>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copyMsg, setCopyMsg] = useState<Key | ''>('');
  const [changing, setChanging] = useState(false);

  useEffect(() => {
    const abort = new AbortController();
    setBusy(true); setError(''); setCopyMsg(''); setQr(undefined);
    void readOnboardingQr(req.host, abort.signal)
      .then(result => { if (!abort.signal.aborted) setQr(result); })
      .catch(err => { if (!abort.signal.aborted) setError(errorText(err)); })
      .finally(() => { if (!abort.signal.aborted) setBusy(false); });
    return () => abort.abort();
  }, [req]);

  const svgSrc = qr?.svg ? `data:image/svg+xml;charset=utf-8,${encodeURIComponent(qr.svg)}` : '';

  async function copyUrl() {
    if (!qr?.url) return;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(qr.url);
        setCopyMsg('copiedLink');
        return;
      }
    } catch { /* Fallback below */ }
    try {
      const ta = document.createElement('textarea');
      ta.value = qr.url;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      if (ok) { setCopyMsg('copiedLink'); return; }
    } catch { /* Fallback notice below */ }
    setCopyMsg('httpCopy');
  }

  async function mobileAccess(enabled: boolean) {
    if (changing || busy) return;
    onBusy(true); setChanging(true); setError(''); setCopyMsg('');
    try {
      setQr(await changeMobileAccess(enabled));
      setHost('');
    } catch (err) { setError(setupError(err)); }
    finally { setChanging(false); onBusy(false); }
  }

  const disabled = busy || changing;
  return (
    <div class="stack">
      <p class="muted">{t('privateQr')}</p>
      <form class="row wrap" onSubmit={event => { event.preventDefault(); setReq(prev => ({ host: host.trim(), tick: prev.tick + 1 })); }}>
        <input type="text" value={host} disabled={disabled} placeholder={t('optionalIp')}
          aria-label={t('accessIp')} onInput={event => setHost(event.currentTarget.value)}/>
        <button type="submit" disabled={disabled}><RefreshCw size={13}/>{busy ? t('generating') : t('refreshQr')}</button>
      </form>
      {error && <Notice error>{error}</Notice>}
      {qr && <>
        {qr.error && !error && <Notice error>{qr.error}</Notice>}
        {local && qr.mobile_tailscale_can_enable && qr.tailscale_available && !qr.mobile_tailscale_enabled &&
          <button type="button" class="primary" disabled={disabled} onClick={() => void mobileAccess(true)}>
            {t('mobileOn')}
          </button>}
        {local && (qr.mobile_tailscale_enabled || qr.mobile_tailscale_configured) &&
          <button type="button" disabled={disabled} onClick={() => void mobileAccess(false)}>{t('mobileOff')}</button>}
        {qr.demo_mode ? <DemoAccess message={t('demoPhone')} onBusy={onBusy}
          reload={() => setReq(prev => ({ ...prev, tick: prev.tick + 1 }))}/>
          : !qr.reachable_from_phone && <Notice>{qr.tailscale_available ? t('notListening') : t('unreachable')}</Notice>}
        {qr.reachable_from_phone && <p class="muted">{t('privateHint')}</p>}
        {qr.reachable_from_phone && <div class="panel stack" style={{ alignItems: 'center', gap: '10px' }}>
          {svgSrc && <img src={svgSrc} alt={t('mobileQr')} width={220} height={220}
            style={{ width: '220px', height: '220px', background: '#fff', padding: '8px' }}/>}
          <code style={{ fontFamily: 'var(--mono)', fontSize: '12px', overflowWrap: 'anywhere', userSelect: 'all' }}>{qr.url}</code>
          <div class="row wrap">
            <span class="badge">{t('listener')}{qr.bound_host}:{qr.port}</span>
            <span class="badge">{t('entry')}{qr.ingress}</span>
            <button type="button" onClick={() => void copyUrl()}><Copy size={13}/>{copyMsg === 'copiedLink' ? t('copiedLink') : t('copyAddress')}</button>
          </div>
          {copyMsg && copyMsg !== 'copiedLink' && <Notice>{t(copyMsg)}</Notice>}
        </div>}
      </>}
    </div>
  );
}

const WINDOWS_INSTALL = 'winget install --id Cloudflare.cloudflared -e';
const MAC_INSTALL = 'brew install cloudflared';
const blank = { hostname: '', port: '18091', issuer: '', aud: '', owner_email: '' };

export function cloudflareQr(state?: CloudflareState) {
  return state?.config.enabled && state.listener_running && !state.demo_mode && state.url && state.svg
    ? { url: state.url, svg: state.svg } : undefined;
}

function CloudflarePanel({ local, onBusy }: { local: boolean; onBusy: (busy: boolean) => void }) {
  const [state, setState] = useState<CloudflareState>();
  const [revision, setRevision] = useState(0);
  const [draft, setDraft] = useState(blank);
  const [token, setToken] = useState('');
  const [tutorial, setTutorial] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copyMsg, setCopyMsg] = useState<Key | ''>('');

  function load(result: CloudflareState) {
    const { hostname, port, issuer, aud, owner_email } = result.config;
    setState(result);
    setDraft({ hostname, port: String(port), issuer, aud, owner_email });
  }

  useEffect(() => {
    if (!local) return;
    const abort = new AbortController();
    void readCloudflare(abort.signal).then(result => {
      if (!abort.signal.aborted) load(result);
    }).catch(err => { if (!abort.signal.aborted) setError(setupError(err)); });
    return () => abort.abort();
  }, [local, revision]);

  useEffect(() => {
    if (!local || busy || !state?.listener_running) return;
    let request: AbortController | undefined;
    const timer = window.setInterval(() => {
      if (request) return;
      const abort = request = new AbortController();
      void readCloudflare(abort.signal).then(result => {
        if (!abort.signal.aborted) setState(result);
      }).catch(() => { /* Keep the last confirmed state during temporary disconnects. */ })
        .finally(() => { request = undefined; });
    }, 5000);
    return () => { window.clearInterval(timer); request?.abort(); };
  }, [local, busy, state?.listener_running]);

  async function act(run: () => Promise<CloudflareState>, updateDraft = true) {
    if (busy || !local) return;
    onBusy(true); setBusy(true); setError(''); setCopyMsg('');
    try {
      const result = await run();
      if (updateDraft) load(result);
      else setState(result);
      return true;
    } catch (err) {
      setError(setupError(err));
      // A restart can fail after the configuration was saved.
      try { setState(await readCloudflare()); } catch { /* Keep the original error. */ }
      return false;
    } finally { setBusy(false); onBusy(false); }
  }

  function save(start: boolean) {
    const issuer = draft.issuer.trim();
    const port = Number(draft.port);
    if (!Number.isInteger(port) || port < 1024 || port > 65535) {
      setError(t('portRange')); return;
    }
    void act(() => saveCloudflare({ hostname: draft.hostname.trim().toLowerCase(), port,
      issuer: issuer && (!issuer.includes('://') ? 'https://' + issuer : issuer), aud: draft.aud.trim(),
      owner_email: draft.owner_email.trim(), ...(token.trim() ? { token } : {}), start }))
      .then(saved => { if (saved) setToken(''); });
  }

  async function copy(text: string, done: Key) {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        setCopyMsg(done); return;
      }
    } catch { /* Manual fallback below. */ }
    setCopyMsg('copyManual');
  }

  const runtime = state?.runtime, qr = cloudflareQr(state);
  const disabled = !state || state.demo_mode || busy;
  const rescan = () => void act(rescanCloudflare, false);
  const fields = [
    ['hostname', t('hostname'), 'mobile.example.com'], ['port', t('isolatedPort'), '18091'],
    ['issuer', t('team'), 'team.cloudflareaccess.com'],
    ['aud', 'AUD', t('audience')], ['owner_email', t('email'), 'owner@example.com'],
  ] as const;
  return <section class="stack">
    <div class="row wrap">
      <span class="badge">{t('recommend')}</span>
      <button type="button" aria-expanded={tutorial} aria-controls="cf-onboarding-tutorial"
        onClick={() => setTutorial(value => !value)}>{t('tutorial')}</button>
    </div>
    {tutorial && <div id="cf-onboarding-tutorial" class="panel stack">
      <ol class="stack">
        <li>{t('install')} <code>cloudflared</code>{t('versionHint')}
          <div class="stack">
            <div class="row wrap"><code>{WINDOWS_INSTALL}</code><button type="button"
              onClick={() => void copy(WINDOWS_INSTALL, 'winCopied')}>{t('copyWin')}</button></div>
            <div class="row wrap"><code>{MAC_INSTALL}</code><button type="button"
              onClick={() => void copy(MAC_INSTALL, 'macCopied')}>{t('copyMac')}</button></div>
            <div><button type="button" disabled={disabled || !local} onClick={rescan}>{t('rescan')}</button></div>
          </div>
        </li>
        <li>{t('createTunnel')}
          {' '}<code>http://127.0.0.1:{draft.port || '18091'}</code>{t('defaultPort')}</li>
        <li>{t('createAccess')}</li>
        <li>{t('startAccess')}</li>
        <li>{t('scanAccess')}</li>
      </ol>
    </div>}
    {!local && <Notice>{t('gatewayOnly')}</Notice>}
    {local && <div class="row wrap" role="status">
      <span class="badge">{t('cloudflared')}{!runtime ? t('notChecked') : runtime.cloudflared_found
        ? t('found') + (runtime.cloudflared_version ? ' · ' + runtime.cloudflared_version : '') : t('missingCloudflared')}</span>
      <span class="badge">{t('portLabel')}{state?.listener_running ? t('listening') + state.config.port : t('stoppedListener')}</span>
      <span class="badge">{t('tunnel')}{runtime?.ready ? t('tunnelReady', { count: runtime.ready_connections })
        : runtime?.running || state?.listener_running ? t('connecting') : t('stopped')}</span>
    </div>}
    {state?.demo_mode && <DemoAccess message={t('tunnelDemo')} onBusy={onBusy}
      reload={() => setRevision(value => value + 1)}/>}
    {error ? <Notice error>{error}</Notice> : state?.error && <Notice error>{state.error}</Notice>}
    {runtime?.last_error && !runtime.ready && <Notice>{t('recovering')}</Notice>}
    {local && <form class="stack" onSubmit={event => { event.preventDefault(); save(true); }}>
      {fields.map(([key, label, placeholder]) => <label class="stack" key={key}>
        <span>{label}</span>
        <input type="text" inputMode={key === 'port' ? 'numeric' : key === 'owner_email' ? 'email' : undefined}
          autoComplete="off" disabled={disabled} value={draft[key]} placeholder={placeholder}
          onInput={event => { const value = event.currentTarget.value; setDraft(old => ({ ...old, [key]: value })); }}/>
      </label>)}
      <label class="stack"><span>{t('tunnelToken')}</span>
        <input type="password" autoComplete="new-password" disabled={disabled} value={token}
          onInput={event => setToken(event.currentTarget.value)}
          placeholder={state?.token_configured ? t('savedToken') : t('pasteToken')}/>
      </label>
      <div class="row wrap">
        <button type="submit" class="primary" disabled={disabled || !runtime?.cloudflared_found}>{t('saveStart')}</button>
        <button type="button" disabled={disabled || !state?.config.enabled}
          onClick={() => void act(() => toggleCloudflare(false), false)}>{t('stopTunnel')}</button>
        <button type="button" disabled={disabled} onClick={() => save(false)}>{t('saveOnly')}</button>
        <button type="button" disabled={busy || state?.demo_mode} onClick={rescan}>{t('checkCloudflared')}</button>
      </div>
    </form>}
    {qr && <div class="panel stack" style={{ alignItems: 'center' }}>
      <img src={`data:image/svg+xml;charset=utf-8,${encodeURIComponent(qr.svg)}`} alt={t('publicQr')}
        width={220} height={220} style={{ background: '#fff', padding: '8px' }}/>
      <code style={{ overflowWrap: 'anywhere', userSelect: 'all' }}>{qr.url}</code>
      <button type="button" onClick={() => void copy(qr.url, 'copiedLink')}><Copy size={13}/>{t('copyLink')}</button>
      <p class="muted">{t('homeScreen')}</p>
    </div>}
    {copyMsg && <Notice>{t(copyMsg)}</Notice>}
  </section>;
}
