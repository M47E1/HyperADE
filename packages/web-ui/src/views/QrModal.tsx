import { t as tx, rich as richScope, useScope } from '../i18n/modals';
import { useEffect, useState } from 'preact/hooks';
import { errorText } from '../api';
import { Copy } from '../icons';
import { RefreshCw } from '../IconsExtra';
import type { OnboardingQrResponse } from '../types';
import { Modal, Notice } from '../ui';
import {
  changeMobileAccess, readCloudflare, readOnboardingQr, rescanCloudflare, saveCloudflare, setupError, toggleCloudflare,
} from './setupApi';
import type { CloudflareState } from './setupApi';

export default function QrModal({ close }: { close: () => void }) {
  useScope();
  const [tab, setTab] = useState<'cloudflare' | 'tailscale'>('cloudflare');
  const [busy, setBusy] = useState(false);
  const local = ['localhost', '[::1]'].includes(location.hostname) || /^127(?:\.\d{1,3}){3}$/.test(location.hostname);
  return <Modal title={tx('qr.title')} close={close} busy={busy}>
    <div class="stack">
      <div class="row wrap" role="group" aria-label={tx('qr.methodAria')}>
        <button type="button" class={tab === 'cloudflare' ? 'primary' : ''} aria-pressed={tab === 'cloudflare'}
          disabled={busy} onClick={() => setTab('cloudflare')}>{tx('qr.tabCloudflare')}</button>
        <button type="button" class={tab === 'tailscale' ? 'primary' : ''} aria-pressed={tab === 'tailscale'}
          disabled={busy} onClick={() => setTab('tailscale')}>{tx('qr.tabTailscale')}</button>
      </div>
      {tab === 'cloudflare' ? <CloudflarePanel local={local} onBusy={setBusy}/>
        : <TailscalePanel local={local} onBusy={setBusy}/>}
    </div>
  </Modal>;
}

