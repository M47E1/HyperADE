import { useEffect, useRef, useState } from 'preact/hooks';
import { errorText } from '../api';
import { language, t } from '../i18n';
import {
  AUTOMATION_MIN_TIMEOUT_S, createAutomation, deleteAutomation, listAutomations, listRuns, parseTarget, updateAutomation, webhookPath,
  type Automation, type AutomationInput, type AutomationRun,
} from '../roomApi';
import { beginWrite, getState, useStore } from '../state';
import { Modal, Notice } from '../ui';
import './room.css';

function timestamp(seconds: number | null) {
  return seconds == null ? t('roomNA') : new Date(seconds * 1000).toLocaleString(language);
}

function Receiver({ id, mode }: { id?: string; mode: Automation['webhook_mode'] }) {
  return <div class="room-receiver stack">
    {id ? <label class="field"><span>{t('autoEndpoint')}</span>
      <input readOnly value={webhookPath(id)} onFocus={e => e.currentTarget.select()}/>
    </label> : <small>{t('autoEndpointAfter')}</small>}
    <small>{t(mode === 'github' ? 'autoHeadersGithub' : 'autoHeadersV2')}</small>
  </div>;
}

function History({ id, revision }: { id: string; revision: number }) {
  const [open, setOpen] = useState(false);
  const [runs, setRuns] = useState<AutomationRun[]>();
  const [error, setError] = useState('');
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    const { signal } = controller;
    setError('');
    void listRuns(id, signal).then(result => {
      if (!signal.aborted) setRuns(result.runs);
    }).catch(err => { if (!signal.aborted) setError(errorText(err)); });
    return () => controller.abort();
  }, [id, open, revision]);
  return <details class="room-fold" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>{t('autoRuns')}</summary>
    {open && <div class="stack">
      {error && <Notice error>{error}</Notice>}
      {!error && !runs?.length && <p class="muted">{t(runs ? 'autoNoRuns' : 'readingData')}</p>}
      {runs?.map(run => <article key={run.run_id} class="room-tile stack">
        <div class="row wrap">
          <span class="room-badge" data-state={run.status}>{t(`autoRun_${run.status}`)}</span>
          <code>{run.run_id}</code>
          <small>{timestamp(run.started_at)} → {timestamp(run.finished_at)}</small>
        </div>
        {run.worktree_task_id && <code>{run.worktree_task_id}</code>}
        {run.summary && <p class="room-copy">{run.summary}</p>}
      </article>)}
    </div>}
  </details>;
}

const limits = [
  ['cooldown_s', 0], ['max_concurrent', 1], ['max_runs_per_hour', 1], ['timeout_s', AUTOMATION_MIN_TIMEOUT_S],
] as const;

