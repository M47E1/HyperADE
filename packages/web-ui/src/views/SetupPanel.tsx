import { t, withScope } from '../i18n';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { defaultAgentDescription, describedAdapters } from '../agentDescription';
import { errorText, writeTheme } from '../api';
import { RefreshCw } from '../openIcons';
import { RefreshButton } from '../RefreshButton';
import { mutateTheme, refreshExtensions, refreshMeshAfterWrite as refreshMesh, useStore } from '../state';
import { agentDisplay, probeLabel } from '../types';
import { Notice } from '../ui';
import { changeAcp, changeExtDir, diagnosticReason, parseAcpCommand, readSetup, rescanSetup, setupError } from './setupApi';
import type { Diagnostic, SetupState } from './setupApi';

const AgentManagerModal = lazy(() => withScope('modals', import('./AgentManagerModal')));

function AgentDescriptions({ ready }: { ready: boolean }) {
  const epoch = useStore(state => state.epoch);
  const nodes = useStore(state => state.nodes);
  const descriptions = useStore(state => state.theme.agent_descriptions);
  const [selected, setSelected] = useState('codex');
  const adapters = new Set([...describedAdapters, ...nodes.flatMap(node => node.adapters.map(agent => agent.id))]);
  return <section class="panel stack">
    <h2>{t('agentDescriptions')}</h2>
    <p class="muted">{t('descHint')}</p>
    <label class="field"><span>{t('selectCard')}</span><select value={selected} disabled={!ready}
      onChange={event => setSelected(event.currentTarget.value)}>
      <optgroup label={t('allHosts')}>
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
  const placeholder = (adapter !== target && own(adapter)) || defaultAgentDescription(adapter) || t('autoDesc');
  async function save(text: string) {
    if (!ready || busy || [...text].length > 60) return;
    setBusy(true); setFeedback(undefined);
    try {
      await mutateTheme(epoch, () => writeTheme({ agent_descriptions: { [target]: text } }));
      setDraft(undefined);
      setFeedback({ message: text ? t('descSaved') : t('descCleared') });
    } catch (err) { setFeedback({ message: errorText(err), error: true }); }
    finally { setBusy(false); }
  }
  return <>
    <form class="row wrap" onSubmit={event => { event.preventDefault(); void save(value.trim()); }}>
      <label class="field"><span>{t('customDesc')}</span><input value={value} placeholder={placeholder}
        maxLength={120} disabled={!ready || busy} onInput={event => setDraft(event.currentTarget.value)}/></label>
      <button type="submit" class="primary" disabled={!ready || busy || [...value.trim()].length > 60 || value.trim() === saved}>{t('saveDesc')}</button>
      <button type="button" disabled={!ready || busy || (!saved && !draft)} onClick={() => {
        if (saved) void save('');
        else setDraft(undefined);
      }}>{t('clear')}</button>
    </form>
    {feedback && <Notice error={feedback.error}>{feedback.message}</Notice>}
  </>;
}

