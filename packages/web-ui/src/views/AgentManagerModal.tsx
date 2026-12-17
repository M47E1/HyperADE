import { t as tx, useScope } from '../i18n/modals';
import { useEffect, useState } from 'preact/hooks';
import { errorText } from '../api';
import { isNative, pickExecutable } from '../native';
import { refreshMesh, useStore } from '../state';
import { probeLabel } from '../types';
import { Modal, Notice } from '../ui';
import { changeAgentPath, changeNodeAcp, probeAgent, readAgentSetup, rescanNode, setupError } from './setupApi';
import type { AgentSetup } from './setupApi';

export default function AgentManagerModal({ nodeId, close }: { nodeId: string; close: () => void }) {
  useScope();
  const meshNodes = useStore(s => s.nodes);
  const nodes = meshNodes.filter(n => (!n.kind || n.kind === 'host') && (n.online === true || n.transport === 'loopback'));
  const [selected, setSelected] = useState(nodeId);
  const node = nodes.find(n => n.id === selected) ?? nodes[0];
  const [tab, setTab] = useState<'builtin' | 'custom'>('builtin');
  return <Modal title={tx('agentMgr.title')} close={close}>
    <label class="field"><span>{tx('agentMgr.targetNode')}</span><select value={node?.id ?? ''} onChange={e => setSelected(e.currentTarget.value)}>
      {nodes.map(n => <option key={n.id} value={n.id}>{n.name}</option>)}
    </select></label>
    <div class="row wrap" role="group" aria-label={tx('agentMgr.typeAria')}>
      <button type="button" aria-pressed={tab === 'builtin'} onClick={() => setTab('builtin')}>{tx('agentMgr.tabBuiltin')}</button>
      <button type="button" aria-pressed={tab === 'custom'} onClick={() => setTab('custom')}>{tx('agentMgr.tabCustom')}</button>
    </div>
    {node ? <NodeAgents key={node.id} id={node.id} tab={tab} browse={node.transport === 'loopback' && isNative()}/>
      : <Notice>{tx('agentMgr.noOnlineNode')}</Notice>}
  </Modal>;
}