function RuleEditor({ rule, disabled, error, save, close }: {
  rule?: Automation; disabled: boolean; error: string; save: (input: AutomationInput) => Promise<boolean>; close: () => void;
}) {
  const [name, setName] = useState(rule?.name ?? '');
  const [enabled, setEnabled] = useState(rule?.enabled ?? false);
  const [trigger, setTrigger] = useState(rule?.trigger_kind ?? 'interval');
  const [interval, setIntervalValue] = useState(String(rule?.interval_s ?? 300));
  const [mode, setMode] = useState(rule?.webhook_mode ?? 'custom_v2');
  const [tunnel, setTunnel] = useState(rule?.allow_tunnel ?? false);
  const [kind, setKind] = useState(rule?.target_kind ?? 'thread');
  const [targets, setTargets] = useState(() => ({
    thread: rule?.target_kind === 'thread' ? JSON.stringify(rule.target, null, 2) : '',
    room: rule?.target_kind === 'room' ? JSON.stringify(rule.target, null, 2) : '',
  }));
  const [prompt, setPrompt] = useState(rule?.prompt_template ?? '');
  const [values, setValues] = useState({
    cooldown_s: String(rule?.cooldown_s ?? 60), max_concurrent: String(rule?.max_concurrent ?? 1),
    max_runs_per_hour: String(rule?.max_runs_per_hour ?? 12), timeout_s: String(rule?.timeout_s ?? 600),
  });
  const secret = useRef<HTMLInputElement>(null);
  const [clear, setClear] = useState(false);
  const webhook = trigger === 'webhook';
  const targetText = targets[kind];
  const target = parseTarget(targetText);
  const invalidMemory = target && 'inject_memory' in target &&
    (kind !== 'thread' || typeof target.inject_memory !== 'boolean');
  const timeout = Number(values.timeout_s);
  const validTimeout = Number.isSafeInteger(timeout) && timeout >= AUTOMATION_MIN_TIMEOUT_S;
  const canSave = !disabled && !!target && !invalidMemory && !!name.trim() && !!prompt.trim() && validTimeout;
  return <Modal title={t(rule ? 'autoEdit' : 'autoCreate')} busy={disabled} close={close}>
    <form class="room-ui" onSubmit={async e => {
      e.preventDefault();
      if (!canSave || !target) return;
      const field = secret.current;
      const saved = await save({
        name: name.trim(), enabled, trigger_kind: trigger,
        interval_s: webhook ? null : Number(interval), webhook_mode: webhook ? mode : null,
        allow_tunnel: webhook && tunnel, target_kind: kind, target, prompt_template: prompt,
        cooldown_s: Number(values.cooldown_s), max_concurrent: Number(values.max_concurrent),
        max_runs_per_hour: Number(values.max_runs_per_hour), timeout_s: timeout,
        secret: clear ? null : field?.value,
      });
      if (saved && field) field.value = '';
    }}>
      <fieldset disabled={disabled} class="room-form stack">
        <label class="field"><span>{t('autoName')}</span>
          <input required value={name} onInput={e => setName(e.currentTarget.value)}/>
        </label>
        <label class="row"><input type="checkbox" checked={enabled}
          onChange={e => setEnabled(e.currentTarget.checked)}/>{t('autoEnabled')}</label>
        <div class="room-fields">
          <label class="field"><span>{t('autoTrigger')}</span>
            <select value={trigger} onChange={e => setTrigger(e.currentTarget.value as Automation['trigger_kind'])}>
              <option value="interval">{t('autoTrigger_interval')}</option>
              <option value="webhook">{t('autoTrigger_webhook')}</option>
            </select>
          </label>
          {webhook ? <label class="field"><span>{t('autoMode')}</span>
            <select value={mode} onChange={e => setMode(e.currentTarget.value as typeof mode)}>
              <option value="custom_v2">{t('autoMode_custom_v2')}</option>
              <option value="github">{t('autoMode_github')}</option>
            </select>
          </label> : <label class="field"><span>{t('autoInterval')}</span>
            <input type="number" required min={60} step={1} value={interval} onInput={e => setIntervalValue(e.currentTarget.value)}/>
          </label>}
        </div>
        {webhook && <>
          <Receiver id={rule?.id} mode={mode}/>
          <label class="row"><input type="checkbox" checked={tunnel}
            onChange={e => setTunnel(e.currentTarget.checked)}/>{t('autoTunnel')}</label>
          {tunnel && <p class="room-banner" role="alert">{t('autoTunnelRisk')}</p>}
        </>}
        <label class="field"><span>{t('autoTargetKind')}</span>
          <select value={kind} onChange={e => setKind(e.currentTarget.value as Automation['target_kind'])}>
            <option value="thread">{t('autoTarget_thread')}</option>
            <option value="room">{t('autoTarget_room')}</option>
          </select>
        </label>
        <label class="field"><span>{t('autoTarget')}</span>
          <textarea required spellcheck={false} rows={3} value={targetText} placeholder={t(`autoExample_${kind}`)}
            onInput={e => setTargets({ ...targets, [kind]: e.currentTarget.value })}/>
        </label>
        {targetText && !target && <Notice error>{t('autoInvalidTarget')}</Notice>}
        {invalidMemory && <Notice error>{t('autoMemoryInvalid')}</Notice>}
        {kind === 'thread' && <div class="room-tile stack">
          <label class="row">
            <input type="checkbox" role="switch" checked={target?.inject_memory === true} disabled={!target} onChange={e => {
              if (!target) return;
              const thread = JSON.stringify({ ...target, inject_memory: e.currentTarget.checked }, null, 2);
              setTargets({ ...targets, thread });
            }}/>{t('autoMemory')}
          </label>
          <small>{t('autoMemoryHint')}</small>
          <small class="muted">{t('autoMemoryExample')}</small>
        </div>}
        <label class="field"><span>{t('autoPrompt')}</span>
          <textarea rows={3} required value={prompt} onInput={e => setPrompt(e.currentTarget.value)}/>
        </label>
        <div class="room-fields">
          {limits.map(([key, min]) => <label key={key} class="field"><span>{t(`autoLimit_${key}`)}</span>
            <input type="number" required min={min} step={1} value={values[key]} aria-invalid={key === 'timeout_s' && !validTimeout}
              onInput={e => setValues({ ...values, [key]: e.currentTarget.value })}/>
          </label>)}
        </div>
        {!validTimeout && <Notice error>{t('autoLimit_timeout_s')} ≥ {AUTOMATION_MIN_TIMEOUT_S}</Notice>}
        <label class="field"><span>{t('autoSecret')}</span>
          <input ref={secret} type="password" autoComplete="new-password" disabled={clear}
            placeholder={rule ? t('autoKeep') : undefined}/>
        </label>
        {rule?.secret.configured && <label class="row">
          <input type="checkbox" checked={clear} onChange={e => setClear(e.currentTarget.checked)}/>{t('autoClear')}
        </label>}
        {error && <Notice error>{error}</Notice>}
        <div class="row wrap">
          <button class="primary" type="submit" disabled={!canSave}>{t('autoSave')}{disabled && '…'}</button>
          <button type="button" onClick={close}>{t('cancel')}</button>
        </div>
      </fieldset>
    </form>
  </Modal>;
}