export function SetupPanel({ ready, demo, section }: { ready: boolean; demo: boolean; section: 'agents' | 'extensions' }) {
  const [manage, setManage] = useState<{ initialAdapter?: string }>();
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
      .catch(err => { if (!abort.signal.aborted) setError(setupError(err)); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [ready, demo, local]);

  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true); setError('');
    try { await action(); }
    catch (err) { setError(setupError(err)); }
    finally { setBusy(false); }
  }

  async function copyCommand(value: string) {
    try { await navigator.clipboard.writeText(value); setCommandHint(''); setCopy(t('copiedCmd')); }
    catch { setCommandHint(value); setCopy(t('manualCmd')); }
  }

  function updateDir(action: 'add' | 'remove', value: string) {
    void run(async () => {
      setState(await changeExtDir(action, value));
      if (action === 'add') setPath('');
      await Promise.all([refreshExtensions(), refreshMesh()]);
    });
  }

  if (demo) return <Notice>{t('demoSetup')}</Notice>;
  const disabled = !state || busy || !!state.error;
  const installed = (state?.diagnostics ?? []).filter(item => item.executable_found || item.status === 'ready');
  const others = (state?.diagnostics ?? []).filter(item => !item.executable_found && item.status !== 'ready');
  const renderDiagnostic = (item: Diagnostic) => <div class="setup-agent-row row spread wrap" key={item.id}>
    <div><strong>{item.display_name}</strong> <span class={'badge ' + (item.status === 'ready' ? 'good' : '')}>{t(probeLabel[item.status] ?? 'checking')}</span>
      {item.status !== 'ready' && <small class="muted"> · {diagnosticReason(item)}</small>}</div>
    <div class="row wrap">
      {item.group !== 'custom' && (item.status === 'not_installed' || item.status === 'error') &&
        <button type="button" disabled={!ready || busy} onClick={() => setManage({ initialAdapter: item.id })}>{t('manualCliPath')}</button>}
      {item.status === 'not_installed' && item.install_cmd && <button type="button" onClick={() => void copyCommand(item.install_cmd)}>{t('copyInstall')}</button>}
      {item.login_cmd && item.executable_found && <button type="button" onClick={() => void copyCommand(item.login_cmd)}>{t('copyLogin')}</button>}
    </div>
  </div>;
  return <>
    {section === 'extensions' && error && <Notice error>{error}</Notice>}
    {section === 'agents' && <>
    <section class="panel stack">
      <header class="row spread wrap">
        <h2>{t('setupAgents')}</h2>
        <button type="button" disabled={!ready} onClick={() => setManage({})}>{t('managePaths')}</button>
        <RefreshButton disabled={!ready || busy || loading} onClick={() => void run(async () => {
          const next = await rescanSetup();
          if (state) setState({ ...state, diagnostics: next.diagnostics });
          else setState(await readSetup());
          await refreshMesh();
        })}><RefreshCw size={13}/>{t('rescan')}</RefreshButton>
      </header>
      <p class="muted">{t('rescanHint')}</p>
      {state?.error && <Notice error>{state.error}</Notice>}
      {error && <Notice error>{error}</Notice>}
      {copy && <p role="status">{copy} {commandHint && <code>{commandHint}</code>}</p>}
      {state?.diagnostics.length === 0 && <p class="muted">{t('localUnavailable')}</p>}
      {installed.map(renderDiagnostic)}
      {others.length > 0 && <details class="setup-other-agents">
        <summary>{t('otherAgents', { count: others.length })}</summary>
        {others.map(renderDiagnostic)}
      </details>}
    </section>
    {manage && <Suspense fallback={null}><AgentManagerModal nodeId={local?.id ?? 'local'} initialAdapter={manage.initialAdapter}
      close={() => { setManage(undefined); void readSetup().then(setState).catch(() => {}); }}/></Suspense>}
    <AgentDescriptions ready={ready}/>
    <section class="panel stack">
      <h2>{t('customAcp')}</h2>
      <form class="row wrap" onSubmit={event => {
        event.preventDefault();
        void run(async () => {
          setState(await changeAcp({ action: 'add', id: id.trim(), display_name: name.trim(), ...parseAcpCommand(command) }));
          setId(''); setName(''); setCommand('');
          await refreshMesh();
        });
      }}>
        <label class="field"><span>{t('adapterId')}</span><input required maxLength={32} value={id} onInput={e => setId(e.currentTarget.value)}/></label>
        <label class="field"><span>{t('displayName')}</span><input required maxLength={100} value={name} onInput={e => setName(e.currentTarget.value)}/></label>
        <label class="field"><span>{t('commandArgs')}</span><input required placeholder="my-agent --acp" value={command} onInput={e => setCommand(e.currentTarget.value)}/></label>
        <button class="primary" type="submit" disabled={disabled}>{t('addAcp')}</button>
      </form>
      {state?.custom_acp.map(item => <div class="peer-row row spread wrap" key={item.id}>
        <span>{item.display_name} <code>{item.id}</code></span>
        <button type="button" disabled={disabled} onClick={() => void run(async () => {
          setState(await changeAcp({ action: 'remove', id: item.id }));
          await refreshMesh();
        })}>{t('remove')}</button>
      </div>)}
    </section>
    </>}
    {section === 'extensions' && <section class="panel stack">
      <h2>{t('pluginDirs')}</h2>
      {state?.error && <Notice error>{state.error}</Notice>}
      <form class="row wrap" onSubmit={event => { event.preventDefault(); updateDir('add', path.trim()); }}>
        <label class="field"><span>{t('externalDirs')}</span><input required placeholder={t('localPath')} value={path} onInput={e => setPath(e.currentTarget.value)}/></label>
        <button class="primary" type="submit" disabled={disabled}>{t('addDir')}</button>
      </form>
      <small>{t('dirHint')}</small>
      {state?.fixed_ext_dirs?.map(dir => <div class="peer-row row spread wrap" key={'fixed/' + dir}>
        <code style={{ overflowWrap: 'anywhere' }}>{dir}</code><small>{t('launchConfig')}</small>
      </div>)}
      {state?.ext_dirs.map(dir => <div class="peer-row row spread wrap" key={dir}>
        <code style={{ overflowWrap: 'anywhere' }}>{dir}</code>
        <button type="button" disabled={disabled} onClick={() => updateDir('remove', dir)}>{t('remove')}</button>
      </div>)}
      {state && ['hub', 'node'].flatMap(role => state.extensions[role as 'hub' | 'node']
        .filter(ext => ext.status === 'error').map((ext, index) =>
          <Notice key={role + index} error>{t('extLoadError', { role: role === 'hub' ? t('gateway') : t('localNode'), name: ext.name, error: ext.error ?? '—' })}</Notice>))}
    </section>}
  </>;
}
