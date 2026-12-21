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
import { agentDisplay, probeLabel, type MeshAdapter, type ProbeStatus, type Workspace } from '../types';
import { Modal, Notice } from '../ui';

const hex = (bytes: number) =>
  Array.from(crypto.getRandomValues(new Uint8Array(bytes)), n => n.toString(16).padStart(2, '0')).join('');

const isReady = (adapter: MeshAdapter) => adapter.online !== false &&
  !['needs_login', 'error', 'not_installed'].includes(adapter.probe_status ?? '');

interface ComboOption {
  key: string;
  nodeId: string;
  nodeName: string;
  adapterId: string;
  adapterLabel: string;
  label: string;
  online: boolean;
  ready: boolean;
  probeStatus?: ProbeStatus;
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
      const nodeName = node.id !== selfId && node.transport !== 'loopback' && node.name.trim().toLowerCase() === 'local node'
        ? node.name + ' · ' + (node.tailscale_ip || node.id) : node.name;
      for (const adapter of node.adapters) {
        const adapterLabel = agentDisplay(adapter.id, adapter.display_name);
        rows.push({
          key: JSON.stringify([node.id, adapter.id]),
          nodeId: node.id,
          nodeName,
          adapterId: adapter.id,
          adapterLabel,
          label: `${nodeName} · ${adapterLabel}`,
          online: adapter.online !== false,
          probeStatus: adapter.probe_status,
          ready: isReady(adapter),
        });
      }
    }
    return rows;
  }, [nodes, selfId, demo]);

  const readyCount = options.filter(o => o.ready).length;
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
  const inFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const epochRef = useRef(epoch);
  epochRef.current = epoch;
  const onLaunchedRef = useRef(onLaunched);
  onLaunchedRef.current = onLaunched;
  const closeRef = useRef(close);
  closeRef.current = close;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      for (const controller of inflight.current.values()) controller.abort();
      inflight.current.clear();
    };
  }, []);

  const locked = launching || launchedCount > 0;

  // Drop checked keys whose host/adapter vanished from the eligible list while idle.
  useEffect(() => {
    if (locked) return;
    setChecked(prev => {
      const next = prev.filter(key => options.some(o => o.key === key));
      return next.length === prev.length ? prev : next;
    });
  }, [options, locked]);

  // Load workspaces lazily when a target combination is checked.
  useEffect(() => {
    for (const key of checked) {
      if (wsCache[key] || inflight.current.has(key)) continue;
      const option = options.find(o => o.key === key);
      if (!option?.ready) continue;
      const abort = new AbortController();
      inflight.current.set(key, abort);
      setWsLoading(prev => ({ ...prev, [key]: true }));
      setWsError(prev => { const next = { ...prev }; delete next[key]; return next; });
      void readWorkspaces({ node: option.nodeId, adapter: option.adapterId }, abort.signal)
        .then(rows => {
          if (abort.signal.aborted || !mountedRef.current || epochRef.current !== epoch) return;
          setWsCache(prev => ({ ...prev, [key]: rows }));
          const preferred =
            (option.nodeId === sourceNodeId && sourceWorkspaceId && rows.find(w => w.id === sourceWorkspaceId)) ||
            (sourceWorkspaceName && rows.find(w => w.name === sourceWorkspaceName)) ||
            rows[0];
          setWsChoice(prev => (prev[key] && rows.some(w => w.id === prev[key]) ? prev : { ...prev, [key]: preferred?.id ?? '' }));
        })
        .catch(err => {
          if (abort.signal.aborted || !mountedRef.current || epochRef.current !== epoch) return;
          setWsError(prev => ({ ...prev, [key]: errorText(err) }));
        })
        .finally(() => {
          inflight.current.delete(key);
          if (!abort.signal.aborted && mountedRef.current) setWsLoading(prev => ({ ...prev, [key]: false }));
        });
    }
  }, [checked, options, wsCache, epoch, sourceNodeId, sourceWorkspaceId, sourceWorkspaceName]);

  function toggleOption(key: string) {
    if (launching || launchedCount > 0) return;
    setChecked(prev => {
      if (prev.includes(key)) return prev.filter(item => item !== key);
      const option = options.find(o => o.key === key);
      if (!option?.ready || prev.length >= 3) return prev;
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

  const selectedOptions = checked.map(key => options.find(o => o.key === key)).filter((o): o is ComboOption => Boolean(o));
  const selectedOffline = selectedOptions.length !== checked.length || selectedOptions.some(o => !o.ready);
  const readyWorkspaces = selectedOptions.every(o =>
    !wsLoading[o.key] && Boolean(wsChoice[o.key]) && (wsCache[o.key] ?? []).some(w => w.id === wsChoice[o.key]));
  const canLaunch = !demo && !locked && readyCount >= 2 && checked.length >= 2 && checked.length <= 3 &&
    !selectedOffline && Boolean(prompt.trim()) && readyWorkspaces;

  async function launch() {
    if (inFlightRef.current || !canLaunch) return;
    const reqEpoch = epoch;
    const isActive = () => mountedRef.current && epochRef.current === reqEpoch && getState().epoch === reqEpoch;
    const latest = getState();
    if (latest.demo || !isActive()) return;
    const latestHosts = eligibleHostNodes(latest.nodes, latest.mesh?.self?.id);
    const allOnline = selectedOptions.every(option => {
      const host = latestHosts.find(h => h.id === option.nodeId);
      const adapter = host?.adapters.find(a => a.id === option.adapterId);
      return adapter && isReady(adapter);
    });
    if (!allOnline) {
      if (mountedRef.current) {
        setSummaryNote(t('fanoutOfflineSelected'));
        setSummaryError(true);
      }
      return;
    }
    const text = prompt.trim();
    const raceId = hex(4);
    const selectedKeys = selectedOptions.map(option => option.key);
    const targets: FanoutTarget[] = selectedOptions.map(option => ({
      nodeId: option.nodeId,
      adapterId: option.adapterId,
      workspaceId: wsChoice[option.key],
      label: option.label,
    }));
    inFlightRef.current = true;
    setLaunching(true);
    setOutcomes({});
    setSummaryNote('');
    setSummaryError(false);
    let end: (() => void) | undefined;
    try {
      end = beginWrite(reqEpoch);
      const settled = await Promise.allSettled(targets.map(async (target, index): Promise<SplitPaneState | null> => {
        const taskId = makeRaceTaskId(raceId, index);
        const agent = { node: target.nodeId, adapter: target.adapterId };
        const tree = await createWorktree(agent, target.workspaceId, taskId, false);
        if (!isActive()) return null;
        const requestId = hex(16);
        const readAt = eventVersion();
        try {
          const receipt = await startTurn(agent, {
            prompt: text,
            workspace_id: tree.workspace_id,
            request_id: requestId,
          });
          if (!receipt?.thread_id) throw new Error(t('retryId'));
          if (!isActive()) return null;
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
              workspaceId: tree.workspace_id,
              branch: tree.branch,
              label: target.label,
            },
          };
        } catch (err) {
          // Only reclaim an empty worktree on a definite 4xx rejection while still active; never force-delete.
          if (isActive() && err instanceof ApiError && err.status >= 400 && err.status < 500) {
            await deleteWorktree(agent, target.workspaceId, taskId, false, true).catch(() => {});
          }
          throw err;
        }
      }));
      if (!isActive()) return;
      const summary = summarizeFanoutResults(settled, targets, errorText);
      const succeeded = summary.succeeded.filter((item): item is SplitPaneState => item !== null);
      const nextOutcomes: Record<string, TargetOutcome> = {};
      for (let i = 0; i < settled.length; i++) {
        const entry = settled[i];
        const key = selectedKeys[i];
        if (entry.status === 'fulfilled' && entry.value) {
          nextOutcomes[key] = { ok: true, text: t('fanoutStarted', { branch: entry.value.raceMeta?.branch ?? '' }) };
        } else if (entry.status === 'rejected') {
          nextOutcomes[key] = { ok: false, text: t('fanoutFailed', { error: errorText(entry.reason) }) };
        }
      }
      setOutcomes(nextOutcomes);
      if (succeeded.length > 0 && summary.failed.length === 0) {
        onLaunchedRef.current(succeeded);
        closeRef.current();
      } else if (succeeded.length > 0) {
        setLaunchedCount(succeeded.length);
        setSummaryNote(t('fanoutPartialSummary', { ok: succeeded.length, total: targets.length }));
        setSummaryError(false);
        onLaunchedRef.current(succeeded);
      } else if (summary.failed.length > 0) {
        setSummaryNote(t('fanoutAllFailed'));
        setSummaryError(true);
      }
    } catch (err) {
      if (isActive()) {
        setSummaryNote(errorText(err));
        setSummaryError(true);
      }
    } finally {
      end?.();
      inFlightRef.current = false;
      if (mountedRef.current) setLaunching(false);
    }
  }

  return <Modal title={t('fanoutTitle')} close={close} busy={launching}>
    <form class="stack cmd-fanout-form" onSubmit={event => { event.preventDefault(); void launch(); }}>
      {demo && <Notice error>{t('handoffErrForbidden')}</Notice>}
      {!demo && readyCount < 2 && <Notice>{t('fanoutNoTargets')}</Notice>}
      {!demo && options.length > 0 && <>
        <div class="cmd-warn-banner" role="status">
          <strong>{t('fanoutQuotaWarn', { count: Math.max(checked.length, 2) })}</strong>
        </div>
        <div class="stack cmd-fanout-list" role="group" aria-label={t('fanoutTargets')}>
          <span class="muted">{t('fanoutPickCount', { count: checked.length })}</span>
          {options.map(option => {
            const isChecked = checked.includes(option.key);
            const disabled = locked || (!isChecked && (!option.ready || checked.length >= 3));
            const rows = wsCache[option.key] ?? [];
            const outcome = outcomes[option.key];
            return <div key={option.key} class={'cmd-fanout-item' + (isChecked ? ' is-selected' : '')}>
              <label class="row spread">
                <span class="row">
                  <input type="checkbox" checked={isChecked} disabled={disabled} onChange={() => toggleOption(option.key)}/>
                  <strong>{option.nodeName}</strong>
                  <span class="badge">{option.adapterLabel}</span>
                </span>
                {!option.online ? <span class="badge">{t('offline')}</span> :
                  option.probeStatus && option.probeStatus !== 'ready' && <span class="badge">{t(probeLabel[option.probeStatus])}</span>}
              </label>
              {isChecked && <div class="cmd-fanout-ws">
                <select aria-label={t('fanoutWorkspace', { label: option.label })} value={wsChoice[option.key] ?? ''}
                  disabled={locked || wsLoading[option.key] || !rows.length}
                  onChange={e => setWsChoice(prev => ({ ...prev, [option.key]: e.currentTarget.value }))}>
                  {wsLoading[option.key] && <option value="">{t('handoffLoadingWorkspaces')}</option>}
                  {!wsLoading[option.key] && !rows.length && <option value="">{t('handoffNoWorkspaces')}</option>}
                  {rows.map(ws => <option key={ws.id} value={ws.id}>{ws.name}{
                    rows.some(w => w !== ws && w.name.toLowerCase() === ws.name.toLowerCase()) && ' · ' + (ws.path || ws.id)
                  }</option>)}
                </select>
                {wsError[option.key] && <small class="cmd-fanout-err" role="alert">{wsError[option.key]}</small>}
              </div>}
              {outcome && <small class={outcome.ok ? 'cmd-fanout-ok' : 'cmd-fanout-err'} role={outcome.ok ? 'status' : 'alert'}>
                {outcome.text}
              </small>}
            </div>;
          })}
        </div>
        {selectedOffline && <Notice error>{t('fanoutOfflineSelected')}</Notice>}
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
