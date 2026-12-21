import { t, withScope } from '../i18n';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { defaultAgentDescription, describedAdapters } from '../agentDescription';
import { errorText, writeTheme } from '../api';
import { RefreshCw } from '../openIcons';
import { RefreshButton } from '../RefreshButton';
import { getState, mutateTheme, refreshExtensions, refreshMeshAfterWrite as refreshMesh, useStore } from '../state';
import { agentDisplay, probeLabel } from '../types';
import { Notice } from '../ui';
import {
  changeAcp, changeExtDir, diagnosticReason, exitDemo, parseAcpCommand, readFirewall, readSetup, rescanSetup, setupError,
} from './setupApi';
import type { Diagnostic, FirewallReport, SetupState } from './setupApi';

const AgentManagerModal = lazy(() => withScope('modals', import('./AgentManagerModal')));

const localOwner = (s: ReturnType<typeof getState>) =>
  s.mesh?.local_setup === true && !s.demo && !s.mesh.demo_mode && !s.switching;

function firewallLabel(status: string) {
  switch (status) {
    case 'allowed': return t('firewallAllowed');
    case 'blocked': return t('firewallBlocked');
    case 'missing': return t('firewallMissing');
    case 'unknown': return t('firewallUnknown');
    default: return status || t('firewallUnknown');
  }
}

function FirewallCard() {
  const [request] = useState<{ current: AbortController | null }>({ current: null });
  const [busy, setBusy] = useState(false);
  const [report, setReport] = useState<FirewallReport>();
  const [error, setError] = useState('');
  useEffect(() => () => request.current?.abort(), []);

  async function check() {
    if (request.current || !localOwner(getState())) return;
    const abort = request.current = new AbortController();
    setBusy(true); setError(''); setReport(undefined);
    try {
      const result = await readFirewall(abort.signal);
      if (!abort.signal.aborted) setReport(result);
    } catch (err) {
      if (!abort.signal.aborted) setError(setupError(err));
    } finally {
      request.current = null;
      if (!abort.signal.aborted) setBusy(false);
    }
  }

  return <section class="panel stack" aria-busy={busy}>
    <header class="row spread wrap">
      <h2>{t('firewallTitle')}</h2>
      <button type="button" disabled={busy} onClick={() => void check()}>
        {busy ? t('checking') : t('firewallCheck')}
      </button>
    </header>
    <p class="muted">{t('firewallReadOnly')}</p>
    {error && <Notice error>{t('firewallFailed', { error })}</Notice>}
    {report && <div class="stack" role="status">
      {!report.supported || report.status === 'not_applicable' ? <p>{t('firewallUnsupported')}</p> :
        <div class="row wrap">
          <span class="badge">{t('firewallSupported')}</span>
          <strong>{t('firewallStatus', { status: firewallLabel(report.status) })}</strong>
        </div>}
      {report.detail && <p>{report.detail}</p>}
      {report.hint && <p class="muted">{report.hint}</p>}
    </div>}
  </section>;
}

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

