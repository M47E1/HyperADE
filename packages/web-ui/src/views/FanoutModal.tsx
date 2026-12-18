import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { ApiError, errorText } from '../api';
import { createWorktree, deleteWorktree } from '../commanderOpsApi';
import {
  eligibleHostNodes, makeRaceTaskId, summarizeFanoutResults,
  type FanoutTarget, type SplitPaneState,
} from '../handoffApi';
import { t } from '../i18n';
import { readWorkspaces, startTurn } from '../routeApi';
import { beginWrite, eventVersion, getState, saveReceipt, useStore } from '../state';
import { agentDisplay, type Workspace } from '../types';
import { Modal, Notice } from '../ui';

const hex = (bytes: number) =>
  Array.from(crypto.getRandomValues(new Uint8Array(bytes)), n => n.toString(16).padStart(2, '0')).join('');

interface ComboOption {
  key: string;
  nodeId: string;
  nodeName: string;
  adapterId: string;
  adapterLabel: string;
  label: string;
  online: boolean;
}

interface TargetOutcome {
  ok: boolean;
  text: string;
}

export default function FanoutModal({
  sourceNodeId, sourceWorkspaceId, sourceWorkspaceName, epoch, maxCols, close, onLaunched,
}: {
  sourceNodeId: string;
  sourceWorkspaceId: string;
  sourceWorkspaceName?: string;
  epoch: number;
  maxCols: 1 | 2 | 3;
  close: () => void;
  onLaunched: (panes: SplitPaneState[]) => void;
}) {
  const nodes = useStore(state => state.nodes);
  const selfId = useStore(state => state.mesh?.self?.id);
  const demo = useStore(state => state.demo);

  const options = useMemo<ComboOption[]>(() => {
    if (demo) return [];
    const rows: ComboOption[] = [];
    for (const node of eligibleHostNodes(nodes, selfId)) {
      for (const adapter of node.adapters) {
        const adapterLabel = agentDisplay(adapter.id, adapter.display_name);
        rows.push({
          key: JSON.stringify([node.id, adapter.id]),
          nodeId: node.id,
          nodeName: node.name,
          adapterId: adapter.id,
          adapterLabel,
          label: `${node.name} · ${adapterLabel}`,
          online: adapter.online !== false,
        });
      }
    }
    return rows;
  }, [nodes, selfId, demo]);

  const onlineCount = useMemo(() => options.filter(o => o.online).length, [options]);
  const [checked, setChecked] = useState<string[]>([]);
  const [wsCache, setWsCache] = useState<Record<string, Workspace[]>>({});
  const [wsLoading, setWsLoading] = useState<Record<string, boolean>>({});
  const [wsError, setWsError] = useState<Record<string, string>>({});
  const [wsChoice, setWsChoice] = useState<Record<string, string>>({});
  const [prompt, setPrompt] = useState('');
  const [launching, setLaunching] = useState(false);
  const [launchedCount, setLaunchedCount] = useState(0);
  const [outcomes, setOutcomes] = useState<Record<string, TargetOutcome>>({});
  const [summaryNote, setSummaryNote] = useState('');
  const [summaryError, setSummaryError] = useState(false);
  const inflight = useRef<Map<string, AbortController>>(new Map());

  useEffect(() => () => {
    for (const controller of inflight.current.values()) controller.abort();
    inflight.current.clear();
  }, []);

  // Load workspaces lazily when a target combination is checked.
  useEffect(() => {
    for (const key of checked) {
      if (wsCache[key] || inflight.current.has(key)) continue;
      const option = options.find(o => o.key === key);
      if (!option) continue;
      const abort = new AbortController();
      inflight.current.set(key, abort);
      setWsLoading(prev => ({ ...prev, [key]: true }));
      setWsError(prev => { const next = { ...prev }; delete next[key]; return next; });
      void readWorkspaces({ node: option.nodeId, adapter: option.adapterId }, abort.signal)
        .then(rows => {
          if (abort.signal.aborted) return;
          setWsCache(prev => ({ ...prev, [key]: rows }));
          const preferred =
            (option.nodeId === sourceNodeId && sourceWorkspaceId && rows.find(w => w.id === sourceWorkspaceId)) ||
            (sourceWorkspaceName && rows.find(w => w.name === sourceWorkspaceName)) ||
            rows[0];
          setWsChoice(prev => (prev[key] ? prev : { ...prev, [key]: preferred?.id ?? '' }));
        })
        .catch(err => {
          if (abort.signal.aborted) return;
          setWsError(prev => ({ ...prev, [key]: errorText(err) }));
        })
        .finally(() => {
          inflight.current.delete(key);
          if (!abort.signal.aborted) setWsLoading(prev => ({ ...prev, [key]: false }));
        });
    }
  }, [checked, options, wsCache, sourceNodeId, sourceWorkspaceId, sourceWorkspaceName]);

  function toggleOption(key: string) {
    if (launching || launchedCount > 0) return;
    setChecked(prev => {
      if (prev.includes(key)) return prev.filter(item => item !== key);
      if (prev.length >= 3) return prev;
      return [...prev, key];
    });
    setOutcomes(prev => {
      if (!(key in prev)) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
    setSummaryNote('');
    setSummaryError(false);
  }

  const locked = launching || launchedCount > 0;
  const selectedOptions = checked.map(key => options.find(o => o.key === key)).filter((o): o is ComboOption => Boolean(o));
  const readyWorkspaces = selectedOptions.every(o => Boolean(wsChoice[o.key]));
  const canLaunch = !demo && !locked && selectedOptions.length >= 2 && selectedOptions.length <= 3 &&
    Boolean(prompt.trim()) && readyWorkspaces;

  async function launch() {
    if (!canLaunch) return;
    const text = prompt.trim();
    const raceId = hex(4);
    const targets: FanoutTarget[] = selectedOptions.map(option => ({
      nodeId: option.nodeId,
      adapterId: option.adapterId,
      workspaceId: wsChoice[option.key],
      label: option.label,
    }));
    setLaunching(true);
    setOutcomes({});
    setSummaryNote('');
    setSummaryError(false);
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const settled = await Promise.allSettled(targets.map(async (target, index): Promise<SplitPaneState> => {
        const taskId = makeRaceTaskId(raceId, index);
        const agent = { node: target.nodeId, adapter: target.adapterId };
        const tree = await createWorktree(agent, target.workspaceId, taskId, false);
        const requestId = hex(16);
        const readAt = eventVersion();
        try {
          const receipt = await startTurn(agent, {
            prompt: text,
            workspace_id: tree.workspace_id,
            request_id: requestId,
          });
          if (!receipt?.thread_id) throw new Error(t('retryId'));
          const threadId = saveReceipt(agent, receipt, text, requestId, readAt);
          return {
            paneId: taskId,
            nodeId: target.nodeId,
            adapterId: target.adapterId,
            threadId,
            workspaceId: tree.workspace_id,
            raceMeta: {
              raceId,
              taskId,
              parentWorkspaceId: target.workspaceId,
              branch: tree.branch,
              label: target.label,
            },
          };
        } catch (err) {
          // Only reclaim an empty worktree on a definite 4xx rejection; never force-delete.
          if (err instanceof ApiError && err.status >= 400 && err.status < 500) {
            await deleteWorktree(agent, target.workspaceId, taskId, false, true).catch(() => {});
          }
          throw err;
        }
      }));
      if (getState().epoch !== epoch) return;
      const summary = summarizeFanoutResults(settled, targets, errorText);
      const nextOutcomes: Record<string, TargetOutcome> = {};
      for (let i = 0; i < settled.length; i++) {
        const entry = settled[i];
        const key = selectedOptions[i].key;
        nextOutcomes[key] = entry.status === 'fulfilled'
          ? { ok: true, text: t('fanoutStarted', { branch: entry.value.raceMeta?.branch ?? '' }) }
          : { ok: false, text: t('fanoutFailed', { error: errorText(entry.reason) }) };
      }
      setOutcomes(nextOutcomes);
      if (summary.succeeded.length > 0 && !summary.partial) {
        onLaunched(summary.succeeded);
        close();
      } else if (summary.succeeded.length > 0) {
        setLaunchedCount(summary.succeeded.length);
        setSummaryNote(t('fanoutPartialSummary', { ok: summary.succeeded.length, total: targets.length }));
        setSummaryError(false);
        onLaunched(summary.succeeded);
      } else {
        setSummaryNote(t('fanoutAllFailed'));
        setSummaryError(true);
      }
    } catch (err) {
      setSummaryNote(errorText(err));
      setSummaryError(true);
    } finally {
      end?.();
      setLaunching(false);
    }
  }

  return <Modal title={t('fanoutTitle')} close={close} busy={launching}>
    <form class="stack cmd-fanout-form" onSubmit={event => { event.preventDefault(); void launch(); }}>
      {demo && <Notice error>{t('handoffErrForbidden')}</Notice>}
      {!demo && onlineCount < 2 && <Notice>{t('fanoutNoTargets')}</Notice>}
      {!demo && onlineCount >= 2 && <>
        <div class="cmd-warn-banner" role="status">
          <strong>{t('fanoutQuotaWarn', { count: Math.max(checked.length, 2) })}</strong>
        </div>
        <div class="stack cmd-fanout-list" role="group" aria-label={t('fanoutTargets')}>
          <span class="muted">{t('fanoutPickCount', { count: checked.length })}</span>
          {options.map(option => {
            const isChecked = checked.includes(option.key);
            const disabled = locked || !option.online || (!isChecked && checked.length >= 3);
            const rows = wsCache[option.key] ?? [];
            const outcome = outcomes[option.key];
            return <div key={option.key} class={'cmd-fanout-item' + (isChecked ? ' is-selected' : '')}>
              <label class="row spread">
                <span class="row">
                  <input type="checkbox" checked={isChecked} disabled={disabled} onChange={() => toggleOption(option.key)}/>
                  <strong>{option.nodeName}</strong>
                  <span class="badge">{option.adapterLabel}</span>
                </span>
                {!option.online && <span class="badge">{t('offline')}</span>}
              </label>
              {isChecked && <div class="cmd-fanout-ws">
                <select aria-label={t('fanoutWorkspace', { label: option.label })} value={wsChoice[option.key] ?? ''}
                  disabled={locked || wsLoading[option.key] || !rows.length}
                  onChange={e => setWsChoice(prev => ({ ...prev, [option.key]: e.currentTarget.value }))}>
                  {wsLoading[option.key] && <option value="">{t('handoffLoadingWorkspaces')}</option>}
                  {!wsLoading[option.key] && !rows.length && <option value="">{t('handoffNoWorkspaces')}</option>}
                  {rows.map(ws => <option key={ws.id} value={ws.id}>{ws.name}</option>)}
                </select>
                {wsError[option.key] && <small class="cmd-fanout-err" role="alert">{wsError[option.key]}</small>}
              </div>}
              {outcome && <small class={outcome.ok ? 'cmd-fanout-ok' : 'cmd-fanout-err'} role={outcome.ok ? 'status' : 'alert'}>
                {outcome.text}
              </small>}
            </div>;
          })}
        </div>
        {checked.length > maxCols && <Notice>{t('fanoutViewportHint', { cols: maxCols })}</Notice>}
        <label class="field">
          <span>{t('fanoutPrompt')}</span>
          <textarea rows={3} required value={prompt} disabled={locked} placeholder={t('fanoutPromptPlaceholder')}
            onInput={e => setPrompt(e.currentTarget.value)}/>
        </label>
      </>}
      {summaryNote && <Notice error={summaryError}>{summaryNote}</Notice>}
      <div class="row wrap spread">
        <button type="button" disabled={launching} onClick={close}>
          {launchedCount > 0 ? t('fanoutOpenDone') : t('cancel')}
        </button>
        {launchedCount === 0 && <button type="submit" class="primary" disabled={!canLaunch}>
          {launching ? t('fanoutLaunching') : t('fanoutLaunch', { count: Math.max(checked.length, 2) })}
        </button>}
      </div>
    </form>
  </Modal>;
}
