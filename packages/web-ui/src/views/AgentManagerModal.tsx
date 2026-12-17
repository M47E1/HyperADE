import { useEffect, useState } from 'preact/hooks';
import { errorText } from '../api';
import { isNative, pickExecutable } from '../native';
import { refreshMesh, useStore } from '../state';
import { probeLabel } from '../types';
import { Modal, Notice } from '../ui';
import { changeAgentPath, changeNodeAcp, probeAgent, readAgentSetup, rescanNode, setupError } from './setupApi';
import type { AgentSetup } from './setupApi';

export default function AgentManagerModal({ nodeId, close }: { nodeId: string; close: () => void }) {
  const meshNodes = useStore(s => s.nodes);
  const nodes = meshNodes.filter(n => (!n.kind || n.kind === 'host') && (n.online === true || n.transport === 'loopback'));
  const [selected, setSelected] = useState(nodeId);
  const node = nodes.find(n => n.id === selected) ?? nodes[0];
  const [tab, setTab] = useState<'builtin' | 'custom'>('builtin');
  return <Modal title="管理 Agent" close={close}>
    <label class="field"><span>目标节点</span><select value={node?.id ?? ''} onChange={e => setSelected(e.currentTarget.value)}>
      {nodes.map(n => <option key={n.id} value={n.id}>{n.name}</option>)}
    </select></label>
    <div class="row wrap" role="group" aria-label="Agent 类型">
      <button type="button" aria-pressed={tab === 'builtin'} onClick={() => setTab('builtin')}>内置 Agent</button>
      <button type="button" aria-pressed={tab === 'custom'} onClick={() => setTab('custom')}>自定义 ACP</button>
    </div>
    {node ? <NodeAgents key={node.id} id={node.id} tab={tab} browse={node.transport === 'loopback' && isNative()}/>
      : <Notice>没有在线的主机节点。</Notice>}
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
    setNotice(`${probeLabel[result.probe_status]} · ${result.latency_ms}ms · ${result.message}`);
  });
  async function copy(text: string) {
    try { await navigator.clipboard.writeText(text); setNotice('已复制命令'); }
    catch { setNotice(text); }
  }
  async function pick(update: (path: string) => void) {
    const picked = await pickExecutable();
    if (picked) update(picked);
  }

  return <div class="stack">
    <div class="row spread"><button type="button" disabled={busy} onClick={() => void run(async () => { await rescanNode(id); })}>重新检测</button></div>
    {error && <Notice error>{error}</Notice>}
    {notice && <p role="status">{notice}</p>}
    {!state && !error && <Notice>正在读取节点 Agent…</Notice>}
    {tab === 'builtin' ? state?.diagnostics.filter(row => row.group !== 'custom').map(row =>
      <div key={row.id} class="peer-row stack">
        <div class="row wrap"><strong>{row.display_name}</strong>
          <span class={'badge ' + (row.status === 'ready' ? 'good' : '')}>{probeLabel[row.status] ?? '检测中'}</span>
          {row.probe_latency_ms !== undefined && <small>{row.probe_latency_ms}ms</small>}
        </div>
        <small>{row.hint} {row.executable_path}</small>
        <div class="row wrap">
          <button type="button" disabled={busy} onClick={() => void probe(row.id)}>实测</button>
          {row.install_cmd && <button type="button" onClick={() => void copy(row.install_cmd)}>复制安装命令</button>}
          {row.login_cmd && <button type="button" onClick={() => void copy(row.login_cmd)}>复制登录命令</button>}
          <button type="button" aria-expanded={edit === row.id} disabled={busy}
            onClick={() => { setEdit(edit === row.id ? '' : row.id); setPath(state.adapter_paths?.[row.id] ?? ''); }}>指定程序路径</button>
        </div>
        {edit === row.id && <form class="row wrap" onSubmit={e => {
          e.preventDefault(); void run(async () => { const result = await changeAgentPath(id, row.id, path.trim()); setNotice(result.message); });
        }}>
          <label class="field"><span>目标机上的绝对路径</span><input required value={path} onInput={e => setPath(e.currentTarget.value)}/></label>
          {browse && <button type="button" disabled={busy} onClick={() => void pick(setPath)}>浏览</button>}
          <button type="submit" disabled={busy || !path.trim()}>保存</button>
          <button type="button" disabled={busy || !state.adapter_paths?.[row.id]}
            onClick={() => void run(async () => { await changeAgentPath(id, row.id, null); setPath(''); })}>清除</button>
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
          <label class="field"><span>显示名称</span><input required maxLength={100} value={name} onInput={e => setName(e.currentTarget.value)}/></label>
          <label class="field"><span>ID（自动生成，可编辑）</span><input value={customId || derived} maxLength={32}
            pattern="[a-z0-9][a-z0-9_\-]{0,31}" onInput={e => setCustomId(e.currentTarget.value)}/></label>
          <div class="row wrap"><label class="field"><span>程序绝对路径</span>
            <input required value={command} onInput={e => setCommand(e.currentTarget.value)}/></label>
            {browse && <button type="button" disabled={busy} onClick={() => void pick(setCommand)}>浏览</button>}</div>
          <label class="field"><span>启动参数（用空格分隔）</span><input value={args} placeholder="--acp" onInput={e => setArgs(e.currentTarget.value)}/></label>
          <button type="submit" class="primary" disabled={busy || !state}>测试并添加</button>
        </form>
        {state?.custom_acp.map(row => <div key={row.id} class="peer-row row spread wrap">
          <strong>{row.display_name} · {probeLabel[state.diagnostics.find(d => d.id === row.id)?.status ?? 'unverified']}</strong>
          <div class="row wrap"><button type="button" disabled={busy} onClick={() => void probe(row.id)}>实测</button>
            <button type="button" disabled={busy} onClick={() => void run(async () => { await changeNodeAcp(id, { action: 'remove', id: row.id }); })}>移除</button></div>
        </div>)}
      </>}
  </div>;
}
