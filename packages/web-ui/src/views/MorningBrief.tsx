import { useEffect, useRef, useState } from 'preact/hooks';
import { ApiError, apiFetch, errorText } from '../api';
import { enqueue, isRemoteDrop } from '../drop';
import { stageExtensionPrompt } from '../extensionsApi';
import { ic, Send, Sparkles } from '../icons';
import { t, type Key } from '../i18n';
import { availableLocalAgents } from '../onboarding';
import { clipTooLarge, sendClip } from '../routeApi';
import { getState, nodeIsOnline, selectCommander, setInboxPending, useStore, type KnownNode } from '../state';
import { agentDisplay, isAdapterId, type MeshState } from '../types';
import { Notice } from '../uiCore';
import { riskBadgeClass, useDecisionInbox, type DecisionAction, type DecisionItem } from './DecisionInbox';
import './morningBrief.css';

const PaperclipIcon = ic('m21.4 11.1-9.2 9.2a6 6 0 0 1-8.5-8.5l9.2-9.2a4 4 0 0 1 5.6 5.6l-9.2 9.2a2 2 0 0 1-2.8-2.8l8.5-8.5');
const DEFAULT_AGENT_KEY = 'hyperade-default-agent';

export interface AutomationBriefDigest {
  excerpt?: string;
  target_adapter?: string;
  node_id?: string;
  thread_id?: string;
  fallback_from?: string;
  error_code?: string;
}

export interface AutomationBriefRun {
  run_id: string;
  auto_id: string;
  auto_name: string;
  status: 'running' | 'ok' | 'failed' | 'timeout';
  started_at: number;
  finished_at: number | null;
  summary: string | null;
  target_kind: 'thread' | 'room';
  target?: Record<string, unknown>;
  digest?: AutomationBriefDigest | null;
}

export interface AutomationBriefResponse {
  rules_count: number;
  hours: number;
  runs: AutomationBriefRun[];
}

export interface MorningBriefProps {
  localSetup: boolean;
  demo: boolean;
}

type InboxHookResult = ReturnType<typeof useDecisionInbox>;
type DecisionCardVNodeProps = {
  busy?: boolean;
  note?: string;
  onSubmit?: (decision: DecisionAction, explicitAnswer?: string | Record<string, unknown>) => void;
};

const RISK_LABEL_KEYS: Record<string, Key> = {
  low: 'inboxRiskLow',
  normal: 'inboxRiskNormal',
  medium: 'inboxRiskMedium',
  high: 'inboxRiskHigh',
  critical: 'inboxRiskCritical',
};

function readTargetField(target: Record<string, unknown> | undefined, ...keys: string[]): string {
  if (!target || typeof target !== 'object') return '';
  for (const key of keys) {
    const val = target[key];
    if (typeof val === 'string' && val.trim()) return val.trim();
  }
  return '';
}

function runPriority(status: AutomationBriefRun['status']): number {
  if (status === 'failed' || status === 'timeout') return 0;
  if (status === 'running') return 1;
  return 2;
}

export function sortBriefRuns(runs: readonly AutomationBriefRun[]): AutomationBriefRun[] {
  return [...runs].sort((a, b) => {
    const diff = runPriority(a.status) - runPriority(b.status);
    if (diff !== 0) return diff;
    const timeA = a.finished_at ?? a.started_at ?? 0;
    const timeB = b.finished_at ?? b.started_at ?? 0;
    return timeB - timeA;
  });
}

export function formatBriefTime(ts: number | null | undefined): string {
  if (typeof ts !== 'number' || !Number.isFinite(ts) || ts <= 0) return '--:--';
  const ms = ts > 1e12 ? ts : ts * 1000;
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return '--:--';
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
}

