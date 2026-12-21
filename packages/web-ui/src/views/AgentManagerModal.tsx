import { t } from '../i18n';
import { useEffect, useState } from 'preact/hooks';
import { isNative } from '../native';
import { pickExecutable } from '../nativePicker';
import { refreshMesh, useStore } from '../state';
import { probeLabel } from '../types';
import { Modal, Notice } from '../ui';
import { changeAgentPath, changeNodeAcp, diagnosticReason, probeAgent, readAgentSetup, rescanNode, setupError } from './setupApi';
import type { AgentSetup, Probe } from './setupApi';

const focusPath = (input: HTMLInputElement | null) => input?.focus();

export default function AgentManagerModal({ nodeId, initialAdapter, close }: {
  nodeId: string; initialAdapter?: string; close: () => void;
}) {
  const meshNodes = useStore(s => s.nodes);
  const nodes = meshNodes.filter(n => (!n.kind || n.kind === 'host') && (n.online === true || n.transport === 'loopback'));
  const [selected, setSelected] = useState(nodeId);
  const node = nodes.find(n => n.id === selected) ?? (initialAdapter ? undefined : nodes[0]);
  const [tab, setTab] = useState<'builtin' | 'custom'>('builtin');
  const [busy, setBusy] = useState(false);
  const [dirty, setDirty] = useState(false);
  return <Modal title={t('manageAgents')} busy={busy} dirty={dirty} close={close}>
    <label class="field"><span>{t('targetNode')}</span><select disabled={busy} value={node?.id ?? ''} onChange={e => setSelected(e.currentTarget.value)}>
      {nodes.map(n => <option key={n.id} value={n.id}>{n.name}</option>)}
    </select></label>
    <div class="row wrap" role="group" aria-label={t('agentType')}>
      <button type="button" aria-pressed={tab === 'builtin'} onClick={() => setTab('builtin')}>{t('builtin')}</button>
      <button type="button" aria-pressed={tab === 'custom'} onClick={() => setTab('custom')}>{t('customAcp')}</button>
    </div>
    {node ? <NodeAgents key={node.id} busy={busy} setBusy={setBusy} setDirty={setDirty} id={node.id} tab={tab} initialAdapter={node.id === nodeId ? initialAdapter : undefined}
      browse={node.transport === 'loopback' && isNative()}/>
      : <Notice>{t('noOnlineHost')}</Notice>}
  </Modal>;
}

