import './colab.css';

import { useState } from '../kit';
import { apiFetch, errorText } from '../api';
import { useStore } from '../state';
import type { EphemeralInviteRequest, EphemeralInviteResponse } from '../types';
import { Modal, Notice } from '../ui';

const MODE_LABELS: Record<EphemeralInviteResponse['endpoint_mode'], string> = {
  'quick-tunnel': 'Cloudflare Quick Tunnel',
  custom: '自定义 HTTPS 隧道',
  configured: '已配置默认隧道',
  loopback: '本机回环调试',
  'quick-tunnel-required': '需启动 Quick Tunnel',
};

const REASON_LABELS: Record<string, string> = {
  expired: 'TTL 到期归档',
  heartbeat_timeout: '心跳超时归档',
  disconnected: '主动断开',
};

const TTL_OPTIONS = [
  [7200, '2 小时'],
  [14400, '4 小时'],
  [28800, '8 小时'],
  [43200, '12 小时'],
] as const;

async function copyText(text: string, onDone: (ok: boolean) => void) {
  try {
    await navigator.clipboard.writeText(text);
    onDone(true);
  } catch {
    onDone(false);
  }
}

export default function ColabModal({ close, onNotice }: { close: () => void; onNotice?: (msg: string) => void }) {
  const archived = useStore(s => s.mesh?.archived_ephemeral ?? []);
  const demo = useStore(s => s.demo);
  const [label, setLabel] = useState('Colab A100');
  const [sessionTtl, setSessionTtl] = useState(14400);
  const [endpointUrl, setEndpointUrl] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copied, setCopied] = useState('');
  const [invite, setInvite] = useState<EphemeralInviteResponse>();

  async function generate(customLabel?: string) {
    if (busy) return;
    setBusy(true); setError(''); setCopied('');
    try {
      const payload: EphemeralInviteRequest = {
        label: (customLabel ?? label).trim() || 'Cloud GPU',
        ttl_seconds: 300,
        session_ttl_seconds: sessionTtl,
        warning_before_s: Math.min(900, sessionTtl - 1),
      };
      const url = endpointUrl.trim();
      if (url) payload.endpoint_url = url;
      const result = await apiFetch<EphemeralInviteResponse>('/api/mesh/ephemeral-invite', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      setInvite(result);
      onNotice?.(result.demo ? '已生成演示接入短码（不会连接真实节点）。' : `已生成 ${payload.label} 的 5 分钟单次接入短码。`);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return <Modal title="接入 Colab / 临时云 GPU 算力" close={close} busy={busy}>
    <div class="stack">
      <p class="muted">纯内存单次短码（5 分钟有效、SHA-256 验签、固定 Hub 公钥），零公网开端口且绝不写入 <code>nodes.json</code>。</p>
      {demo && <Notice>LIVE DEMO 下仅生成演示代码片段，不会创建真实邀请或接受外部回连。</Notice>}
      <form class="stack" onSubmit={e => { e.preventDefault(); void generate(); }}>
        <div class="ephem-grid">
          <label class="field"><span>临时节点名称</span>
            <input type="text" maxLength={48} value={label} disabled={busy} placeholder="如 Colab A100"
              onInput={e => setLabel(e.currentTarget.value)}/>
          </label>
          <label class="field"><span>运行时长</span>
            <select value={sessionTtl} disabled={busy} onChange={e => setSessionTtl(Number(e.currentTarget.value))}>
              {TTL_OPTIONS.map(([sec, name]) => <option key={sec} value={sec}>{name}</option>)}
            </select>
          </label>
        </div>
        <label class="field"><span>隧道入口 URL（优先复用已有 Cloudflare Tunnel / Access 域名，或填 Quick Tunnel）</span>
          <input type="url" value={endpointUrl} disabled={busy} placeholder="留空则提示本地 cloudflared Quick Tunnel 命令"
            onInput={e => setEndpointUrl(e.currentTarget.value)}/>
        </label>
        {error && <Notice error>{error}</Notice>}
        <div class="row spread wrap">
          <small class="muted">如需在到期前 15 分钟收手机推送，请在「设置 → 常规与系统」开启「临时云算力即将到期」。</small>
          <button type="submit" class="primary ephem-submit" disabled={busy}>{busy ? '生成中…' : invite ? '重新生成短码' : '生成接入短码'}</button>
        </div>
      </form>

      {invite && <div class="stack">
        <div class="ephem-meta-row">
          <span class={'ephem-badge' + (invite.endpoint_mode === 'quick-tunnel-required' ? '' : ' ok')}>
            {MODE_LABELS[invite.endpoint_mode] ?? invite.endpoint_mode}
          </span>
          <span>短码 {Math.round(invite.expires_in / 60)} 分钟内单次有效</span>
          <span>SHA-256: {invite.worker_sha256.slice(0, 12)}…</span>
        </div>
        {invite.endpoint_hint && <Notice>{invite.endpoint_hint}</Notice>}
        {invite.endpoint_mode === 'quick-tunnel-required' && <div class="ephem-code-box">
          <div class="ephem-code-head">
            <span>STEP 1 // 本机启动临时 Quick Tunnel（获取 https://*.trycloudflare.com 后填入上方重新生成）</span>
            <button type="button" onClick={() => void copyText(invite.quick_tunnel_cmd, ok => setCopied(ok ? '已复制 Quick Tunnel 命令。' : '复制失败，请手动复制。'))}>复制命令</button>
          </div>
          <pre class="ephem-pre">{invite.quick_tunnel_cmd}</pre>
        </div>}
        <div class="ephem-code-box">
          <div class="ephem-code-head">
            <span>COLAB CELL // 3 行纯 stdlib 出站回连（零 pip 依赖）</span>
            <button type="button" class="primary" onClick={() => void copyText(invite.colab_snippet, ok => setCopied(ok ? '已复制 Colab 接入代码。' : '复制失败，请手动复制。'))}>一键复制代码</button>
          </div>
          <pre class="ephem-pre">{invite.colab_snippet}</pre>
        </div>
        {copied && <Notice>{copied}</Notice>}
      </div>}

      {archived.length > 0 && <div class="ephem-arch">
        <small class="ephem-subhead">ARCHIVED EPHEMERAL // 最近归档会话</small>
        {archived.slice(0, 6).map(item => <div key={item.id + item.archived_at} class="ephem-arch-row">
          <div>
            <strong>{item.name}</strong>
            <br/>
            <small>{item.gpu_name ? `${item.gpu_name} · ` : ''}{REASON_LABELS[item.reason] ?? item.reason}</small>
          </div>
          <button type="button" disabled={busy} onClick={() => { setLabel(item.name); void generate(item.name); }}>重新接入</button>
        </div>)}
      </div>}
    </div>
  </Modal>;
}