export function pickHealthyPrimaryTarget(
  nodes: readonly KnownNode[],
  mesh?: MeshState,
  excludeAdapter?: string,
): { node: string; adapter: string } | null {
  const localNode =
    nodes.find(n => n.id === mesh?.self?.id)
    ?? nodes.find(n => n.transport === 'loopback')
    ?? nodes.find(n => nodeIsOnline(n))
    ?? nodes[0];
  const candidates: KnownNode[] = [];
  if (localNode) candidates.push(localNode);
  for (const node of nodes) {
    if (node !== localNode && nodeIsOnline(node)) candidates.push(node);
  }
  let preferred = '';
  try {
    preferred = (typeof localStorage !== 'undefined' ? localStorage.getItem(DEFAULT_AGENT_KEY) : '')?.trim() ?? '';
  } catch { /* ignore storage errors */ }

  const pickFromNode = (node: KnownNode, skip?: string) => {
    const available = availableLocalAgents(node);
    const pool = available.length ? available : node.adapters;
    const healthy = pool.filter(a => a.online !== false && a.probe_status !== 'error' && a.probe_status !== 'not_installed');
    const filtered = skip ? healthy.filter(a => a.id !== skip) : healthy;
    if (preferred && filtered.some(a => a.id === preferred)) return preferred;
    return filtered[0]?.id ?? '';
  };

  if (excludeAdapter) {
    for (const node of candidates) {
      const adapter = pickFromNode(node, excludeAdapter);
      if (adapter) return { node: node.id, adapter };
    }
  }
  for (const node of candidates) {
    const adapter = pickFromNode(node);
    if (adapter) return { node: node.id, adapter };
  }
  for (const node of candidates) {
    if (node.adapters.length > 0) return { node: node.id, adapter: node.adapters[0].id };
  }
  return null;
}

export function pickDropTarget(nodes: readonly KnownNode[], mesh?: MeshState): KnownNode | undefined {
  const canDrop = (n: KnownNode) => n.drop_enabled !== false;
  const localNode =
    nodes.find(n => n.id === mesh?.self?.id && canDrop(n))
    ?? nodes.find(n => n.transport === 'loopback' && canDrop(n));
  if (localNode && nodeIsOnline(localNode)) return localNode;
  return nodes.find(n => nodeIsOnline(n) && canDrop(n)) ?? localNode ?? nodes.find(canDrop);
}

export function buildAutoFixPrompt(run: AutomationBriefRun): string {
  const statusText = run.status === 'timeout' ? t('mbStatusTimeout') : t('mbStatusFailed');
  const detail = (run.digest?.excerpt || run.summary || '').trim();
  const adapter = run.digest?.target_adapter || readTargetField(run.target, 'adapter_id', 'adapter');
  const errCode = run.digest?.error_code?.trim();
  const lines = [
    t('mbFixPromptIntro', { name: run.auto_name, status: statusText }),
    t('mbFixPromptAutoId', { id: run.auto_id }),
    t('mbFixPromptRunId', { id: run.run_id }),
  ];
  if (adapter) lines.push(t('mbFixPromptAdapter', { label: agentDisplay(adapter), id: adapter }));
  if (errCode) lines.push(t('mbFixPromptError', { code: errCode }));
  if (detail) lines.push(t('mbFixPromptSummary', { detail }));
  lines.push(t('mbFixPromptOutro'));
  return lines.join('\n');
}

function buildClipTextFile(text: string, date = new Date()): File {
  const pad = (n: number) => String(n).padStart(2, '0');
  const name = `clip-${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}.txt`;
  return new File([text], name, { type: 'text/plain;charset=utf-8' });
}

function extractRunRouting(run: AutomationBriefRun, nodes: readonly KnownNode[], mesh?: MeshState) {
  const localId = mesh?.self?.id ?? nodes.find(n => n.transport === 'loopback')?.id ?? nodes[0]?.id ?? '';
  const nodeId = run.digest?.node_id?.trim() || readTargetField(run.target, 'node_id', 'node') || localId;
  const rawAdapter = run.digest?.target_adapter?.trim() || readTargetField(run.target, 'adapter_id', 'adapter');
  const adapterId = isAdapterId(rawAdapter) ? rawAdapter : '';
  const threadId = run.digest?.thread_id?.trim() || readTargetField(run.target, 'thread_id', 'thread');
  return { nodeId, adapterId, threadId };
}