function NodeAgents({ id, tab, browse, busy, setBusy, setDirty, initialAdapter = '' }: {
  busy?: boolean; setBusy?: (value: boolean) => void; setDirty?: (value: boolean) => void;
  id: string; tab: 'builtin' | 'custom'; browse: boolean; initialAdapter?: string;
}) {
  const [state, setState] = useState<AgentSetup>();
  const [failure, setFailure] = useState<unknown>();
  const error = failure ? setupError(failure) : '';
  const [notice, setNotice] = useState<string | (Probe & { adapter: string })>('');
  const [edit, setEdit] = useState(initialAdapter);
  const [path, setPath] = useState('');
  const [name, setName] = useState('');
  const [customId, setCustomId] = useState('');
  const [command, setCommand] = useState('');
  const [args, setArgs] = useState('');
  const slug = name.trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 32);
  const derived = slug || 'acp-' + ([...name].reduce((n, c) => Math.imul(n, 31) + c.codePointAt(0)!, 0) >>> 0).toString(36);
  const pending = state?.diagnostics.some(row => row.status === 'unverified');
  const dirty = !!(name || customId || command || args || (edit && path !== (state?.adapter_paths?.[edit] ?? '')));
  useEffect(() => {
    setDirty?.(dirty);
    return () => setDirty?.(false);
  }, [dirty, setDirty]);

  useEffect(() => {
    const abort = new AbortController();
    void readAgentSetup(id, abort.signal).then(result => {
      if (abort.signal.aborted) return;
      setState(result);
      if (initialAdapter) setPath(result.adapter_paths?.[initialAdapter] ?? '');
    }).catch(e => {
      if (!abort.signal.aborted) setFailure(e);
    });
    return () => abort.abort();
  }, [id, initialAdapter]);
  useEffect(() => {
    if (!pending || busy) return;
    const abort = new AbortController();
    let remaining = 38;
    let timer = setTimeout(poll, 1000);
    async function poll() {
      try {
        const result = await readAgentSetup(id, abort.signal);
        if (!abort.signal.aborted) setState(result);
      } catch { /* Keep retrying transient polling failures. */ }
      if (!abort.signal.aborted && --remaining > 0) timer = setTimeout(poll, 1000);
    }
    return () => { abort.abort(); clearTimeout(timer); };
  }, [pending, busy, id]);

  async function run(task: () => Promise<void>) {
    if (busy) return;
    setBusy?.(true); setFailure(undefined); setNotice('');
    try {
      await task();
      await Promise.all([readAgentSetup(id).then(setState), refreshMesh()]);
    } catch (e) { setFailure(e); }
    finally { setBusy?.(false); }
  }
  const probe = (adapter: string) => run(async () => {
    const result = await probeAgent({ node: id, adapter });
    setNotice({ ...result, adapter });
  });
  async function copy(text: string) {
    try { await navigator.clipboard.writeText(text); setNotice(t('commandCopied')); }
    catch { setNotice(text); }
  }
  async function pick(update: (path: string) => void) {
    const picked = await pickExecutable();
    if (picked) update(picked);
  }

  return <div class="stack">
    <div class="row spread"><button type="button" disabled={busy} onClick={() => void run(async () => { await rescanNode(id); })}>{t('rescan')}</button></div>
    {error && <Notice error>{error}</Notice>}
    {notice && <p role="status">{typeof notice === 'string' ? notice : [
      t(probeLabel[notice.probe_status] ?? 'checking'), notice.latency_ms + 'ms',
      notice.probe_status !== 'ready' && diagnosticReason({
        status: notice.probe_status, reason_code: notice.reason_code, hint: notice.message,
        login_cmd: state?.diagnostics.find(row => row.id === notice.adapter)?.login_cmd,
      }),
    ].filter(Boolean).join(' · ')}</p>}
    {!state && !error && <Notice>{t('loadingAgents')}</Notice>}
    {tab === 'builtin' ? state?.diagnostics.filter(row => row.group !== 'custom').map(row =>
      <div key={row.id} class="peer-row stack">
        <div class="row wrap"><strong>{row.display_name}</strong>
          <span class={'badge ' + (row.status === 'ready' ? 'good' : '')}>{t(probeLabel[row.status] ?? 'checking')}</span>
          {row.probe_latency_ms !== undefined && <small>{row.probe_latency_ms}ms</small>}
        </div>
        <small>{[diagnosticReason(row), row.executable_path].filter(Boolean).join(' · ')}</small>
        <div class="row wrap">
          <button type="button" disabled={busy} onClick={() => void probe(row.id)}>{t('probe')}</button>
          {row.install_cmd && <button type="button" onClick={() => void copy(row.install_cmd)}>{t('copyInstall')}</button>}
          {row.login_cmd && <button type="button" onClick={() => void copy(row.login_cmd)}>{t('copyLogin')}</button>}
          <button type="button" aria-expanded={edit === row.id} disabled={busy}
            onClick={() => { setEdit(edit === row.id ? '' : row.id); setPath(state.adapter_paths?.[row.id] ?? ''); }}>{t('setPath')}</button>
        </div>
        {edit === row.id && <form class="row wrap" onSubmit={e => {
          e.preventDefault(); void run(async () => { const result = await changeAgentPath(id, row.id, path.trim()); setNotice({ ...result, adapter: row.id }); });
        }}>
          <label class="field"><span>{t('targetPath')}</span><input ref={focusPath} required value={path} onInput={e => setPath(e.currentTarget.value)}/></label>
          {browse && <button type="button" disabled={busy} onClick={() => void pick(setPath)}>{t('browse')}</button>}
          <button type="submit" disabled={busy || !path.trim()}>{t('save')}</button>
          <button type="button" disabled={busy || !state.adapter_paths?.[row.id]}
            onClick={() => void run(async () => { await changeAgentPath(id, row.id, null); setPath(''); })}>{t('clear')}</button>
        </form>}
      </div>) : <>
        <form class="stack" onSubmit={e => {
          e.preventDefault();
          void run(async () => {
            await changeNodeAcp(id, { action: 'add', id: customId || derived, display_name: name.trim(),
              command: command.trim(), args: args.trim().split(/\s+/).filter(Boolean), test_first: true });
            setName(''); setCustomId(''); setCommand(''); setArgs('');
          });
        }}>
          <label class="field"><span>{t('displayName')}</span><input required maxLength={100} value={name} onInput={e => setName(e.currentTarget.value)}/></label>
          <label class="field"><span>{t('generatedId')}</span><input value={customId || derived} maxLength={32}
            pattern="[a-z0-9][a-z0-9_\-]{0,31}" onInput={e => setCustomId(e.currentTarget.value)}/></label>
          <div class="row wrap"><label class="field"><span>{t('absolutePath')}</span>
            <input required value={command} onInput={e => setCommand(e.currentTarget.value)}/></label>
            {browse && <button type="button" disabled={busy} onClick={() => void pick(setCommand)}>{t('browse')}</button>}</div>
          <label class="field"><span>{t('args')}</span><input value={args} placeholder="--acp" onInput={e => setArgs(e.currentTarget.value)}/></label>
          <button type="submit" class="primary" disabled={busy || !state}>{t('testAdd')}</button>
        </form>
        {state?.custom_acp.map(row => <div key={row.id} class="peer-row row spread wrap">
          <strong>{row.display_name} · {t(probeLabel[state.diagnostics.find(d => d.id === row.id)?.status ?? 'unverified'])}</strong>
          <div class="row wrap"><button type="button" disabled={busy} onClick={() => void probe(row.id)}>{t('probe')}</button>
            <button type="button" disabled={busy} onClick={() => {
              if (window.confirm(t('acpRemoveConfirm', { node: id, name: row.display_name, id: row.id }))) {
                void run(async () => { await changeNodeAcp(id, { action: 'remove', id: row.id }); });
              }
            }}>{t('remove')}</button></div>
        </div>)}
      </>}
  </div>;
}