function TailscalePanel({ local, onBusy }: { local: boolean; onBusy: (busy: boolean) => void }) {
  const [host, setHost] = useState('');
  const [req, setReq] = useState({ host: '', tick: 0 });
  const [qr, setQr] = useState<OnboardingQrResponse>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copyMsg, setCopyMsg] = useState<'copied' | 'manual'>();
  const [changing, setChanging] = useState(false);

  useEffect(() => {
    const abort = new AbortController();
    setBusy(true); setError(''); setCopyMsg(undefined); setQr(undefined);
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
        setCopyMsg('copied');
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
      if (ok) { setCopyMsg('copied'); return; }
    } catch { /* Fallback notice below */ }
    setCopyMsg('manual');
  }

  async function mobileAccess(enabled: boolean) {
    if (changing || busy) return;
    onBusy(true); setChanging(true); setError(''); setCopyMsg(undefined);
    try {
      setQr(await changeMobileAccess(enabled));
      setHost('');
    } catch (err) { setError(setupError(errorText(err))); }
    finally { setChanging(false); onBusy(false); }
  }

  const disabled = busy || changing;
  return (
    <div class="stack">
      <p class="muted">{tx('qr.privateDesc')}</p>
      <form class="row wrap" onSubmit={event => { event.preventDefault(); setReq(prev => ({ host: host.trim(), tick: prev.tick + 1 })); }}>
        <input type="text" value={host} disabled={disabled} placeholder={tx('qr.hostPlaceholder')}
          aria-label={tx('qr.hostAria')} onInput={event => setHost(event.currentTarget.value)}/>
        <button type="submit" disabled={disabled}><RefreshCw size={13}/>{busy ? tx('colab.generating') : tx('qr.refreshQr')}</button>
      </form>
      {error && <Notice error>{error}</Notice>}
      {qr && <>
        {qr.error && !error && <Notice error>{qr.error}</Notice>}
        {local && qr.mobile_tailscale_can_enable && qr.tailscale_available && !qr.mobile_tailscale_enabled &&
          <button type="button" class="primary" disabled={disabled} onClick={() => void mobileAccess(true)}>{tx('qr.enableMobilePrivate')}</button>}
        {local && (qr.mobile_tailscale_enabled || qr.mobile_tailscale_configured) &&
          <button type="button" disabled={disabled} onClick={() => void mobileAccess(false)}>{tx('qr.disableMobilePrivate')}</button>}
        {!qr.reachable_from_phone && <Notice>{qr.demo_mode ? tx('qr.demoMobileDisabled')
          : !qr.tailscale_available ? tx('qr.tailscaleUnavailable')
          : tx('qr.notListening')}</Notice>}
        {qr.reachable_from_phone && <p class="muted">{tx('qr.scanHint')}</p>}
        {qr.reachable_from_phone && <div class="panel stack" style={{ alignItems: 'center', gap: '10px' }}>
          {svgSrc && <img src={svgSrc} alt={tx('qr.qrAlt')} width={220} height={220}
            style={{ width: '220px', height: '220px', background: '#fff', padding: '8px' }}/>}
          <code style={{ fontFamily: 'var(--mono)', fontSize: '12px', overflowWrap: 'anywhere', userSelect: 'all' }}>{qr.url}</code>
          <div class="row wrap">
            <span class="badge">{tx('qr.listeningBadge', { host: qr.bound_host, port: qr.port })}</span>
            <span class="badge">{tx('qr.ingressBadge', { ingress: qr.ingress })}</span>
            <button type="button" onClick={() => void copyUrl()}><Copy size={13}/>{copyMsg === 'copied' ? tx('qr.linkCopied') : tx('qr.copyAddress')}</button>
          </div>
          {copyMsg === 'manual' && <Notice>{tx('qr.httpCopyFallback')}</Notice>}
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
  const [draft, setDraft] = useState(blank);
  const [token, setToken] = useState('');
  const [tutorial, setTutorial] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copyMsg, setCopyMsg] = useState('');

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
    }).catch(err => { if (!abort.signal.aborted) setError(setupError(errorText(err))); });
    return () => abort.abort();
  }, [local]);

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
      setError(setupError(errorText(err)));
      // A restart can fail after the configuration was saved.
      try { setState(await readCloudflare()); } catch { /* Keep the original error. */ }
      return false;
    } finally { setBusy(false); onBusy(false); }
  }

  function save(start: boolean) {
    const issuer = draft.issuer.trim();
    const port = Number(draft.port);
    if (!Number.isInteger(port) || port < 1024 || port > 65535) {
      setError(tx('qr.invalidPort')); return;
    }
    void act(() => saveCloudflare({ hostname: draft.hostname.trim().toLowerCase(), port,
      issuer: issuer && (!issuer.includes('://') ? 'https://' + issuer : issuer), aud: draft.aud.trim(),
      owner_email: draft.owner_email.trim(), ...(token.trim() ? { token } : {}), start }))
      .then(saved => { if (saved) setToken(''); });
  }

  async function copy(text: string, done: string) {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        setCopyMsg(done); return;
      }
    } catch { /* Manual fallback below. */ }
    setCopyMsg(tx('qr.manualCopyFallback'));
  }

  const runtime = state?.runtime, qr = cloudflareQr(state);
  const disabled = !state || state.demo_mode || busy;
  const rescan = () => void act(rescanCloudflare, false);
  const fields = [
    ['hostname', tx('qr.fieldHostname'), 'mobile.example.com'], ['port', tx('qr.fieldPort'), '18091'],
    ['issuer', tx('qr.fieldIssuer'), 'team.cloudflareaccess.com'],
    ['aud', 'AUD', tx('qr.fieldAudPlaceholder')], ['owner_email', tx('qr.fieldOwnerEmail'), 'owner@example.com'],
  ] as const;
  return <section class="stack">
    <div class="row wrap">
      <span class="badge">{tx('qr.recommendedBadge')}</span>
      <button type="button" aria-expanded={tutorial} aria-controls="cf-onboarding-tutorial"
        onClick={() => setTutorial(value => !value)}>{tx('qr.tutorialToggle')}</button>
    </div>
    {tutorial && <div id="cf-onboarding-tutorial" class="panel stack">
      <ol class="stack">
        <li>{richScope('qr.tutorialStep1', { bin: <code>cloudflared</code> })}<div class="stack">
            <div class="row wrap"><code>{WINDOWS_INSTALL}</code><button type="button"
              onClick={() => void copy(WINDOWS_INSTALL, tx('qr.winCmdCopied'))}>{tx('qr.copyWinCmd')}</button></div>
            <div class="row wrap"><code>{MAC_INSTALL}</code><button type="button"
              onClick={() => void copy(MAC_INSTALL, tx('qr.macCmdCopied'))}>{tx('qr.copyMacCmd')}</button></div>
            <div><button type="button" disabled={disabled || !local} onClick={rescan}>{tx('qr.rescan')}</button></div>
          </div>
        </li>
        <li>{richScope('qr.tutorialStep2', { targetUrl: <code>http://127.0.0.1:{draft.port || '18091'}</code> })}</li>
        <li>{tx('qr.tutorialStep3')}</li>
        <li>{tx('qr.tutorialStep4')}</li>
        <li>{tx('qr.tutorialStep5')}</li>
      </ol>
    </div>}
    {!local && <Notice>{tx('qr.remoteConfigNotice')}</Notice>}
    {local && <div class="row wrap" role="status">
      <span class="badge">{!runtime ? tx('qr.cfStatusPending') : !runtime.cloudflared_found ? tx('qr.cfStatusNotFound')
        : runtime.cloudflared_version ? tx('qr.cfStatusFoundVersion', { version: runtime.cloudflared_version }) : tx('qr.cfStatusFound')}</span>
      <span class="badge">{state?.listener_running ? tx('qr.portStatusListening', { port: state.config.port }) : tx('qr.portStatusIdle')}</span>
      <span class="badge">{runtime?.ready ? tx('qr.tunnelStatusReady', { count: runtime.ready_connections })
        : tx(runtime?.running || state?.listener_running ? 'qr.tunnelStatusConnecting' : 'qr.tunnelStatusStopped')}</span>
    </div>}
    {state?.demo_mode && <Notice>{tx('qr.demoTunnelDisabled')}</Notice>}
    {error ? <Notice error>{error}</Notice> : state?.error && <Notice error>{state.error}</Notice>}
    {runtime?.last_error && !runtime.ready && <Notice>{tx('qr.tunnelRecovering')}</Notice>}
    {local && <form class="stack" onSubmit={event => { event.preventDefault(); save(true); }}>
      {fields.map(([key, label, placeholder]) => <label class="stack" key={key}>
        <span>{label}</span>
        <input type="text" inputMode={key === 'port' ? 'numeric' : key === 'owner_email' ? 'email' : undefined}
          autoComplete="off" disabled={disabled} value={draft[key]} placeholder={placeholder}
          onInput={event => { const value = event.currentTarget.value; setDraft(old => ({ ...old, [key]: value })); }}/>
      </label>)}
      <label class="stack"><span>Tunnel Token</span>
        <input type="password" autoComplete="new-password" disabled={disabled} value={token}
          onInput={event => setToken(event.currentTarget.value)}
          placeholder={state?.token_configured ? tx('qr.tokenSavedPlaceholder') : tx('qr.tokenInputPlaceholder')}/>
      </label>
      <div class="row wrap">
        <button type="submit" class="primary" disabled={disabled || !runtime?.cloudflared_found}>{tx('qr.saveAndStartTunnel')}</button>
        <button type="button" disabled={disabled || !state?.config.enabled}
          onClick={() => void act(() => toggleCloudflare(false), false)}>{tx('qr.stopTunnel')}</button>
        <button type="button" disabled={disabled} onClick={() => save(false)}>{tx('qr.saveOnly')}</button>
        <button type="button" disabled={busy || state?.demo_mode} onClick={rescan}>{tx('qr.rescanCloudflared')}</button>
      </div>
    </form>}
    {qr && <div class="panel stack" style={{ alignItems: 'center' }}>
      <img src={`data:image/svg+xml;charset=utf-8,${encodeURIComponent(qr.svg)}`} alt={tx('qr.cfQrAlt')}
        width={220} height={220} style={{ background: '#fff', padding: '8px' }}/>
      <code style={{ overflowWrap: 'anywhere', userSelect: 'all' }}>{qr.url}</code>
      <button type="button" onClick={() => void copy(qr.url, tx('qr.linkCopied'))}><Copy size={13}/>{tx('qr.copyLink')}</button>
      <p class="muted">{tx('qr.addToHomeHint')}</p>
    </div>}
    {copyMsg && <Notice>{copyMsg}</Notice>}
  </section>;
}