function jumpToCommanderThread(node: string, adapter: string, thread = '', intent: 'chat' | 'new' = 'chat') {
  selectCommander({ node, adapter, workspace: '', thread, intent });
  location.hash = '#commander';
}

function openRunTarget(run: AutomationBriefRun, nodes: readonly KnownNode[], mesh?: MeshState, preferCommander = false) {
  if (run.target_kind === 'room') {
    location.hash = '#rooms';
    return;
  }
  const { nodeId, adapterId, threadId } = extractRunRouting(run, nodes, mesh);
  if (threadId && nodeId && adapterId) {
    jumpToCommanderThread(nodeId, adapterId, threadId, 'chat');
    return;
  }
  if (preferCommander) {
    if (nodeId && adapterId) {
      jumpToCommanderThread(nodeId, adapterId, '', 'chat');
      return;
    }
    const target = pickHealthyPrimaryTarget(nodes, mesh);
    if (target) {
      jumpToCommanderThread(target.node, target.adapter, '', 'chat');
      return;
    }
  }
  location.hash = '#automations';
}

function useAutomationBrief(demo: boolean) {
  const epoch = useStore(s => s.epoch);
  const recovery = useStore(s => s.recovery);
  const [data, setData] = useState<AutomationBriefResponse | null>(null);
  const [loading, setLoading] = useState(!demo);
  const [error, setError] = useState('');
  const [unavailable, setUnavailable] = useState(false);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    if (demo) return;
    const onFinished = () => setTick(n => n + 1);
    window.addEventListener('automation.run_finished', onFinished);
    return () => window.removeEventListener('automation.run_finished', onFinished);
  }, [demo]);

  useEffect(() => {
    if (demo) {
      setData(null);
      setLoading(false);
      setError('');
      setUnavailable(false);
      return;
    }
    const abort = new AbortController();
    setLoading(true);
    setError('');
    void apiFetch<AutomationBriefResponse>('/api/automations/brief?hours=24', { signal: abort.signal }).then(res => {
      if (abort.signal.aborted) return;
      const rulesCount = typeof res?.rules_count === 'number' && Number.isFinite(res.rules_count)
        ? Math.max(0, Math.trunc(res.rules_count)) : 0;
      const hours = typeof res?.hours === 'number' && Number.isFinite(res.hours) ? res.hours : 24;
      const runs = Array.isArray(res?.runs) ? res.runs : [];
      setData({ rules_count: rulesCount, hours, runs });
      setUnavailable(false);
      setLoading(false);
    }).catch(err => {
      if (abort.signal.aborted) return;
      if (err instanceof ApiError && err.status === 404) {
        setData({ rules_count: 0, hours: 24, runs: [] });
        setUnavailable(true);
        setError('');
      } else {
        setError(errorText(err));
      }
      setLoading(false);
    });
    return () => abort.abort();
  }, [demo, epoch, recovery, tick]);

  const refresh = () => setTick(n => n + 1);
  return { data, loading, error, unavailable, refresh };
}