export default function AutomationsView() {
  const demo = useStore(s => s.demo);
  const ready = useStore(s => !!s.mesh && !s.switching);
  const local = useStore(s => s.mesh?.can_check_update === true);
  const epoch = useStore(s => s.epoch);
  const recovery = useStore(s => s.recovery);
  const [rules, setRules] = useState<Automation[]>();
  const [editor, setEditor] = useState<Automation | 'new'>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [notice, setNotice] = useState('');
  const [revision, setRevision] = useState(0);
  const available = !demo && ready && local;
  const disabled = !available || busy || refreshing;

  useEffect(() => {
    setRules(undefined); setEditor(undefined); setError(''); setNotice(''); setRefreshing(false);
  }, [epoch, available]);

  useEffect(() => {
    if (!available || busy || editor) return;
    const controller = new AbortController();
    const { signal } = controller;
    void listAutomations(signal).then(result => {
      if (signal.aborted) return;
      setRules(result.automations);
      if (refreshing) setNotice(t('roomRefresh') + ' · ' + t('autoRun_ok'));
    }).catch(err => { if (!signal.aborted) setError(errorText(err)); })
      .finally(() => { if (!signal.aborted) setRefreshing(false); });
    return () => controller.abort();
  }, [available, busy, editor, revision, recovery, epoch]);

  async function write(
    operation: () => Promise<{ automation: Automation } | { removed: string }>,
    action: 'autoSave' | 'autoEnabled' | 'autoDisabled' | 'roomDelete' = 'autoSave',
  ) {
    const live = () => {
      const state = getState();
      return state.epoch === epoch && !state.switching && !state.demo && state.mesh?.can_check_update === true;
    };
    if (disabled || !live()) return false;
    let end;
    setBusy(true); setError(''); setNotice(t(action) + '…');
    try {
      end = beginWrite(epoch);
      const result = await operation();
      if (!live()) return false;
      setRules(rows => {
        if ('removed' in result) return rows?.filter(row => row.id !== result.removed);
        const saved = result.automation;
        return rows?.some(row => row.id === saved.id)
          ? rows.map(row => row.id === saved.id ? saved : row)
          : [saved, ...rows ?? []];
      });
      setEditor(undefined);
      setNotice(t(action) + ' · ' + t('autoRun_ok'));
      setRevision(n => n + 1);
      return true;
    } catch (err) {
      setNotice('');
      if (live()) setError(errorText(err));
      return false;
    } finally { end?.(); setBusy(false); }
  }

  return <section class="room-ui stack" aria-label={t('automations')}>
    <header class="panel row spread wrap">
      <h1>{t('automations')}</h1>
      <div class="row wrap">
        <button type="button" disabled={disabled || !!editor} aria-busy={refreshing} onClick={() => {
          setNotice(''); setError(''); setRefreshing(true); setRevision(n => n + 1);
        }}>{t('roomRefresh')}</button>
        <button class="primary" disabled={disabled} onClick={() => { setError(''); setNotice(''); setEditor('new'); }}>{t('autoCreate')}</button>
      </div>
    </header>
    {demo ? <Notice>{t('roomDemo')}</Notice> : !local ? <Notice>{t(ready ? 'autoLocalOnly' : 'readingData')}</Notice> : <>
      {error && !editor && <Notice error>{error}</Notice>}
      {!editor && (notice || refreshing) && <small role="status">{refreshing ? t('readingData') : notice}</small>}
      {!error && !rules?.length && <Notice>{t(rules ? 'autoEmpty' : 'readingData')}</Notice>}
      {rules?.map(rule => <article key={rule.id} class="panel stack">
        <div class="row wrap spread">
          <div class="row wrap">
            <h2>{rule.name}</h2>
            <span class="room-badge">{t(`autoTrigger_${rule.trigger_kind}`)}</span>
            <span class="room-badge">{t(`autoTarget_${rule.target_kind}`)}</span>
            {rule.target_kind === 'thread' && rule.target?.inject_memory === true &&
              <span class="room-badge">{t('autoMemoryBadge')}</span>}
            <span class="room-badge" data-state={rule.secret.configured ? 'ok' : undefined}>
              {t(rule.secret.configured ? 'autoConfigured' : 'autoUnset')}
            </span>
          </div>
          <div class="row wrap">
            <label class="row"><input type="checkbox" role="switch" aria-label={t('autoToggle', { name: rule.name })}
              checked={rule.enabled} disabled={disabled} onChange={e => {
                const enabled = e.currentTarget.checked;
                e.currentTarget.checked = rule.enabled;
                void write(() => updateAutomation(rule.id, { enabled }), enabled ? 'autoEnabled' : 'autoDisabled');
              }}/>{t(rule.enabled ? 'autoEnabled' : 'autoDisabled')}</label>
            <button disabled={disabled} onClick={() => { setError(''); setNotice(''); setEditor(rule); }}>{t('autoEdit')}</button>
            <button class="room-danger" disabled={disabled} onClick={() => {
              if (window.confirm(t('autoDeleteConfirm', { name: rule.name }))) {
                void write(async () => { await deleteAutomation(rule.id); return { removed: rule.id }; }, 'roomDelete');
              }
            }}>{t('roomDelete')}</button>
          </div>
        </div>
        <div class="row wrap muted">
          <span>{rule.trigger_kind === 'interval' ? t('autoEvery', { seconds: rule.interval_s ?? t('roomNA') })
            : rule.webhook_mode && t(`autoMode_${rule.webhook_mode}`)}</span>
          <span>{t('autoLast', { time: timestamp(rule.last_triggered_at) })}</span>
        </div>
        {rule.trigger_kind === 'webhook' && <Receiver id={rule.id} mode={rule.webhook_mode}/>}
        {rule.allow_tunnel && <p class="room-banner">{t('autoTunnelRisk')}</p>}
        <History id={rule.id} revision={revision + recovery}/>
      </article>)}
      {editor && <RuleEditor rule={editor === 'new' ? undefined : editor} disabled={disabled} error={error}
        close={() => { setEditor(undefined); setError(''); }}
        save={data => write(() => editor === 'new' ? createAutomation(data) : updateAutomation(editor.id, data))}/>}
    </>}
  </section>;
}
