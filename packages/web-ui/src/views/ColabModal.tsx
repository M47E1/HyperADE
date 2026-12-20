import { t } from '../i18n';
import './colab.css';
import { useId } from 'preact/hooks';
import { useEffect, useRef, useState } from '../kit';
import { apiFetch, errorText, post } from '../api';
import { useStore, type KnownNode, type getState } from '../state';
import type { EphemeralInviteRequest, EphemeralInviteResponse } from '../types';
import { Modal, Notice } from '../ui';

const QUICK_TUNNEL_API = '/api/mesh/ephemeral/quick-tunnel';

type InviteRequest = EphemeralInviteRequest & { allow_commands?: boolean };
type InviteResponse = EphemeralInviteResponse & {
  allow_commands?: boolean;
  scopes?: string[];
  runpod_cmd?: string;
};
type QuickTunnelState = {
  available: boolean;
  version: string | null;
  install_cmd: string;
  running: boolean;
  starting?: boolean;
  url: string | null;
  last_error: string | null;
};

type CommandSession = { session_id?: string; allow_commands?: boolean; scopes?: string[] };
type ExecResult = {
  ok: boolean; exit_code: number | null; stdout: string; stderr: string;
  stdout_truncated: boolean; stderr_truncated: boolean; timed_out: boolean; duration_ms: number;
};

function commandNodes(s: ReturnType<typeof getState>) {
  return s.mesh?.local_setup === true && !s.demo && !s.mesh.demo_mode && !s.switching &&
    !s.meshError && s.connection === 'live' ? s.nodes : undefined;
}

// Authorization belongs to a connected session, never to the invite form or archive.
function commandSession(node: KnownNode) {
  const session = (node as KnownNode & { ephemeral?: CommandSession }).ephemeral;
  if (node.kind !== 'ephemeral' || node.online !== true || session?.allow_commands !== true ||
      !/^[a-z0-9][a-z0-9_-]{0,31}$/.test(node.id) || typeof session.session_id !== 'string' || !session.session_id ||
      (session.scopes !== undefined && (!Array.isArray(session.scopes) || !session.scopes.includes('exec')))) return;
  return session.session_id;
}

function execError(err: unknown) {
  const code = err && typeof err === 'object' && 'code' in err ? err.code : err;
  switch (code) {
    case 'commands_not_allowed': case 'local_setup_only': case 'ephemeral_disabled_in_demo': case 'forbidden':
      return t('execDenied');
    case 'ephemeral_offline': case 'not_found': return t('execOffline');
    case 'ephemeral_queue_full': return t('execQueueFull');
    case 'ephemeral_task_timeout': return t('execTimeout');
    case 'invalid_request': case 'payload_too_large': return t('execInvalid');
    default: return errorText(err) || t('execFailed');
  }
}