function NodeAgents({ id, tab, browse }: { id: string; tab: 'builtin' | 'custom'; browse: boolean }) {
  const [state, setState] = useState<AgentSetup>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [edit, setEdit] = useState('');
  const [path, setPath] = useState('');
  const [name, setName] = useState('');
  const [customId, setCustomId] = useState('');
  const [command, setCommand] = useState('');
  const [args, setArgs] = useState('');
  const slug = name.trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 32);
  const derived = slug || 'acp-' + ([...name].reduce((n, c) => Math.imul(n, 31) + c.codePointAt(0)!, 0) >>> 0).toString(36);
  const pending = state?.diagnostics.some(row => row.status === 'unverified');

  useEffect(() => {
    const abort = new AbortController();
    void readAgentSetup(id, abort.signal).then(result => {
      if (!abort.signal.aborted) setState(result);
    }).catch(e => {
      if (!abort.signal.aborted) setError(setupError(errorText(e)));
    });
    return () => abort.abort();
  }, [id]);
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
    setBusy(true); setError(''); setNotice('');
    try {
      await task();
      await Promise.all([readAgentSetup(id).then(setState), refreshMesh()]);
    } catch (e) { setError(setupError(errorText(e))); }
    finally { setBusy(false); }
  }
  const probe = (adapter: string) => run(async () => {
    const result = await probeAgent({ node: id, adapter });
    setNotice(`${probeLabel(result.probe_status)} · ${result.latency_ms}ms · ${result.message}`);
  });
  async function copy(text: string) {
    try { await navigator.clipboard.writeText(text); setNotice(tx('agentMgr.cmdCopied')); }
    catch { setNotice(text); }
  }
  async function pick(update: (path: string) => void) {
    const picked = await pickExecutable();
    if (picked) update(picked);
  }

  return <div class="stack">
    <div class="row spread"><button type="button" disabled={busy} onClick={() => void run(async () => { await rescanNode(id); })}>{tx('agentMgr.rescan')}</button></div>
    {error && <Notice error>{error}</Notice>}
    {notice && <p role="status">{notice}</p>}
    {!state && !error && <Notice>{tx('agentMgr.loadingAgents')}</Notice>}
    {tab === 'builtin' ? state?.diagnostics.filter(row => row.group !== 'custom').map(row =>
      <div key={row.id} class="peer-row stack">
        <div class="row wrap"><strong>{row.display_name}</strong>
          <span class={'badge ' + (row.status === 'ready' ? 'good' : '')}>{probeLabel(row.status)}</span>
          {row.probe_latency_ms !== undefined && <small>{row.probe_latency_ms}ms</small>}
        </div>
        <small>{row.hint} {row.executable_path}</small>
        <div class="row wrap">
          <button type="button" disabled={busy} onClick={() => void probe(row.id)}>{tx('agentMgr.probe')}</button>
          {row.install_cmd && <button type="button" onClick={() => void copy(row.install_cmd)}>{tx('agentMgr.copyInstallCmd')}</button>}
          {row.login_cmd && <button type="button" onClick={() => void copy(row.login_cmd)}>{tx('agentMgr.copyLoginCmd')}</button>}
          <button type="button" aria-expanded={edit === row.id} disabled={busy}
            onClick={() => { setEdit(edit === row.id ? '' : row.id); setPath(state.adapter_paths?.[row.id] ?? ''); }}>{tx('agentMgr.specifyPath')}</button>
        </div>
        {edit === row.id && <form class="row wrap" onSubmit={e => {
          e.preventDefault(); void run(async () => { const result = await changeAgentPath(id, row.id, path.trim()); setNotice(result.message); });
        }}>
          <label class="field"><span>{tx('agentMgr.absPathLabel')}</span><input required value={path} onInput={e => setPath(e.currentTarget.value)}/></label>
          {browse && <button type="button" disabled={busy} onClick={() => void pick(setPath)}>{tx('agentMgr.browse')}</button>}
          <button type="submit" disabled={busy || !path.trim()}>{tx('agentMgr.save')}</button>
          <button type="button" disabled={busy || !state.adapter_paths?.[row.id]}
            onClick={() => void run(async () => { await changeAgentPath(id, row.id, null); setPath(''); })}>{tx('agentMgr.clear')}</button>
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
          <label class="field"><span>{tx('agentMgr.displayName')}</span><input required maxLength={100} value={name} onInput={e => setName(e.currentTarget.value)}/></label>
          <label class="field"><span>{tx('agentMgr.idLabel')}</span><input value={customId || derived} maxLength={32}
            pattern="[a-z0-9][a-z0-9_\-]{0,31}" onInput={e => setCustomId(e.currentTarget.value)}/></label>
          <div class="row wrap"><label class="field"><span>{tx('agentMgr.binaryAbsPath')}</span>
            <input required value={command} onInput={e => setCommand(e.currentTarget.value)}/></label>
            {browse && <button type="button" disabled={busy} onClick={() => void pick(setCommand)}>{tx('agentMgr.browse')}</button>}</div>
          <label class="field"><span>{tx('agentMgr.launchArgs')}</span><input value={args} placeholder="--acp" onInput={e => setArgs(e.currentTarget.value)}/></label>
          <button type="submit" class="primary" disabled={busy || !state}>{tx('agentMgr.testAndAdd')}</button>
        </form>
        {state?.custom_acp.map(row => <div key={row.id} class="peer-row row spread wrap">
          <strong>{row.display_name} · {probeLabel(state.diagnostics.find(d => d.id === row.id)?.status ?? 'unverified')}</strong>
          <div class="row wrap"><button type="button" disabled={busy} onClick={() => void probe(row.id)}>{tx('agentMgr.probe')}</button>
            <button type="button" disabled={busy} onClick={() => void run(async () => { await changeNodeAcp(id, { action: 'remove', id: row.id }); })}>{tx('agentMgr.remove')}</button></div>
        </div>)}
      </>}
  </div>;
}
