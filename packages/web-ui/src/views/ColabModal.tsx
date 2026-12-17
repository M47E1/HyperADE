import { t } from '../i18n';
import './colab.css';
import { useState } from '../kit';
import { apiFetch, errorText } from '../api';
import { useStore } from '../state';
import type { EphemeralInviteRequest, EphemeralInviteResponse } from '../types';
import { Modal, Notice } from '../ui';

async function copyText(text: string, onDone: (ok: boolean) => void) {
  try {
    await navigator.clipboard.writeText(text);
    onDone(true);
  } catch {
    onDone(false);
  }
}

export default function ColabModal({ close, onNotice }: { close: () => void; onNotice?: (msg: string) => void }) {
  const MODE_LABELS: Record<EphemeralInviteResponse['endpoint_mode'], string> = {
    'quick-tunnel': 'Cloudflare Quick Tunnel',
    custom: t('customTunnel'),
    configured: t('defaultTunnel'),
    loopback: t('debugLoopback'),
    'quick-tunnel-required': t('needsQuick'),
  };

  const REASON_LABELS: Record<string, string> = {
    expired: t('ttlEnded'),
    heartbeat_timeout: t('heartbeatLost'),
    disconnected: t('disconnected'),
  };

  const TTL_OPTIONS = [
    [7200, t('hours2')],
    [14400, t('hours4')],
    [28800, t('hours8')],
    [43200, t('hours12')],
  ] as const;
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
      const name = (customLabel ?? label).trim() || 'Cloud GPU';
      const payload: EphemeralInviteRequest = {
        label: name,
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
      onNotice?.(result.demo ? t('demoCode') : t('inviteCreated', { name }));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return <Modal title={t('connectColab')} close={close} busy={busy}>
    <div class="stack">
      <p class="muted">{t('codeSecurity')} <code>nodes.json</code>{t('period')}</p>
      {demo && <Notice>{t('demoOnly')}</Notice>}
      <form class="stack" onSubmit={e => { e.preventDefault(); void generate(); }}>
        <div class="ephem-grid">
          <label class="field"><span>{t('tempName')}</span>
            <input type="text" maxLength={48} value={label} disabled={busy} placeholder={t('colabExample')}
              onInput={e => setLabel(e.currentTarget.value)}/>
          </label>
          <label class="field"><span>{t('duration')}</span>
            <select value={sessionTtl} disabled={busy} onChange={e => setSessionTtl(Number(e.currentTarget.value))}>
              {TTL_OPTIONS.map(([sec, name]) => <option key={sec} value={sec}>{name}</option>)}
            </select>
          </label>
        </div>
        <label class="field"><span>{t('tunnelUrl')}</span>
          <input type="url" value={endpointUrl} disabled={busy} placeholder={t('quickHint')}
            onInput={e => setEndpointUrl(e.currentTarget.value)}/>
        </label>
        {error && <Notice error>{error}</Notice>}
        <div class="row spread wrap">
          <small class="muted">{t('alertHint')}</small>
          <button type="submit" class="primary ephem-submit" disabled={busy}>{busy ? t('generating') : invite ? t('regenerateCode') : t('generateCode')}</button>
        </div>
      </form>

      {invite && <div class="stack">
        <div class="ephem-meta-row">
          <span class={'ephem-badge' + (invite.endpoint_mode === 'quick-tunnel-required' ? '' : ' ok')}>
            {MODE_LABELS[invite.endpoint_mode] ?? invite.endpoint_mode}
          </span>
          <span>{t('validMinutes', { minutes: Math.round(invite.expires_in / 60) })}</span>
          <span>SHA-256: {invite.worker_sha256.slice(0, 12)}…</span>
        </div>
        {invite.endpoint_hint && <Notice>{invite.endpoint_hint}</Notice>}
        {invite.endpoint_mode === 'quick-tunnel-required' && <div class="ephem-code-box">
          <div class="ephem-code-head">
            <span>{t('quickStep')}</span>
            <button type="button" onClick={() => void copyText(invite.quick_tunnel_cmd, ok => setCopied(ok ? t('quickCopied') : t('copyFailed')))}>{t('copyCommand')}</button>
          </div>
          <pre class="ephem-pre">{invite.quick_tunnel_cmd}</pre>
        </div>}
        <div class="ephem-code-box">
          <div class="ephem-code-head">
            <span>{t('colabCell')}</span>
            <button type="button" class="primary" onClick={() => void copyText(invite.colab_snippet, ok => setCopied(ok ? t('cellCopied') : t('copyFailed')))}>{t('copyCell')}</button>
          </div>
          <pre class="ephem-pre">{invite.colab_snippet}</pre>
        </div>
        {copied && <Notice>{copied}</Notice>}
      </div>}

      {archived.length > 0 && <div class="ephem-arch">
        <small class="ephem-subhead">{t('archived')}</small>
        {archived.slice(0, 6).map(item => <div key={item.id + item.archived_at} class="ephem-arch-row">
          <div>
            <strong>{item.name}</strong>
            <br/>
            <small>{item.gpu_name ? `${item.gpu_name} · ` : ''}{REASON_LABELS[item.reason] ?? item.reason}</small>
          </div>
          <button type="button" disabled={busy} onClick={() => { setLabel(item.name); void generate(item.name); }}>{t('rejoin')}</button>
        </div>)}
      </div>}
    </div>
  </Modal>;
}
