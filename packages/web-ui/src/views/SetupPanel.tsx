import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { defaultAgentDescription, describedAdapters } from '../agentDescription';
import { errorText, writeTheme } from '../api';
import { RefreshCw } from '../IconsExtra';
import { RefreshButton } from '../RefreshButton';
import { mutateTheme, refreshExtensions, refreshMesh, useStore } from '../state';
import { agentDisplay, probeLabel } from '../types';
import { Notice } from '../ui';
import { changeAcp, changeExtDir, parseAcpCommand, readSetup, rescanSetup, setupError } from './setupApi';
import type { Diagnostic, SetupState } from './setupApi';

const AgentManagerModal = lazy(() => import('./AgentManagerModal'));

function AgentDescriptions({ ready }: { ready: boolean }) {
  const epoch = useStore(state => state.epoch);
  const nodes = useStore(state => state.nodes);
  const descriptions = useStore(state => state.theme.agent_descriptions);
  const [selected, setSelected] = useState('codex');
  const adapters = new Set([...describedAdapters, ...nodes.flatMap(node => node.adapters.map(agent => agent.id))]);
  return <section class="panel stack">
    <h2>Agent 卡片描述</h2>
    <p class="muted">可为同一 Agent 统一设置描述，也可只修改一台电脑上的卡片。清除单台设置后，优先使用通用描述。</p>
    <label class="field"><span>选择卡片</span><select value={selected} disabled={!ready}
      onChange={event => setSelected(event.currentTarget.value)}>
      <optgroup label="所有电脑">
        {[...adapters].map(id => <option key={id} value={id}>{agentDisplay(id)}</option>)}
      </optgroup>
      {nodes.filter(node => node.adapters.length).map(node => <optgroup key={node.id} label={node.name}>
        {node.adapters.map(agent => <option key={agent.id} value={node.id + ':' + agent.id}>
          {node.name} / {agentDisplay(agent.id, agent.display_name)}
        </option>)}
      </optgroup>)}
    </select></label>
    <DescriptionEditor key={epoch + '/' + selected} ready={ready} epoch={epoch}
      target={selected} descriptions={descriptions}/>
  </section>;
}

function DescriptionEditor({ ready, epoch, target, descriptions }: {
  ready: boolean; epoch: number; target: string; descriptions?: Record<string, string>;
}) {
  const [draft, setDraft] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ message: string; error?: boolean }>();
  const own = (key: string) => descriptions && Object.prototype.hasOwnProperty.call(descriptions, key) ? descriptions[key] : '';
  const adapter = target.slice(target.lastIndexOf(':') + 1);
  const saved = own(target);
  const value = draft ?? saved;
  const placeholder = (adapter !== target && own(adapter)) || defaultAgentDescription(adapter) || '按卡片功能自动显示';
  async function save(text: string) {
    if (!ready || busy || [...text].length > 60) return;
    setBusy(true); setFeedback(undefined);
    try {
      await mutateTheme(epoch, () => writeTheme({ agent_descriptions: { [target]: text } }));
      setDraft(undefined);
      setFeedback({ message: text ? '卡片描述已保存。' : '已清除自定义描述。' });
    } catch (err) { setFeedback({ message: errorText(err), error: true }); }
    finally { setBusy(false); }
  }
  return <>
    <form class="row wrap" onSubmit={event => { event.preventDefault(); void save(value.trim()); }}>
      <label class="field"><span>自定义描述（最多 60 字符）</span><input value={value} placeholder={placeholder}
        maxLength={120} disabled={!ready || busy} onInput={event => setDraft(event.currentTarget.value)}/></label>
      <button type="submit" class="primary" disabled={!ready || busy || [...value.trim()].length > 60 || value.trim() === saved}>保存描述</button>
      <button type="button" disabled={!ready || busy || (!saved && !draft)} onClick={() => {
        if (saved) void save('');
        else setDraft(undefined);
      }}>清除</button>
    </form>
    {feedback && <Notice error={feedback.error}>{feedback.message}</Notice>}
  </>;
}

