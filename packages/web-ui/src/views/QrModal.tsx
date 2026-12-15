import { useEffect, useState } from 'preact/hooks';
import { errorText, readOnboardingQr } from '../api';
import { Copy } from '../icons';
import { RefreshCw } from '../IconsExtra';
import type { OnboardingQrResponse } from '../types';
import { Modal, Notice } from '../ui';

export default function QrModal({ close }: { close: () => void }) {
  const [host, setHost] = useState('');
  const [req, setReq] = useState({ host: '', tick: 0 });
  const [qr, setQr] = useState<OnboardingQrResponse>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copyMsg, setCopyMsg] = useState('');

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

  return <Modal title="移动端扫码接入" close={close}>
    <div class="stack">
      <p class="muted">生成纯私网入口二维码（绝不包含一次性票据或敏感令牌）。</p>
      <form class="row wrap" onSubmit={event => { event.preventDefault(); setReq(prev => ({ host: host.trim(), tick: prev.tick + 1 })); }}>
        <input type="text" value={host} disabled={busy} placeholder="可选：指定 Tailscale / 私网 IP"
          aria-label="指定接入主机 IP" onInput={event => setHost(event.currentTarget.value)}/>
        <button type="submit" disabled={busy}><RefreshCw size={13}/>{busy ? '生成中…' : '刷新二维码'}</button>
      </form>
      {error && <Notice error>{error}</Notice>}
      {qr && <>
        <div class="panel stack" style={{ alignItems: 'center', gap: '10px' }}>
          {svgSrc && <img src={svgSrc} alt="移动端接入二维码" width={220} height={220}
            style={{ width: '220px', height: '220px', background: '#fff', padding: '8px' }}/>}
          <code style={{ fontFamily: 'var(--mono)', fontSize: '12px', overflowWrap: 'anywhere', userSelect: 'all' }}>{qr.url}</code>
          <div class="row wrap">
            <span class="badge">监听：{qr.bound_host}:{qr.port}</span>
            <span class="badge">入口：{qr.ingress}</span>
            <button type="button" onClick={() => void copyUrl()}><Copy size={13}/>{copyMsg === '已复制链接' ? '已复制链接' : '复制地址'}</button>
          </div>
          {copyMsg && copyMsg !== '已复制链接' && <Notice>{copyMsg}</Notice>}
        </div>
        {qr.warnings.map((warn, i) => <Notice key={i}>{warn}</Notice>)}
      </>}
    </div>
  </Modal>;
}
