import { useEffect, useState } from 'preact/hooks';
import { errorText, readOnboardingQr } from '../api';
import { Copy } from '../icons';
import { RefreshCw } from '../IconsExtra';
import type { OnboardingQrResponse } from '../types';
import { Modal, Notice } from '../ui';
import {
  changeMobileAccess, readCloudflare, rescanCloudflare, saveCloudflare, setupError, toggleCloudflare,
} from './setupApi';
import type { CloudflareState } from './setupApi';

export default function QrModal({ close }: { close: () => void }) {
  const [tab, setTab] = useState<'cloudflare' | 'tailscale'>('cloudflare');
  const [busy, setBusy] = useState(false);
  const local = ['localhost', '[::1]'].includes(location.hostname) || /^127(?:\.\d{1,3}){3}$/.test(location.hostname);
  return <Modal title="移动端扫码接入" close={close} busy={busy}>
    <div class="stack">
      <div class="row wrap" role="group" aria-label="手机接入方式">
        <button type="button" class={tab === 'cloudflare' ? 'primary' : ''} aria-pressed={tab === 'cloudflare'}
          disabled={busy} onClick={() => setTab('cloudflare')}>Cloudflare 公网入口</button>
        <button type="button" class={tab === 'tailscale' ? 'primary' : ''} aria-pressed={tab === 'tailscale'}
          disabled={busy} onClick={() => setTab('tailscale')}>Tailscale / 纯内网</button>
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
  const [copyMsg, setCopyMsg] = useState('');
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
        setCopyMsg('已复制链接');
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
      if (ok) { setCopyMsg('已复制链接'); return; }
    } catch { /* Fallback notice below */ }
    setCopyMsg('当前私网 HTTP 页面无法自动复制，请长按或选中上方链接手动复制。');
  }

  async function mobileAccess(enabled: boolean) {
    if (changing || busy) return;
    onBusy(true); setChanging(true); setError(''); setCopyMsg('');
    try {
      setQr(await changeMobileAccess(enabled));
      setHost('');
    } catch (err) { setError(setupError(errorText(err))); }
    finally { setChanging(false); onBusy(false); }
  }

  const disabled = busy || changing;
  return (
    <div class="stack">
      <p class="muted">生成纯私网入口二维码（绝不包含一次性票据或敏感令牌）。</p>
      <form class="row wrap" onSubmit={event => { event.preventDefault(); setReq(prev => ({ host: host.trim(), tick: prev.tick + 1 })); }}>
        <input type="text" value={host} disabled={disabled} placeholder="可选：指定 Tailscale / 私网 IP"
          aria-label="指定接入主机 IP" onInput={event => setHost(event.currentTarget.value)}/>
        <button type="submit" disabled={disabled}><RefreshCw size={13}/>{busy ? '生成中…' : '刷新二维码'}</button>
      </form>
      {error && <Notice error>{error}</Notice>}
      {qr && <>
        {qr.error && !error && <Notice error>{qr.error}</Notice>}
        {local && qr.mobile_tailscale_can_enable && qr.tailscale_available && !qr.mobile_tailscale_enabled &&
          <button type="button" class="primary" disabled={disabled} onClick={() => void mobileAccess(true)}>
            一键开启手机 Tailscale 私网接入
          </button>}
        {local && (qr.mobile_tailscale_enabled || qr.mobile_tailscale_configured) &&
          <button type="button" disabled={disabled} onClick={() => void mobileAccess(false)}>关闭手机私网监听</button>}
        {!qr.reachable_from_phone && <Notice>{qr.demo_mode ? '示范会话不开放手机接入。'
          : !qr.tailscale_available ? '当前地址不能从手机访问。请在电脑和手机上连接同一 Tailscale 私网，再刷新检测。'
          : '当前地址未监听。请在网关电脑上开启手机私网接入，或填写已监听的地址。'}</Notice>}
        {qr.reachable_from_phone && <p class="muted">手机连接私网后扫码；能否访问还取决于私网访问规则。</p>}
        {qr.reachable_from_phone && <div class="panel stack" style={{ alignItems: 'center', gap: '10px' }}>
          {svgSrc && <img src={svgSrc} alt="移动端接入二维码" width={220} height={220}
            style={{ width: '220px', height: '220px', background: '#fff', padding: '8px' }}/>}
          <code style={{ fontFamily: 'var(--mono)', fontSize: '12px', overflowWrap: 'anywhere', userSelect: 'all' }}>{qr.url}</code>
          <div class="row wrap">
            <span class="badge">监听：{qr.bound_host}:{qr.port}</span>
            <span class="badge">入口：{qr.ingress}</span>
            <button type="button" onClick={() => void copyUrl()}><Copy size={13}/>{copyMsg === '已复制链接' ? '已复制链接' : '复制地址'}</button>
          </div>
          {copyMsg && copyMsg !== '已复制链接' && <Notice>{copyMsg}</Notice>}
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
      setError('请输入 1024 到 65535 之间的隔离端口。'); return;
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
    setCopyMsg('无法自动复制，请选中文本手动复制。');
  }

  const runtime = state?.runtime, qr = cloudflareQr(state);
  const disabled = !state || state.demo_mode || busy;
  const rescan = () => void act(rescanCloudflare, false);
  const fields = [
    ['hostname', '公网域名', 'mobile.example.com'], ['port', '本机隔离端口', '18091'],
    ['issuer', 'Access Team 域名', 'team.cloudflareaccess.com'],
    ['aud', 'AUD', '应用的 Audience 标签'], ['owner_email', '允许邮箱', 'owner@example.com'],
  ] as const;
  return <section class="stack">
    <div class="row wrap">
      <span class="badge">推荐 · 不抢手机 VPN</span>
      <button type="button" aria-expanded={tutorial} aria-controls="cf-onboarding-tutorial"
        onClick={() => setTutorial(value => !value)}>配置教程</button>
    </div>
    {tutorial && <div id="cf-onboarding-tutorial" class="panel stack">
      <ol class="stack">
        <li>安装 <code>cloudflared</code>（2025.4.0 或更新版本），安装后重新检测。
          <div class="stack">
            <div class="row wrap"><code>{WINDOWS_INSTALL}</code><button type="button"
              onClick={() => void copy(WINDOWS_INSTALL, '已复制 Windows 命令')}>复制 Windows 命令</button></div>
            <div class="row wrap"><code>{MAC_INSTALL}</code><button type="button"
              onClick={() => void copy(MAC_INSTALL, '已复制 macOS 命令')}>复制 macOS 命令</button></div>
            <div><button type="button" disabled={disabled || !local} onClick={rescan}>重新检测</button></div>
          </div>
        </li>
        <li>在 Cloudflare Zero Trust → Networks → Tunnels 创建 Tunnel，保留 Token。在 Public Hostname 将域名指向
          {' '}<code>http://127.0.0.1:{draft.port || '18091'}</code>（默认 18091，不能填主网关端口）。</li>
        <li>在 Zero Trust → Access → Applications 为同一域名创建 Self-hosted 应用，启用 One-Time PIN，
          仅允许自己的邮箱；复制 Team 域名和应用 AUD。</li>
        <li>填写域名、端口、Token、Team 域名、AUD 和邮箱，再点「保存并启动隧道」。
          系统会启动隔离回环监听、RS256 验签和防掉线自愈（Windows 最多四级）。</li>
        <li>状态就绪后用手机扫码，输入邮箱验证码。在 Safari 或手机浏览器选择「添加到主屏幕」。
          手机不需要切换代理或 VPN。</li>
      </ol>
    </div>}
    {!local && <Notice>请在网关电脑上打开 HyperADE 配置公网入口。教程可以在此查看。</Notice>}
    {local && <div class="row wrap" role="status">
      <span class="badge">cloudflared：{!runtime ? '待检测' : runtime.cloudflared_found
        ? '已找到' + (runtime.cloudflared_version ? ' · ' + runtime.cloudflared_version : '') : '未找到'}</span>
      <span class="badge">隔离端口：{state?.listener_running ? '已监听 · ' + state.config.port : '未监听'}</span>
      <span class="badge">隧道：{runtime?.ready ? `已就绪 · ${runtime.ready_connections} 连接`
        : runtime?.running || state?.listener_running ? '连接中' : '未启动'}</span>
    </div>}
    {state?.demo_mode && <Notice>示范模式不开放隧道。请回到真实模式再配置。</Notice>}
    {error ? <Notice error>{error}</Notice> : state?.error && <Notice error>{state.error}</Notice>}
    {runtime?.last_error && !runtime.ready && <Notice>连接未就绪，正在尝试恢复。请检查网关网络和 Cloudflare 路由。</Notice>}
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
          placeholder={state?.token_configured ? '已安全保存，留空保持原 Token' : '粘贴 Tunnel Token'}/>
      </label>
      <div class="row wrap">
        <button type="submit" class="primary" disabled={disabled || !runtime?.cloudflared_found}>保存并启动隧道</button>
        <button type="button" disabled={disabled || !state?.config.enabled}
          onClick={() => void act(() => toggleCloudflare(false), false)}>停止隧道</button>
        <button type="button" disabled={disabled} onClick={() => save(false)}>仅保存配置</button>
        <button type="button" disabled={busy || state?.demo_mode} onClick={rescan}>重新检测 cloudflared</button>
      </div>
    </form>}
    {qr && <div class="panel stack" style={{ alignItems: 'center' }}>
      <img src={`data:image/svg+xml;charset=utf-8,${encodeURIComponent(qr.svg)}`} alt="Cloudflare 手机接入二维码"
        width={220} height={220} style={{ background: '#fff', padding: '8px' }}/>
      <code style={{ overflowWrap: 'anywhere', userSelect: 'all' }}>{qr.url}</code>
      <button type="button" onClick={() => void copy(qr.url, '已复制链接')}><Copy size={13}/>复制链接</button>
      <p class="muted">登录后可在 Safari 或 Android 浏览器菜单中选择「添加到主屏幕」。</p>
    </div>}
    {copyMsg && <Notice>{copyMsg}</Notice>}
  </section>;
}