export function SetupPanel({ ready, demo, section }: { ready: boolean; demo: boolean; section: 'agents' | 'extensions' }) {
  const [manage, setManage] = useState(false);
  const local = useStore(s => s.nodes.find(n => n.transport === 'loopback'));
  const [state, setState] = useState<SetupState>();
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [copy, setCopy] = useState('');
  const [commandHint, setCommandHint] = useState('');
  const [id, setId] = useState('');
  const [name, setName] = useState('');
  const [command, setCommand] = useState('');
  const [path, setPath] = useState('');

  useEffect(() => {
    if (!ready || demo) return;
    const abort = new AbortController();
    setError(''); setLoading(true);
    void readSetup(abort.signal).then(next => { if (!abort.signal.aborted) setState(next); })
      .catch(err => { if (!abort.signal.aborted) setError(setupError(errorText(err))); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [ready, demo, local]);

  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true); setError('');
    try { await action(); }
    catch (err) { setError(setupError(errorText(err))); }
    finally { setBusy(false); }
  }

  async function copyCommand(value: string) {
    try { await navigator.clipboard.writeText(value); setCommandHint(''); setCopy('已复制命令。'); }
    catch { setCommandHint(value); setCopy('当前页面无法自动复制，请手动复制命令。'); }
  }

  function updateDir(action: 'add' | 'remove', value: string) {
    void run(async () => {
      setState(await changeExtDir(action, value));
      if (action === 'add') setPath('');
      await Promise.all([refreshExtensions(), refreshMesh()]);
    });
  }

  if (demo) return <Notice>当前为示范会话，不提供本机接入设置。</Notice>;
  const disabled = !state || busy || !!state.error;
  const installed = (state?.diagnostics ?? []).filter(item => item.executable_found || item.status === 'ready');
  const others = (state?.diagnostics ?? []).filter(item => !item.executable_found && item.status !== 'ready');
  const renderDiagnostic = (item: Diagnostic) => <div class="setup-agent-row row spread wrap" key={item.id}>
    <div><strong>{item.display_name}</strong> <span class={'badge ' + (item.status === 'ready' ? 'good' : '')}>{probeLabel[item.status] ?? '检测中'}</span>
      {item.status !== 'ready' && <small class="muted"> · {item.hint}</small>}</div>
    <div class="row wrap">
      {item.status === 'not_installed' && item.install_cmd && <button type="button" onClick={() => void copyCommand(item.install_cmd)}>复制安装命令</button>}
      {item.login_cmd && item.executable_found && <button type="button" onClick={() => void copyCommand(item.login_cmd)}>复制登录命令</button>}
    </div>
  </div>;
  return <>
    {section === 'extensions' && error && <Notice error>{error}</Notice>}
    {section === 'agents' && <>
    <section class="panel stack">
      <header class="row spread wrap">
        <h2>本机 Agent 接入与热重扫</h2>
        <button type="button" disabled={!ready} onClick={() => setManage(true)}>管理 Agent · 路径与实测</button>
        <RefreshButton disabled={!ready || busy || loading} onClick={() => void run(async () => {
          const next = await rescanSetup();
          if (state) setState({ ...state, diagnostics: next.diagnostics });
          else setState(await readSetup());
          await refreshMesh();
        })}><RefreshCw size={13}/>重新检测</RefreshButton>
      </header>
      <p class="muted">安装或登录完成后可重新检测，不用重启网关，也不会中断正在运行的会话。</p>
      {state?.error && <Notice error>{state.error}</Notice>}
      {error && <Notice error>{error}</Notice>}
      {copy && <p role="status">{copy} {commandHint && <code>{commandHint}</code>}</p>}
      {state?.diagnostics.length === 0 && <p class="muted">本机节点组件不可用。</p>}
      {installed.map(renderDiagnostic)}
      {others.length > 0 && <details class="setup-other-agents">
        <summary>其他支持的 Agent（{others.length}）</summary>
        {others.map(renderDiagnostic)}
      </details>}
    </section>
    {manage && <Suspense fallback={null}><AgentManagerModal nodeId={local?.id ?? 'local'} close={() => { setManage(false); void readSetup().then(setState).catch(() => {}); }}/></Suspense>}
    <AgentDescriptions ready={ready}/>
    <section class="panel stack">
      <h2>自定义 ACP</h2>
      <form class="row wrap" onSubmit={event => {
        event.preventDefault();
        void run(async () => {
          setState(await changeAcp({ action: 'add', id: id.trim(), display_name: name.trim(), ...parseAcpCommand(command) }));
          setId(''); setName(''); setCommand('');
          await refreshMesh();
        });
      }}>
        <label class="field"><span>适配器 ID</span><input required maxLength={32} value={id} onInput={e => setId(e.currentTarget.value)}/></label>
        <label class="field"><span>显示名称</span><input required maxLength={100} value={name} onInput={e => setName(e.currentTarget.value)}/></label>
        <label class="field"><span>程序与参数</span><input required placeholder="my-agent --acp" value={command} onInput={e => setCommand(e.currentTarget.value)}/></label>
        <button class="primary" type="submit" disabled={disabled}>添加 ACP</button>
      </form>
      {state?.custom_acp.map(item => <div class="peer-row row spread wrap" key={item.id}>
        <span>{item.display_name} <code>{item.id}</code></span>
        <button type="button" disabled={disabled} onClick={() => void run(async () => {
          setState(await changeAcp({ action: 'remove', id: item.id }));
          await refreshMesh();
        })}>移除</button>
      </div>)}
    </section>
    </>}
    {section === 'extensions' && <section class="panel stack">
      <h2>外设与插件目录</h2>
      {state?.error && <Notice error>{state.error}</Notice>}
      <form class="row wrap" onSubmit={event => { event.preventDefault(); updateDir('add', path.trim()); }}>
        <label class="field"><span>外部插件目录</span><input required placeholder="本机绝对路径" value={path} onInput={e => setPath(e.currentTarget.value)}/></label>
        <button class="primary" type="submit" disabled={disabled}>添加目录</button>
      </form>
      <small>添加目录会加载其中的插件代码，只添加你信任的目录。移除仅解除加载，不删除文件。</small>
      {state?.fixed_ext_dirs?.map(dir => <div class="peer-row row spread wrap" key={'fixed/' + dir}>
        <code style={{ overflowWrap: 'anywhere' }}>{dir}</code><small>启动参数或环境配置</small>
      </div>)}
      {state?.ext_dirs.map(dir => <div class="peer-row row spread wrap" key={dir}>
        <code style={{ overflowWrap: 'anywhere' }}>{dir}</code>
        <button type="button" disabled={disabled} onClick={() => updateDir('remove', dir)}>移除</button>
      </div>)}
      {state && ['hub', 'node'].flatMap(role => state.extensions[role as 'hub' | 'node']
        .filter(ext => ext.status === 'error').map((ext, index) =>
          <Notice key={role + index} error>{role === 'hub' ? '网关' : '本机节点'}：{ext.name} 加载失败（{ext.error}）</Notice>))}
    </section>}
  </>;
}