function CommandPanel({ node, session }: { node: KnownNode; session: string }) {
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState<ExecResult>();
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  async function execute() {
    if (request.current) return;
    setResult(undefined); setError('');
    let argv: unknown;
    try { argv = JSON.parse(input); }
    catch { setError(t('execInvalid')); return; }
    if (!Array.isArray(argv) || !argv.length || !argv.every(arg => typeof arg === 'string' && !arg.includes('\0')) ||
        !argv[0].trim()) {
      setError(t('execInvalid')); return;
    }
    const abort = request.current = new AbortController();
    setBusy(true);
    let finish: (() => void) | undefined;
    try {
      const { beginWrite, getState } = await import('./demoSwitch');
      if (abort.signal.aborted) return;
      const current = getState();
      const target = commandNodes(current)?.find(row => row.id === node.id);
      if (!target || commandSession(target) !== session) { setError(t('execDenied')); return; }
      finish = beginWrite(current.epoch);
      const reply = await apiFetch<ExecResult>('/api/mesh/ephemeral/' + encodeURIComponent(node.id) + '/exec', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, cache: 'no-store',
        signal: abort.signal, body: JSON.stringify({ argv }),
      });
      if (abort.signal.aborted) return;
      if (typeof reply?.stdout !== 'string' || typeof reply.stderr !== 'string' ||
          (reply.exit_code !== null && !Number.isInteger(reply.exit_code))) {
        setError(t('execFailed')); return;
      }
      setResult(reply);
    } catch (err) {
      if (!abort.signal.aborted) setError(execError(err));
    } finally {
      finish?.();
      request.current = null;
      if (!abort.signal.aborted) setBusy(false);
    }
  }

  return <form class="ephem-code-box" aria-busy={busy} onSubmit={event => { event.preventDefault(); void execute(); }}>
    <div class="row spread wrap"><strong>{node.name}</strong><code>{node.id}</code></div>
    <label class="field"><span>{t('execArgv')}</span>
      <textarea rows={2} value={input} disabled={busy} autoComplete="off" spellcheck={false}
        placeholder='["nvidia-smi", "-L"]' onInput={e => setInput(e.currentTarget.value)}/>
    </label>
    <small class="muted">{t('execHint')}</small>
    <button type="submit" disabled={busy || !input.trim()}>{busy ? t('execRunning') : t('execRun')}</button>
    {error && <Notice error>{error}</Notice>}
    {result && <>
      <div class="row wrap" role="status">
        <span class="badge">{t('execExit', { code: result.exit_code ?? '—' })}</span>
        {result.timed_out === true && <span>{t('execTimeout')}</span>}
        {(result.stdout_truncated || result.stderr_truncated) && <span>{t('truncated')}</span>}
      </div>
      <strong>{t('execStdout')}</strong><pre class="ephem-pre">{result.stdout}</pre>
      <strong>{t('execStderr')}</strong><pre class="ephem-pre">{result.stderr}</pre>
    </>}
  </form>;
}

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
  const nodes = useStore(commandNodes);
  const demo = useStore(s => s.demo);
  const localSetup = useStore(s => s.mesh?.local_setup === true);
  const canManage = !demo && localSetup;
  const tabId = useId();
  const [label, setLabel] = useState('Colab A100');
  const [sessionTtl, setSessionTtl] = useState(14400);
  const [endpointUrl, setEndpointUrl] = useState('');
  const [allowCommands, setAllowCommands] = useState(false);
  const [targetTab, setTargetTab] = useState<'colab' | 'runpod'>('colab');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copied, setCopied] = useState('');
  const [invite, setInvite] = useState<InviteResponse>();
  const [qt, setQt] = useState<QuickTunnelState>();
  const [qtBusy, setQtBusy] = useState(false);
  const [qtError, setQtError] = useState('');
  const managedUrlRef = useRef('');
  const inviteReqRef = useRef(0);
  const activeInviteRef = useRef(0);
  const qtReqRef = useRef(0);
  const activeQtRef = useRef(0);
  const canManageRef = useRef(canManage);
  canManageRef.current = canManage;
  const mountedRef = useRef(true);

  function clearInvite() {
    inviteReqRef.current += 1;
    setInvite(undefined);
    setCopied('');
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      inviteReqRef.current += 1;
      qtReqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    const reqId = ++qtReqRef.current;
    if (!canManage) {
      const previous = managedUrlRef.current;
      managedUrlRef.current = '';
      if (previous) setEndpointUrl(prev => prev === previous ? '' : prev);
      setQt(undefined);
      setQtError('');
      setError('');
      clearInvite();
      return () => {
        inviteReqRef.current += 1;
        qtReqRef.current += 1;
      };
    }
    const abort = new AbortController();
    void apiFetch<QuickTunnelState>(QUICK_TUNNEL_API, { signal: abort.signal })
      .then(state => {
        if (abort.signal.aborted || !mountedRef.current || !canManageRef.current || reqId !== qtReqRef.current) return;
        setQt(state);
        const nextUrl = state.running && state.url ? state.url : '';
        if (nextUrl) {
          const changed = managedUrlRef.current !== nextUrl;
          managedUrlRef.current = nextUrl;
          setEndpointUrl(prev => prev || nextUrl);
          if (changed) clearInvite();
        } else if (managedUrlRef.current) {
          const previous = managedUrlRef.current;
          managedUrlRef.current = '';
          setEndpointUrl(prev => prev === previous ? '' : prev);
          clearInvite();
        }
      })
      .catch(() => { /* Optional helper: keep manual invite workflow usable. */ });
    return () => {
      abort.abort();
      inviteReqRef.current += 1;
      qtReqRef.current += 1;
    };
  }, [canManage]);

  async function toggleQuickTunnel(start: boolean) {
    if (qtBusy || busy || !canManageRef.current) return;
    const reqId = ++qtReqRef.current;
    activeQtRef.current = reqId;
    setQtBusy(true);
    setQtError('');
    clearInvite();
    try {
      const next = await post<QuickTunnelState>(`${QUICK_TUNNEL_API}/${start ? 'start' : 'stop'}`, {});
      if (!mountedRef.current || !canManageRef.current || reqId !== qtReqRef.current) return;
      setQt(next);
      if (next.running && next.url) {
        managedUrlRef.current = next.url;
        setEndpointUrl(next.url);
      } else if (managedUrlRef.current) {
        const previous = managedUrlRef.current;
        managedUrlRef.current = '';
        setEndpointUrl(prev => prev === previous ? '' : prev);
      }
      clearInvite();
    } catch (err) {
      if (!mountedRef.current || !canManageRef.current || reqId !== qtReqRef.current) return;
      clearInvite();
      setQtError(errorText(err) || t('qtFailed'));
    } finally {
      if (mountedRef.current && activeQtRef.current === reqId) setQtBusy(false);
    }
  }

  async function generate(customLabel?: string, grantCommands = allowCommands) {
    if (busy || qtBusy || !canManageRef.current) return;
    const reqId = ++inviteReqRef.current;
    activeInviteRef.current = reqId;
    setBusy(true); setError(''); setCopied('');
    try {
      const name = (customLabel ?? label).trim() || 'Cloud GPU';
      const payload: InviteRequest = {
        label: name,
        ttl_seconds: 300,
        session_ttl_seconds: sessionTtl,
        warning_before_s: Math.min(900, sessionTtl - 1),
      };
      const url = endpointUrl.trim();
      if (url) payload.endpoint_url = url;
      if (grantCommands) payload.allow_commands = true;
      const result = await apiFetch<InviteResponse>('/api/mesh/ephemeral-invite', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (!mountedRef.current || !canManageRef.current || reqId !== inviteReqRef.current) return;
      setInvite(result);
      onNotice?.(result.demo ? t('demoCode') : t('inviteCreated', { name }));
    } catch (err) {
      if (!mountedRef.current || !canManageRef.current || reqId !== inviteReqRef.current) return;
      setError(errorText(err));
    } finally {
      if (mountedRef.current) {
        setAllowCommands(false);
        if (activeInviteRef.current === reqId) setBusy(false);
      }
    }
  }

  return <Modal title={t('connectColab')} close={close} busy={busy || qtBusy}>
    <div class="stack">
      <p class="muted">{t('codeSecurity')} <code>nodes.json</code>{t('period')}</p>
      {demo && <Notice>{t('demoOnly')}</Notice>}
      {!demo && localSetup && qt && (qt.available || qt.running) && <div class="ephem-code-box">
        <div class="ephem-code-head">
          <span>{t('qtTitle')}</span>
          <span class={'ephem-badge' + (qt.running ? ' ok' : '')}>
            {qt.running ? t('qtReady') : t('qtIdle')}
          </span>
        </div>
        <small class="muted">{t('qtHint')}</small>
        {qt.running && qt.url && <code class="ephem-kv-val">{qt.url}</code>}
        {qtError && <Notice error>{qtError}</Notice>}
        <div class="row wrap">
          {qt.running ? <button type="button" disabled={qtBusy || busy} onClick={() => void toggleQuickTunnel(false)}>
            {qtBusy ? t('qtStopping') : t('qtStop')}
          </button> : <button type="button" class="primary" disabled={qtBusy || busy} onClick={() => void toggleQuickTunnel(true)}>
            {qtBusy ? t('qtStarting') : t('qtStart')}
          </button>}
        </div>
      </div>}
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
          <input type="url" value={endpointUrl} disabled={busy || qtBusy} placeholder={t('quickHint')}
            onInput={e => {
              const next = e.currentTarget.value;
              setEndpointUrl(next);
              if (next.trim() !== endpointUrl.trim()) clearInvite();
            }}/>
        </label>
        <label class="ssh-check">
          <input type="checkbox" checked={allowCommands} disabled={busy || qtBusy}
            onChange={e => setAllowCommands(e.currentTarget.checked)}/>
          <span>{t('allowCommands')}</span>
        </label>
        <small class="muted">{t('allowCommandsHint')}</small>
        {error && <Notice error>{error}</Notice>}
        <div class="row spread wrap">
          <small class="muted">{t('alertHint')}</small>
          <button type="submit" class="primary ephem-submit" disabled={busy || qtBusy || !canManage}>{busy ? t('generating') : invite ? t('regenerateCode') : t('generateCode')}</button>
        </div>
      </form>

      {!demo && localSetup && invite && <div class="stack">
        <div class="ephem-meta-row">
          <span class={'ephem-badge' + (invite.endpoint_mode === 'quick-tunnel-required' ? '' : ' ok')}>
            {MODE_LABELS[invite.endpoint_mode] ?? invite.endpoint_mode}
          </span>
          {invite.allow_commands && <span class="ephem-badge">{t('commandsEnabled')}</span>}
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
        <div class="ephem-tabs" role="tablist" aria-label={t('launchTarget')} onKeyDown={event => {
          if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
          event.preventDefault();
          const next = event.key === 'Home' ? 'colab' : event.key === 'End' ? 'runpod' : targetTab === 'colab' ? 'runpod' : 'colab';
          setTargetTab(next);
          document.getElementById(`${tabId}-${next}`)?.focus();
        }}>
          {([['colab', t('tabColab')], ['runpod', t('tabRunpod')]] as const).map(([key, text]) => (
            <button key={key} id={`${tabId}-${key}`} type="button" role="tab"
              aria-selected={targetTab === key} aria-controls={`${tabId}-panel`}
              tabIndex={targetTab === key ? 0 : -1} onClick={() => setTargetTab(key)}>
              {text}
            </button>
          ))}
        </div>
        <div id={`${tabId}-panel`} role="tabpanel" aria-labelledby={`${tabId}-${targetTab}`}>
          {targetTab === 'colab' ? <div class="ephem-code-box">
            <div class="ephem-code-head">
              <span>{t('colabCell')}</span>
              <button type="button" class="primary" onClick={() => void copyText(invite.colab_snippet, ok => setCopied(ok ? t('cellCopied') : t('copyFailed')))}>{t('copyCell')}</button>
            </div>
            <pre class="ephem-pre">{invite.colab_snippet}</pre>
          </div> : <div class="ephem-code-box">
            <div class="ephem-code-head">
              <span>{t('runpodCmd')}</span>
              <button type="button" class="primary" disabled={!invite.runpod_cmd}
                onClick={() => invite.runpod_cmd && void copyText(invite.runpod_cmd, ok => setCopied(ok ? t('runpodCopied') : t('copyFailed')))}>
                {t('copyCommand')}
              </button>
            </div>
            <pre class="ephem-pre">{invite.runpod_cmd ?? ''}</pre>
          </div>}
        </div>
        {copied && <Notice>{copied}</Notice>}
      </div>}

      {nodes?.map(node => {
        const session = commandSession(node);
        return session && <CommandPanel key={node.id + '/' + session} node={node} session={session}/>;
      })}
      {archived.length > 0 && <div class="ephem-arch">
        <small class="ephem-subhead">{t('archived')}</small>
        {archived.slice(0, 6).map(item => <div key={item.id + item.archived_at} class="ephem-arch-row">
          <div>
            <strong>{item.name}</strong>
            <br/>
            <small>{item.gpu_name ? `${item.gpu_name} · ` : ''}{REASON_LABELS[item.reason] ?? item.reason}</small>
          </div>
          <button type="button" disabled={busy || qtBusy || !canManage} onClick={() => { setLabel(item.name); setAllowCommands(false); void generate(item.name, false); }}>{t('rejoin')}</button>
        </div>)}
      </div>}
    </div>
  </Modal>;
}