function PendingDecisionRow({
  item, inbox, localSetup, nodes,
}: {
  item: DecisionItem;
  inbox: InboxHookResult;
  localSetup: boolean;
  nodes: readonly KnownNode[];
}) {
  const machineName = nodes.find(n => n.id === item.node_id)?.name || item.node_id;
  const agentName = agentDisplay(item.adapter_id);
  const inboxVNode = inbox.card(item);
  const vprops = inboxVNode && typeof inboxVNode === 'object'
    ? (inboxVNode as { props?: DecisionCardVNodeProps }).props : undefined;
  const simpleApproval = item.kind === 'approval' && !item.filtered && !(item.options?.length) && typeof vprops?.onSubmit === 'function';
  const highRisk = item.filtered || item.risk_level === 'high' || item.risk_level === 'critical';
  const restricted = item.source === 'mcp' && !localSetup;
  const canOpenCommander = Boolean(item.node_id && isAdapterId(item.adapter_id));

  if (!simpleApproval) {
    return <div className={highRisk ? 'mb-decision mb-decision-high' : 'mb-decision'} data-decision-id={item.id}>
      <div className="mb-decision-meta">
        <span>{machineName} · {agentName}</span>
        {canOpenCommander && <button type="button" className="mb-action mb-action-link"
          onClick={() => jumpToCommanderThread(item.node_id, item.adapter_id, item.thread_id || '', 'chat')}>
          {t('mbOpenCommander')}
        </button>}
      </div>
      {inboxVNode}
    </div>;
  }

  const busy = Boolean(vprops?.busy);
  const riskKey = RISK_LABEL_KEYS[item.risk_level] ?? 'inboxRiskNormal';

  return <article className={highRisk ? 'mb-decision mb-decision-high' : 'mb-decision'} data-decision-id={item.id}>
    <div className="mb-decision-meta">
      <span>{machineName} · {agentName}</span>
      <span className={riskBadgeClass(item.risk_level)}>{t(riskKey)}</span>
    </div>
    <strong className="mb-decision-title">{item.title || 'N/A'}</strong>
    <p className="mb-decision-summary">{item.summary || 'N/A'}</p>
    {vprops?.note && <Notice>{vprops.note}</Notice>}
    {restricted && <div className="mb-decision-hint">
      <span>{t('mbRestrictedHint')}</span>
      {canOpenCommander && <button type="button" className="mb-action mb-action-link"
        onClick={() => jumpToCommanderThread(item.node_id, item.adapter_id, item.thread_id || '', 'chat')}>
        {t('mbOpenCommander')}
      </button>}
    </div>}
    <div className="mb-decision-actions">
      <button type="button" className="mb-btn mb-btn-approve" disabled={busy}
        onClick={() => { if (!busy) vprops?.onSubmit?.('accept'); }}>
        {t('mbApproveContinue')}
      </button>
      <button type="button" className="mb-btn mb-btn-reject" disabled={busy}
        onClick={() => { if (!busy) vprops?.onSubmit?.('decline'); }}>
        {t('mbReject')}
      </button>
    </div>
  </article>;
}

function PendingSectionContent({
  inbox, localSetup, nodes,
}: {
  inbox: InboxHookResult;
  localSetup: boolean;
  nodes: readonly KnownNode[];
}) {
  if (!inbox.items.length && !inbox.error) return null;
  const displayCount = inbox.count ?? inbox.items.length;
  return <section className="mb-band mb-band-pending" data-mb-section="pending" aria-label={t('mbPendingTitle')}>
    <div className="mb-band-head">
      <div className="mb-band-label">
        <span>{t('mbPendingTitle')}</span>
        <span className="mb-pill mb-pill-warn">{t('mbPendingCount', { count: displayCount })}</span>
      </div>
      {inbox.refresh}
    </div>
    {inbox.error && <Notice error>{inbox.error}</Notice>}
    {inbox.items.length > 0 && <div className="mb-list">
      {inbox.items.map(item => <PendingDecisionRow key={item.id} item={item} inbox={inbox} localSetup={localSetup} nodes={nodes}/>)}
    </div>}
  </section>;
}

function LivePendingSection({ localSetup, nodes }: { localSetup: boolean; nodes: readonly KnownNode[] }) {
  const inbox = useDecisionInbox({ localSetup, triage: true, onCount: setInboxPending });
  return <PendingSectionContent inbox={inbox} localSetup={localSetup} nodes={nodes}/>;
}

