import { rich as richScope, t as tx, useScope } from '../i18n/modals';
import './colab.css';

import { useState } from '../kit';
import { apiFetch, errorText } from '../api';
import { useStore } from '../state';
import type { EphemeralInviteRequest, EphemeralInviteResponse } from '../types';
import { Modal, Notice } from '../ui';

const MODE_LABELS = {
  custom: 'colab.tunnelCustom',
  configured: 'colab.tunnelConfigured',
  loopback: 'colab.tunnelLoopback',
  'quick-tunnel-required': 'colab.tunnelQuickRequired',
} as const;

const REASON_LABELS = {
  expired: 'colab.archiveExpired',
  heartbeat_timeout: 'colab.archiveHeartbeat',
  disconnected: 'colab.archiveDisconnected',
} as const;

const TTL_OPTIONS = [7200, 14400, 28800, 43200] as const;

async function copyText(text: string, onDone: (ok: boolean) => void) {
  try {
    await navigator.clipboard.writeText(text);
    onDone(true);
  } catch {
    onDone(false);
  }
}

export default function ColabModal({ close, onNotice }: { close: () => void; onNotice?: (msg: string) => void }) {
  useScope();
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
      onNotice?.(result.demo ? tx('colab.demoInviteNotice') : tx('colab.inviteNotice', { label: payload.label ?? 'Cloud GPU' }));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return <Modal title={tx('colab.title')} close={close} busy={busy}>
    <div class="stack">
      <p class="muted">{richScope('colab.securityDesc', { configFile: <code>nodes.json</code> })}</p>
      {demo && <Notice>{tx('colab.liveDemoNotice')}</Notice>}
      <form class="stack" onSubmit={e => { e.preventDefault(); void generate(); }}>
        <div class="ephem-grid">
          <label class="field"><span>{tx('colab.nodeNameLabel')}</span>
            <input type="text" maxLength={48} value={label} disabled={busy} placeholder={tx('colab.nodeNamePlaceholder')}
              onInput={e => setLabel(e.currentTarget.value)}/>
          </label>
          <label class="field"><span>{tx('colab.durationLabel')}</span>
            <select value={sessionTtl} disabled={busy} onChange={e => setSessionTtl(Number(e.currentTarget.value))}>
              {TTL_OPTIONS.map(sec => <option key={sec} value={sec}>{tx('colab.durationHours', { hours: sec / 3600 })}</option>)}
            </select>
          </label>
        </div>
        <label class="field"><span>{tx('colab.endpointLabel')}</span>
          <input type="url" value={endpointUrl} disabled={busy} placeholder={tx('colab.endpointPlaceholder')}
            onInput={e => setEndpointUrl(e.currentTarget.value)}/>
        </label>
        {error && <Notice error>{error}</Notice>}
        <div class="row spread wrap">
          <small class="muted">{tx('colab.expiryHint')}</small>
          <button type="submit" class="primary ephem-submit" disabled={busy}>{busy ? tx('colab.generating') : invite ? tx('colab.regenerateCode') : tx('colab.generateCode')}</button>
        </div>
      </form>

      {invite && <div class="stack">
        <div class="ephem-meta-row">
          <span class={'ephem-badge' + (invite.endpoint_mode === 'quick-tunnel-required' ? '' : ' ok')}>
            {invite.endpoint_mode === 'quick-tunnel' ? 'Cloudflare Quick Tunnel' : tx(MODE_LABELS[invite.endpoint_mode])}
          </span>
          <span>{tx('colab.codeValidMinutes', { minutes: Math.round(invite.expires_in / 60) })}</span>
          <span>SHA-256: {invite.worker_sha256.slice(0, 12)}…</span>
        </div>
        {invite.endpoint_hint && <Notice>{invite.endpoint_hint}</Notice>}
        {invite.endpoint_mode === 'quick-tunnel-required' && <div class="ephem-code-box">
          <div class="ephem-code-head">
            <span>{tx('colab.step1QuickTunnel')}</span>
            <button type="button" onClick={() => void copyText(invite.quick_tunnel_cmd, ok => setCopied(ok ? tx('colab.quickTunnelCopied') : tx('colab.copyFailed')))}>{tx('colab.copyCmd')}</button>
          </div>
          <pre class="ephem-pre">{invite.quick_tunnel_cmd}</pre>
        </div>}
        <div class="ephem-code-box">
          <div class="ephem-code-head">
            <span>{tx('colab.colabCellHead')}</span>
            <button type="button" class="primary" onClick={() => void copyText(invite.colab_snippet, ok => setCopied(ok ? tx('colab.snippetCopied') : tx('colab.copyFailed')))}>{tx('colab.copySnippet')}</button>
          </div>
          <pre class="ephem-pre">{invite.colab_snippet}</pre>
        </div>
        {copied && <Notice>{copied}</Notice>}
      </div>}

      {archived.length > 0 && <div class="ephem-arch">
        <small class="ephem-subhead">{tx('colab.archivedHead')}</small>
        {archived.slice(0, 6).map(item => <div key={item.id + item.archived_at} class="ephem-arch-row">
          <div>
            <strong>{item.name}</strong>
            <br/>
            <small>{item.gpu_name ? `${item.gpu_name} · ` : ''}{Object.hasOwn(REASON_LABELS, item.reason) ? tx(REASON_LABELS[item.reason as keyof typeof REASON_LABELS]) : item.reason}</small>
          </div>
          <button type="button" disabled={busy} onClick={() => { setLabel(item.name); void generate(item.name); }}>{tx('colab.reconnect')}</button>
        </div>)}
      </div>}
    </div>
  </Modal>;
}
