import { t } from '../i18n';
import './colab.css';
import {
  buildSshAgentPrompt, copyAgentText, parseSshAgentConfig, readClipboardText,
} from '../agentReady';
import { useEffect, useState } from '../kit';
import {
  connectSshNode, formatSshError, listSshConfigHosts, listSshNodes,
  normalizeSshPayload, probeSshNode, reconnectSshNode, removeSshNode,
  type SshNodeEntry,
} from '../sshApi';
import { refreshMesh } from '../state';
import { Modal, Notice } from '../ui';

function emptyCleanupMap(): Record<string, boolean> {
  return Object.create(null) as Record<string, boolean>;
}

function nextCleanupMap(prev: Record<string, boolean>, id: string, checked?: boolean): Record<string, boolean> {
  const next = emptyCleanupMap();
  for (const [key, value] of Object.entries(prev)) {
    if (value === true) next[key] = true;
  }
  if (checked === true) next[id] = true;
  else delete next[id];
  return next;
}

export default function SshModal({ close, onNotice }: { close: () => void; onNotice?: (msg: string) => void }) {
  const [hosts, setHosts] = useState<string[]>([]);
  const [nodes, setNodes] = useState<SshNodeEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [name, setName] = useState('');
  const [host, setHost] = useState('');
  const [user, setUser] = useState('');
  const [port, setPort] = useState('');
  const [acceptHostKey, setAcceptHostKey] = useState(false);
  const [cleanupMap, setCleanupMap] = useState<Record<string, boolean>>(emptyCleanupMap);
  const [busyAction, setBusyAction] = useState('');
  const [error, setError] = useState('');
  const [listError, setListError] = useState('');
  const [probeOk, setProbeOk] = useState('');
  const [agentNotice, setAgentNotice] = useState('');
  const [pasteOpen, setPasteOpen] = useState(false);
  const [pasteRaw, setPasteRaw] = useState('');

  const busy = Boolean(busyAction);

  async function reloadNodes(signal?: AbortSignal) {
    const res = await listSshNodes(signal);
    if (!signal?.aborted) setNodes(res.nodes ?? []);
  }

  useEffect(() => {
    const abort = new AbortController();
    setLoading(true);
    setListError('');
    void Promise.allSettled([
      listSshConfigHosts(abort.signal),
      listSshNodes(abort.signal),
    ]).then(([cfg, saved]) => {
      if (abort.signal.aborted) return;
      if (cfg.status === 'fulfilled') setHosts(cfg.value.hosts ?? []);
      if (saved.status === 'fulfilled') setNodes(saved.value.nodes ?? []);
      else setListError(formatSshError(saved.reason));
    }).finally(() => {
      if (!abort.signal.aborted) setLoading(false);
    });
    return () => abort.abort();
  }, []);

  function resetTrust() {
    setAcceptHostKey(false);
    setProbeOk('');
  }

  function onHostChange(next: string) {
    setHost(next);
    resetTrust();
  }

  function onUserChange(next: string) {
    setUser(next);
    resetTrust();
  }

  function onPortChange(next: string) {
    setPort(next);
    resetTrust();
  }

  function onPickConfigHost(alias: string) {
    setHost(alias);
    if (alias.includes('@')) setUser('');
    if (alias && !name.trim()) setName(alias);
    resetTrust();
    setError('');
  }

  async function copySshPrompt() {
    setError('');
    const ok = await copyAgentText(buildSshAgentPrompt({ host, user, port }));
    setAgentNotice(t(ok ? 'arSshPromptCopied' : 'copyManual'));
  }

  function applyPastedSsh(raw: string) {
    const parsed = parseSshAgentConfig(raw);
    if (!parsed.ok) {
      setError(t(parsed.errorKey));
      setAgentNotice('');
      return;
    }
    const { values } = parsed;
    setHost(values.host);
    setUser(values.user ?? '');
    setPort(values.port ?? '');
    setName(values.name);
    resetTrust();
    setError('');
    setPasteOpen(false);
    setPasteRaw('');
    setAgentNotice(t('arSshFilled', { host: values.host }));
  }

  async function pasteSshConfig() {
    setError('');
    const clip = await readClipboardText();
    if (clip) {
      applyPastedSsh(clip);
    } else {
      setPasteOpen(true);
      setAgentNotice(t('arPastePrompt'));
    }
  }

  async function testConnection() {
    if (busy) return;
    setError('');
    setProbeOk('');
    setAgentNotice('');
    try {
      const payload = normalizeSshPayload({ host, user, port }, { requireName: false, acceptNewHostKey: acceptHostKey });
      setBusyAction('probe');
      const res = await probeSshNode(payload);
      const version = Array.isArray(res.python_version) ? res.python_version.join('.') : '3.10+';
      setProbeOk(t('sshProbeOk', { version }));
    } catch (err) {
      setError(formatSshError(err));
    } finally {
      setAcceptHostKey(false);
      setBusyAction('');
    }
  }

  async function connect() {
    if (busy) return;
    setError('');
    setProbeOk('');
    setAgentNotice('');
    try {
      const effectiveName = name.trim() || host.trim();
      const payload = normalizeSshPayload(
        { name: effectiveName, host, user, port },
        { requireName: true, acceptNewHostKey: acceptHostKey },
      ) as ReturnType<typeof normalizeSshPayload> & { name: string };
      setBusyAction('connect');
      const created = await connectSshNode(payload);
      setName('');
      setHost('');
      setUser('');
      setPort('');
      setProbeOk('');
      await reloadNodes();
      void refreshMesh();
      onNotice?.(t('sshConnected', { name: created.name }));
    } catch (err) {
      setError(formatSshError(err));
    } finally {
      setAcceptHostKey(false);
      setBusyAction('');
    }
  }

  async function reconnect(node: SshNodeEntry) {
    if (busy) return;
    setListError('');
    setBusyAction('reconnect:' + node.id);
    try {
      await reconnectSshNode(node.id);
      await reloadNodes();
      void refreshMesh();
      onNotice?.(t('sshReconnected', { name: node.name }));
    } catch (err) {
      setListError(formatSshError(err));
      await reloadNodes().catch(() => {});
    } finally {
      setBusyAction('');
    }
  }

  async function remove(node: SshNodeEntry) {
    if (busy) return;
    const cleanup = Object.hasOwn(cleanupMap, node.id) && cleanupMap[node.id] === true;
    if (!window.confirm(t(cleanup ? 'sshCleanupConfirm' : 'sshRemoveConfirm', { name: node.name, host: node.host }))) return;
    setListError('');
    setBusyAction('remove:' + node.id);
    try {
      await removeSshNode(node.id, cleanup);
      setCleanupMap(prev => nextCleanupMap(prev, node.id));
      onNotice?.(t('sshRemoved', { name: node.name }));
    } catch (err) {
      setListError(formatSshError(err));
    } finally {
      await reloadNodes().catch(() => {});
      void refreshMesh();
      setBusyAction('');
    }
  }

  async function refreshList() {
    if (busy) return;
    setListError('');
    setLoading(true);
    try {
      await reloadNodes();
    } catch (err) {
      setListError(formatSshError(err));
    } finally {
      setLoading(false);
    }
  }

  return <Modal title={t('sshTitle')} close={close} busy={busy}>
    <div class="stack">
      <p class="muted">{t('sshHint')}</p>
      <form class="stack" onSubmit={e => { e.preventDefault(); void connect(); }}>
        {hosts.length > 0 && <label class="field">
          <span>{t('sshConfigLabel')}</span>
          <select value={hosts.includes(host) ? host : ''} disabled={busy}
            onChange={e => onPickConfigHost(e.currentTarget.value)}>
            <option value="">{t('sshConfigPlaceholder')}</option>
            {hosts.map(alias => <option key={alias} value={alias}>{alias}</option>)}
          </select>
        </label>}
        <div class="ssh-grid">
          <label class="field">
            <span>{t('sshName')}</span>
            <input type="text" maxLength={80} value={name} disabled={busy} placeholder={t('sshNamePlaceholder')}
              onInput={e => setName(e.currentTarget.value)}/>
          </label>
          <label class="field">
            <span>{t('sshHost')}</span>
            <input type="text" maxLength={253} value={host} disabled={busy} placeholder={t('sshHostPlaceholder')}
              onInput={e => onHostChange(e.currentTarget.value)}/>
          </label>
          <label class="field">
            <span>{t('sshUser')}</span>
            <input type="text" maxLength={64} value={user} disabled={busy} placeholder={t('sshUserPlaceholder')}
              onInput={e => onUserChange(e.currentTarget.value)}/>
          </label>
          <label class="field">
            <span>{t('sshPort')}</span>
            <input type="number" min={1} max={65535} placeholder="22" value={port} disabled={busy}
              onInput={e => onPortChange(e.currentTarget.value)}/>
          </label>
        </div>
        <label class="ssh-check">
          <input type="checkbox" checked={acceptHostKey} disabled={busy}
            onChange={e => setAcceptHostKey(e.currentTarget.checked)}/>
          <span>{t('sshAcceptHostKey')}</span>
        </label>
        <small class="muted">{t('sshAcceptHint')}</small>
        {probeOk && <Notice>{probeOk}</Notice>}
        {agentNotice && <Notice>{agentNotice}</Notice>}
        {error && <Notice error>{error}</Notice>}
        <div class="row wrap">
          <button type="button" disabled={busy || !host.trim()} onClick={() => void testConnection()}>
            {busyAction === 'probe' ? t('sshTesting') : t('sshTest')}
          </button>
          <button type="submit" class="primary" disabled={busy || !host.trim()}>
            {busyAction === 'connect' ? t('sshConnecting') : t('sshConnect')}
          </button>
          <button type="button" disabled={busy} onClick={() => void copySshPrompt()}>
            {t('arSshCopyPrompt')}
          </button>
          <button type="button" disabled={busy} onClick={() => void pasteSshConfig()}>
            {t('arSshPasteFill')}
          </button>
        </div>
        {pasteOpen && <div class="panel stack">
          <textarea rows={4} value={pasteRaw} disabled={busy} placeholder={t('arPastePlaceholder')}
            onInput={e => setPasteRaw(e.currentTarget.value)}/>
          <div class="row wrap">
            <button type="button" class="primary" disabled={busy || !pasteRaw.trim()}
              onClick={() => applyPastedSsh(pasteRaw)}>{t('arPasteApply')}</button>
            <button type="button" disabled={busy}
              onClick={() => { setPasteOpen(false); setPasteRaw(''); }}>{t('arPasteCancel')}</button>
          </div>
        </div>}
      </form>

      <div class="ephem-arch">
        <div class="row spread">
          <small class="ephem-subhead">{t('sshSavedNodes')}</small>
          <button type="button" disabled={busy || loading} onClick={() => void refreshList()}>{t('refresh')}</button>
        </div>
        {listError && <Notice error>{listError}</Notice>}
        {loading && !nodes.length && <small class="muted">{t('sshLoading')}</small>}
        {!loading && !nodes.length && !listError && <small class="muted">{t('sshEmpty')}</small>}
        {nodes.map(node => {
          const target = `${node.user ? node.user + '@' : ''}${node.host}${node.port == null ? '' : ':' + node.port}`;
          const reconnecting = busyAction === 'reconnect:' + node.id;
          const removing = busyAction === 'remove:' + node.id;
          return <div key={node.id} class="ssh-node">
            <div class="row spread wrap">
              <div>
                <strong>{node.name}</strong>
                <div class="ssh-node-meta">{target}</div>
              </div>
              <span class={'ephem-badge' + (node.online ? ' ok' : '')}>
                {node.online ? t('online') : t('offline')}
              </span>
            </div>
            {node.error && <Notice error>{formatSshError(node.error)}</Notice>}
            <div class="row spread wrap">
              <label class="ssh-check">
                <input type="checkbox" checked={Object.hasOwn(cleanupMap, node.id) && cleanupMap[node.id] === true} disabled={busy}
                  onChange={e => {
                    const checked = e.currentTarget.checked;
                    setCleanupMap(prev => nextCleanupMap(prev, node.id, checked));
                  }}/>
                <span>{t('sshCleanup')}</span>
              </label>
              <div class="row wrap">
                <button type="button" disabled={busy} onClick={() => void reconnect(node)}>
                  {reconnecting ? t('sshReconnecting') : t('sshReconnect')}
                </button>
                <button type="button" disabled={busy} onClick={() => void remove(node)}>
                  {removing ? t('sshRemoving') : t('sshRemove')}
                </button>
              </div>
            </div>
          </div>;
        })}
      </div>
    </div>
  </Modal>;
}