function AutomationBriefSection({
  brief, demo, nodes, mesh,
}: {
  brief: ReturnType<typeof useAutomationBrief>;
  demo: boolean;
  nodes: readonly KnownNode[];
  mesh?: MeshState;
}) {
  const runs = sortBriefRuns(brief.data?.runs ?? []);
  const rulesCount = brief.data?.rules_count ?? 0;

  function triggerAutoFix(run: AutomationBriefRun) {
    const failedAdapter = run.digest?.target_adapter || readTargetField(run.target, 'adapter_id', 'adapter');
    const target = pickHealthyPrimaryTarget(nodes, mesh, failedAdapter || undefined);
    stageExtensionPrompt(getState().epoch, buildAutoFixPrompt(run));
    if (target) {
      jumpToCommanderThread(target.node, target.adapter, '', 'new');
    } else {
      location.hash = '#commander';
    }
  }

  return <section className="mb-band" data-mb-section="automations" aria-label={t('mbAutoTitle')}>
    <div className="mb-band-head">
      <div className="mb-band-label">
        <span>{t('mbAutoTitle')}</span>
        {runs.length > 0 && <span className="mb-pill mb-pill-accent">{runs.length}</span>}
      </div>
      {!demo && <button type="button" className="mb-icon-btn" disabled={brief.loading} onClick={brief.refresh}>
        {t('mbAutoRefresh')}
      </button>}
    </div>
    {demo ? <div className="mb-empty">
      <span>{t('mbDemoHint')}</span>
      <a href="#automations">{t('mbEmptyManageLink')}</a>
    </div> : <>
      {brief.error && <Notice error>{brief.error}</Notice>}
      {brief.loading && runs.length === 0 && !brief.error && <div className="mb-empty">
        <span>{t('mbAutoLoading')}</span>
      </div>}
      {!brief.loading && runs.length === 0 && !brief.error && (
        rulesCount === 0 ? <div className="mb-empty" data-mb-empty="no-rules">
          <span>{t('mbEmptyNoRules')}</span>
          <a href="#automations">{t('mbEmptyNoRulesLink')}</a>
        </div> : <div className="mb-empty" data-mb-empty="standby">
          <span>{t('mbEmptyStandby', { count: rulesCount })}</span>
          <a href="#automations">{t('mbEmptyManageLink')}</a>
        </div>
      )}
      {runs.length > 0 && <div className="mb-list">
        {runs.map(run => {
          const isAlert = run.status === 'failed' || run.status === 'timeout';
          const { adapterId } = extractRunRouting(run, nodes, mesh);
          const adapterLabel = adapterId ? agentDisplay(adapterId) : '';
          const timeLabel = formatBriefTime(run.finished_at ?? run.started_at);
          const excerpt = (run.digest?.excerpt || run.summary || '').trim();
          const fallbackFrom = run.digest?.fallback_from?.trim() || '';
          const statusKey: Key = run.status === 'failed' ? 'mbStatusFailed'
            : run.status === 'timeout' ? 'mbStatusTimeout'
            : run.status === 'running' ? 'mbStatusRunning'
            : 'mbStatusOk';
          const pillClass = isAlert ? 'mb-pill mb-pill-bad'
            : run.status === 'running' ? 'mb-pill mb-pill-warn'
            : 'mb-pill mb-pill-ok';
          const metaParts = [timeLabel, adapterLabel, isAlert ? run.digest?.error_code : ''].filter(Boolean);

          return <article key={run.run_id} className={isAlert ? 'mb-run mb-run-alert' : 'mb-run'} data-run-status={run.status}>
            <div className="mb-run-head">
              <div>
                <div className="mb-run-name">
                  {run.auto_name}{!isAlert && ` · ${t(statusKey)}`}
                </div>
                <div className="mb-run-meta">{metaParts.join(' · ')}</div>
              </div>
              <span className={pillClass}>{t(statusKey)}</span>
            </div>
            {fallbackFrom && <div className="mb-run-fallback">
              {t('mbFallbackNote', { from: agentDisplay(fallbackFrom), to: adapterLabel || t('mbBackupAgent') })}
            </div>}
            {excerpt && <p className="mb-run-excerpt">{excerpt}</p>}
            <div className="mb-run-foot">
              {isAlert ? <>
                <button type="button" className="mb-action mb-action-fix" onClick={() => triggerAutoFix(run)}>
                  {t('mbAutoFix')}
                </button>
                <button type="button" className="mb-action" onClick={() => openRunTarget(run, nodes, mesh, true)}>
                  {t('mbFollowUp')}
                </button>
              </> : <button type="button" className="mb-action mb-action-link" onClick={() => openRunTarget(run, nodes, mesh, false)}>
                {t('mbViewDetail')}
              </button>}
            </div>
          </article>;
        })}
      </div>}
    </>}
  </section>;
}