export function SetupPanel({ ready, demo, section, expandAdvanced = false }: {
  ready: boolean; demo: boolean; section: 'agents' | 'extensions'; expandAdvanced?: boolean;
}) {
  const [manage, setManage] = useState<{ initialAdapter?: string }>();
  const local = useStore(s => s.nodes.find(n => n.transport === 'loopback'));
  const owner = useStore(localOwner);
  const epoch = useStore(s => s.epoch);
  const [state, setState] = useState<SetupState>();
  const [running] = useState({ current: false });
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [failure, setError] = useState<unknown>();
  const error = failure ? setupError(failure) : '';
  const [copy, setCopy] = useState('');
  const [commandHint, setCommandHint] = useState('');
  const [id, setId] = useState('');
  const [name, setName] = useState('');
  const [command, setCommand] = useState('');
  const [path, setPath] = useState('');

  useEffect(() => {
    if (!ready || demo || !owner) { setState(undefined); setLoading(false); return; }
    const abort = new AbortController();
    setError(''); setLoading(true);
    void readSetup(abort.signal).then(next => { if (!abort.signal.aborted) setState(next); })
      .catch(err => { if (!abort.signal.aborted) setError(err); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [ready, demo, owner, local, epoch]);

  async function run(action: () => Promise<void>) {
    if (running.current) return;
    running.current = true;
    setBusy(true); setError('');
    try { await action(); }
    catch (err) { setError(err); }
    finally { running.current = false; setBusy(false); }
  }

  async function copyCommand(value: string) {
    try { await navigator.clipboard.writeText(value); setCommandHint(''); setCopy(t('copiedCmd')); }
    catch { setCommandHint(value); setCopy(t('manualCmd')); }
  }

  const applySetupWrite = (next: SetupState) => setState({ ...next, wsl_running: next.wsl_running ?? state?.wsl_running });

  function updateDir(action: 'add' | 'remove', value: string) {
    void run(async () => {
      applySetupWrite(await changeExtDir(action, value));
      if (action === 'add') setPath('');
      await Promise.all([refreshExtensions(), refreshMesh()]);
    });
  }

  if (demo) return <div class="stack">
    <div class="row spread wrap">
      <Notice>{t('demoSetup')}</Notice>
      <button type="button" class="primary" disabled={busy} aria-busy={busy} onClick={() => void run(exitDemo)}>
        {busy ? t('setupSwitching') : t('setupExitDemo')}
      </button>
    </div>
    {error && <Notice error>{error}</Notice>}
  </div>;
  const disabled = !state || busy || !!state.error;
  const wsl = Array.isArray(state?.wsl_running) && state.wsl_running.every(name => typeof name === 'string')
    ? state.wsl_running : undefined;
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
      {state?.diagnostics?.length === 0 && <p class="muted">{t('localUnavailable')}</p>}
      {installed.map(renderDiagnostic)}
      {others.length > 0 && <details class="setup-other-agents">
        <summary>{t('otherAgents', { count: others.length })}</summary>
        {others.map(renderDiagnostic)}
      </details>}
    </section>
    {ready && owner && state && <section class="panel stack">
      <h2>{t('wslRunning')}</h2>
      <p class="muted">{t('wslRunningHint')}</p>
      {wsl?.length ? <ul>{wsl.map(name =>
        <li key={name}><code style={{ overflowWrap: 'anywhere' }}>{name}</code></li>)}</ul>
        : <p>{wsl ? t('wslEmpty') : 'N/A'}</p>}
    </section>}
    {ready && owner && <FirewallCard key={epoch}/>}
    {manage && <Suspense fallback={null}><AgentManagerModal nodeId={local?.id ?? 'local'} initialAdapter={manage.initialAdapter}
      close={() => { setManage(undefined); void readSetup().then(setState).catch(() => {}); }}/></Suspense>}
    <details class="settings-advanced" open={expandAdvanced}>
      <summary>{t('agentsAdvanced')}</summary>
      <div class="settings-advanced-body stack">
        <AgentDescriptions ready={ready}/>
        <section class="panel stack">
          <h2>{t('customAcp')}</h2>
          <form class="row wrap" onSubmit={event => {
            event.preventDefault();
            void run(async () => {
              applySetupWrite(await changeAcp({ action: 'add', id: id.trim(), display_name: name.trim(), ...parseAcpCommand(command) }));
              setId(''); setName(''); setCommand('');
              await refreshMesh();
            });
          }}>
            <label class="field"><span>{t('adapterId')}</span><input required maxLength={32} value={id} onInput={e => setId(e.currentTarget.value)}/></label>
            <label class="field"><span>{t('displayName')}</span><input required maxLength={100} value={name} onInput={e => setName(e.currentTarget.value)}/></label>
            <label class="field"><span>{t('commandArgs')}</span><input required placeholder="my-agent --acp" value={command} onInput={e => setCommand(e.currentTarget.value)}/></label>
            <button class="primary" type="submit" disabled={disabled}>{t('addAcp')}</button>
          </form>
          {state?.custom_acp?.map(item => <div class="peer-row row spread wrap" key={item.id}>
            <span>{item.display_name} <code>{item.id}</code></span>
            <button type="button" disabled={disabled} onClick={() => void run(async () => {
              applySetupWrite(await changeAcp({ action: 'remove', id: item.id }));
              await refreshMesh();
            })}>{t('remove')}</button>
          </div>)}
        </section>
      </div>
    </details>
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