function QuickDropDock({ demo, nodes, mesh }: { demo: boolean; nodes: readonly KnownNode[]; mesh?: MeshState }) {
  const [mode, setMode] = useState<'drop' | 'agent'>('drop');
  const [text, setText] = useState('');
  const [sending, setSending] = useState(false);
  const [receipt, setReceipt] = useState<{ text: string; error?: boolean; showDrop?: boolean } | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  function handlePickFiles(files: File[]) {
    if (!files.length) return;
    if (demo) {
      setReceipt({ text: t('mbDemoHint'), error: true });
      return;
    }
    const target = pickDropTarget(nodes, mesh);
    if (!target) {
      setReceipt({ text: t('mbNoDropNode'), error: true });
      return;
    }
    try {
      enqueue(target.id, target.name, files, getState().epoch, { remote: isRemoteDrop(target, mesh) });
      setReceipt({ text: t('mbSentFiles', { count: files.length, node: target.name }), showDrop: true });
    } catch (err) {
      setReceipt({ text: errorText(err), error: true });
    }
  }

  async function handleSubmit(event?: Event) {
    event?.preventDefault();
    const trimmed = text.trim();
    if (!trimmed || sending) return;
    setReceipt(null);

    if (mode === 'agent') {
      const target = pickHealthyPrimaryTarget(nodes, mesh);
      if (!target) {
        setReceipt({ text: t('mbNoAgent'), error: true });
        return;
      }
      stageExtensionPrompt(getState().epoch, trimmed);
      selectCommander({ node: target.node, adapter: target.adapter, workspace: '', thread: '', intent: 'new' });
      setText('');
      location.hash = '#commander';
      return;
    }

    if (demo) {
      setReceipt({ text: t('mbDemoHint'), error: true });
      return;
    }

    if (clipTooLarge(trimmed)) {
      const target = pickDropTarget(nodes, mesh);
      if (!target) {
        setReceipt({ text: t('mbNoDropNode'), error: true });
        return;
      }
      try {
        enqueue(target.id, target.name, [buildClipTextFile(trimmed)], getState().epoch, { remote: isRemoteDrop(target, mesh) });
        setText('');
        setReceipt({ text: t('mbSentLargeClip', { node: target.name }), showDrop: true });
      } catch (err) {
        setReceipt({ text: errorText(err), error: true });
      }
      return;
    }

    setSending(true);
    try {
      await sendClip(trimmed);
      setText('');
      setReceipt({ text: t('mbSentClip'), showDrop: true });
    } catch (err) {
      setReceipt({ text: errorText(err), error: true });
    } finally {
      setSending(false);
    }
  }

  return <section className="mb-band mb-band-drop" data-mb-section="drop" aria-label={t('mbDropTitle')}>
    <div className="mb-mode-row">
      <span className="mb-band-label">{t('mbDropTitle')}</span>
      <div className="mb-mode-pills" role="group" aria-label={t('mbDropTitle')}>
        <button type="button" className="mb-mode-btn" aria-pressed={mode === 'drop'} onClick={() => setMode('drop')}>
          {t('mbModeDrop')}
        </button>
        <button type="button" className="mb-mode-btn" aria-pressed={mode === 'agent'} onClick={() => setMode('agent')}>
          {t('mbModeAgent')}
        </button>
      </div>
    </div>
    <form className="mb-compose" onSubmit={e => void handleSubmit(e)}>
      <input ref={fileRef} type="file" multiple className="mb-file-input"
        aria-label={t('mbPickFile')}
        onChange={e => {
          const picked = Array.from(e.currentTarget.files ?? []);
          e.currentTarget.value = '';
          handlePickFiles(picked);
        }}/>
      <button type="button" className="mb-attach-btn" title={t('mbPickFile')} aria-label={t('mbPickFile')}
        onClick={() => fileRef.current?.click()}>
        <PaperclipIcon size={16}/>
      </button>
      <input type="text" className="mb-input" value={text} disabled={sending}
        placeholder={mode === 'drop' ? t('mbInputDropPlaceholder') : t('mbInputAgentPlaceholder')}
        onInput={e => setText(e.currentTarget.value)}/>
      <button type="submit" className="mb-send-btn" disabled={sending || !text.trim()}>
        <Send size={14}/><span>{t('mbSend')}</span>
      </button>
    </form>
    {receipt && <div className={receipt.error ? 'mb-receipt mb-receipt-err' : 'mb-receipt'} role="status">
      <span>{receipt.text}</span>
      {receipt.showDrop && !receipt.error && <a href="#drop">{t('mbOpenDrop')}</a>}
    </div>}
  </section>;
}

export default function MorningBrief({ localSetup, demo }: MorningBriefProps) {
  const nodes = useStore(s => s.nodes);
  const mesh = useStore(s => s.mesh);
  const brief = useAutomationBrief(demo);

  return <section className="mb-pass" data-view="morning-brief" aria-label={t('mbTitle')}>
    <header className="mb-pass-head">
      <div className="mb-pass-title">
        <Sparkles size={16}/>
        <div>
          <strong>{t('mbTitle')}</strong>
          <small>{t('mbSubtitle')}</small>
        </div>
      </div>
    </header>
    {!demo && <LivePendingSection localSetup={localSetup} nodes={nodes}/>}
    <AutomationBriefSection brief={brief} demo={demo} nodes={nodes} mesh={mesh}/>
    <QuickDropDock demo={demo} nodes={nodes} mesh={mesh}/>
  </section>;
}

function MorningBriefStripLive({ localSetup }: { localSetup: boolean }) {
  const nodes = useStore(s => s.nodes);
  const mesh = useStore(s => s.mesh);
  const pendingApprovals = useStore(s => s.pendingApprovals);
  const inbox = useDecisionInbox({ localSetup, triage: true, onCount: setInboxPending });
  const brief = useAutomationBrief(false);
  const [expanded, setExpanded] = useState(false);

  const runs = sortBriefRuns(brief.data?.runs ?? []);
  const pendingCount = Math.max(inbox.count ?? inbox.items.length, inbox.items.length, pendingApprovals);

  if (pendingCount === 0 && runs.length === 0) return null;

  const okCount = runs.filter(r => r.status === 'ok').length;
  const attentionCount = runs.filter(r => r.status === 'failed' || r.status === 'timeout').length;
  const runningCount = runs.filter(r => r.status === 'running').length;

  return <section className="mb-strip" data-view="morning-brief-strip" aria-label={t('mbTitle')}>
    <div className="mb-strip-bar">
      <div className="mb-strip-summary">
        <Sparkles size={15}/>
        <span className="mb-strip-title">{t('mbStripPrefix')}</span>
        {pendingCount > 0 && <span className="mb-pill mb-pill-warn">{t('mbStripPending', { count: pendingCount })}</span>}
        {okCount > 0 && <span className="mb-pill mb-pill-ok">{t('mbStripDone', { count: okCount })}</span>}
        {attentionCount > 0 && <span className="mb-pill mb-pill-bad">{t('mbStripAttention', { count: attentionCount })}</span>}
        {runningCount > 0 && okCount === 0 && attentionCount === 0 && (
          <span className="mb-pill mb-pill-accent">{t('mbStripRunning', { count: runningCount })}</span>
        )}
      </div>
      <button type="button" className="mb-strip-toggle" aria-expanded={expanded} onClick={() => setExpanded(v => !v)}>
        {expanded ? t('mbCollapse') : t('mbExpand')}
      </button>
    </div>
    {expanded && <div className="mb-strip-body">
      <PendingSectionContent inbox={inbox} localSetup={localSetup} nodes={nodes}/>
      <AutomationBriefSection brief={brief} demo={false} nodes={nodes} mesh={mesh}/>
    </div>}
  </section>;
}

export function MorningBriefStrip({ localSetup, demo }: MorningBriefProps) {
  if (demo) return null;
  return <MorningBriefStripLive localSetup={localSetup}/>;
}
