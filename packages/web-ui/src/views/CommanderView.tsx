import { t, language, translationFailed, withScope } from '../i18n';
import { lazy, memo, Suspense } from 'preact/compat';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'preact/hooks';
import { ApiError, errorText, post, segment } from '../api';
import {
  buildRelayPrompt, extractRetryAtMs, formatCooldownTime, getAdapterCooldown, getAutoSwitchOn429,
  isAdapterCooling, isRateLimitError, markAdapterCooldown, pickHealthyFallbackAdapter,
  setAutoSwitchOn429, subscribeCooldown,
} from '../cooldown';
import { createWorktree, formatUsageCapsule, isLoopbackHost, readCheckpointDiff, readVerifyProfile, slotPorts, verifyLocked, worktreePort,
  type CreatedTree, type GitAction, type SecondLookResponse, type VerifyRunResponse } from '../commanderOpsApi';
import { answerApproval, createWorkspace, MAX_MEDIA_COUNT, MAX_MEDIA_SIZE, readAgent, readGitDiff, readModels, readThreads, readWorkspaces, startTurn, turnConflict, uploadMedia } from '../routeApi';
import { subscribeHandoffs, takeHandoffs } from '../handoff';
import type * as ExtensionsApi from '../extensionsApi';
import type { ActiveContextProvider, AttachedContext, TriggerMatch } from '../extensionsApi';
let extApiPromise: Promise<typeof ExtensionsApi> | undefined;
const loadExtApi = () => (extApiPromise ??= import('../extensionsApi').catch(err => { extApiPromise = undefined; throw err; }));
import { Sparkles, Square, X } from '../icons';
import { ArrowLeftRight, ChevronDown, Plus, Route } from '../IconsExtra';
import { ArrowLeft, ArrowUp, ChevronRight, Clock, FolderKanban, Paperclip, RefreshCw, Search } from '../openIcons';
import { Art } from '../Art';
import { ExtensionHost } from '../extensions';
import { formatTtl, isEphemeralNode, transportBadge } from '../fleetSeats';
import { SegmentedSwitch } from '../SegmentedSwitch';
import { RefreshButton } from '../RefreshButton';
import { useMedia } from '../kit';
import { hasAvailableAgents } from '../onboarding';
import '../ops.css';
import '../replyReader.css';
import { refreshMeshAfterWrite, beginWrite, controlSelectedTurn, dismissApproval, eventVersion, getCommanderBusy, getListRevision, getState, getThreadState, nodeIsOnline, observeThreadList, observedRunning, refreshThread, saveDetail, saveReceipt, selectCommander, setCommanderBusy, threadKey, useStore } from '../state';
import { cachePage, markHandoffs, moveHandoffs, readDraft, readMedia, readPage, readSavedSelection, saveDraft, saveMedia, saveSelection, subscribeDrafts } from '../draftStore';
import { agentDisplay, spriteFamily } from '../types';
import type { Selection } from '../state';
import type { AgentHealth, AgentTarget, Approval, ApprovalDecision, GitDiffResponse, MediaReceipt, MeshAdapter, Message, ModelCatalog, Workspace } from '../types';
import { ColabModal, Notice, PairModal } from '../uiCore';
import * as dialogs from '../ui';
import { Artifacts, useArtifactPreview } from '../ReplyArtifacts';
import { checkpointSeq, finalProjection, MessageBlocks, splitHistory, turnMessages, TurnDiff, type DiffRequest } from './MessageBlocks';
import type { HandoffSource } from '../handoffApi';
import type { ExecutionPolicy } from '../../../protocol/ts';
import { PolicySelector, policyErrorKey } from './PolicySelector';
import type { SecondLookSource } from './SecondLookModal';
import { clampExtraPanes, isSplitDiffValid, maxSplitColumns, resolveRedirectThread, type PaneIdentity, type RaceMeta, type SplitPaneState } from '../splitHelpers';
import type { PaneLocalState, PaneRetryState, PaneStatus, ReviewStore, SplitDiffActions, SplitDiffRequest } from './SplitAgentPane';
import { isolationHint, useIsolation, useRepository, WorktreeBadge } from './WorktreeBadge';
import UsageBadge from './UsageBadge';

const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
const GitDiffModal = lazy(() => withScope('modals', import('./GitDiffModal')));
const VerifyModal = lazy(() => withScope('modals', import('./VerifyModal')));
const LivePreviewDrawer = lazy(() => withScope('modals', import('./LivePreviewDrawer')));
const WorktreeHygieneDrawer = lazy(() => withScope('modals', import('./WorktreeHygieneDrawer')));
const AgentManagerModal = lazy(() => withScope('modals', import('./AgentManagerModal')));
const GlobalSearchModal = lazy(() => import('./GlobalSearchModal'));
const TerminalDrawer = lazy(() => import('./TerminalDrawer'));
const MadeArtifactsDrawer = lazy(() => import('./MadeArtifactsDrawer'));
const ComposerSuggest = lazy(() => import('./ComposerSuggest'));
const VoiceButton = lazy(() => import('../voice'));
const HandoffModal = lazy(() => import('./HandoffModal'));
const SecondLookModal = lazy(() => import('./SecondLookModal'));
const FanoutModal = lazy(() => import('./FanoutModal'));
const SplitAgentPane = lazy(() => import('./SplitAgentPane'));
const RaceBar = lazy(() => import('./SplitAgentPane').then(mod => ({ default: mod.RaceBar })));
const sameSelection = (a: Selection, b: Selection) => a.node === b.node && a.adapter === b.adapter && a.thread === b.thread && a.workspace === b.workspace;
const canonicalThread = (state: ReturnType<typeof getState>, dest: AgentTarget, id: string) =>
  resolveRedirectThread(dest, id, (nodeId, adapterId, tid) =>
    getThreadState(state, threadKey({ node: nodeId, adapter: adapterId }, tid)).redirect);
type PromotedState = PaneLocalState & { paneId: string; scope: string; seq: number };
type ExtraPane = SplitPaneState & { revision?: number };
const modelKey = ({ node, adapter }: AgentTarget) => `hyperade:model:${node}:${adapter}`;
type ModelChoice = { model: string; effort: string };
const modelFallback = new Map<string, ModelChoice>();

function readChoice(key: string): ModelChoice {
  try {
    const stored = JSON.parse(localStorage.getItem(key) ?? 'null');
    if (typeof stored?.model === 'string' && typeof stored.effort === 'string') return stored;
  } catch { /* Storage can be unavailable. */ }
  return modelFallback.get(key) ?? { model: '', effort: '' };
}

function relativeTime(iso?: string) {
  if (!iso) return '';
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return '';
  const m = Math.max(0, (Date.now() - ts) / 60000);
  return m < 1 ? t('justNow') : m < 60 ? t('minutesAgo', { n: Math.floor(m) })
    : m < 1440 ? t('hoursAgo', { n: Math.floor(m / 60) }) : t('daysAgo', { n: Math.floor(m / 1440) });
}

const shortAdapter = (id: string, displayName?: string) =>
  id === 'agy-acp' ? 'Agy' : id === 'claude-code' ? 'Claude' : id === 'codex' ? 'Codex' : id === 'dsh' ? 'DSH' : agentDisplay(id, displayName);

const engineToken: Record<string, string> = { codex: 'CDX', 'claude-code': 'CLD', 'agy-acp': 'AGY', dsh: 'DSH', 'pi-rpc': 'PI' };

const attachmentSize = (bytes: number) => bytes >= 2 ** 20 ? `${(bytes / 2 ** 20).toFixed(1)} MB`
  : bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${bytes} B`;

function isOfflineError(message: string) {
  return /^(?:(?:agent|adapter|node|codex)[_ -])?offline$/i.test(message.trim());
}

function threadListStatus(search: string, size: number | undefined, offline: boolean, error: string) {
  if (size) return;
  if (size == null && !offline) return error ? undefined : 'loadingThreads';
  if (search.trim()) return 'noMatch';
  return offline ? 'agentOffline' : 'emptyThreads';
}

function searchShortcut(event: KeyboardEvent) {
  return !event.defaultPrevented && !event.repeat && !event.isComposing && event.keyCode !== 229
    && !event.altKey && event.shiftKey && (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'f';
}

async function exportThread(target: AgentTarget, thread: string, format: 'markdown' | 'html', redact: boolean) {
  const path = `/api/nodes/${segment(target.node)}/agents/${segment(target.adapter)}/threads/${segment(thread)}/export`;
  const response = await fetch(path, {
    method: 'POST', mode: 'same-origin', credentials: 'same-origin', redirect: 'error',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ format, redact }),
  });
  if (!response.ok || response.headers.get('Content-Type')?.includes('application/json')) throw new Error(t('cmdExportFailed'));
  const blob = await response.blob();
  if (!blob.size) throw new Error(t('cmdExportFailed'));
  const id = Array.from(thread.replace(/[^\p{L}\p{N}._-]/gu, '_')).slice(-56).join('');
  const link = document.createElement('a');
  link.download = `thread-${id}.${format === 'markdown' ? 'md' : 'html'}`;
  const url = URL.createObjectURL(blob);
  try {
    link.href = url;
    link.click();
    return link.download;
  } finally { setTimeout(() => URL.revokeObjectURL(url), 1000); }
}

function contextChoice(draft: string, caret: number, match?: TriggerMatch | null) {
  if (!match || caret !== draft.length || /(?:^|\s)@/.test(match.query)) return;
  const token = draft.slice(match.start).split(/\s/, 1)[0].toLowerCase();
  return match.providers.find(p => p.context_provider.trigger.toLowerCase() === token);
}

type RowProps = {
  target: AgentTarget; label: string; locale: string; preview: (url: string, label: string) => void;
  openDiff?: (request: DiffRequest) => void; onSecondLook?: () => void;
};
const MessageRow = memo(({ message, target, label, preview, streaming = false, openDiff, onSecondLook }: RowProps & {
  message: Message; streaming?: boolean;
}) => <article data-role={message.role}>
  {message.role === 'assistant' && <Art family={target.adapter} expression={streaming ? 'focus' : undefined} className="msg-ava-pop"/>}
  <div class="msg-body"><span class="message-author">{message.role === 'user' ? t('you') : message.role === 'system' ? t('system') : label}</span>
    {message.role === 'assistant' || message.blocks?.length
      ? <MessageBlocks message={message} node={target.node} preview={preview} streaming={streaming} openDiff={openDiff}/>
      : <div class="prose-line">{message.text}</div>}
    {onSecondLook && message.role === 'assistant' && !streaming && <div class="row wrap" style={{ marginTop: 6 }}><button type="button" class="war-mini-btn" title={t('secondLookSubtitle')} onClick={onSecondLook}><Search size={12}/>{t('secondLookOpen')}</button></div>}</div>
</article>);

const EarlierMessages = memo(({ rows, lastReply, onSecondLook, ...props }: RowProps & { rows: Message[]; lastReply: number }) =>
  <>{rows.map((message, i) => <MessageRow key={message.id ?? i} message={message} {...props}
    onSecondLook={i === lastReply ? onSecondLook : undefined}/>)}</>);

type ReplyFlags = {
  turn_id?: string; status?: string; turn_status?: string; final?: boolean; completed?: boolean;
  running?: boolean; streaming?: boolean; failed?: boolean; cancelled?: boolean; canceled?: boolean;
};

// Match extract_latest_reply on the detail, never on merged streaming deltas.
function secondLookReplyIndex(detail: ReplyFlags & { messages: (Message & ReplyFlags)[] }, running: boolean) {
  function completion(row: ReplyFlags) {
    const statuses = [row.status, row.turn_status].filter(s => s !== undefined);
    if (statuses.some(s => !['completed', 'done', 'succeeded', 'end_turn'].includes(s))
        || row.final === false || row.completed === false || row.running || row.streaming
        || row.failed || row.cancelled || row.canceled) return false;
    if (statuses.length || row.final === true || row.completed === true) return true;
  }
  function plainBlock(b: { kind?: string; type?: string; text?: string }) {
    return (b.kind ?? b.type) === 'text' && typeof b.text === 'string' && b.text.trim();
  }
  let latest = -1, candidate = -1, visible = -1;
  let turnId: string | undefined, confirmed = false, blocked = false;
  for (const row of detail.messages) {
    if (row.turn_id && turnId ? row.turn_id !== turnId : row.role === 'user') {
      if (!blocked && candidate >= 0) latest = candidate;
      candidate = -1;
      turnId = undefined;
      blocked = false;
    }
    turnId = row.turn_id || turnId;
    const state = completion(row);
    if (state === false && (row.role !== 'assistant' || row.turn_status !== undefined
        || ['failed', 'cancelled', 'canceled', 'interrupted', 'aborted'].includes(row.status ?? '')
        || row.failed || row.cancelled || row.canceled)) blocked = true;
    const text = row.text?.trim();
    if (text || row.blocks?.length) visible++; // splitHistory omits empty rows.
    if (row.role === 'assistant') {
      const countOnly = row.blocks?.length && /^(?:(?:tool call|file change|thinking|text) × \d+(?: · |$))+$/.test(row.text);
      candidate = state !== false && ((text && !countOnly) || row.blocks?.some(plainBlock)) ? visible : -1;
      confirmed = state === true;
    }
  }
  const state = completion(detail);
  return candidate >= 0 && !running && !blocked && state !== false && (detail.running === false || state || confirmed)
    ? candidate : latest;
}

export function ModelPicker({ catalog, model, effort, disabled, change }: ModelChoice & {
  catalog: ModelCatalog; disabled: boolean; change: (choice: ModelChoice) => void;
}) {
  const current = catalog.models.find(row => row.id === (model || catalog.default_model));
  return <>
    <select aria-label={t('model')} title={t('model')} value={model} disabled={disabled} onChange={e => {
      const next = e.currentTarget.value;
      const options = catalog.models.find(row => row.id === (next || catalog.default_model))?.efforts;
      change({ model: next, effort: options?.includes(effort) ? effort : '' });
    }}>
      <option value="">{t('defaultModel')}</option>
      {catalog.models.map(row => <option key={row.id} value={row.id}>{row.label}</option>)}
    </select>
    {!!current?.efforts.length && <select aria-label={t('effort')} title={t('effort')} disabled={disabled}
      value={effort === current.default_effort ? '' : effort}
      onChange={e => change({ model, effort: e.currentTarget.value || current.default_effort || '' })}>
      <option value="">{current.default_effort ? t('effort') + ' · ' + current.default_effort : t('keepEffort')}</option>
      {current.efforts.map(level => level !== current.default_effort && <option key={level} value={level}>{t('effort')} · {level}</option>)}
    </select>}
  </>;
}

export function ApprovalCard({ approval, busy, answer, confirm, busyHint }: { approval: Approval; busyHint?: string; busy: boolean; confirm?: boolean; answer: (decision: ApprovalDecision) => void }) {
  const input = approval.method === 'item/tool/requestUserInput' || Boolean(approval.questions?.length);
  const filtered = Boolean(approval.filtered);
  const risk = 'risk_level' in approval ? approval.risk_level : 'riskLevel' in approval ? approval.riskLevel : undefined;
  const highRisk = risk === 'high' || risk === 'critical' || !!approval.grantRoot;
  const wait = busy ? busyHint || t('cmdBusy') : undefined;
  const blockedHint = filtered ? t('filteredApprovalWarning') : wait;
  const command = Array.isArray(approval.command) ? approval.command.join(' ') : approval.command;
  const title = input ? t('agentAsks') : approval.method === 'item/commandExecution/requestApproval' ? t('runCommand')
    : approval.method === 'item/fileChange/requestApproval' ? t('editFiles') : t('requestApproval');
  return <form class="approval stack"
    style={highRisk || filtered ? { background: 'color-mix(in srgb, var(--danger, #dc2626) 12%, var(--card))' } : undefined}
    onSubmit={event => {
      event.preventDefault();
      if (busy || filtered || !input || !approval.questions?.length) return;
      const values = new FormData(event.currentTarget);
      answer(Object.fromEntries(approval.questions.map(q => [q.id, { answers: [String(values.get(q.id) ?? '')] }])));
    }}>
    <div class="row wrap"><span class="badge warning">{t('decide')}</span><strong>{title}</strong>
      {highRisk && <span class="badge danger">{t('cmdHighRisk')}</span>}
      {filtered && <span class="badge danger">{t('filteredApproval')}</span>}
    </div>
    {filtered && <p role="alert">{t('filteredApprovalWarning')}</p>}
    {Array.from(new Set([approval.summary, approval.reason, approval.message, 'text' in approval && approval.text]),
      detail => typeof detail === 'string' && detail && <p key={detail}>{detail}</p>)}
    {command && <pre><code>{command}</code></pre>}
    {approval.cwd && <p class="muted">{t('cwdLabel')}{approval.cwd}</p>}
    {approval.grantRoot && <p class="muted">{t('grantLabel')}{approval.grantRoot}</p>}
    {translationFailed('commander') && <p role="alert">{t('translationRetry')}</p>}
    {input ? <>
      {approval.questions?.map(question => <label class="field" key={question.id}>
        <span>{question.question || question.header || question.id}</span>
        {question.options?.length && !question.isOther && !question.isSecret ? <select name={question.id} required defaultValue="" disabled={busy || filtered}>
          <option value="" disabled>{t('select')}</option>
          {question.options.map(option => <option key={option.label} value={option.label}>{option.label}{option.description ? ` — ${option.description}` : ''}</option>)}
        </select> : <input required name={question.id} type={question.isSecret ? 'password' : 'text'} disabled={busy || filtered}
          autoComplete="off" placeholder={question.isSecret ? undefined : question.options?.map(option => option.label).join(' / ')}/>}
      </label>)}
      <button type="submit" class="primary" title={blockedHint || (!approval.questions?.length ? t('cmdNoQuestions') : undefined)} disabled={busy || filtered || !approval.questions?.length}>{t('submitAnswer')}</button>
      {filtered && <button type="button" disabled={busy} title={wait} onClick={() => !busy && answer('decline')}>{t('decline')}</button>}
    </> : <div class="row wrap">
      {!filtered && Array.isArray(approval.options) && approval.options.length ? approval.options.map(option =>
        typeof option?.optionId === 'string' && option.optionId &&
        (option.kind == null || (typeof option.kind === 'string' && !['allow_always', 'allow_forever', 'always'].includes(option.kind.trim().toLowerCase()))) && <button type="button" key={option.optionId}
          class={option.kind === 'allow_once' ? 'primary' : undefined} disabled={busy} title={wait}
          onClick={() => !busy && answer({ optionId: option.optionId })}>{typeof option.name === 'string' && option.name ? option.name : option.optionId}</button>) : <>
        <button type="button" class="primary" disabled={busy || filtered} title={blockedHint} onClick={() => { if (!busy && !filtered) answer('accept'); }}>{confirm ? t('yes') : t('once')}</button>
        <button type="button" disabled={busy} title={wait} onClick={() => !busy && answer('decline')}>{confirm ? t('no') : t('decline')}</button>
      </>}
    </div>}
  </form>;
}

async function submitApproval(target: AgentTarget, thread: string, epoch: number, approval: Approval, decision: ApprovalDecision) {
  const state = getState();
  const key = threadKey(target, thread);
  const before = getThreadState(state, key);
  const id = approval.request_id;
  if (state.epoch !== epoch || before.redirect || !before.approvals.includes(approval)) return;
  try {
    const receipt: unknown = await answerApproval(target, thread, id, decision);
    if (receipt && typeof receipt === 'object' && 'ok' in receipt && receipt.ok === false) throw new Error(t('cmdApprovalFailed'));
  } catch (error) {
    // The other launcher may have hidden this ID while our request was in flight.
    // A failed write alone is not proof that it is still pending.
    const failed = getState();
    const pending = getThreadState(failed, key);
    if (failed.epoch === epoch && failed.recovery === state.recovery && pending.dismissed?.includes(id)) {
      const readAt = eventVersion();
      const detail = await refreshThread(target, thread, epoch, AbortSignal.timeout(10_000)).catch(() => undefined);
      const current = getState();
      const live = getThreadState(current, key);
      if (detail && current.epoch === epoch && current.recovery === state.recovery && !live.redirect
          && live.detail === detail && live.version <= readAt && live.dismissed?.includes(id)
          && detail.node_instance_id === before.detail?.node_instance_id && detail.turn_seq === (before.detail?.turn_seq ?? before.turnSeq)
          && detail.pending_approvals?.some(row => row.request_id === id)) {
        live.dismissed = live.dismissed.filter(value => value !== id);
        saveDetail(key, detail, live.detailVersion ?? readAt, epoch);
      }
    }
    throw error;
  }
  const current = getState();
  if (current.epoch === epoch && getThreadState(current, key).approvals.includes(approval)) dismissApproval(key, id, epoch);
}

const readError = (err: unknown) => err instanceof ApiError && (err.code === 'timed_out' || err.code === 'node_transport_failed')
  ? err.code : errorText(err);
const readHint = (message: string) => message === 'timed_out' ? t('cmdTimeout')
  : message === 'node_transport_failed' ? t('cmdTransport') : message;

function useThreadList(target: AgentTarget | undefined, epoch: number, recovery: number, refresh: number) {
  const revision = useStore(state => target && getListRevision(state, target));
  const [error, setError] = useState('');
  const [more, setMore] = useState(false);
  const [, redraw] = useState(0);
  const request = useRef<AbortController>();
  const page = target && readPage(epoch, target);
  async function load(append = false) {
    if (!target || (append && (more || page?.next_cursor == null))) return;
    request.current?.abort();
    const { signal } = request.current = new AbortController();
    setMore(append);
    setError('');
    const readAt = eventVersion();
    try {
      const result = await readThreads(target, signal, append ? page?.next_cursor ?? undefined : undefined);
      if (signal.aborted) return;
      cachePage(epoch, target, append && page ? {
        ...result, threads: [...page.threads, ...result.threads.filter(row => !page.threads.some(old => old.id === row.id))],
      } : result);
      observeThreadList(target, result.threads, readAt, epoch, append);
      redraw(v => v + 1);
    } catch (err) { if (!signal.aborted) setError(readError(err)); }
    finally { if (!signal.aborted) setMore(false); }
  }
  useEffect(() => {
    void load();
    return () => request.current?.abort();
  }, [target, epoch, recovery, revision, refresh]);
  return { page, error, more, loadMore: () => load(true) };
}

function matchingSplitStatus(status: PaneStatus | undefined, diff: SplitDiffRequest) {
  if (status && status.nodeId === diff.target.node && status.adapterId === diff.target.adapter &&
    status.threadId === diff.thread && status.workspaceId === diff.workspaceId) return status;
}

function AgentPane({ target, selection, epoch, offline, agent, node, roster, computeOnly, onAddNode, onManage, reviews,
  maxCols, primaryPaneId, promotedState, extraPanes, focusedPaneId, indexCollapsed, primaryRaceMeta, splitDiff, workspaceTick,
  sendingPanes, paneStatus, isPaneSending, isSplitPaneOffline, isSplitDiffCurrent, getPaneLocal, getPrimaryPaneId,
  onToggleIndex, onToggleSplit, onAddPane, onClosePrimary, onFocusPane, onUpdatePane, onClosePane,
  onPaneSending, onPaneLocal, onPaneStatus, onClearPaneRetry, onConsumePromoted, registerRetryClear,
  onOpenHandoff, onOpenSecondLook, onOpenFanout, onOpenSplitDiff, onCloseSplitDiff, onClearPrimaryRace, onNotice }: {
  reviews: ReviewStore;
  target: AgentTarget; selection: Selection; epoch: number; offline: boolean; agent?: MeshAdapter;
  node: ReturnType<typeof getState>['nodes'][number];
  roster: ReturnType<typeof getState>['nodes'];
  computeOnly: ReturnType<typeof getState>['nodes'];
  onAddNode: () => void;
  onManage: () => void;
  maxCols: 1 | 2 | 3;
  primaryPaneId: string;
  promotedState?: PromotedState;
  extraPanes: ExtraPane[];
  focusedPaneId: string;
  indexCollapsed: boolean;
  primaryRaceMeta?: RaceMeta;
  splitDiff?: SplitDiffRequest;
  workspaceTick: number;
  sendingPanes: string[];
  paneStatus: Record<string, PaneStatus>;
  isPaneSending: (paneId: string) => boolean;
  isSplitPaneOffline: (paneId: string) => boolean;
  isSplitDiffCurrent: (req: SplitDiffRequest) => boolean;
  getPaneLocal: (paneId: string) => PaneLocalState | undefined;
  getPrimaryPaneId?: () => string;
  onToggleIndex: () => void;
  onToggleSplit: () => void;
  onAddPane: () => void;
  onClosePrimary: () => void;
  onFocusPane: (paneId: string) => void;
  onUpdatePane: (paneId: string, patch: Partial<SplitPaneState>, expected?: PaneIdentity) => void;
  onClosePane: (paneId: string) => void;
  onPaneSending: (paneId: string, sending: boolean) => void;
  onPaneLocal: (paneId: string, local: PaneLocalState) => void;
  onPaneStatus: (paneId: string, status: PaneStatus) => void;
  onClearPaneRetry?: (paneId: string, expected: PaneIdentity) => void;
  onConsumePromoted?: (seq: number) => void;
  registerRetryClear?: (fn: ((paneId: string, expected: PaneIdentity) => void) | undefined) => void;
  onOpenHandoff: (source: HandoffSource) => void;
  onOpenSecondLook?: (source: SecondLookSource) => void;
  onOpenFanout: (context: { workspaceId: string; workspaceName?: string }) => void;
  onOpenSplitDiff: (req: SplitDiffRequest) => void;
  onCloseSplitDiff: () => void;
  onClearPrimaryRace: () => void;
  onNotice: (message: string) => void;
}) {
  const primaryTargetKey = JSON.stringify([target.node, target.adapter]);
  const [targetSnap, setTargetSnap] = useState(primaryTargetKey);
  const targetFresh = targetSnap === primaryTargetKey;
  const key = threadKey(target, selection.thread);
  const live = useStore(state => getThreadState(state, key));
  const knownRunning = useStore(state => observedRunning(state, key));
  const demo = useStore(state => state.demo);
  const tab = useStore(state => state.tab);
  const mesh = useStore(state => state.mesh);
  const mobile = useMedia('(max-width:890px)');
  const extensions = useStore(state => state.extensions);
  const allThreads = useStore(state => state.threads);
  const pendingCount = useStore(state => state.pendingApprovals);
  const recovery = useStore(state => state.recovery);
  const [rawWorkspaceList, setWorkspaces] = useState<Workspace[]>();
  const workspaceList = targetFresh ? rawWorkspaceList : undefined;
  const workspaces = workspaceList ?? [];
  const [rawHealth, setHealth] = useState<AgentHealth>();
  const health = targetFresh ? rawHealth : undefined;
  const [rawCatalog, setCatalog] = useState<ModelCatalog>();
  const catalog = targetFresh ? rawCatalog : undefined;
  const [choice, setChoice] = useState(() => readChoice(modelKey(target)));
  const [modelError, setModelError] = useState('');
  const [modelRefresh, setModelRefresh] = useState(0);
  const modelRefreshedTarget = useRef('');
  const [projectError, setProjectError] = useState('');
  const [workspaceError, setWorkspaceError] = useState('');
  const [detailError, setDetailError] = useState('');
  const [actionError, setActionError] = useState('');
  const [hygiene, setHygiene] = useState('');
  const [policy, setPolicy] = useState<ExecutionPolicy>('default');
  const [listRefresh, setListRefresh] = useState(0);
  const [detailRefresh, setDetailRefresh] = useState(0);
  const [loading, setLoading] = useState(false);
  const thread = selection.thread;
  const scope = JSON.stringify([primaryPaneId, target.node, target.adapter, thread, selection.workspace]);
  const draftScope = JSON.stringify(['primary', target.node, target.adapter, thread, thread ? '' : selection.workspace]);
  const [draftRevision, setDraftRevision] = useState(0);
  const draft = useMemo(() => readDraft(demo, draftScope), [demo, draftScope, draftRevision]);
  function setDraft(next: string | ((old: string) => string)) {
    const text = typeof next === 'function' ? next(readDraft(demo, draftScope)) : next;
    saveDraft(demo, draftScope, text);
  }
  const [binding, setBinding] = useState<{ scope: string; id: string }>();
  const boundWorkspace = binding?.scope === scope ? binding.id : '';
  const [parent, setParent] = useState('');
  const parentPath = workspaces.find(w => w.id === parent)?.path;
  const [probeTick, setProbeTick] = useState(0);
  const [probing, setProbing] = useState(false);
  const [freshProbe, setFreshProbe] = useState<{ key: string; mesh: typeof mesh; status: AgentHealth['probe_status'] }>();
  const [caret, setCaret] = useState(0);
  const [showChat, setShowChat] = useState(Boolean(selection.thread));
  const [byProject, setByProject] = useState(false);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [searchOpen, setSearchOpen] = useState(false);
  const [search, setSearch] = useState('');
  const [globalSearch, setGlobalSearch] = useState(false);
  const searchTrigger = useRef<Element | null>(null);
  function openGlobalSearch() {
    searchTrigger.current = document.activeElement;
    setGlobalSearch(true);
  }
  const [terminalScope, setTerminalScope] = useState('');
  const switching = useStore(state => state.switching);
  const [exportOpen, setExportOpen] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const moreMenuRef = useRef<HTMLDivElement>(null);
  const [, setCooldownTick] = useState(0);
  useEffect(() => subscribeCooldown(() => setCooldownTick(v => v + 1)), []);
  const [autoSwitch429, setAutoSwitch429State] = useState(() => getAutoSwitchOn429());
  const toggleAutoSwitch429 = (next: boolean) => {
    setAutoSwitchOn429(next);
    setAutoSwitch429State(next);
  };
  const [rateLimitHit, setRateLimitHit] = useState<{ targetKey: string; prompt: string; until: number }>();
  const activeRateHit = rateLimitHit?.targetKey === primaryTargetKey ? rateLimitHit : undefined;
  const [relayedThreads, setRelayedThreads] = useState<Record<string, string>>({});
  const pendingRelayRef = useRef<{
    node: string; adapter: string; workspace: string; prompt: string; toLabel: string; auto: boolean;
    fromNode: string; fromAdapter: string; fromThread: string; arrived?: boolean;
  }>();
  const lastPromptRef = useRef<{ targetKey: string; prompt: string }>();
  useEffect(() => {
    if (!moreOpen || typeof window === 'undefined' || typeof document === 'undefined') return;
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setMoreOpen(false); };
    const onDown = (event: Event) => {
      const el = moreMenuRef.current;
      if (el && typeof Node !== 'undefined' && event.target instanceof Node && !el.contains(event.target)) setMoreOpen(false);
    };
    window.addEventListener('keydown', onKey);
    document.addEventListener('pointerdown', onDown);
    return () => {
      window.removeEventListener('keydown', onKey);
      document.removeEventListener('pointerdown', onDown);
    };
  }, [moreOpen]);
  const [exportFile, setExportFile] = useState('');
  useEffect(() => {
    if (!exportFile) return;
    const timer = setTimeout(() => setExportFile(''), 4000);
    return () => clearTimeout(timer);
  }, [exportFile]);
  const [redact, setRedact] = useState(true);
  useEffect(() => { if (selection.thread) setShowChat(true); }, [selection.thread]);
  const busyForTarget = (state = getState()) => getCommanderBusy(state, target);
  const busy = useStore(busyForTarget);
  useEffect(() => {
    if (typeof window === 'undefined' || tab !== 'commander' || switching || globalSearch) return;
    const keydown = (event: KeyboardEvent) => {
      if (!searchShortcut(event) || busyForTarget() || document.querySelector('dialog[open], [aria-modal="true"]')) return;
      event.preventDefault();
      openGlobalSearch();
    };
    window.addEventListener('keydown', keydown);
    return () => window.removeEventListener('keydown', keydown);
  }, [tab, switching, globalSearch, target]);
  const cols = (1 + extraPanes.length) as 1 | 2 | 3;
  const isSplit = cols > 1;
  const splitRoster = useMemo(() => demo || !isSplit ? roster : roster.map(row => ({
    ...row, adapters: row.adapters.map(a => ['needs_login', 'error', 'not_installed'].includes(a.probe_status ?? '')
      ? { ...a, online: false } : a),
  })), [demo, isSplit, roster]);
  const focusedExtra = isSplit && focusedPaneId !== 'primary' ? extraPanes.find(p => p.paneId === focusedPaneId) : undefined;
  const focusedExtraTargetBusy = useStore(state => (focusedExtra
    ? Boolean(getCommanderBusy(state, { node: focusedExtra.nodeId, adapter: focusedExtra.adapterId })) : false));
  const focusedExtraBusy = Boolean(focusedExtra && (sendingPanes.includes(focusedExtra.paneId) || focusedExtraTargetBusy));
  const sidebarLocked = focusedExtra ? focusedExtraBusy : Boolean(busy);
  const sidebarTarget = useMemo(() => focusedExtra
    ? { node: focusedExtra.nodeId, adapter: focusedExtra.adapterId } : target,
  [focusedExtra?.nodeId, focusedExtra?.adapterId, target]);
  const separate = sidebarTarget.node !== target.node || sidebarTarget.adapter !== target.adapter;
  const sidebarNode = roster.find(row => row.id === sidebarTarget.node)
    ?? { id: sidebarTarget.node, name: sidebarTarget.node, adapters: [], online: false };
  const sidebarAgent = sidebarNode.adapters.find(a => a.id === sidebarTarget.adapter);
  const [extraRefresh, setExtraRefresh] = useState(0);
  const refreshSidebar = () => separate ? setExtraRefresh(v => v + 1) : setListRefresh(v => v + 1);
  const primaryList = useThreadList(target, epoch, recovery, listRefresh);
  const extraList = useThreadList(separate ? sidebarTarget : undefined, epoch, recovery, extraRefresh);
  const { page } = primaryList;
  const { page: sidebarPage, error: listError, more, loadMore } = separate ? extraList : primaryList;
  const [extraIndex, setExtraIndex] = useState<{ target: AgentTarget; rows: Workspace[]; error?: string }>();
  const index = extraIndex?.target === sidebarTarget ? extraIndex : undefined;
  const sidebarWorkspaces = separate ? index?.rows ?? [] : workspaces;
  const indexError = separate ? index?.error ?? '' : workspaceError;
  useEffect(() => {
    if (!separate) return;
    const abort = new AbortController();
    const { signal } = abort;
    void readWorkspaces(sidebarTarget, signal)
      .then(rows => { if (!signal.aborted) setExtraIndex({ target: sidebarTarget, rows }); })
      .catch(err => { if (!signal.aborted) setExtraIndex({ target: sidebarTarget, rows: sidebarWorkspaces, error: readError(err) }); });
    return () => abort.abort();
  }, [sidebarTarget, separate, recovery, extraRefresh, workspaceTick]);
  const nextPrimary = extraPanes.find(p =>
    roster.some(r => r.id === p.nodeId && r.adapters.some(a => a.id === p.adapterId)));
  const nextPrimaryTargetBusy = useStore(state => (nextPrimary
    ? Boolean(getCommanderBusy(state, { node: nextPrimary.nodeId, adapter: nextPrimary.adapterId })) : false));
  const closePrimaryBusy = Boolean(busy) || nextPrimaryTargetBusy
    || Boolean(nextPrimary && (sendingPanes.includes(nextPrimary.paneId) || isPaneSending(nextPrimary.paneId)));
  type MediaState = { scope: string; rows: MediaReceipt[] };
  const [media, restoreMedia] = useState<MediaState>();
  useLayoutEffect(() => subscribeDrafts(changed => {
    if (changed !== draftScope) return;
    setDraftRevision(n => n + 1);
    restoreMedia({ scope, rows: readMedia(epoch, draftScope) });
  }), [epoch, scope, draftScope]);
  function setMedia(update: (old?: MediaState) => MediaState | undefined) {
    const next = update({ scope, rows: readMedia(epoch, draftScope) });
    saveMedia(epoch, draftScope, next?.rows ?? []);
  }
  const [mediaError, setMediaError] = useState('');
  const [uploadScope, setUploadScope] = useState('');
  const [extMod, setExtMod] = useState<typeof ExtensionsApi>();
  const [extContexts, setExtContexts] = useState<{ scope: string; rows: AttachedContext[] }>();
  const [ctxOpen, setCtxOpen] = useState(false);
  const [ctxProviderId, setCtxProviderId] = useState('');
  const [ctxQuery, setCtxQuery] = useState('');
  const [ctxLoading, setCtxLoading] = useState(false);
  const [ctxError, setCtxError] = useState('');
  const [ctxPreviewKey, setCtxPreviewKey] = useState('');
  const ctxAbort = useRef<AbortController>();
  const ctxSeq = useRef(0);
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const extContextsRef = useRef(extContexts);
  extContextsRef.current = extContexts;
  const promotedStateRef = useRef(promotedState);
  promotedStateRef.current = promotedState;
  const pendingExtPrompt = useRef<{ text: string; paneId: string; targetKey: string }>();
  const stagedDraftRef = useRef<{ text: string; paneId: string; targetKey: string }>();
  const prevScopeRef = useRef<string>();
  const lastExtEpoch = useRef(epoch);
  const [patch, setPatch] = useState<DiffRequest & { scope: string }>();
  const [compareOpen, setCompareOpen] = useState(false);
  const primaryReview = useRef<{ thread: string; workspace: string; prompt: string }>();
  const composer = useRef<HTMLTextAreaElement>(null);
  const [isolated, setIsolated] = useIsolation();
  const [rawCreated, setCreated] = useState<CreatedTree & { thread?: string; targetKey?: string }>();
  const created = targetFresh && rawCreated?.targetKey === primaryTargetKey ? rawCreated : undefined;
  const treeTask = useRef<{ id: string; source: string; targetKey?: string }>();
  const [treeNotice, setTreeNotice] = useState('');
  const workspaceRead = useRef<AbortController>();
  const refreshedAfterConnect = useRef(false);
  const batch = useRef<{ scope: string; abort: AbortController }>();
  const uploadBatchRef = useRef(0);
  const retryId = useRef<PaneRetryState>();
  const projectDialog = useRef<HTMLDialogElement>(null);
  const projectForm = useRef<HTMLFormElement>(null);
  const projectIntent = useRef<{ scope: string; bindUnbound: boolean }>();
  const primaryPaneIdRef = useRef(primaryPaneId);
  primaryPaneIdRef.current = primaryPaneId;
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);
  const searchInput = useRef<HTMLInputElement>(null);
  const switches = useRef<HTMLDivElement>(null);
  const feed = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const artifact = useArtifactPreview(target.node);
  const history = live.detail?.messages;
  const seq = checkpointSeq(live);
  const final = finalProjection(live);
  const confirmed = final ? seq : undefined;
  const links = useMemo(() => new Map(), [key]);
  const { earlier, tail, projected } = useMemo(() => splitHistory(history, links, confirmed, live.prompt), [history, links, confirmed, live.prompt]);
  const rows = useMemo(() => turnMessages(tail, live), [tail, live]);
  const artifacts = useMemo(() => [...new Map([...(live.detail?.artifacts ?? []), ...live.artifacts].map(row => [row.url, row])).values()],
    [live.detail?.artifacts, live.artifacts]);
  const attachments = media?.scope === scope ? media.rows : [];
  const attachedContexts = !demo && extContexts?.scope === scope ? extContexts.rows : [];
  const uploading = uploadScope === scope;
  const contextProviders = useMemo(
    () => (demo || !extMod ? [] : extensions.filter(extMod.isExtensionContextActive)),
    [demo, extMod, extensions],
  );
  const activeCtxProvider = contextProviders.find(p => p.id === ctxProviderId) ?? contextProviders[0];
  const clearContexts = useCallback(() => {
    ctxAbort.current?.abort();
    ctxAbort.current = undefined;
    ctxSeq.current++;
    extContextsRef.current = undefined;
    setExtContexts(undefined);
    setCtxOpen(false);
    setCtxQuery('');
    setCtxLoading(false);
    setCtxError('');
    setCtxPreviewKey('');
  }, []);
  const capabilities = { ...agent?.capabilities, ...health?.capabilities };
  const supportsModels = capabilities.models === true;
  const label = agentDisplay(target.adapter, agent?.display_name);
  const accent = spriteFamily(target.adapter)[1];
  useEffect(() => {
    // Keep the selection in view when a narrow sidebar has to scroll its pills.
    switches.current?.querySelectorAll('.cmd-pill-strip').forEach(strip => {
      const active = strip.querySelector('[aria-pressed=true]');
      if (!active) return;
      const item = active.getBoundingClientRect();
      const track = strip.getBoundingClientRect();
      strip.scrollLeft += item.left < track.left ? item.left - track.left : Math.max(0, item.right - track.right);
    });
  }, [sidebarTarget, roster.length, sidebarNode?.adapters.length]);
  const model = supportsModels && catalog?.models.some(row => row.id === choice.model) ? choice.model : '';
  const efforts = supportsModels ? catalog?.models.find(row => row.id === (model || catalog.default_model))?.efforts ?? [] : [];
  const effort = efforts.includes(choice.effort) ? choice.effort : '';
  const isCurrent = () => {
    const state = getState();
    const activePaneId = getPrimaryPaneId ? getPrimaryPaneId() : primaryPaneIdRef.current;
    return mountedRef.current && state.tab === 'commander' && state.epoch === epoch
      && activePaneId === primaryPaneId && sameSelection(state.selection, selection);
  };

  function refreshWorkspaces() {
    workspaceRead.current?.abort();
    const { signal } = workspaceRead.current = new AbortController();
    setWorkspaceError('');
    void readWorkspaces(target, signal).then(value => { if (!signal.aborted) setWorkspaces(value); })
      .catch(error => { if (!signal.aborted) setWorkspaceError(readError(error)); });
  }

  useEffect(() => {
    const abort = new AbortController();
    const signal = abort.signal;
    refreshWorkspaces();
    void readAgent(target, signal).then(value => { if (!signal.aborted) setHealth(value); }).catch(() => {});
    return () => { abort.abort(); workspaceRead.current?.abort(); };
  }, [recovery, target, listRefresh, probeTick]);

  useEffect(() => {
    if (!supportsModels) return;
    const abort = new AbortController();
    setModelError('');
    void readModels(target, abort.signal).then(value => { if (!abort.signal.aborted) setCatalog(value); })
      .catch(error => { if (!abort.signal.aborted) setModelError(errorText(error)); });
    return () => abort.abort();
  }, [supportsModels, recovery, modelRefresh, target]);

  function takeScopeExtPrompt(hasReview: boolean, prevScope?: string): string {
    const stagedPending = pendingExtPrompt.current;
    pendingExtPrompt.current = undefined;
    const stagedDraft = stagedDraftRef.current;
    stagedDraftRef.current = undefined;
    if (hasReview || demo || thread || promotedState) return '';
    if (
      stagedPending && !selection.workspace &&
      stagedPending.paneId === primaryPaneId && stagedPending.targetKey === primaryTargetKey
    ) {
      stagedDraftRef.current = { text: stagedPending.text, paneId: primaryPaneId, targetKey: primaryTargetKey };
      draftRef.current = stagedPending.text;
      return stagedPending.text;
    }
    if (
      stagedDraft && prevScope &&
      stagedDraft.paneId === primaryPaneId && stagedDraft.targetKey === primaryTargetKey &&
      readDraft(demo, prevScope) === stagedDraft.text
    ) {
      return stagedDraft.text;
    }
    return '';
  }

  const mountedPane = useRef(primaryPaneId);
  useLayoutEffect(() => {
    pinned.current = true;
    setExportOpen(false);
    setMoreOpen(false);
    setPolicy('default');
    setHygiene('');
    const blank = JSON.stringify(['primary', target.node, target.adapter, '', '']);
    const samePane = mountedPane.current === primaryPaneId;
    const prevScope = samePane && !thread && selection.workspace && prevScopeRef.current === blank ? blank : undefined;
    prevScopeRef.current = draftScope;
    if (!samePane && !promotedState) saveMedia(epoch, draftScope, []);
    const overflow = prevScope && moveHandoffs(epoch, prevScope, draftScope, MAX_MEDIA_COUNT);
    restoreMedia({ scope, rows: readMedia(epoch, draftScope) });
    setMediaError(overflow ? t('mediaCount', { count: MAX_MEDIA_COUNT }) : '');
    setBinding(undefined);
    const pending = primaryReview.current;
    primaryReview.current = undefined;
    const review = pending?.thread === thread && pending.workspace === selection.workspace
      && live.detail?.workspace_id === pending.workspace ? pending : undefined;
    const extPrompt = takeScopeExtPrompt(Boolean(review), prevScope);
    setActionError('');
    if (review?.prompt) setDraft(old => old ? old + '\n\n' + review.prompt : review.prompt);
    else if (extPrompt) setDraft(extPrompt);
    clearContexts();
    setPatch(review && !review.prompt ? { scope: diffScope } : undefined);
    setCreated(tree => thread && tree?.thread === thread && tree.targetKey === primaryTargetKey ? tree : undefined);
    setUploadScope('');
    treeTask.current = undefined;
    retryId.current = undefined;
  }, [scope]);

  useEffect(() => {
    return () => {
      uploadBatchRef.current++;
      if (batch.current?.scope === scope) {
        batch.current.abort.abort();
        batch.current = undefined;
      }
      ctxAbort.current?.abort();
      ctxAbort.current = undefined;
      ctxSeq.current++;
    };
  }, [scope]);

  useEffect(() => {
    let active = true;
    const reqEpoch = epoch;
    if (lastExtEpoch.current !== reqEpoch) {
      lastExtEpoch.current = reqEpoch;
      pendingExtPrompt.current = undefined;
      stagedDraftRef.current = undefined;
    }
    if (demo) {
      pendingExtPrompt.current = undefined;
      stagedDraftRef.current = undefined;
      clearContexts();
      if (extMod) extMod.consumeExtensionPrompt(-1);
      else void loadExtApi().then(mod => { mod.consumeExtensionPrompt(-1); }).catch(() => {});
      return () => { active = false; };
    }
    if (tab !== 'commander') return () => { active = false; };
    const applyStaged = (mod: typeof ExtensionsApi) => {
      if (!active || !mountedRef.current) return;
      const state = getState();
      if (state.demo || state.epoch !== reqEpoch) { mod.consumeExtensionPrompt(-1); return; }
      const paneId = getPrimaryPaneId ? getPrimaryPaneId() : primaryPaneIdRef.current;
      if (state.tab !== 'commander' || busyForTarget(state) || isPaneSending(paneId) || promotedStateRef.current) return;
      const staged = mod.consumeExtensionPrompt(reqEpoch);
      if (!staged) return;
      setShowChat(true);
      const curTargetKey = JSON.stringify([state.selection.node, state.selection.adapter]);
      if (state.selection.thread) {
        pendingExtPrompt.current = { text: staged, paneId, targetKey: curTargetKey };
        stagedDraftRef.current = undefined;
        selectCommander({ ...state.selection, workspace: '', thread: '' });
      } else if (curTargetKey !== primaryTargetKey || paneId !== primaryPaneId) {
        pendingExtPrompt.current = { text: staged, paneId, targetKey: curTargetKey };
        stagedDraftRef.current = undefined;
      } else {
        pendingExtPrompt.current = undefined;
        stagedDraftRef.current = state.selection.workspace ? undefined : { text: staged, paneId, targetKey: curTargetKey };
        draftRef.current = staged;
        setDraft(staged);
      }
    };
    if (extMod) applyStaged(extMod);
    else void loadExtApi().then(mod => {
      if (!active || !mountedRef.current) return;
      setExtMod(mod);
      applyStaged(mod);
    }).catch(() => {});
    return () => { active = false; };
  }, [tab, epoch, demo, scope]);

  useEffect(() => {
    if (!contextProviders.length) {
      setCtxOpen(false);
      setCtxProviderId('');
    }
  }, [contextProviders.length]);

  useEffect(() => {
    setDetailError('');
    if (!thread) { setLoading(false); return; }
    const abort = new AbortController();
    const signal = abort.signal;
    setLoading(true);
    void refreshThread(target, thread, epoch, signal).catch(error => { if (!signal.aborted) setDetailError(readError(error)); })
      .finally(() => { if (!signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [key, live.revision, detailRefresh]);

  const scrollToEnd = useCallback(() => {
    const box = feed.current;
    if (pinned.current && box) box.scrollTop = box.scrollHeight;
  }, []);
  const latestRequest = live.approvals.at(-1)?.request_id;
  useLayoutEffect(() => {
    if (latestRequest) pinned.current = true;
  }, [latestRequest]);
  useLayoutEffect(() => {
    scrollToEnd();
    if (!latestRequest || !feed.current) return;
    const frame = requestAnimationFrame(scrollToEnd);
    return () => cancelAnimationFrame(frame);
  }, [earlier.length, rows, artifacts, live.approvals]);

  async function act(
    kind: string,
    operation: () => Promise<void>,
    reportError: (message: string) => void = setActionError,
    meta?: { prompt?: string; isRelay?: boolean; toLabel?: string },
  ) {
    if (busyForTarget()) return;
    setCommanderBusy(epoch, target, kind);
    setActionError('');
    if (kind === 'send') {
      if (meta?.prompt) lastPromptRef.current = { targetKey: primaryTargetKey, prompt: meta.prompt };
      setRateLimitHit(undefined);
    }
    let end: (() => void) | undefined;
    try { end = beginWrite(epoch); await operation(); }
    catch (error) {
      if (isCurrent()) {
        if (kind === 'send' && !demo && isRateLimitError(error)) {
          retryId.current = undefined;
          const entry = markAdapterCooldown(target.node, target.adapter, extractRetryAtMs(error));
          const fallback = pickHealthyFallbackAdapter(node, target.adapter);
          if (!meta?.isRelay && getAutoSwitchOn429() && fallback) {
            startRelay(fallback, true, meta?.prompt ?? draft);
            return;
          }
          setRateLimitHit({ targetKey: primaryTargetKey, prompt: meta?.prompt ?? draft, until: entry.until });
          return;
        }
        if (kind === 'project' && error instanceof ApiError) {
          switch (error.code) {
            case 'already_exists': return reportError(t('projectAlreadyExists'));
            case 'workspace_registry_full': return reportError(t('projectRegistryFull'));
            case 'unsupported': return reportError(t('projectUnsupported'));
            case 'invalid_request': return reportError(t('projectInvalidRequest'));
          }
        }
        const policyError = kind === 'send' && policyErrorKey(error);
        if (policyError) return reportError(t(policyError));
        const conflict = (kind === 'send' || kind === 'steer' || kind === 'stop') && turnConflict(error);
        const localOnly = error instanceof ApiError && (error.code === 'checkpoint_restore_local_only' || error.code === 'worktree_force_local_only');
        reportError(localOnly ? t('desktopGitOnly') : conflict || errorText(error));
        if (conflict) {
          if (kind === 'send') retryId.current = undefined;
          await syncAfterControl();
        }
      }
    }
    finally { end?.(); setCommanderBusy(epoch, target); }
  }

  const listedThread = useMemo(() => page?.threads.find(row => row.id === thread), [page, thread]);
  const running = Boolean(thread && knownRunning);
  const checkpoint = seq ?? (final && !running ? projected : undefined);
  const steer = running && capabilities.steer === true;
  const restart = steer && (health?.steer_mode ?? agent?.steer_mode) === 'restart';
  const unavailable = offline || (agent?.online ?? health?.online) === false;
  const meshStatus = agent?.probe_status;
  const probeStatus = demo ? undefined
    : freshProbe?.key === primaryTargetKey && freshProbe.mesh === mesh ? freshProbe.status
    : meshStatus && meshStatus !== 'unverified' ? meshStatus : health?.probe_status ?? agent?.probe_status;
  const readiness = probeStatus === 'needs_login' ? t('cmdNeedsLogin') : probeStatus === 'error' ? t('cmdProbeError')
    : probeStatus === 'not_installed' ? t('cmdNotInstalled') : '';
  const blocked = Boolean(busy) || unavailable;
  const wait = busy ? t('cmdBusy') : undefined;
  const offlineHint = t('agentOffline', { node: node.name, label });
  const blockHint = unavailable ? offlineHint : wait;
  const canControl = running && !blocked && Boolean(live.detail);
  const choose = (next: string, ws = selection.workspace) => {
    setShowChat(true);
    if (next !== thread || ws !== selection.workspace) selectCommander({ ...target, workspace: ws, thread: next });
  };
  const canAttach = capabilities.media === true && !running && !blocked && !uploading;
  const canAttachContext = !demo && !running && !blocked && contextProviders.length > 0;
  const triggerMatch = useMemo(
    () => (canAttachContext && !ctxOpen && extMod ? /(?:^|\s)@$/.test(draft)
      ? { start: draft.length - 1, end: draft.length, token: '@', query: '', providers: contextProviders }
      : extMod.matchContextTrigger(draft, contextProviders) : null),
    [canAttachContext, ctxOpen, draft, contextProviders, extMod],
  );
  const provider = contextChoice(draft, caret, triggerMatch);
  const previewContext = ctxPreviewKey ? attachedContexts.find(item => item.key === ctxPreviewKey) : undefined;
  const draftTree = !thread && !created?.thread ? created : undefined;
  const sessionTree = thread && created?.thread === thread ? created : undefined;
  const taskTargetKey = JSON.stringify([target.node, target.adapter]);
  const source = selection.workspace
    || (treeTask.current?.targetKey === taskTargetKey ? treeTask.current.source : '')
    || (workspaces.length === 1 ? workspaces[0].id : '');
  const activeWorkspaceId = thread
    ? (boundWorkspace || live.detail?.workspace_id || listedThread?.workspace_id || sessionTree?.workspace_id || '')
    : draftTree?.workspace_id ?? source;
  // Codex can return a cwd before the workspace list supplies its registered ID.
  const pathKey = (path: string) => {
    const drive = /^[a-z]:[\\/]/i.test(path);
    if (drive) path = path.replaceAll('\\', '/').toLowerCase();
    else if (!path.startsWith('/')) return path;
    let end = path.length;
    while (end > (drive ? 3 : 1) && path[end - 1] === '/') end--;
    return path.slice(0, end);
  };
  const workspaceMatcher = (rows: Workspace[], adapter: string) => {
    const byId = new Map<string, Workspace>();
    const byPath = new Map<string, Workspace>();
    for (const w of rows) {
      if (!byId.has(w.id)) byId.set(w.id, w);
      if (adapter === 'codex' && w.path) {
        const key = pathKey(w.path);
        if (!byPath.has(key)) byPath.set(key, w);
      }
    }
    return (id?: string | null) => id ? byId.get(id) ?? byPath.get(pathKey(id)) : undefined;
  };
  const matchWorkspace = useMemo(() => workspaceMatcher(workspaces, target.adapter), [workspaces, target.adapter]);
  const activeWorkspace = draftTree?.workspace ?? matchWorkspace(activeWorkspaceId);
  const activeWorkspaceName = boundWorkspace ? activeWorkspace?.path || activeWorkspace?.name || boundWorkspace : activeWorkspace?.name;
  const unbound = !demo && !!thread && !!live.detail && !running && !boundWorkspace
    && (capabilities.workspaces === true || workspaces.length > 0)
    && (!activeWorkspaceId || (workspaceList !== undefined && !activeWorkspace));
  const [repo, retryRepo] = useRepository(target, demo ? '' : activeWorkspaceId, recovery, activeWorkspace?.path);
  const showIsolation = !demo && !thread && (!!draftTree || !!(repo && repo.git));
  const isolate = showIsolation && isolated && !draftTree;
  const hint = isolate ? isolationHint(source, repo) : '';
  const tree = draftTree ?? (sessionTree?.workspace_id === activeWorkspaceId ? sessionTree : repo?.tree);
  const primaryId = repo?.primaryPath && workspaces.find(w => (w.path || w.id) === repo.primaryPath)?.id;
  const ready = !blocked && !unbound && !readiness && !hint && (running ? steer && canControl : !uploading && (!thread || Boolean(live.detail)));
  const canSend = ready && Boolean(draft.trim());
  const diffScope = JSON.stringify([target.node, target.adapter, activeWorkspaceId, thread]);
  const rowProps = { target, label, locale: language, preview: artifact.open,
    openDiff: useCallback((request: DiffRequest) => {
      setCompareOpen(false);
      onCloseSplitDiff();
      setPatch({ ...request, scope: diffScope });
    }, [diffScope, onCloseSplitDiff]) };
  const diffOpen = patch?.scope === diffScope;
  const policySupport = health?.policy_support ?? agent?.policy_support;
  const localSetup = mesh?.local_setup === true;
  const canFullAccess = localSetup && !demo && mesh.can_full_access === true && node.id === mesh.self?.id;
  const inWorktree = !!tree || isolate;
  const executionPolicy = demo || (policySupport?.[policy] ?? 'unsupported') === 'unsupported' ||
    (policy === 'full_access' && !canFullAccess) || (policy === 'workspace_auto' && !inWorktree) ? 'default' : policy;
  useEffect(() => { if (executionPolicy !== policy) setPolicy('default'); }, [executionPolicy, policy]);
  const lastReply = useMemo(() => !demo && thread && !blocked && onOpenSecondLook && live.detail
    ? secondLookReplyIndex(live.detail, running || !final) : -1,
    [demo, thread, blocked, onOpenSecondLook, live.detail, running, final]);
  const openSecondLook = useCallback(() => onOpenSecondLook?.({ nodeId: target.node, adapterId: target.adapter, threadId: thread, title: live.detail?.title || listedThread?.title }), [onOpenSecondLook, target.node, target.adapter, thread, live.detail?.title, listedThread?.title]);
  const placeholder = running ? (steer ? t('steerHint') : t('noSteer')) : t('sendHint', { node: node.name, label });
  const inputHint = blockHint || (running && !steer ? t('noSteer') : undefined);
  const sendHint = readiness || (unbound ? t('cmdUnbound') : '') || inputHint || hint || (uploading ? t('uploading') : thread && !live.detail ? t('readFirst') : t('cmdPromptRequired'));
  const raceCompareTargets = useMemo(() => {
    const targets: RaceCompareTarget[] = [];
    if (primaryRaceMeta && thread) {
      const wsId = resolveRaceWorkspace(primaryRaceMeta, activeWorkspaceId);
      targets.push({
        key: 'primary', paneId: primaryPaneId, isPrimary: true, target, title: `${node.name} · ${label}`,
        workspaceId: wsId, canOpenFull: Boolean(wsId && activeWorkspaceId && activeWorkspaceId === wsId), thread, raceMeta: primaryRaceMeta,
      });
    }
    for (const pane of extraPanes) {
      if (!pane.raceMeta) continue;
      const pNode = roster.find(r => r.id === pane.nodeId);
      const pAgent = pNode?.adapters.find(a => a.id === pane.adapterId);
      if (!pNode || !pAgent) continue;
      const wsId = resolveRaceWorkspace(pane.raceMeta, paneStatus[pane.paneId]?.workspaceId, pane.workspaceId);
      targets.push({
        key: pane.paneId, paneId: pane.paneId, isPrimary: false, target: { node: pane.nodeId, adapter: pane.adapterId },
        title: `${pNode.name} · ${agentDisplay(pAgent.id, pAgent.display_name)}`,
        workspaceId: wsId, canOpenFull: Boolean(wsId), thread: pane.threadId, raceMeta: pane.raceMeta,
      });
    }
    return targets;
  }, [primaryRaceMeta, thread, activeWorkspaceId, primaryPaneId, target, node.name, label, extraPanes, roster, paneStatus]);
  const canCompare = !demo && raceCompareTargets.length >= 2;
  useEffect(() => { setCompareOpen(false); }, [epoch, canCompare]);

  const gitDisabled = blocked || running || demo || (thread !== '' && !live.detail);
  const runGit: GitAction = (write, report) => {
    if (!gitDisabled && isCurrent()) void act('git', write, report);
  };
  const splitActions = useRef(new Map<string, SplitDiffActions>());
  const splitStatus = splitDiff && matchingSplitStatus(paneStatus[splitDiff.paneId], splitDiff);
  const splitRepo = splitStatus?.primaryId && splitStatus.tree ? splitStatus : splitDiff;
  const splitDiffKey = splitDiff ? threadKey(splitDiff.target, splitDiff.thread) : '';
  const splitDiffBusy = useStore(state => (splitDiff ? getCommanderBusy(state, splitDiff.target) : undefined));
  const splitDiffRunning = useStore(state => (splitDiff?.thread ? Boolean(observedRunning(state, splitDiffKey)) : false));
  const splitDiffLive = useStore(state => (splitDiff?.thread ? getThreadState(state, splitDiffKey) : undefined));
  const splitDiffNode = splitDiff ? roster.find(r => r.id === splitDiff.target.node) : undefined;
  const splitDiffAgent = splitDiffNode?.adapters.find(a => a.id === splitDiff?.target.adapter);
  const splitDiffOffline = !splitDiffNode || splitDiffNode.online === false || !splitDiffAgent
    || splitDiffAgent.online === false || !splitStatus || splitStatus.offline;
  const splitDiffSending = Boolean(splitDiff && sendingPanes.includes(splitDiff.paneId));
  const splitBusy = Boolean(splitDiffBusy || splitDiffSending || splitStatus?.openingPrimary);
  const splitDiffDisabled = !splitDiff || demo || splitDiffOffline || splitBusy
    || splitDiffRunning || (splitDiff.thread !== '' && !splitDiffLive?.detail);
  // A running turn may accept steering even though Git mutations are locked.
  const reviewReady = splitDiff && splitStatus?.reviewReady && !demo && !switching && !splitDiffOffline
    && !splitBusy && isSplitDiffCurrent(splitDiff);
  function currentSplitActions() {
    if (!splitDiff || !mountedRef.current || !isSplitDiffCurrent(splitDiff) || isPaneSending(splitDiff.paneId)
      || isSplitPaneOffline(splitDiff.paneId)) return;
    const state = getState();
    if (getCommanderBusy(state, splitDiff.target)) return;
    if (splitDiff.thread && Boolean(observedRunning(state, splitDiffKey)) !== splitDiffRunning) return;
    return splitActions.current.get(splitDiff.paneId);
  }
  const runSplitGit: GitAction = (write, report) => {
    if (!splitDiff || splitBusy) return;
    const snap = splitDiff;
    const state = getState();
    if (state.demo || state.epoch !== epoch || snap.epoch !== epoch) return;
    if (!isSplitDiffCurrent(snap)) { onCloseSplitDiff(); return; }
    const splitTarget = snap.target;
    if (isSplitPaneOffline(snap.paneId)) return;
    if (getCommanderBusy(state, splitTarget) || isPaneSending(snap.paneId)) return;
    const sKey = threadKey(splitTarget, snap.thread);
    if (snap.thread && (observedRunning(state, sKey) || !getThreadState(state, sKey).detail)) return;
    setCommanderBusy(epoch, splitTarget, 'git');
    let end: (() => void) | undefined;
    void (async () => {
      try { end = beginWrite(epoch); await write(); }
      catch (err) {
        if (getState().epoch === epoch && isSplitDiffCurrent(snap)) {
          const localOnly = err instanceof ApiError && (err.code === 'checkpoint_restore_local_only' || err.code === 'worktree_force_local_only');
          report(localOnly ? t('desktopGitOnly') : errorText(err));
        }
      } finally { end?.(); setCommanderBusy(epoch, splitTarget); }
    })();
  };

  const sidebarMatch = useMemo(() => separate ? workspaceMatcher(sidebarWorkspaces, sidebarTarget.adapter) : matchWorkspace,
    [separate, sidebarWorkspaces, sidebarTarget.adapter, matchWorkspace]);
  const filter = focusedExtra ? '' : selection.workspace;
  const wsName = (id?: string | null) => sidebarMatch(id)?.name || '';
  const selectedWorkspace = sidebarMatch(filter)?.id ?? filter;
  const query = search.trim().toLocaleLowerCase();
  const listed = useMemo(() => sidebarPage?.threads.filter(row => {
    const workspace = sidebarMatch(row.workspace_id);
    return (!selectedWorkspace || (workspace?.id ?? row.workspace_id) === selectedWorkspace) &&
      `${row.title} ${row.preview ?? ''} ${workspace?.name ?? ''}`.toLocaleLowerCase().includes(query);
  }), [sidebarPage, selectedWorkspace, query, sidebarWorkspaces, sidebarMatch]);
  const groups = useMemo(() => {
    if (!byProject) return [];
    const map = new Map<string, NonNullable<typeof listed>>();
    for (const row of listed ?? []) {
      const id = sidebarMatch(row.workspace_id)?.id ?? row.workspace_id ?? '';
      let group = map.get(id);
      if (!group) map.set(id, group = []);
      group.push(row);
    }
    for (const w of sidebarWorkspaces) {
      if (!map.has(w.id) && (!selectedWorkspace || w.id === selectedWorkspace) &&
          (!query || w.name.toLocaleLowerCase().includes(query))) map.set(w.id, []);
    }
    return [...map];
  }, [byProject, listed, sidebarWorkspaces, selectedWorkspace, query, sidebarMatch]);
  const sidebarOffline = separate ? sidebarNode.online === false || sidebarAgent?.online === false : unavailable;
  const sidebarHint = t('agentOffline', { node: sidebarNode.name, label: agentDisplay(sidebarTarget.adapter, sidebarAgent?.display_name) });
  const listOffline = sidebarOffline || isOfflineError(listError) || isOfflineError(indexError);
  const listStatus = threadListStatus(search, listed?.length, listOffline, listError);
  const listErrors = [...new Set([indexError, listError].filter(message => message && !isOfflineError(message)))];

  useEffect(() => {
    // The first workspace read can precede Codex's project/list connection.
    if (target.adapter !== 'codex' || !page || refreshedAfterConnect.current) return;
    if (!workspaces.length || (thread && activeWorkspaceId && !workspaces.some(w => w.id === activeWorkspaceId))) {
      refreshedAfterConnect.current = true;
      refreshWorkspaces();
    }
  }, [page, workspaceList, thread, activeWorkspaceId]);

  useEffect(() => {
    const { intent } = selection;
    if (!intent || getState().selection !== selection) return;
    setShowChat(true);
    if (intent === 'diff') {
      if (activeWorkspaceId) rowProps.openDiff({});
      else if (thread ? !live.detail && !detailError : !workspaceList && !workspaceError) return;
      else setActionError(t('diffProject'));
    } else if (intent === 'new') {
      const focus = () => composer.current?.focus();
      if (mobile) requestAnimationFrame(focus);
      else focus();
    }
    selectCommander({ ...selection, intent: undefined });
  }, [selection, activeWorkspaceId, live.detail, detailError, workspaceList, workspaceError]);

  useEffect(() => {
    const consume = () => {
      const incoming = takeHandoffs(target.node, target.adapter);
      if (!incoming.length) return;
      setShowChat(true);
      setMedia(old => {
        const base = old?.scope === scope ? old.rows : [];
        const merged = [...new Map([...base, ...incoming].map(item => [item.media_id, item])).values()];
        if (!thread && !selection.workspace) markHandoffs(epoch, draftScope, incoming);
        if (merged.length > MAX_MEDIA_COUNT) setMediaError(t('mediaCount', { count: MAX_MEDIA_COUNT }));
        return { scope, rows: merged.slice(0, MAX_MEDIA_COUNT) };
      });
    };
    consume();
    return subscribeHandoffs(consume);
  }, [target.node, target.adapter, scope]);

  useEffect(() => {
    if (workspaceTick > 0) refreshWorkspaces();
  }, [workspaceTick]);

  // Reset primary-only per-target state without remounting sibling SplitAgentPanes.
  const mountedTarget = useRef(primaryTargetKey);
  useEffect(() => {
    if (mountedTarget.current === primaryTargetKey) return;
    mountedTarget.current = primaryTargetKey;
    refreshedAfterConnect.current = false;
    primaryReview.current = undefined;
    pendingExtPrompt.current = undefined;
    stagedDraftRef.current = undefined;
    clearContexts();
    treeTask.current = undefined;
    retryId.current = undefined;
    uploadBatchRef.current++;
    batch.current?.abort.abort();
    batch.current = undefined;
    if (projectDialog.current?.open) projectDialog.current.close();
    projectForm.current?.reset();
    projectIntent.current = undefined;
    artifact.close();
    setWorkspaces(undefined);
    setHealth(undefined);
    setFreshProbe(undefined);
    setCatalog(undefined);
    setChoice(readChoice(modelKey(target)));
    setModelError('');
    modelRefreshedTarget.current = '';
    setProjectError('');
    setWorkspaceError('');
    setDetailError('');
    setActionError('');
    setShowChat(Boolean(selection.thread));
    setByProject(false);
    setCollapsed({});
    setSearchOpen(false);
    setSearch('');
    setGlobalSearch(false);
    setExportOpen(false);
    setMoreOpen(false);
    setRateLimitHit(undefined);
    setRedact(true);
    setUploadScope('');
    setPatch(undefined);
    setCreated(undefined);
    setTreeNotice('');
    setTargetSnap(primaryTargetKey);
  }, [primaryTargetKey, target, selection.thread, artifact.close]);

  // Cancel pane-specific uploads and dialogs, not the promoted target's saved attachments.
  useEffect(() => {
    if (mountedPane.current === primaryPaneId) return;
    mountedPane.current = primaryPaneId;
    pendingExtPrompt.current = undefined;
    stagedDraftRef.current = undefined;
    uploadBatchRef.current++;
    batch.current?.abort.abort();
    batch.current = undefined;
    if (projectDialog.current?.open) projectDialog.current.close();
    projectForm.current?.reset();
    projectIntent.current = undefined;
    artifact.close();
    treeTask.current = undefined;
    retryId.current = undefined;
    setProjectError('');
    clearContexts();
    setUploadScope('');
    setPatch(undefined);
    setCreated(undefined);
    setByProject(false);
    setRedact(true);
    setExportOpen(false);
    setGlobalSearch(false);
  }, [primaryPaneId, artifact.close]);

  useEffect(() => {
    if (!registerRetryClear) return;
    registerRetryClear((paneId, expected) => {
      if (paneId === primaryPaneId && target.node === expected.nodeId
        && target.adapter === expected.adapterId && thread === expected.threadId) {
        retryId.current = undefined;
      }
    });
    return () => registerRetryClear(undefined);
  }, [registerRetryClear, primaryPaneId, target.node, target.adapter, thread]);

  // Apply transferred draft/retry state once the promoted pane's scope is active (handles both same- and cross-render flush).
  const lastPromoteSeq = useRef(0);
  useEffect(() => {
    if (!promotedState || promotedState.seq === lastPromoteSeq.current) return;
    if (promotedState.paneId !== primaryPaneId || promotedState.scope !== scope) return;
    lastPromoteSeq.current = promotedState.seq;
    pendingExtPrompt.current = undefined;
    stagedDraftRef.current = undefined;
    if (promotedState.draft) setDraft(promotedState.draft);
    retryId.current = promotedState.retry;
    if (promotedState.retry) {
      setChoice({ model: promotedState.retry.model ?? '', effort: promotedState.retry.effort ?? '' });
    }
    setCreated(promotedState.created?.targetKey === primaryTargetKey ? promotedState.created : undefined);
    treeTask.current = promotedState.treeTask?.targetKey === primaryTargetKey ? promotedState.treeTask : undefined;
    setPatch(undefined);
    setActionError('');
    onConsumePromoted?.(promotedState.seq);
  }, [promotedState, scope, primaryPaneId, primaryTargetKey, onConsumePromoted]);

  function expectedSeq() {
    const latest = getThreadState(getState(), key);
    return latest.detail?.turn_seq ?? latest.turnSeq;
  }

  async function syncAfterControl() {
    if (!thread) return;
    try { await refreshThread(target, thread, epoch, AbortSignal.timeout(10_000)); }
    catch (error) { if (isCurrent()) setDetailError(t('syncError', { error: errorText(error) })); }
  }

  async function syncAfterRestore() {
    // Invalidate old reads and retry bodies even if the new detail is unreachable.
    retryId.current = undefined;
    saveDetail(key, undefined, eventVersion(), epoch);
    await syncAfterControl();
  }

  function setModelChoice(next: ModelChoice) {
    setChoice(next);
    const storageKey = modelKey(target);
    modelFallback.set(storageKey, next);
    try { localStorage.setItem(storageKey, JSON.stringify(next)); }
    catch { /* Keep the in-memory choice. */ }
  }

  async function retryProbe() {
    if (probing || demo) return;
    setProbing(true);
    setActionError('');
    try {
      if (mesh?.local_setup === true) {
        const { probe_status } = await (await import('./setupApi')).probeAgent(target);
        if (isCurrent()) setFreshProbe({ key: primaryTargetKey, mesh: getState().mesh, status: probe_status });
      }
      await refreshMeshAfterWrite();
      if (isCurrent()) setProbeTick(v => v + 1);
    } catch (err) {
      if (isCurrent()) setActionError(errorText(err));
    } finally { setProbing(false); }
  }

  function openProject(bindUnbound = false) {
    setProjectError('');
    setParent('');
    projectForm.current?.reset();
    projectIntent.current = { scope, bindUnbound };
    projectDialog.current?.showModal();
  }

  function validateProjectName(raw: string) {
    const name = raw.trim();
    if (!name) return 'projectRequired';
    if (name.endsWith('.') || /[<>:"/\\|?*%\p{Cc}]/u.test(name)) return 'projectInvalidName';
  }

  function checkProjectName(raw: string) {
    const problem = validateProjectName(raw);
    setProjectError(problem ? t(problem) : '');
  }

  function newProject(form: HTMLFormElement) {
    const reqTarget: AgentTarget = { node: target.node, adapter: target.adapter };
    const intent = projectIntent.current;
    if (intent?.scope !== scope) return;
    if (blocked || busyForTarget() || !isCurrent()) return;
    const values = new FormData(form);
    const name = String(values.get('name') ?? '').trim();
    const problem = validateProjectName(name);
    if (problem) { setProjectError(t(problem)); return; }
    const parent_id = String(values.get('parent') ?? '') || undefined;
    const git_init = values.has('gitInit');
    setProjectError('');
    void act('project', async () => {
      const workspace = await createWorkspace(reqTarget, { name, parent_id, git_init });
      if (!workspace?.id) throw new Error(t('projectAck'));
      if (!isCurrent() || projectIntent.current !== intent) return;
      setWorkspaces((rows = []) => [...rows.filter(row => row.id !== workspace.id), workspace]);
      refreshWorkspaces();
      projectIntent.current = undefined;
      projectDialog.current?.close();
      if (intent.bindUnbound && unbound) setBinding({ scope, id: workspace.id });
      else selectCommander({ ...reqTarget, workspace: workspace.id, thread: '' });
    }, setProjectError);
  }

  async function addFiles(files: File[]) {
    if (!files.length || !canAttach || busyForTarget() || batch.current?.scope === scope || !isCurrent()) return;
    if (attachments.length + files.length > MAX_MEDIA_COUNT) { setMediaError(t('attachmentLimit')); return; }
    if (files.some(file => file.size > MAX_MEDIA_SIZE)) { setMediaError(t('mediaSize')); return; }
    const abort = new AbortController();
    batch.current?.abort.abort();
    const uploadId = ++uploadBatchRef.current;
    const upload = batch.current = { scope, abort };
    const uploadActive = () => isCurrent() && !abort.signal.aborted && uploadBatchRef.current === uploadId && batch.current === upload;
    setUploadScope(scope);
    setMediaError('');
    let end: (() => void) | undefined;
    let name = '';
    try {
      end = beginWrite(epoch);
      for (const file of files) {
        if (!uploadActive()) break;
        name = file.name;
        const result = await uploadMedia(target.node, file, abort.signal);
        if (!uploadActive()) break;
        setMedia(old => ({ scope, rows: [...(old?.scope === scope ? old.rows : []), { ...result, name: file.name }] }));
      }
    } catch (error) {
      if (!abort.signal.aborted && uploadBatchRef.current === uploadId && isCurrent()) {
        setMediaError(name ? t('namedError', { name, error: errorText(error) }) : errorText(error));
      }
    } finally {
      end?.();
      if (batch.current === upload) { batch.current = undefined; if (mountedRef.current) setUploadScope(''); }
    }
  }

  function send() {
    if (canSend) sendPrompt(draft.trim());
  }

  function exportChat(format: 'markdown' | 'html') {
    if (!thread || blocked || !isCurrent()) return;
    setExportOpen(false);
    setExportFile('');
    void act('export', async () => {
      const file = await exportThread(target, thread, format, redact);
      if (isCurrent()) setExportFile(file);
    });
  }

  function sendPrompt(
    prompt: string,
    delivered?: () => void,
    report?: (message: string) => void,
    relay?: { isRelay?: boolean; toLabel?: string },
  ) {
    if (!ready || !isCurrent() || (!running && batch.current?.scope === scope)) return;
    pinned.current = true;
    void act(running ? 'steer' : 'send', async () => {
      if (running) {
        await controlSelectedTurn(target, thread, 'steer', prompt);
        await syncAfterControl();
      } else {
        let prepared = draftTree;
        const reqTargetKey = JSON.stringify([target.node, target.adapter]);
        if (isolate) {
          const activeTask = treeTask.current?.targetKey === reqTargetKey ? treeTask.current : undefined;
          const retry = !!activeTask;
          const task = activeTask ?? (treeTask.current = { source, id: newId(), targetKey: reqTargetKey });
          prepared = await createWorktree(target, source, task.id, retry);
          if (!isCurrent()) return;
          setCreated({ ...prepared, targetKey: reqTargetKey });
          refreshWorkspaces();
        }
        const workspace = thread ? boundWorkspace || activeWorkspaceId : prepared?.workspace_id ?? source;
        const media_ids = delivered ? [] : attachments.map(row => row.media_id);
        const contextBlock = !delivered && attachedContexts.length && extMod ? extMod.formatContextBlock(attachedContexts) : '';
        const fullPrompt = contextBlock ? `${contextBlock}\n\n${prompt}` : prompt;
        const body = { prompt: fullPrompt, thread_id: thread || undefined,
          ...(executionPolicy !== 'default' && { execution_policy: executionPolicy }),
          workspace_id: workspace || undefined,
          model: model || undefined, effort: effort || undefined, media_ids: media_ids.length ? media_ids : undefined };
        const context = JSON.stringify(body);
        if (retryId.current?.context !== context) retryId.current = { context, id: newId(), seq: thread ? expectedSeq() : undefined, workspaceId: workspace || undefined };
        const { id: request, seq } = retryId.current;
        const readAt = eventVersion();
        const receipt = await startTurn(target, { ...body, request_id: request, expected_turn_seq: seq });
        if (!receipt?.thread_id) throw new Error(t('retryId'));
        if (getState().epoch !== epoch) return;
        const id = saveReceipt(target, receipt, fullPrompt, request, readAt);
        if (isCurrent()) {
          if (supportsModels && modelRefreshedTarget.current !== primaryTargetKey) {
            modelRefreshedTarget.current = primaryTargetKey;
            setModelRefresh(value => value + 1);
          }
          if (!delivered) { setMediaError(''); clearContexts(); }
          if (prepared) {
            setCreated({ ...prepared, thread: id, targetKey: reqTargetKey });
            choose(id, '');
          } else choose(id);
        }
      }
      if (!delivered) {
        saveDraft(demo, draftScope, '');
        if (!running) saveMedia(epoch, draftScope, []);
        if (isCurrent()) stagedDraftRef.current = undefined;
      }
      delivered?.();
      if (isCurrent()) retryId.current = undefined;
    }, report, { prompt, isRelay: relay?.isRelay, toLabel: relay?.toLabel });
  }

  async function fetchContext(provider: ActiveContextProvider, rawQuery: string, strip?: TriggerMatch) {
    const query = rawQuery.trim();
    if (!query || !canAttachContext || !isCurrent()) return;
    ctxAbort.current?.abort();
    const abort = new AbortController();
    ctxAbort.current = abort;
    const reqId = ++ctxSeq.current;
    const reqEpoch = epoch;
    const reqDraft = draft;
    setCtxLoading(true);
    setCtxError('');
    let api: typeof ExtensionsApi | undefined = extMod;
    try {
      api ??= await loadExtApi();
      if (abort.signal.aborted || ctxSeq.current !== reqId) return;
      const res = await api.queryExtensionContext(
        provider.id,
        provider.context_provider.endpoint,
        { query, workspace_id: activeWorkspaceId || undefined, max_items: 5 },
        abort.signal,
      );
      if (abort.signal.aborted || ctxSeq.current !== reqId || getState().epoch !== reqEpoch || getState().demo || !isCurrent()) {
        return;
      }
      if (!res.items.length) {
        setCtxError(t('cmdCtxEmpty'));
        return;
      }
      const base = extContextsRef.current?.scope === scope ? extContextsRef.current.rows : [];
      const merged = api.mergeAttachedContexts(base, {
        id: provider.id,
        trigger: provider.context_provider.trigger,
        label: provider.context_provider.label,
      }, res.items);
      const next = { scope, rows: merged.rows };
      extContextsRef.current = next;
      setExtContexts(next);
      if (merged.truncated) setCtxError(t('cmdCtxTruncated'));
      setCtxOpen(false);
      setCtxQuery('');
      if (strip) {
        stagedDraftRef.current = undefined;
        setDraft(prev => (prev === reqDraft ? api!.stripTriggerMatch(prev, strip) : prev));
      }
    } catch (error) {
      if (!abort.signal.aborted && ctxSeq.current === reqId && getState().epoch === reqEpoch && !getState().demo && isCurrent()) {
        setCtxError(api ? api.extErrorText(error, 'commander') : errorText(error));
      }
    } finally {
      if (ctxAbort.current === abort) ctxAbort.current = undefined;
      if (mountedRef.current && ctxSeq.current === reqId) setCtxLoading(false);
    }
  }

  function treeRemoved(notice: string, paths: string[] = []) {
    treeTask.current = undefined;
    setCreated(undefined);
    if (primaryRaceMeta) onClearPrimaryRace();
    refreshWorkspaces();
    setListRefresh(n => n + 1);
    const selected = matchWorkspace(selection.workspace)?.path || selection.workspace;
    if (isCurrent() && (!draftTree || selected && paths.some(p => pathKey(p) === pathKey(selected)))) choose('', '');
    setTreeNotice(notice);
  }

  function chooseProvider(next: ActiveContextProvider) {
    if (!triggerMatch || ctxLoading || !isCurrent() || draftRef.current !== draft) return;
    if (triggerMatch.query) void fetchContext(next, triggerMatch.query, triggerMatch);
    else {
      setCtxProviderId(next.id);
      setCtxQuery('');
      setCtxError('');
      setCtxOpen(true);
    }
  }

  function fillPrompt(text: string) {
    if (!isCurrent() || busyForTarget()) return false;
    stagedDraftRef.current = undefined;
    setDraft(old => old ? old + '\n\n' + text : text);
    requestAnimationFrame(() => { if (isCurrent()) composer.current?.focus(); });
    return true;
  }

  async function openPrimary(workspace: string, prompt: string) {
    const dest = page?.threads.find(row => row.workspace_id === workspace && row.id !== thread);
    if (!dest || busyForTarget() || !isCurrent()) return false;
    try { await refreshThread(target, dest.id, epoch, AbortSignal.timeout(10_000)); }
    catch { return false; }
    const detail = getThreadState(getState(), threadKey(target, dest.id)).detail;
    if (!isCurrent() || busyForTarget() || detail?.workspace_id !== workspace) return false;
    primaryReview.current = { workspace, thread: dest.id, prompt };
    choose(dest.id, workspace);
    return true;
  }

  const renderThreadRow = (row: NonNullable<typeof listed>[number]) => {
    const projectTag = !byProject ? wsName(row.workspace_id) : '';
    const isSelected = row.id === (focusedExtra?.threadId ?? thread);
    return <button key={row.id} type="button" class="cmd-row" disabled={sidebarLocked} title={sidebarLocked ? t('splitPaneBusy') : undefined}
      aria-current={isSelected ? 'true' : undefined} onClick={() => pickThread(row.id)}>
      <span class="cmd-row-top">
        <strong>{row.title || t('untitled')}</strong>
        {row.running && <small class="cmd-row-running"><i aria-hidden="true"/>{t('running')}</small>}
        <small>{relativeTime(row.updated_at)}</small>
      </span>
      <span class="cmd-row-sub">
        {projectTag && <em class="cmd-proj-tag">{projectTag}</em>}
        <span class="cmd-row-preview">{row.preview || t('viewChat')}</span>
      </span>
    </button>;
  };

  const pickThread = (next: string, ws = focusedExtra ? '' : selection.workspace, dest = sidebarTarget) => {
    if (sidebarLocked) return;
    const currentExtra = focusedExtra;
    if (currentExtra) {
      if (isPaneSending(currentExtra.paneId) || getCommanderBusy(getState(), sidebarTarget)) return;
      onUpdatePane(currentExtra.paneId, {
        nodeId: dest.node, adapterId: dest.adapter, threadId: next, workspaceId: ws, raceMeta: undefined,
      });
    } else {
      pendingRelayRef.current = undefined;
      if (dest.node !== target.node || dest.adapter !== target.adapter) {
        selectCommander({ ...dest, workspace: ws, thread: next });
      } else choose(next, ws);
    }
  };


  // The Hub excludes tunnel listeners and mobile clients from local workspace access.
  const localDesktop = !mobile && mesh?.can_check_update === true && mesh.can_open_workspace === true && mesh.local_setup === true;
  const terminalWorkspaceId = activeWorkspace?.id ?? '';
  const canOpenTerminal = localDesktop && !demo && !switching && tab === 'commander' && node.id === mesh.self?.id
    && node.transport === 'loopback' && !!terminalWorkspaceId;
  const terminalTarget = canOpenTerminal ? JSON.stringify([node.id, terminalWorkspaceId]) : '';
  useEffect(() => {
    if (terminalScope && terminalScope !== terminalTarget) setTerminalScope('');
  }, [terminalScope, terminalTarget]);
  const [madeScope, setMadeScope] = useState('');
  const canOpenMade = localDesktop && !demo && !switching && tab === 'commander' && node.id === mesh.self?.id
    && node.transport === 'loopback' && !unavailable && !!thread;
  useEffect(() => { setMadeScope(''); }, [scope, canOpenMade]);
  type VerifyState = { roundIdx: number; circuitBroken?: boolean; result?: VerifyRunResponse };
  const [verify, setVerify] = useState<Record<string, VerifyState>>({});
  const verifyState = verify[diffScope];
  const { roundIdx = 0, circuitBroken = false, result } = verifyState ?? {};
  const updateVerify = (next: VerifyState) => setVerify(prev => ({ ...prev, [diffScope]: next }));
  const [verifyOpen, setVerifyOpen] = useState('');
  const verifyActive = verifyOpen === diffScope;
  const [previewOpen, setPreviewOpen] = useState('');
  useEffect(() => { setVerify({}); }, [primaryTargetKey]);
  useEffect(() => {
    setVerifyOpen('');
    setPreviewOpen('');
  }, [diffScope]);
  const canVerify = !demo && canFullAccess && !!activeWorkspaceId;
  // Restore the header on reload, without loading the dialog or caching its command.
  useEffect(() => {
    if (!canVerify || !thread || verifyState || verifyActive) return;
    const abort = new AbortController();
    void readVerifyProfile(activeWorkspaceId, { adapter_id: target.adapter, thread_id: thread }, abort.signal)
      .then(({ round_idx, circuit_broken }) => {
        if (!abort.signal.aborted && round_idx != null) updateVerify({ roundIdx: round_idx, circuitBroken: circuit_broken });
      }).catch(() => { /* The dialog retries and displays read errors. */ });
    return () => abort.abort();
  }, [canVerify, diffScope, verifyState, verifyActive]);
  const previewPortBase = tree ? worktreePort(tree) : undefined;
  const canPreview = !demo && localDesktop && !switching && tab === 'commander' && node.id === mesh.self?.id
    && node.transport === 'loopback' && previewPortBase != null && slotPorts(previewPortBase).length === 10
    && isLoopbackHost(location.hostname);
  const canSendToThread = !!thread && ready && !running && !switching;
  useEffect(() => {
    if (madeScope || verifyOpen || previewOpen || hygiene || terminalScope || exportOpen || compareOpen || busy) {
      setMoreOpen(false);
    }
  }, [madeScope, verifyOpen, previewOpen, hygiene, terminalScope, exportOpen, compareOpen, busy]);
  const openHandoff = (preferredAdapterId?: string) => onOpenHandoff({
    paneId: 'primary', nodeId: target.node, adapterId: target.adapter, threadId: thread,
    workspaceId: activeWorkspaceId || undefined, workspaceName: activeWorkspaceName,
    title: live.detail?.title || listedThread?.title, preferredAdapterId,
  });
  const quota = live.detail?.quota_hint;
  const quotaError = !demo && !!thread && quota?.is_quota_error;
  const liveRateLimited = !demo && Boolean((!running && quotaError) || (live.error && (isRateLimitError(live.error) || live.retryAtMs !== undefined)));
  useEffect(() => {
    if (!liveRateLimited) return;
    const existing = getAdapterCooldown(target.node, target.adapter);
    if (!existing || (live.retryAtMs && live.retryAtMs > Date.now() && existing.until !== live.retryAtMs)) {
      markAdapterCooldown(target.node, target.adapter, live.retryAtMs);
    }
  }, [liveRateLimited, live.retryAtMs, target.node, target.adapter]);
  const suggestions = quotaError ? quota.suggested_adapters : [];
  const quotaFallbackAdapter = node.online !== false
    ? suggestions.find(id => node.adapters.some(a => a.id === id && a.online !== false))
    : undefined;
  const currentCooldown = !demo ? getAdapterCooldown(target.node, target.adapter) : undefined;
  const showRateCard = !demo && !running && Boolean(activeRateHit || liveRateLimited);
  const rateUntil = activeRateHit?.until ?? currentCooldown?.until ?? (Date.now() + 15 * 60_000);
  const fallbackAdapter = useMemo(() => {
    if (!showRateCard && !liveRateLimited) return undefined;
    if (quotaFallbackAdapter) {
      const suggested = node.adapters.find(a => a.id === quotaFallbackAdapter && a.online !== false);
      if (suggested && !isAdapterCooling(node.id, suggested.id)) return suggested;
    }
    return pickHealthyFallbackAdapter(node, target.adapter);
  }, [showRateCard, liveRateLimited, quotaFallbackAdapter, node, target.adapter]);
  const fallbackLabel = fallbackAdapter ? agentDisplay(fallbackAdapter.id, fallbackAdapter.display_name) : '';
  const relayedBy = thread ? relayedThreads[threadKey(target, thread)] : undefined;
  const invalidWorkspace = !demo && !thread && Boolean(selection.workspace) && workspaceList !== undefined && !activeWorkspace;

  function startRelay(fallback: MeshAdapter, auto: boolean, blockedPrompt?: string) {
    if (demo) return;
    const recentMsgs = (live.detail?.messages ?? [...earlier, ...rows]).map(m => ({ role: m.role, text: m.text }));
    const rawPrompt = (
      blockedPrompt
      ?? activeRateHit?.prompt
      ?? (lastPromptRef.current?.targetKey === primaryTargetKey ? lastPromptRef.current.prompt : '')
      ?? draft
    ).trim();
    const relayPrompt = buildRelayPrompt(rawPrompt, recentMsgs, label);
    const nextWorkspace = activeWorkspaceId || selection.workspace;
    const toLabel = agentDisplay(fallback.id, fallback.display_name);
    pendingRelayRef.current = {
      node: target.node,
      adapter: fallback.id,
      workspace: nextWorkspace,
      prompt: relayPrompt,
      toLabel,
      auto,
      fromNode: target.node,
      fromAdapter: target.adapter,
      fromThread: thread,
    };
    setRateLimitHit(undefined);
    setActionError('');
    setShowChat(true);
    selectCommander({ node: target.node, adapter: fallback.id, workspace: nextWorkspace, thread: '' });
  }

  useEffect(() => {
    const pending = pendingRelayRef.current;
    if (!pending) return;
    if (demo) { pendingRelayRef.current = undefined; return; }
    const atDest = pending.node === target.node && pending.adapter === target.adapter && !thread;
    if (!atDest) {
      const atOrigin = pending.fromNode === target.node && pending.fromAdapter === target.adapter && pending.fromThread === thread;
      if (pending.arrived || !atOrigin) pendingRelayRef.current = undefined;
      return;
    }
    pending.arrived = true;
    if (!targetFresh) return;
    if (pending.workspace) {
      if (workspaceList === undefined) {
        if (!workspaceError) return;
        pending.workspace = '';
        if (selection.workspace) {
          selectCommander({ node: pending.node, adapter: pending.adapter, workspace: '', thread: '' });
          return;
        }
      } else {
        const matched = matchWorkspace(pending.workspace);
        if (!matched) {
          pending.workspace = '';
          if (selection.workspace) {
            selectCommander({ node: pending.node, adapter: pending.adapter, workspace: '', thread: '' });
            return;
          }
        } else if (matched.id !== selection.workspace) {
          pending.workspace = matched.id;
          selectCommander({ node: pending.node, adapter: pending.adapter, workspace: matched.id, thread: '' });
          return;
        }
      }
    }
    if (blocked || readiness || unbound || hint || uploading) return;
    pendingRelayRef.current = undefined;
    setDraft(pending.prompt);
    sendPrompt(pending.prompt, () => {
      const latest = getState().selection;
      if (latest.node === pending.node && latest.adapter === pending.adapter && latest.thread) {
        setRelayedThreads(prev => ({ ...prev, [threadKey(pending, latest.thread)]: pending.toLabel }));
      }
    }, undefined, { isRelay: true, toLabel: pending.toLabel });
  }, [targetFresh, demo, target.node, target.adapter, thread, selection.workspace, workspaceList, workspaceError, matchWorkspace, blocked, readiness, unbound, hint, uploading]);

  const rateLimitCard = showRateCard && <div class="cmd-rate-card" role="alert">
    <div class="cmd-rate-head">
      <strong>{t('cmdRateLimitTitle', { agent: label, time: formatCooldownTime(rateUntil) })}</strong>
      {activeRateHit && <button type="button" class="cmd-icon-btn" aria-label={t('dismiss')} onClick={() => setRateLimitHit(undefined)}><X size={13}/></button>}
    </div>
    <div class="cmd-rate-actions">
      {fallbackAdapter
        ? <button type="button" class="primary cmd-rate-relay-btn" disabled={!!busy}
            onClick={() => startRelay(fallbackAdapter, false)}>
            ⚡ {t('cmdRateRelayBtn', { agent: fallbackLabel })}
          </button>
        : <span class="muted">{t('cmdRateNoFallback')}</span>}
      <label class="cmd-rate-auto">
        <input type="checkbox" checked={autoSwitch429} onChange={e => toggleAutoSwitch429(e.currentTarget.checked)}/>
        <span>{t('cmdRateAutoSwitch')}</span>
      </label>
    </div>
  </div>;
  const threadAlert = live.error && !isRateLimitError(live.error) && live.retryAtMs === undefined && <div class="cmd-alert">
    <span role="alert">{isOfflineError(live.error) ? offlineHint : live.error}</span>
  </div>;
  const globalSearchButton = <button type="button" class="war-mini-btn" style={{ display: 'inline-flex', flexShrink: 0 }}
    title={wait || t('cmdSearchShortcut')} aria-label={t('globalSearch')} aria-haspopup="dialog"
    aria-keyshortcuts="Control+Shift+F Meta+Shift+F" disabled={!!busy} onClick={openGlobalSearch}>
    <Search size={15}/>{t('globalSearch')}
  </button>;

  function renderSidebar(rawNode: typeof roster[number], target: AgentTarget) {
    const node = {
      ...rawNode,
      adapters: rawNode.adapters.map(entry => ({ ...entry, cooling: !demo && isAdapterCooling(rawNode.id, entry.id) })),
    };
    const agent = sidebarAgent;
    const label = agentDisplay(target.adapter, agent?.display_name);
    const accent = spriteFamily(target.adapter)[1];
    const sidebarThread = focusedExtra?.threadId ?? thread;
    const running = sidebarPage?.threads.some(row => row.id === sidebarThread && row.running);
    const pickMachine = (row: typeof roster[number]) => {
      if (row.id === node.id) return;
      const next = row.adapters.find(entry => entry.id === target.adapter && entry.online !== false)
        ?? row.adapters.find(entry => entry.online !== false) ?? row.adapters[0];
      if (next) pickThread('', '', { node: row.id, adapter: next.id });
    };
    return (
      <aside class="cmd-index" style={{ '--unit': accent }}>
        <div class={'cmd-hero' + (running || sidebarThread ? ' is-active' : '')}>
          <Art family={target.adapter} expression={running ? 'full' : undefined} className="cmd-hero-art"/>
          <div class="cmd-hero-copy">
            <strong title={node.name + ' · ' + label}>{node.name} · {shortAdapter(target.adapter, agent?.display_name)}</strong>
          </div>
          <div class="cmd-quota">
            <UsageBadge health={separate ? undefined : health} loaded={sidebarPage?.threads.length}/>
            {!demo && <ExtensionHost kind="commander_hero_widget" nodeId={node.id} nodeKind={node.kind ?? 'host'} adapterId={target.adapter} extensions={extensions}/>}
            {isEphemeralNode(node) && <span class="cmd-ephem-badge">
              {node.compute?.vram_total_mb ? `${Math.round(((node.compute.vram_used_mb ?? 0) / node.compute.vram_total_mb) * 100)}% VRAM` : 'GPU'}
              {node.ephemeral?.expires_at ? ' · ' + formatTtl(node.ephemeral.expires_at) : ''}
            </span>}
            <RefreshButton className="cmd-icon-btn" aria-label={t('refreshThreads')} title={t('refreshOnly')}
              onClick={refreshSidebar}><RefreshCw size={15}/></RefreshButton>
          </div>
        </div>
        <header class="cmd-heading">
          <div class="cmd-switches" ref={switches}>
            <div class="cmd-switch-group">
              <span class="cmd-switch-label" aria-hidden="true">{t('engine')}</span>
              {node.adapters.length <= 3 ? <SegmentedSwitch kind="engine" label={t('engines')} accent={accent}
                active={Math.max(0, node.adapters.findIndex(entry => entry.id === target.adapter))} count={node.adapters.length}>
                {node.adapters.map(({ id, display_name, cooling }) => {
                  const name = shortAdapter(id, display_name);
                  return <button key={id} type="button" aria-pressed={id === target.adapter} title={name} aria-label={name}
                    data-token={engineToken[id]} data-cooling={cooling || undefined}
                    disabled={sidebarLocked} onClick={() => { if (id !== target.adapter) pickThread('', '', { ...target, adapter: id }); }}>
                    <span>{name}</span>
                    {cooling && <em class="cmd-cool-tag">{t('cmdCooling')}</em>}
                  </button>;
                })}
              </SegmentedSwitch> : <div class="cmd-pill-strip is-engine" role="group" aria-label={t('engines')}>
                {node.adapters.map(({ id, display_name, online, cooling }: MeshAdapter & { cooling?: boolean }) => {
                  const name = shortAdapter(id, display_name);
                  return <button key={id} type="button" title={name} aria-label={name} data-token={engineToken[id]}
                    data-online={online !== false} data-cooling={cooling || undefined} aria-pressed={id === target.adapter}
                    disabled={sidebarLocked} onClick={() => { if (id !== target.adapter) pickThread('', '', { ...target, adapter: id }); }}>
                    <i aria-hidden="true"/><span>{name}</span>
                    {cooling && <em class="cmd-cool-tag">{t('cmdCooling')}</em>}
                  </button>;
                })}
              </div>}
              {mesh?.local_setup === true && !demo && <button type="button" class="cmd-slot-add" disabled={sidebarOffline} title={sidebarOffline ? sidebarHint : undefined} onClick={onManage}>{t('addAgent')}</button>}
            </div>
            {(roster.length > 1 || computeOnly.length > 0) && <div class="cmd-switch-group cmd-host-row">
              <span class="cmd-switch-label" aria-hidden="true">{t('machine')}</span>
              {roster.length === 1 ? <span class="cmd-host-single" aria-current="true" data-online={nodeIsOnline(node)} title={node.name}>
                <i aria-hidden="true"/><span>{node.name}</span>
              </span> : roster.length === 2 ? <SegmentedSwitch kind="host" label={t('machines')}
                active={Math.max(0, roster.indexOf(node))} count={roster.length}>
                {roster.map(row => <button key={row.id} type="button" data-online={nodeIsOnline(row)} aria-pressed={row.id === node.id} disabled={sidebarLocked}
                  onClick={() => pickMachine(row)} title={row.name}><i aria-hidden="true"/><span>{row.name}</span></button>)}
              </SegmentedSwitch> : <div class="cmd-pill-strip is-host" role="group" aria-label={t('machines')}>
                {roster.map(row => {
                  const hasAlert = [...allThreads.entries()].some(([k, t]) => !t.redirect && t.approvals.length > 0 && k.startsWith(`["${row.id}",`));
                  return <button key={row.id} type="button" data-online={nodeIsOnline(row)} aria-pressed={row.id === node.id} disabled={sidebarLocked}
                    onClick={() => pickMachine(row)}>
                    <i aria-hidden="true"/>{row.name}
                    {hasAlert && <b class="cmd-pill-alert" aria-label={t('pending')}/>}
                  </button>;
                })}
                {computeOnly.map(row => <span key={row.id} class="cmd-compute-tag" title={t('computeOnly', { name: row.name })}>
                  {row.name} {t('onlyCompute')}
                </span>)}
              </div>}
              <button type="button" class="cmd-slot-add cmd-add-host" title={demo ? t('simulated') : t('connectPc')} aria-label={t('addDeviceLabel')}
                disabled={demo} onClick={onAddNode}><Plus size={12}/>{roster.length === 1 ? t('connectDevice') : t('connect')}</button>
            </div>}
          </div>
        </header>
        <div class={'cmd-actions' + (searchOpen ? ' is-searching' : '')}>
          {!searchOpen
            ? <button type="button" class="cmd-new" disabled={sidebarLocked} title={sidebarLocked ? t('splitPaneBusy') : undefined} onClick={() => pickThread('')}><Plus size={15}/><span>{t('cmdNewChat')}</span></button>
            : <div class="cmd-search-wrap"><Search size={14} aria-hidden="true"/><input ref={searchInput} class="cmd-search" type="search"
                aria-label={t('searchThreads')} placeholder={t('searchHint')} value={search}
                onInput={e => setSearch(e.currentTarget.value)}
                onKeyDown={e => { if (e.key === 'Escape') { setSearchOpen(false); setSearch(''); } }}/>
                <div class="cmd-search-scope" role="group" aria-label={t('searchThreads')}>
                  <button type="button" aria-pressed="true">{t('cmdSearchLocal')}</button>
                  <button type="button" disabled={!!busy} title={wait || t('cmdSearchShortcut')} onClick={() => {
                    setSearchOpen(false);
                    setSearch('');
                    openGlobalSearch();
                  }}>{t('cmdSearchAll')}</button>
                </div>
              </div>}
          <button type="button" class="cmd-find" title={searchOpen ? t('closeSearch') : t('searchThreads')} aria-expanded={searchOpen} aria-label={searchOpen ? t('closeSearch') : t('searchThreads')}
            onClick={() => { const next = !searchOpen; setSearchOpen(next); setSearch(''); if (next) requestAnimationFrame(() => searchInput.current?.focus()); }}>
            {searchOpen ? <X size={16}/> : <Search size={16}/>}
          </button>
        </div>
        <div class="cmd-viewbar" role="group" aria-label={t('groupBy')}>
          <button type="button" aria-pressed={!byProject} onClick={() => setByProject(false)}><Clock size={12}/>{t('recent')}</button>
          <button type="button" aria-pressed={byProject} onClick={() => setByProject(true)}><FolderKanban size={12}/>{t('byProject')}</button>
          {pendingCount > 0 && <span class="cmd-row-alert">{t('waitingCount', { count: pendingCount })}</span>}
          <small>{!sidebarPage && listError ? '—' : t('threadCount', { count: listed?.length ?? 0 })}</small>
        </div>
        {listErrors.map(message => <p key={message} class="cmd-live-err" role="status" title={message}>
          {readHint(message)} <button type="button" onClick={refreshSidebar}>{t('retry')}</button>
        </p>)}
        {!!listed?.length && (isOfflineError(listError) || isOfflineError(indexError)) &&
          <p class="cmd-live-err" role="status">{sidebarHint}</p>}
        <div class="cmd-threads">
          {listStatus && !(byProject && groups.length > 0 && (listStatus === 'emptyThreads' || listStatus === 'noMatch')) &&
            <p class="cmd-empty-list" role="status">{listStatus === 'agentOffline' ? sidebarHint : t(listStatus)}</p>}
          {!byProject ? (listed ?? []).map(renderThreadRow) : groups.map(([gid, group]) => {
            const title = wsName(gid) || (gid ? t('otherProjects') : t('defaultWorkspace'));
            const isClosed = Boolean(collapsed[gid]);
            return <div key={gid || '_default'} class="cmd-group">
              <div class="cmd-group-head">
                <button type="button" class="cmd-group-toggle" aria-expanded={!isClosed}
                  onClick={() => setCollapsed(c => ({ ...c, [gid]: !c[gid] }))}>
                  {isClosed ? <ChevronRight size={13}/> : <ChevronDown size={13}/>}
                  <strong>{title}</strong>
                  <span>{group.length}</span>
                </button>
                <button type="button" class="cmd-group-new" aria-label={t('newIn', { title })} title={sidebarLocked ? t('splitPaneBusy') : t('newIn', { title })}
                  disabled={sidebarLocked} onClick={() => pickThread('', gid)}><Plus size={14}/></button>
              </div>
              {!isClosed && <div class="cmd-group-list">{group.map(renderThreadRow)}</div>}
            </div>;
          })}
          {byProject && !focusedExtra && capabilities.workspaces && <button type="button" class="war-mini-btn cmd-more-btn" disabled={blocked} title={blockHint} onClick={() => openProject()}><Plus size={12}/>{t('newProject')}</button>}
          {sidebarPage?.next_cursor != null && <button type="button" class="war-mini-btn cmd-more-btn" disabled={more} title={more ? t('loadingMore') : undefined} onClick={() => void loadMore()}>{more ? t('loadingMore') : t('moreThreads')}</button>}
        </div>
      </aside>
    );
  }

  return <>
    <div class={(showChat ? 'commander war-deck chat-open' : 'commander war-deck')
      + (isSplit ? ' is-split' : '') + (!mobile && indexCollapsed ? ' is-index-collapsed' : '')}
      data-chat={showChat ? 'true' : 'false'} data-split={cols} style={{ '--unit': accent }}>
      {renderSidebar(sidebarNode, sidebarTarget)}
      <div class="cmd-split-grid" data-cols={cols}>
      <article class={'cmd-chat' + (isSplit && focusedPaneId === 'primary' ? ' is-focused' : '')}
        data-pane-id="primary" data-focused={focusedPaneId === 'primary' ? 'true' : 'false'}
        aria-label={t('messages')}
        onMouseDown={() => { if (isSplit) onFocusPane('primary'); }}
        onFocusCapture={() => { if (isSplit) onFocusPane('primary'); }}
        onDragOver={event => {
          if (!event.dataTransfer?.types.includes('Files')) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = canAttach ? 'copy' : 'none';
        }}
        onDrop={event => {
          const files = Array.from(event.dataTransfer?.files ?? []);
          if (!files.length) return;
          event.preventDefault();
          void addFiles(files);
        }}>
        <header class={canOpenTerminal || mobile || indexCollapsed ? 'conversation-header row wrap' : 'conversation-header'}>
          <button class="cmd-back" type="button" aria-label={t('backThreads')} onClick={() => setShowChat(false)}><ArrowLeft size={17}/></button>
          {!mobile && <button class="cmd-icon-btn cmd-index-toggle" type="button" aria-label={t('splitToggleIndex')}
            aria-expanded={!indexCollapsed} title={t('splitToggleIndex')} onClick={onToggleIndex}>
            <ChevronRight size={15} class={indexCollapsed ? undefined : 'is-flipped'}/>
          </button>}
          <div class="cmd-chat-title">
            <h3>{live.detail?.title || listedThread?.title || (thread ? t('threadInfo') : t('newThread', { node: node.name, label }))}</h3>
            <small>{node.name} · {label}{activeWorkspaceName ? ' · ' + activeWorkspaceName : ''}{demo ? t('simulated') : ''}</small>
          </div>
          {(mobile || indexCollapsed) && globalSearchButton}
          {isSplit && <span class="badge cmd-focus-badge" aria-hidden={focusedPaneId !== 'primary'}>{t('splitFocused')}</span>}
          {tree && !demo && <WorktreeBadge key={scope + tree.task_id} target={target} tree={tree}
            workspace={activeWorkspaceId} disabled={gitDisabled} busy={busy === 'git'} allowForce={!primaryRaceMeta} run={runGit}
            removed={treeRemoved}/>}
          {activeWorkspaceId && <button type="button" class="war-mini-btn" aria-pressed={diffOpen && !patch.seq}
            onClick={() => rowProps.openDiff({})}>{t('gitChanges')}</button>}
          {maxCols >= 2 && <button type="button" class="war-mini-btn cmd-split-btn" aria-pressed={isSplit}
            onClick={onToggleSplit}>{isSplit ? t('splitCount', { count: cols }) : t('splitOpen')}</button>}
          {maxCols >= 3 && isSplit && cols < maxCols && <button type="button" class="war-mini-btn cmd-split-btn"
            aria-label={t('splitAddPane')} title={t('splitAddPane')} onClick={onAddPane}><Plus size={13}/></button>}
          {thread && live.detail?.usage_summary && <span class="badge cmd-usage-pill">{formatUsageCapsule(live.detail.usage_summary)}</span>}
          <span class="cmd-badge" data-online={!unavailable && !readiness}>{readiness || (unavailable ? t('cmdOffline') : running ? t('running') : (health?.online ?? agent?.online) === true ? t('cmdOnline') : t('unconfirmed'))}</span>
          {((!mobile && mesh?.can_open_workspace && node.id === mesh.self?.id && activeWorkspace?.id)
            || canOpenTerminal || (thread && !demo && checkpoint != null) || canOpenMade || canVerify || canPreview
            || (repo?.git && !demo && activeWorkspaceId) || (thread && !demo) || (!mobile && !demo) || canCompare || thread) && (
            <div class="cmd-more-wrap" ref={moreMenuRef}>
              <button type="button" class="war-mini-btn cmd-more-trigger" aria-haspopup="menu" aria-expanded={moreOpen}
                aria-label={t('cmdMoreTools')} title={t('cmdMoreTools')} onClick={() => setMoreOpen(v => !v)}>···</button>
              {moreOpen && <div class="cmd-more-menu" role="menu" aria-label={t('cmdMoreTools')}>
                {!mobile && mesh?.can_open_workspace && node.id === mesh.self?.id && activeWorkspace?.id &&
                  <select class="war-mini-btn cmd-more-select" aria-label={t('openIn')} disabled={!!busy} title={busy ? t('cmdBusy') : undefined} value="" onChange={event => {
                    const dest = event.currentTarget.value;
                    event.currentTarget.value = '';
                    void act('open', () => post('/api/local/open-workspace', { workspace_id: activeWorkspace.id, target: dest }),
                      () => setActionError(t('openFailed')));
                  }}>
                    <option value="" disabled>{t('openIn')}</option>
                    <option value="vscode">{t('openCode')}</option>
                    <option value="cursor">{t('openCursor')}</option>
                    <option value="antigravity">{t('openAgy')}</option>
                    <option value="terminal">{t('openTerminal')}</option>
                    <option value="explorer">{t('openExplorer')}</option>
                  </select>}
                {canOpenTerminal && <button type="button" role="menuitem" class="cmd-more-item" aria-haspopup="dialog"
                  title={t('terminalTitle')} onClick={() => setTerminalScope(terminalTarget)}>{t('terminalTitle')}</button>}
                {thread && !demo && checkpoint != null && <button type="button" role="menuitem" class="cmd-more-item"
                  title={t('checkpointTitle', { seq: checkpoint })} onClick={() => { setMoreOpen(false); rowProps.openDiff({ seq: checkpoint }); }}>
                  <Clock size={13}/>{t('checkpointTitle', { seq: checkpoint })}
                </button>}
                {canOpenMade && <button type="button" role="menuitem" class="cmd-more-item" aria-haspopup="dialog"
                  title={t('madeTitle')} onClick={() => setMadeScope(scope)}>{t('madeOpen')}</button>}
                {canVerify && <button type="button" role="menuitem" class="cmd-more-item" aria-haspopup="dialog"
                  onClick={() => setVerifyOpen(diffScope)}>{t('cmdVerify')}
                  {verifyLocked(roundIdx, result, circuitBroken) ? <span class="badge danger">{t('cmdVerifyHuman')}</span>
                    : result?.next_step === 'verified_green' && <span class="badge good">{t('cmdVerifyGreen')}</span>}
                </button>}
                {canPreview && <button type="button" role="menuitem" class="cmd-more-item" aria-haspopup="dialog"
                  onClick={() => setPreviewOpen(diffScope)}>{t('cmdPreview')}</button>}
                {repo?.git && !demo && activeWorkspaceId && <button type="button" role="menuitem" class="cmd-more-item" aria-haspopup="dialog"
                  disabled={blocked} onClick={() => setHygiene(diffScope)}>{t('treeHygiene')}</button>}
                {thread && !demo && <button type="button" role="menuitem" class="cmd-more-item cmd-handoff-btn" disabled={blocked}
                  title={blockHint || t('handoffTitle')} onClick={() => { setMoreOpen(false); openHandoff(); }}><ArrowLeftRight size={13}/>{t('handoffOpen')}</button>}
                {!mobile && !demo && <button type="button" role="menuitem" class="cmd-more-item cmd-fanout-btn" disabled={Boolean(busy)}
                  title={wait || t('fanoutTitle')} onClick={() => { setMoreOpen(false); onOpenFanout({ workspaceId: activeWorkspaceId, workspaceName: activeWorkspaceName }); }}><Route size={13}/>{t('fanoutOpen')}</button>}
                {canCompare && <button type="button" role="menuitem" class="cmd-more-item"
                  onClick={() => { setPatch(undefined); onCloseSplitDiff(); setCompareOpen(true); }}>{t('raceCompareDiffs')}</button>}
                {thread && <button type="button" role="menuitem" class="cmd-more-item" title={blockHint || t('exportThread')}
                  disabled={blocked} onClick={() => { setRedact(true); setExportOpen(true); }}>{t('exportThread')}</button>}
              </div>}
            </div>
          )}
          {isSplit && <button type="button" class="cmd-icon-btn" aria-label={t('splitClosePane')}
            title={closePrimaryBusy ? t('splitPaneBusy') : t('splitClosePane')}
            disabled={closePrimaryBusy} onClick={onClosePrimary}><X size={15}/></button>}
        </header>
        {readiness && <div class="cmd-alert">
          <span role="alert">{label} · {readiness}</span>
          <button type="button" class="cmd-quota-switch" onClick={() => { location.hash = '#settings/agents'; }}>{t('cmdGoSettings')}</button>
          <button type="button" class="cmd-quota-switch" disabled={probing} onClick={retryProbe}>{t('cmdRetryProbe')}</button>
        </div>}
        {primaryRaceMeta && !demo && thread && <Suspense fallback={null}>
          <RaceBar key={JSON.stringify([target.node, target.adapter, primaryRaceMeta.taskId, activeWorkspaceId || primaryRaceMeta.parentWorkspaceId])}
            target={target} workspaceId={activeWorkspaceId || primaryRaceMeta.parentWorkspaceId}
            raceMeta={primaryRaceMeta} disabled={gitDisabled} epoch={epoch}
            onDiff={() => rowProps.openDiff({})} onNotice={setTreeNotice} onError={setActionError}
            onCleaned={msg => {
              onClearPrimaryRace();
              refreshWorkspaces();
              setListRefresh(n => n + 1);
              if (isCurrent()) choose('', '');
              setTreeNotice(msg);
            }}/>
        </Suspense>}
        <div class="cmd-turns" ref={feed} onLoadCapture={scrollToEnd} onScroll={event => {
          const box = event.currentTarget;
          pinned.current = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
        }}>
          {detailError && <div class="cmd-alert"><span role="alert" title={detailError}>{isOfflineError(detailError) ? offlineHint : readHint(detailError)}</span>
            <button type="button" class="cmd-quota-switch" onClick={() => setDetailRefresh(v => v + 1)}><RefreshCw size={12}/> {t('cmdReconnect')}</button>
          </div>}
          {relayedBy && <div class="cmd-relay-banner" role="status">
            <Sparkles size={13}/><span>{running ? t('cmdRelaying', { agent: relayedBy }) : t('cmdRelayedDone', { agent: relayedBy })}</span>
          </div>}
          {loading && !live.detail && <p class="cmd-caption">{t('reading')}</p>}
          {!earlier.length && !rows.length && !loading && !detailError && <div class="cmd-empty war-empty">
            <Art family={target.adapter} expression="full" className="war-watermark"/>
            <Sparkles size={22}/>
            <h3>{t('buildToday')}</h3>
            <p>{t('sendDirect')} {node.name} · {label}{capabilities.media ? t('mediaHint') : t('period')}</p>
            {!thread && (workspaces.length === 0 && capabilities.workspaces
              ? <button type="button" class="primary cmd-empty-new-proj" disabled={blocked} title={blockHint || t('newProject')}
                  onClick={() => openProject()}><Plus size={15}/>{t('newProject')}</button>
              : <label class="cmd-project">
                  <FolderKanban size={16}/><span>{t('existingProject')}</span>
                  <select aria-label={t('pickProject')} value={selection.workspace} disabled={Boolean(busy)}
                    onChange={e => { pendingRelayRef.current = undefined; selectCommander({ ...target, workspace: e.currentTarget.value, thread: '' }); }}>
                    <option value="">{workspaces.length ? t('defaultWorkspace') : t('noProjects')}</option>
                    {workspaces.map(w => <option key={w.id} value={w.id} title={w.path}>{w.path ? `${w.name} — ${w.path}` : w.name}</option>)}
                  </select>
                  {capabilities.workspaces && <button type="button" class="cmd-icon-btn" title={blockHint || t('newProject')} aria-label={t('newProject')}
                    disabled={blocked} onClick={() => openProject()}><Plus size={15}/></button>}
                </label>)}
          </div>}
          <EarlierMessages key={key} rows={earlier} {...rowProps} lastReply={lastReply} onSecondLook={openSecondLook}/>
          {rows.map((message, index) => <MessageRow key={key + ':' + (earlier.length + index)} streaming={running && index === rows.length - 1}
            message={message} {...rowProps} onSecondLook={earlier.length + index === lastReply ? openSecondLook : undefined}/>)}
          {thread && !demo && <TurnDiff key={key + ':diff'} target={target} thread={thread} event={live.checkpoint}
            seq={checkpoint} running={running} revision={live.revision}
            recovery={recovery} busy={busy === 'git'} disabled={gitDisabled} run={runGit} openDiff={rowProps.openDiff}
            onLayout={scrollToEnd} onRestored={syncAfterRestore}/>}
          <Artifacts artifacts={artifacts} node={target.node} preview={artifact.open}/>
          {live.approvals.map(approval => <ApprovalCard key={approval.request_id} approval={approval} busy={blocked} busyHint={blockHint}
            confirm={target.adapter === 'pi-rpc'} answer={decision => {
              if (!blocked && isCurrent()) void act('approval', () => submitApproval(target, thread, epoch, approval, decision));
            }}/>)}
          {rateLimitCard}
          {threadAlert}
        </div>
        <div class="cmd-dock">
          {invalidWorkspace && <div class="cmd-alert">
            <span role="alert">{t('cmdInvalidWorkspace')}</span>
            <button type="button" class="cmd-quota-switch" onClick={() => { pendingRelayRef.current = undefined; selectCommander({ ...target, workspace: '', thread: '' }); }}>{t('cmdFallbackDefaultDir')}</button>
          </div>}
          {unbound && <div class="row wrap">
            <span role="alert">{t('cmdUnbound')}</span>
            <select aria-label={t('pickProject')} value="" disabled={!!busy}
              onChange={e => setBinding({ scope, id: e.currentTarget.value })}>
              <option disabled value="">{t('pickProject')}</option>
              {workspaces.map(w => <option key={w.id} value={w.id} title={w.path}>{w.path ? `${w.name} — ${w.path}` : w.name}</option>)}
            </select>
            {capabilities.workspaces && <button type="button" disabled={blocked} onClick={() => openProject(true)}>+ {t('newProject')}</button>}
            <button type="button" onClick={() => { pendingRelayRef.current = undefined; selectCommander({ ...target, workspace: '', thread: '' }); }}>{t('cmdFallbackDefaultDir')}</button>
          </div>}
          {exportFile && <div class="cmd-alert" role="status">{t('cmdExportReady', { file: exportFile })}</div>}
          {treeNotice && <div class="cmd-alert">
            <span role="status">{treeNotice}</span>
            <button type="button" aria-label={t('dismiss')} onClick={() => setTreeNotice('')}><X size={14}/></button>
          </div>}
          {hint && <div class="cmd-alert">
            <span role="status">{hint}</span>
            {(repo?.error || repo?.unborn) && <button type="button" aria-label={t('retry')} onClick={retryRepo}><RefreshCw size={13}/></button>}
            {isolate && <button type="button" class="cmd-quota-switch" onClick={() => setIsolated(false)}>{t('cmdDisableIsolation')}</button>}
          </div>}
          {(actionError || mediaError) && <div class="cmd-alert">
            <span role="alert">{actionError || mediaError}</span>
            <button type="button" aria-label={t('dismiss')} onClick={() => { setActionError(''); setMediaError(''); }}><X size={14}/></button>
          </div>}
          {modelError && supportsModels && <small class="cmd-effort-hint" role="status">{t('modelError', { error: modelError })}</small>}
          {ctxError && !ctxOpen && <div class="cmd-alert">
            <span role="alert">{ctxError}</span>
            <button type="button" aria-label={t('dismiss')} onClick={() => setCtxError('')}><X size={14}/></button>
          </div>}
          {caret >= 0 && !ctxOpen && !blocked && (!running || steer) && /[@/]/.test(draft) && <div class="row wrap">
          {triggerMatch && caret === draft.length && <div class="cmd-ctx-suggest" role="group" aria-label={t('cmdCtxSuggest')}>
            {triggerMatch.providers.map(option => <button key={option.id} type="button" disabled={ctxLoading}
              title={ctxLoading ? t('cmdCtxFetching') : option.context_provider.description || option.context_provider.label}
              onClick={() => chooseProvider(option)}>
              <span>{option.context_provider.trigger}</span>
              <small>{triggerMatch.query || option.context_provider.label}</small>
            </button>)}
          </div>}
          {!provider && <Suspense fallback={null}><ComposerSuggest key={scope} target={target} workspace={activeWorkspace?.id || activeWorkspaceId}
            draft={draft} caret={caret} input={composer} local={!!mesh?.local_setup && !demo} close={() => setCaret(-1)} choose={value => {
              if (!isCurrent() || draftRef.current !== draft) return;
              stagedDraftRef.current = undefined; setDraft(value); setCaret(-1);
            }}/></Suspense>}
          </div>}
          {ctxOpen && activeCtxProvider && <div class="cmd-ctx-pop" role="region" aria-label={t('cmdCtxAttach')}>
            <form class="cmd-ctx-form" onSubmit={event => {
              event.preventDefault();
              void fetchContext(activeCtxProvider, ctxQuery);
            }}>
              <select aria-label={t('cmdCtxProvider')} value={activeCtxProvider.id} disabled={ctxLoading}
                onChange={e => setCtxProviderId(e.currentTarget.value)}>
                {contextProviders.map(provider => <option key={provider.id} value={provider.id}>
                  {provider.context_provider.trigger} · {provider.context_provider.label}
                </option>)}
              </select>
              <input autoFocus type="text" aria-label={t('cmdCtxQuery')} value={ctxQuery} disabled={ctxLoading}
                placeholder={t('cmdCtxQueryPlaceholder')}
                onInput={e => setCtxQuery(e.currentTarget.value)}
                onKeyDown={e => { if (e.key === 'Escape') { setCtxOpen(false); setCtxError(''); } }}/>
              <button type="submit" class="primary" title={ctxLoading ? t('cmdCtxFetching') : !ctxQuery.trim() ? t('cmdContextQueryRequired') : blockHint} disabled={ctxLoading || !ctxQuery.trim() || !canAttachContext}>
                {ctxLoading ? t('cmdCtxFetching') : t('cmdCtxFetch')}
              </button>
              <button type="button" aria-label={t('close')} onClick={() => { setCtxOpen(false); setCtxError(''); }}>
                <X size={13}/>
              </button>
            </form>
            {ctxError && <p class="cmd-ctx-err" role="alert">{ctxError}</p>}
          </div>}
          {attachedContexts.length > 0 && <div class="cmd-staged cmd-ctx-staged" role="group" aria-label={t('cmdCtxList')}>
            {attachedContexts.map(item => <span key={item.key} class="cmd-staged-chip" title={`${item.trigger} · ${item.source}`}>
              <button type="button" class="cmd-ctx-chip-btn" aria-expanded={ctxPreviewKey === item.key}
                aria-label={t('cmdCtxPreview', { title: item.title })}
                onClick={() => setCtxPreviewKey(cur => (cur === item.key ? '' : item.key))}>
                <small>{item.trigger}</small><em>{item.title}</em>
              </button>
              <button type="button" disabled={Boolean(busy)} title={wait} aria-label={t('cmdCtxRemove', { title: item.title })}
                onClick={() => {
                  const next = extContextsRef.current?.scope === scope
                    ? { scope, rows: extContextsRef.current.rows.filter(row => row.key !== item.key) }
                    : extContextsRef.current;
                  extContextsRef.current = next;
                  setExtContexts(next);
                  if (ctxPreviewKey === item.key) setCtxPreviewKey('');
                }}>
                <X size={12}/>
              </button>
            </span>)}
          </div>}
          {previewContext && <div class="cmd-ctx-preview" role="region" aria-label={previewContext.title}>
            <div class="row spread wrap">
              <strong>{previewContext.title}</strong>
              <small class="muted">{previewContext.trigger} · {previewContext.source}</small>
            </div>
            <pre class="cmd-ctx-preview-body">{previewContext.snippet}</pre>
          </div>}
          {attachments.length > 0 && <div class="cmd-staged" role="group" aria-label={t('selectedFiles')}>
            {attachments.map(row => <span key={row.media_id} class="cmd-staged-chip" title={row.name}>
              <em>{row.name}</em><small>{attachmentSize(row.size)}</small>
              <button type="button" disabled={Boolean(busy)} title={wait} aria-label={t('removeFile', { name: row.name })}
                onClick={() => setMedia(old => old?.scope === scope ? { scope, rows: old.rows.filter(item => item.media_id !== row.media_id) } : old)}>
                <X size={12}/>
              </button>
            </span>)}
          </div>}
          {(!demo || (supportsModels && !!catalog?.models.length)) && <div class="cmd-turn-tools">
            {!demo && <PolicySelector value={executionPolicy} onChange={setPolicy} disabled={blocked || running}
              policySupport={policySupport}
              inWorktree={inWorktree} canFullAccess={canFullAccess}/>}
            {showIsolation && <label class="cmd-isolate">
              <input type="checkbox" role="switch" checked={isolated} disabled={blocked || !!draftTree}
                onChange={e => setIsolated(e.currentTarget.checked)}/>{t('isolatedWorktree')}
            </label>}
            {supportsModels && !!catalog?.models.length && <ModelPicker catalog={catalog} model={model} effort={effort}
              disabled={blocked || running} change={setModelChoice}/>}
          </div>}
          <form onSubmit={event => { event.preventDefault(); send(); }}>
            {contextProviders.length > 0 && !demo && <button type="button" class="cmd-attach cmd-ctx-btn"
              title={blockHint || (running ? t('cmdWaitTurn') : t('cmdCtxAttach'))} aria-label={t('cmdCtxAttach')} aria-expanded={ctxOpen}
              disabled={!canAttachContext}
              onClick={() => { setCtxError(''); setCtxOpen(open => !open); }}>
              <span class="cmd-ctx-at" aria-hidden="true">@</span>
            </button>}
            {capabilities.media && <label class="cmd-attach" title={blockHint || (running ? t('cmdWaitTurn') : uploading ? t('uploading') : t('addAttachment'))}>
              <Paperclip size={18}/>
              <input type="file" multiple disabled={!canAttach} onChange={event => {
                const files = Array.from(event.currentTarget.files ?? []);
                event.currentTarget.value = '';
                void addFiles(files);
              }}/>
            </label>}
            <div class="cmd-input-wrap" style={{ minWidth: 0 }}>
              <div class="cmd-input-mirror" aria-hidden="true">{draft ? draft + (draft.endsWith('\n') ? ' ' : '') : placeholder}</div>
              <textarea ref={composer} rows={1} wrap="soft" title={inputHint}
                style={{ minWidth: 0, maxWidth: '100%', overflowX: 'hidden', overflowWrap: 'anywhere', whiteSpace: 'pre-wrap' }} value={draft} aria-label={t('prompt')}
                placeholder={placeholder}
                aria-describedby={restart ? 'steer-restart-hint' : undefined}
                disabled={!!busy || (!readiness && (unavailable || (running && !steer)))} onInput={event => {
                  stagedDraftRef.current = undefined; setDraft(event.currentTarget.value); setCaret(event.currentTarget.selectionStart);
                }}
                onClick={e => setCaret(e.currentTarget.selectionStart)}
                onKeyUp={e => { if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) setCaret(e.currentTarget.selectionStart); }}
                onPaste={event => {
                  if (!canAttach || !event.clipboardData) return;
                  const images = Array.from(event.clipboardData.files).filter(file => file.type.startsWith('image/'));
                  if (!images.length) return;
                  if (!event.clipboardData.getData('text/plain')) event.preventDefault();
                  void addFiles(images);
                }}
                onKeyDown={event => {
                  if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
                  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); send(); return; }
                  const el = event.currentTarget;
                  if (!provider || event.altKey || event.shiftKey || event.ctrlKey || event.metaKey
                    || el.selectionStart !== caret || el.selectionEnd !== caret || el.value !== draft) return;
                  if (event.key === 'Escape') setCaret(-1);
                  else if (event.key === 'Enter') chooseProvider(provider);
                  else return;
                  event.preventDefault();
                }}/>
            </div>
            <div class="compose-actions row">
              {!blocked && (!running || steer) && tab === 'commander' && mesh && <Suspense fallback={null}>
                <VoiceButton key={scope + epoch + mesh.local_setup} local={!!mesh.local_setup && !demo} insert={fillPrompt} error={setActionError}
                  render={(title, listening, pending, toggle) => <button type="button" class="cmd-attach" title={pending ? t('cmdBusy') : title}
                    aria-label={title} aria-pressed={listening} disabled={pending} onClick={toggle}>
                    {listening ? <Square size={16}/> : <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                      <path d="M9 5a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0zM5 11a7 7 0 0 0 14 0M12 18v4M8 22h8"/>
                    </svg>}
                  </button>}/>
              </Suspense>}
              {running && <button type="button" class="cmd-stop" aria-label={t('stopTurn')} title={canControl ? t('stop') : blockHint || t('readFirst')} disabled={!canControl} onClick={() => {
                if (canControl && isCurrent()) void act('stop', async () => {
                  await controlSelectedTurn(target, thread, 'stop');
                  await syncAfterControl();
                });
              }}><Square size={15}/></button>}
              <button type="submit" aria-label={running ? t('steer') : t('send')} title={!canSend ? sendHint : running ? t('steer') : t('send')} disabled={!canSend}>
                <ArrowUp size={18}/>
              </button>
            </div>
          </form>
          {restart && <small id="steer-restart-hint" class="cmd-effort-hint">{t('restartHint')}</small>}
        </div>
      </article>
      {extraPanes.map(pane => <Suspense key={pane.paneId} fallback={<article class="cmd-chat cmd-split-pane"/>}>
        <SplitAgentPane key={pane.revision ?? 0} pane={pane} epoch={epoch} focused={focusedPaneId === pane.paneId} diffActions={splitActions.current}
          activeDiff={splitDiff?.paneId === pane.paneId ? splitDiff : undefined} reviews={reviews}
          canClose={cols > 1} nodes={splitRoster} demo={demo} isolated={isolated}
          initialLocal={getPaneLocal(pane.paneId)} ApprovalView={ApprovalCard} submitApproval={submitApproval}
          onFocus={() => onFocusPane(pane.paneId)}
          onChange={(next, expected) => onUpdatePane(pane.paneId, next, expected)}
          onClose={() => onClosePane(pane.paneId)}
          onSetIsolated={setIsolated}
          onSendingChange={active => onPaneSending(pane.paneId, active)}
          onLocalChange={local => onPaneLocal(pane.paneId, local)}
          onStatusChange={status => onPaneStatus(pane.paneId, status)}
          onClearRetry={expected => onClearPaneRetry?.(pane.paneId, expected)}
          onOpenDiff={req => { setCompareOpen(false); setPatch(undefined); onOpenSplitDiff(req); }}
          onNotice={onNotice} onOpenHandoff={onOpenHandoff}/>
      </Suspense>)}
      </div>
      {compareOpen && canCompare && <RaceDiffCompareDialog targets={raceCompareTargets} epoch={epoch}
        close={() => setCompareOpen(false)} onOpenFull={item => {
          if (!item.canOpenFull || !item.workspaceId) return;
          if (item.isPrimary && (!activeWorkspaceId || activeWorkspaceId !== item.workspaceId)) return;
          setCompareOpen(false);
          if (item.isPrimary) {
            rowProps.openDiff({});
          } else {
            setPatch(undefined);
            onOpenSplitDiff({
              paneId: item.paneId, epoch, target: item.target, workspaceId: item.workspaceId, thread: item.thread,
              tree: { task_id: item.raceMeta.taskId, branch: item.raceMeta.branch }, request: {},
            });
          }
        }}/>}
      {canVerify && verifyActive && <Suspense fallback={null}>
        <VerifyModal key={diffScope} target={target} workspaceId={activeWorkspaceId} threadId={thread}
          roundIdx={roundIdx} circuitBroken={circuitBroken} result={result}
          close={() => setVerifyOpen('')} canSendRepair={canSendToThread}
          onSyncState={(idx, broken) => updateVerify({ roundIdx: idx, circuitBroken: broken,
            result: idx === roundIdx && broken === circuitBroken ? result : undefined })}
          onResult={next => updateVerify(next?.next_step === 'verified_green' ? { roundIdx: 0, result: next } : {
            roundIdx: next?.round_idx ?? roundIdx, result: next,
            circuitBroken: circuitBroken || next?.next_step === 'circuit_broken_needs_human',
          })}
          onReset={() => updateVerify({ roundIdx: 0 })}
          onSendRepair={(repairPrompt, nextRound) => {
            setVerifyOpen('');
            // A delivery callback keeps the composer's draft and attachments out of this turn.
            sendPrompt(repairPrompt, () => {
              if (isCurrent()) updateVerify({ roundIdx: nextRound });
            });
          }}/>
      </Suspense>}
      {canPreview && previewOpen === diffScope && <Suspense fallback={null}>
        <LivePreviewDrawer key={previewPortBase} portBase={previewPortBase} close={() => setPreviewOpen('')}
          onSendToThread={canSendToThread ? text => sendPrompt(text, () => {}) : undefined}/>
      </Suspense>}
      {hygiene === diffScope && !demo && <Suspense fallback={null}>
        <WorktreeHygieneDrawer target={target} workspaceId={activeWorkspaceId} localSetup={localSetup} demo={demo}
          disabled={gitDisabled} busy={busy === 'git'} run={runGit}
          activeTask={tree?.task_id} close={() => setHygiene('')} onPruned={(removed, paths) => {
            if (removed) { setHygiene(''); treeRemoved('', paths); }
            else { refreshWorkspaces(); setListRefresh(v => v + 1); retryRepo(); }
          }}/>
      </Suspense>}
      {diffOpen && <Suspense fallback={null}>
        <GitDiffModal key={JSON.stringify([diffScope, patch.seq])}
          target={target} workspaceId={activeWorkspaceId} workspaceName={activeWorkspaceName} root={activeWorkspace?.path}
          primaryId={primaryId} openPrimary={openPrimary}
          thread={thread} request={patch} readCheckpoint={readCheckpointDiff} tree={tree} sessions={reviews.sessions}
          demo={demo} revision={live.detailVersion} isolating={isolate}
          onSecondLook={thread && !demo ? initialFocus => {
            setPatch(undefined);
            onOpenSecondLook?.({ nodeId: target.node, adapterId: target.adapter, threadId: thread, initialFocus });
          } : undefined}
          disabled={gitDisabled} busy={!!busy} run={runGit} close={() => setPatch(undefined)}
          fill={!blocked && !demo && !isolate ? fillPrompt : undefined}
          send={ready && !demo && !isolate && !restart && (thread || (!draft && !attachments.length)) ? sendPrompt : undefined}/>
      </Suspense>}
      {!diffOpen && splitDiff && <Suspense fallback={null}>
        <GitDiffModal key={'split:' + JSON.stringify([splitDiff.paneId, splitDiff.target.node, splitDiff.target.adapter, splitDiff.workspaceId, splitDiff.thread, splitDiff.request?.seq])}
          target={splitDiff.target} workspaceId={splitDiff.workspaceId} workspaceName={splitDiff.workspaceName} root={splitDiff.root}
          primaryId={splitRepo?.primaryId} thread={splitDiff.thread} request={splitDiff.request} readCheckpoint={readCheckpointDiff}
          onSecondLook={splitDiff.thread && !demo ? initialFocus => {
            onCloseSplitDiff();
            onOpenSecondLook?.({ nodeId: splitDiff.target.node, adapterId: splitDiff.target.adapter, threadId: splitDiff.thread!, initialFocus });
          } : undefined}
          fill={reviewReady ? text => currentSplitActions()?.fill(text) ?? false : undefined}
          send={reviewReady && splitStatus.sendReady ? (text, delivered, report) => currentSplitActions()?.send(text, delivered, report) : undefined}
          openPrimary={reviewReady && splitStatus.openReady ? async (workspace, prompt) =>
            currentSplitActions()?.openPrimary(workspace, prompt, () => !!currentSplitActions()) ?? false : undefined}
          tree={splitRepo?.tree} sessions={reviews.sessions} demo={demo} revision={splitDiffLive?.detailVersion}
          disabled={splitDiffDisabled}
          busy={splitBusy}
          stillValid={() => {
            if (!mountedRef.current || !isSplitDiffCurrent(splitDiff) || isSplitPaneOffline(splitDiff.paneId) || isPaneSending(splitDiff.paneId)) return false;
            return !(splitDiff.thread && observedRunning(getState(), splitDiffKey));
          }}
          run={runSplitGit} close={onCloseSplitDiff}/>
      </Suspense>}
    </div>
    <dialog ref={projectDialog} class="project-dialog" aria-labelledby="new-project-title"
      onPointerDown={dialogs.backdropDown} onClick={event => {
        if (!dialogs.backdropClick(event) || busyForTarget() || !projectForm.current) return;
        const values = new FormData(projectForm.current);
        if (!values.get('name') && !values.get('parent') && !values.has('gitInit')) event.currentTarget.close();
      }}
      onCancel={event => { if (busyForTarget()) event.preventDefault(); }}
      onClose={() => { if (!busyForTarget()) projectIntent.current = undefined; }}>
      <form ref={projectForm} class="stack" onSubmit={event => {
        event.preventDefault();
        newProject(event.currentTarget);
      }}>
        <h2 id="new-project-title">{t('newProject')}</h2>
        <small>{node.name} · {label}</small>
        <label class="field"><span>{t('projectName')}</span><input name="name" autoFocus required disabled={Boolean(busy)}
          onInput={event => checkProjectName(event.currentTarget.value)} onBlur={event => checkProjectName(event.currentTarget.value)}/></label>
        <label class="field"><span>{t('parentWorkspace')}</span>
          <select name="parent" value={parent} onChange={e => setParent(e.currentTarget.value)} disabled={Boolean(busy)}>
            <option value="">{t('defaultParent')}</option>
            {workspaces.map(row => <option key={row.id} value={row.id} title={row.path}>{row.path ? `${row.name} — ${row.path}` : row.name}</option>)}
          </select>
          <small>{parentPath || t('cmdParentUnknown')}</small>
        </label>
        <label class="row toggle-label"><input type="checkbox" name="gitInit" disabled={Boolean(busy)}/>{t('initGit')}</label>
        {projectError && <Notice error>{projectError}</Notice>}
        <div class="row wrap">
          <button type="button" disabled={Boolean(busy)} title={wait} onClick={() => projectDialog.current?.close()}>{t('cancel')}</button>
          <button type="submit" class="primary" disabled={blocked} title={blockHint}>{busy === 'project' ? t('creating') : t('createProject')}</button>
        </div>
      </form>
    </dialog>
    {globalSearch && <Suspense fallback={null}><GlobalSearchModal trigger={searchTrigger.current} close={() => setGlobalSearch(false)}/></Suspense>}
    {canOpenTerminal && terminalScope === terminalTarget && <Suspense fallback={null}>
      <TerminalDrawer key={terminalTarget} node={node.id} workspace={terminalWorkspaceId}
        close={() => setTerminalScope('')} onNotice={onNotice}/>
    </Suspense>}
    {canOpenMade && madeScope === scope && <Suspense fallback={null}>
      <MadeArtifactsDrawer key={scope} target={target} thread={thread} close={() => setMadeScope('')}/>
    </Suspense>}
    {exportOpen && <dialogs.Modal title={t('exportThread')} close={() => setExportOpen(false)}>
      <div class="stack">
        <label class="row toggle-label"><input type="checkbox" checked={redact}
          onChange={e => setRedact(e.currentTarget.checked)}/>{t('exportRedact')}</label>
        <div class="row wrap">
          <button class="war-mini-btn file-button" type="button" disabled={blocked} title={blockHint} onClick={() => exportChat('markdown')}>{t('exportMarkdown')}</button>
          <button class="war-mini-btn file-button" type="button" disabled={blocked} title={blockHint} onClick={() => exportChat('html')}>{t('exportReplay')}</button>
        </div>
      </div>
    </dialogs.Modal>}
    {artifact.modal}
  </>;
}

export default function CommanderView() {
  const nodes = useStore(state => state.nodes);
  const canManage = useStore(state => state.mesh?.local_setup === true && !state.demo);
  const selection = useStore(state => state.selection);
  const demo = useStore(state => state.demo);
  const [restoreMissing, setRestoreMissing] = useState(false);
  useLayoutEffect(() => setRestoreMissing(false), [demo]);
  const selectionPicked = useStore(state => state.selectionPicked);
  const saved = !selectionPicked && nodes.length ? readSavedSelection(demo) : undefined;
  useLayoutEffect(() => {
    if (saved) {
      if (nodes.some(row => row.id === saved.node && row.adapters.some(a => a.id === saved.adapter))) {
        selectCommander(saved);
      } else {
        saveSelection(demo, undefined);
        setRestoreMissing(true);
      }
    } else if (selectionPicked && selection.node && selection.adapter) saveSelection(demo, selection);
  }, [demo, saved, selection, selectionPicked]);
  const mru = useStore(state => state.fleetSeats?.mru);
  const epoch = useStore(state => state.epoch);
  const mobile = useMedia('(max-width:890px)');
  const wide2 = useMedia('(min-width:1280px)');
  const wide3 = useMedia('(min-width:1720px)');
  const maxCols = maxSplitColumns(wide3 ? 1720 : wide2 ? 1280 : mobile ? 890 : 1024);
  const reviews = useMemo<ReviewStore>(() => ({ sessions: new Map() }), [epoch]);
  const [pairOpen, setPairOpen] = useState(false);
  const [colabOpen, setColabOpen] = useState(false);
  const [agentNode, setAgentNode] = useState('');
  const [pairNotice, setPairNotice] = useState('');
  const [primaryPaneId, setPrimaryPaneId] = useState('primary');
  const [promotedState, setPromotedState] = useState<PromotedState>();
  const [extraPanes, setExtraPanes] = useState<ExtraPane[]>([]);
  const [focusedPaneId, setFocusedPaneId] = useState('primary');
  const [indexCollapsed, setIndexCollapsed] = useState(false);
  const [primaryRace, setPrimaryRace] = useState<{ key: string; meta: RaceMeta }>();
  const [handoffSource, setHandoffSource] = useState<HandoffSource>();
  const [secondLookSource, setSecondLookSource] = useState<SecondLookSource>();
  const [fanoutContext, setFanoutContext] = useState<{ workspaceId: string; workspaceName?: string }>();
  const [splitDiff, setSplitDiff] = useState<SplitDiffRequest>();
  const [workspaceTick, setWorkspaceTick] = useState(0);
  const [sendingPanes, setSendingPanes] = useState<string[]>([]);
  const [paneStatus, setPaneStatus] = useState<Record<string, PaneStatus>>({});
  const primaryPaneIdRef = useRef(primaryPaneId);
  primaryPaneIdRef.current = primaryPaneId;
  const clearPrimaryRetryRef = useRef<(paneId: string, expected: PaneIdentity) => void>();
  const promoteSeqRef = useRef(0);
  const paneLocalRef = useRef<Map<string, PaneLocalState>>(new Map());
  const sendingPanesRef = useRef<Set<string>>(new Set());
  const paneStatusRef = useRef<Record<string, PaneStatus>>({});
  const maxColsRef = useRef<1 | 2 | 3>(maxCols);
  maxColsRef.current = maxCols;
  const epochRef = useRef(epoch);
  epochRef.current = epoch;
  const splitDiffRef = useRef(splitDiff);
  splitDiffRef.current = splitDiff;
  const viewMountedRef = useRef(true);
  useEffect(() => {
    viewMountedRef.current = true;
    return () => {
      viewMountedRef.current = false;
      splitDiffRef.current = undefined;
    };
  }, []);
  const node = nodes.find(row => row.id === selection.node);
  const adapter = selection.adapter;
  const target = useMemo(() => adapter ? { node: selection.node, adapter } : undefined, [selection.node, adapter]);
  const agent = node?.adapters.find(entry => entry.id === adapter);
  const rawRoster = nodes.filter(row => row.adapters.length &&
    (hasAvailableAgents(row) || row.id === selection.node || extraPanes.some(p => p.nodeId === row.id)));
  const roster = rawRoster.length >= 3 && mru?.length
    ? [...rawRoster].sort((a, b) => {
        const ia = mru.indexOf(a.id), ib = mru.indexOf(b.id);
        return (ia < 0 ? 999 : ia) - (ib < 0 ? 999 : ib);
      })
    : rawRoster;
  const computeOnly = nodes.filter(row => !row.adapters.length && (row.capabilities?.compute || Boolean(row.compute) || isEphemeralNode(row)));

  useEffect(() => {
    setPrimaryPaneId('primary');
    primaryPaneIdRef.current = 'primary';
    setPromotedState(undefined);
    setExtraPanes([]);
    setFocusedPaneId('primary');
    setPrimaryRace(undefined);
    setHandoffSource(undefined); setSecondLookSource(undefined);
    setFanoutContext(undefined);
    splitDiffRef.current = undefined;
    setSplitDiff(undefined);
    paneLocalRef.current.clear();
    sendingPanesRef.current.clear();
    setSendingPanes([]);
    paneStatusRef.current = {};
    setPaneStatus({});
  }, [epoch]);

  useEffect(() => {
    if (mobile) setIndexCollapsed(false);
  }, [mobile]);

  useEffect(() => {
    setExtraPanes(prev => {
      const next = clampExtraPanes(prev, maxCols);
      if (next.length === prev.length) return prev;
      return next;
    });
  }, [maxCols]);

  const visibleExtras = useMemo(() => clampExtraPanes(extraPanes, maxCols), [extraPanes, maxCols]);
  const visibleExtrasRef = useRef(visibleExtras);
  visibleExtrasRef.current = visibleExtras;

  useEffect(() => {
    if (focusedPaneId !== 'primary' && !visibleExtras.some(p => p.paneId === focusedPaneId)) {
      setFocusedPaneId('primary');
    }
    const keep = new Set([primaryPaneId, ...visibleExtras.map(p => p.paneId)]);
    for (const id of paneLocalRef.current.keys()) {
      if (!keep.has(id)) paneLocalRef.current.delete(id);
    }
    let sendingChanged = false;
    for (const id of [...sendingPanesRef.current]) {
      if (!keep.has(id)) { sendingPanesRef.current.delete(id); sendingChanged = true; }
    }
    if (sendingChanged) setSendingPanes([...sendingPanesRef.current]);
    const statusKeys = Object.keys(paneStatusRef.current);
    if (statusKeys.some(id => !keep.has(id))) {
      const nextStatus: Record<string, PaneStatus> = {};
      for (const id of statusKeys) if (keep.has(id)) nextStatus[id] = paneStatusRef.current[id];
      paneStatusRef.current = nextStatus;
      setPaneStatus(nextStatus);
    }
  }, [focusedPaneId, visibleExtras, primaryPaneId]);

  const isSplitDiffCurrent = useCallback((req: SplitDiffRequest) => {
    // Each open creates a new request, even when reopening the exact same pane and diff.
    if (!viewMountedRef.current || splitDiffRef.current !== req) return false;
    const state = getState();
    if (state.demo || state.switching || state.epoch !== epochRef.current) return false;
    const status = matchingSplitStatus(paneStatusRef.current[req.paneId], req);
    if (!status) return false;
    const curExtras = clampExtraPanes(visibleExtrasRef.current, maxColsRef.current);
    if (!state.nodes.some(r => r.id === req.target.node && r.online !== false &&
      r.adapters.some(a => a.id === req.target.adapter && a.online !== false))) return false;
    return isSplitDiffValid(
      { paneId: req.paneId, epoch: req.epoch, nodeId: req.target.node, adapterId: req.target.adapter, threadId: req.thread, workspaceId: req.workspaceId },
      curExtras,
      epochRef.current,
      status.workspaceId,
    );
  }, []);

  const splitDiffCurrent = splitDiff && isSplitDiffValid(
    { paneId: splitDiff.paneId, epoch: splitDiff.epoch, nodeId: splitDiff.target.node, adapterId: splitDiff.target.adapter, threadId: splitDiff.thread, workspaceId: splitDiff.workspaceId },
    visibleExtras,
    epoch,
    paneStatus[splitDiff.paneId]?.workspaceId,
  ) && roster.some(r => r.id === splitDiff.target.node && r.adapters.some(a => a.id === splitDiff.target.adapter))
    ? splitDiff
    : undefined;

  useEffect(() => {
    if (splitDiff && !splitDiffCurrent && splitDiffRef.current === splitDiff) {
      splitDiffRef.current = undefined;
      setSplitDiff(undefined);
    }
  }, [splitDiff, splitDiffCurrent]);

  // Track adapter-issued thread ID redirects on the primary race thread without losing raceMeta.
  const primaryRaceRedirect = useStore(state => {
    if (!primaryRace) return undefined;
    const [rNode, rAdapter, rThread] = JSON.parse(primaryRace.key) as [string, string, string];
    const resolved = canonicalThread(state, { node: rNode, adapter: rAdapter }, rThread);
    return resolved !== rThread ? threadKey({ node: rNode, adapter: rAdapter }, resolved) : undefined;
  });
  useEffect(() => {
    if (!primaryRaceRedirect) return;
    setPrimaryRace(prev => (prev && prev.key !== primaryRaceRedirect ? { ...prev, key: primaryRaceRedirect } : prev));
  }, [primaryRaceRedirect]);

  const primaryKey = target ? threadKey(target, selection.thread) : '';
  const effectivePrimaryRaceKey = primaryRaceRedirect ?? primaryRace?.key;
  const primaryRaceMeta = primaryRace && primaryKey && effectivePrimaryRaceKey === primaryKey ? primaryRace.meta : undefined;

  const makeExtraPane = useCallback((existing: readonly SplitPaneState[]): SplitPaneState => {
    const used = new Set([
      JSON.stringify([selection.node, selection.adapter]),
      ...existing.map(p => JSON.stringify([p.nodeId, p.adapterId])),
    ]);
    let picked: { nodeId: string; adapterId: string } | undefined;
    for (const row of roster) {
      if (row.online === false) continue;
      for (const entry of row.adapters) {
        if (entry.online === false) continue;
        if (!used.has(JSON.stringify([row.id, entry.id]))) {
          picked = { nodeId: row.id, adapterId: entry.id };
          break;
        }
      }
      if (picked) break;
    }
    return {
      paneId: 'pane-' + newId().slice(0, 12),
      nodeId: picked?.nodeId ?? selection.node,
      adapterId: picked?.adapterId ?? selection.adapter,
      threadId: '',
      workspaceId: '',
    };
  }, [roster, selection.node, selection.adapter]);

  const handleToggleSplit = useCallback(() => {
    if (maxCols < 2) return;
    setExtraPanes(prev => {
      if (prev.length > 0) {
        setFocusedPaneId('primary');
        splitDiffRef.current = undefined;
        setSplitDiff(undefined);
        return [];
      }
      const next = makeExtraPane(prev);
      setFocusedPaneId(next.paneId);
      return [next];
    });
  }, [maxCols, makeExtraPane]);

  const handleAddPane = useCallback(() => {
    setExtraPanes(prev => {
      if (prev.length + 1 >= maxCols) return prev;
      const next = makeExtraPane(prev);
      setFocusedPaneId(next.paneId);
      return [...prev, next];
    });
  }, [maxCols, makeExtraPane]);

  const paneScope = (p: SplitPaneState) => JSON.stringify([p.paneId, p.nodeId, p.adapterId, p.threadId, p.threadId ? '' : p.workspaceId]);
  const handleUpdatePane = useCallback((paneId: string, patch: Partial<SplitPaneState>, expected?: PaneIdentity) => {
    if (paneId === primaryPaneIdRef.current) {
      if (!expected) return;
      const state = getState();
      if (state.epoch !== epochRef.current) return;
      const sel = state.selection;
      if (sel.node !== expected.nodeId || sel.adapter !== expected.adapterId || sel.thread !== expected.threadId) return;
      if (patch.threadId !== undefined && patch.threadId !== sel.thread) {
        selectCommander({ ...sel, thread: patch.threadId, workspace: '' });
      } else if (patch.threadId === sel.thread) {
        const nextScope = JSON.stringify([paneId, sel.node, sel.adapter, sel.thread, sel.workspace]);
        paneLocalRef.current.delete(paneId);
        setPromotedState({ paneId, scope: nextScope, draft: '', seq: ++promoteSeqRef.current });
      }
      return;
    }
    setExtraPanes(prev => {
      let changed = false;
      const next = prev.map(row => {
        if (row.paneId !== paneId) return row;
        if (expected && (row.nodeId !== expected.nodeId || row.adapterId !== expected.adapterId || row.threadId !== expected.threadId)) {
          return row;
        }
        changed = true;
        const updated = { ...row, ...patch };
        if (!expected && !sendingPanesRef.current.has(paneId) && paneScope(updated) !== paneScope(row)) {
          paneLocalRef.current.delete(paneId);
          return { ...updated, revision: (row.revision ?? 0) + 1 };
        }
        return updated;
      });
      return changed ? next : prev;
    });
  }, []);

  const handleClosePane = useCallback((paneId: string) => {
    paneLocalRef.current.delete(paneId);
    setExtraPanes(prev => prev.filter(row => row.paneId !== paneId));
    setFocusedPaneId(cur => (cur === paneId ? 'primary' : cur));
    if (splitDiffRef.current?.paneId === paneId) splitDiffRef.current = undefined;
    setSplitDiff(cur => (cur?.paneId === paneId ? undefined : cur));
  }, []);

  const handleClosePrimary = useCallback(() => {
    const currentExtras = clampExtraPanes(visibleExtrasRef.current, maxColsRef.current);
    if (!currentExtras.length) return;
    const latestState = getState();
    const curSel = latestState.selection;
    if (curSel.node && curSel.adapter && getCommanderBusy(latestState, { node: curSel.node, adapter: curSel.adapter })) {
      setPairNotice(t('splitPaneBusy'));
      return;
    }
    const currentRoster = latestState.nodes.filter(hasAvailableAgents);
    const pickIndex = currentExtras.findIndex(p =>
      currentRoster.some(r => r.id === p.nodeId && r.adapters.some(a => a.id === p.adapterId)));
    if (pickIndex < 0) {
      setPairNotice(t('splitTargetUnavailable'));
      return;
    }
    const first = currentExtras[pickIndex];
    if (sendingPanesRef.current.has(first.paneId)
      || getCommanderBusy(latestState, { node: first.nodeId, adapter: first.adapterId })) {
      setPairNotice(t('splitPaneBusy'));
      return;
    }
    const rest = currentExtras.filter((_, i) => i !== pickIndex);
    const nextThread = canonicalThread(latestState, { node: first.nodeId, adapter: first.adapterId }, first.threadId);
    const nextTargetKey = JSON.stringify([first.nodeId, first.adapterId]);
    const promoted = paneLocalRef.current.get(first.paneId);
    const promotedCreated = promoted?.created?.targetKey === nextTargetKey ? promoted.created : undefined;
    const promotedTreeTask = promoted?.treeTask?.targetKey === nextTargetKey ? promoted.treeTask : undefined;
    const nextWorkspace = nextThread ? ''
      : (first.workspaceId || (promoted?.retry && !promotedCreated ? (promoted.retry.workspaceId ?? '') : ''));
    const nextScope = JSON.stringify([first.paneId, first.nodeId, first.adapterId, nextThread, nextWorkspace]);
    const promotedDraft = promoted?.retry ? promoted.draft.trim() : (promoted?.draft ?? readDraft(latestState.demo, paneScope(first)));
    if (promotedDraft) saveDraft(latestState.demo, JSON.stringify(['primary', first.nodeId, first.adapterId, nextThread, nextWorkspace]), promotedDraft);
    paneLocalRef.current.delete(primaryPaneIdRef.current);
    primaryPaneIdRef.current = first.paneId;
    setPrimaryPaneId(first.paneId);
    setPromotedState({
      paneId: first.paneId,
      scope: nextScope,
      draft: promotedDraft,
      retry: promoted?.retry,
      created: promotedCreated,
      treeTask: promotedTreeTask,
      seq: ++promoteSeqRef.current,
    });
    selectCommander({
      node: first.nodeId,
      adapter: first.adapterId,
      workspace: nextWorkspace,
      thread: nextThread,
    });
    const promotedRaceMeta = nextThread
      ? withRaceWorkspace(first, paneStatusRef.current[first.paneId]?.workspaceId)
      : undefined;
    setPrimaryRace(promotedRaceMeta
      ? { key: threadKey({ node: first.nodeId, adapter: first.adapterId }, nextThread), meta: promotedRaceMeta }
      : undefined);
    if (splitDiffRef.current?.paneId === first.paneId) splitDiffRef.current = undefined;
    setSplitDiff(cur => (cur?.paneId === first.paneId ? undefined : cur));
    setExtraPanes(rest);
    setFocusedPaneId('primary');
  }, []);

  const handleHandoffComplete = useCallback((result: {
    paneId: string; nodeId: string; adapterId: string; workspaceId: string; threadId: string; warnings: string[];
  }) => {
    setHandoffSource(undefined);
    setWorkspaceTick(n => n + 1);
    const latestState = getState();
    const destNodeRow = latestState.nodes.find(row => row.id === result.nodeId);
    const destNode = destNodeRow?.name ?? result.nodeId;
    const destAdapter = agentDisplay(
      result.adapterId,
      destNodeRow?.adapters.find(a => a.id === result.adapterId)?.display_name,
    );
    setPairNotice(result.warnings.length
      ? t('handoffDoneWarn', { node: destNode, label: destAdapter, count: result.warnings.length })
      : t('handoffDone', { node: destNode, label: destAdapter }));
    const threadId = canonicalThread(latestState, { node: result.nodeId, adapter: result.adapterId }, result.threadId);
    const currentVisible = clampExtraPanes(visibleExtrasRef.current, maxColsRef.current);
    if (result.paneId !== 'primary' && currentVisible.some(p => p.paneId === result.paneId)) {
      handleUpdatePane(result.paneId, {
        nodeId: result.nodeId,
        adapterId: result.adapterId,
        threadId,
        workspaceId: result.workspaceId,
        raceMeta: undefined,
      });
    } else {
      setPrimaryRace(undefined);
      selectCommander({ node: result.nodeId, adapter: result.adapterId, workspace: '', thread: threadId });
    }
  }, [handleUpdatePane]);

  const handleOpenSecondLook = useCallback((res: SecondLookResponse, mode: 'jump' | 'split') => {
    const threadId = canonicalThread(getState(), { node: res.review_node_id, adapter: res.review_adapter_id }, res.review_thread_id);
    if (mode !== 'split') {
      setSecondLookSource(undefined);
      setPrimaryRace(undefined);
      selectCommander({ node: res.review_node_id, adapter: res.review_adapter_id, workspace: '', thread: threadId });
      return;
    }
    setExtraPanes(prev => {
      if (prev.length + 1 >= maxColsRef.current) return prev;
      setSecondLookSource(undefined);
      const next: SplitPaneState = { paneId: 'pane-' + newId().slice(0, 12), nodeId: res.review_node_id, adapterId: res.review_adapter_id, threadId, workspaceId: '' };
      setFocusedPaneId(next.paneId);
      return [...prev, next];
    });
  }, []);

  const handleFanoutLaunched = useCallback((panes: SplitPaneState[]) => {
    if (!panes.length) return;
    const latestState = getState();
    const resolved = panes.map(pane => {
      const threadId = canonicalThread(latestState, { node: pane.nodeId, adapter: pane.adapterId }, pane.threadId);
      return threadId === pane.threadId ? pane : { ...pane, threadId };
    });
    const [first, ...rest] = resolved;
    paneLocalRef.current.clear();
    setPromotedState(undefined);
    setPrimaryPaneId(first.paneId);
    primaryPaneIdRef.current = first.paneId;
    splitDiffRef.current = undefined;
    setSplitDiff(undefined);
    setWorkspaceTick(n => n + 1);
    selectCommander({ node: first.nodeId, adapter: first.adapterId, workspace: '', thread: first.threadId });
    const firstRaceMeta = withRaceWorkspace(first);
    setPrimaryRace(firstRaceMeta
      ? { key: threadKey({ node: first.nodeId, adapter: first.adapterId }, first.threadId), meta: firstRaceMeta }
      : undefined);
    const clamped = clampExtraPanes(rest, maxColsRef.current);
    setExtraPanes(clamped);
    setFocusedPaneId('primary');
    if (rest.length > clamped.length) {
      setPairNotice(t('fanoutHiddenExtra', { total: resolved.length, shown: 1 + clamped.length }));
    }
  }, []);

  const handlePaneSending = useCallback((paneId: string, active: boolean) => {
    const set = sendingPanesRef.current;
    const had = set.has(paneId);
    if (active === had) return;
    if (active) set.add(paneId);
    else set.delete(paneId);
    setSendingPanes([...set]);
  }, []);
  const handlePaneLocal = useCallback((paneId: string, local: PaneLocalState) => {
    paneLocalRef.current.set(paneId, local);
    const pane = visibleExtrasRef.current.find(p => p.paneId === paneId);
    if (pane) saveDraft(demo, paneScope(pane), local.draft);
  }, [demo]);
  const handlePaneStatus = useCallback((paneId: string, status: PaneStatus) => {
    const prev = paneStatusRef.current[paneId];
    if (prev && prev.nodeId === status.nodeId && prev.adapterId === status.adapterId && prev.threadId === status.threadId &&
      prev.workspaceId === status.workspaceId && prev.offline === status.offline &&
      prev.tree === status.tree && prev.openingPrimary === status.openingPrimary &&
      prev.primaryId === status.primaryId && prev.reviewReady === status.reviewReady &&
      prev.sendReady === status.sendReady && prev.openReady === status.openReady) return;
    paneStatusRef.current = { ...paneStatusRef.current, [paneId]: status };
    setPaneStatus(paneStatusRef.current);
  }, []);
  const handleOpenSplitDiff = useCallback((req: SplitDiffRequest) => {
    const prev = paneStatusRef.current[req.paneId];
    if (!matchingSplitStatus(prev, req)) {
      paneStatusRef.current = { ...paneStatusRef.current, [req.paneId]: {
        nodeId: req.target.node, adapterId: req.target.adapter, threadId: req.thread,
        workspaceId: req.workspaceId, offline: prev?.offline ?? false,
      } };
      setPaneStatus(paneStatusRef.current);
    }
    splitDiffRef.current = req;
    setSplitDiff(req);
  }, []);
  const isPaneSending = useCallback((paneId: string) => sendingPanesRef.current.has(paneId), []);
  const isSplitPaneOffline = useCallback((paneId: string) => Boolean(paneStatusRef.current[paneId]?.offline), []);
  const getPaneLocal = useCallback((paneId: string) => {
    const local = paneLocalRef.current.get(paneId);
    if (local) return local;
    const pane = visibleExtrasRef.current.find(p => p.paneId === paneId);
    if (pane) return { draft: readDraft(demo, paneScope(pane)) };
  }, [demo]);
  const getPrimaryPaneId = useCallback(() => primaryPaneIdRef.current, []);
  const handleConsumePromoted = useCallback((seq: number) => {
    setPromotedState(cur => (cur?.seq === seq ? undefined : cur));
  }, []);
  const registerRetryClear = useCallback((fn: ((paneId: string, expected: PaneIdentity) => void) | undefined) => {
    clearPrimaryRetryRef.current = fn;
  }, []);
  const handleClearPaneRetry = useCallback((paneId: string, expected: PaneIdentity) => {
    const existing = paneLocalRef.current.get(paneId);
    if (existing?.retry) paneLocalRef.current.set(paneId, { ...existing, retry: undefined });
    setPromotedState(cur => (cur?.paneId === paneId && cur.retry ? { ...cur, retry: undefined } : cur));
    if (paneId === primaryPaneIdRef.current) clearPrimaryRetryRef.current?.(paneId, expected);
  }, []);

  const closeSplitDiff = useCallback(() => { splitDiffRef.current = undefined; setSplitDiff(undefined); }, []);
  const clearPrimaryRace = useCallback(() => setPrimaryRace(undefined), []);

  if (saved) return null;
  return <section class="page commander-page">
    {restoreMissing && <Notice>{t('cmdRestoreMissing')} <button onClick={() => setRestoreMissing(false)}>{t('dismiss')}</button></Notice>}
    {pairNotice && <Notice>{pairNotice}</Notice>}
    {node && target && agent ? <AgentPane key={epoch} target={target} selection={selection}
        epoch={epoch} reviews={reviews} offline={node.online === false} agent={agent} node={node} roster={roster} computeOnly={computeOnly}
        maxCols={maxCols} primaryPaneId={primaryPaneId} promotedState={promotedState} extraPanes={visibleExtras}
        focusedPaneId={focusedPaneId} indexCollapsed={indexCollapsed}
        primaryRaceMeta={primaryRaceMeta} splitDiff={splitDiffCurrent} workspaceTick={workspaceTick}
        sendingPanes={sendingPanes} paneStatus={paneStatus} isPaneSending={isPaneSending}
        isSplitPaneOffline={isSplitPaneOffline} isSplitDiffCurrent={isSplitDiffCurrent} getPaneLocal={getPaneLocal}
        getPrimaryPaneId={getPrimaryPaneId}
        onToggleIndex={() => setIndexCollapsed(v => !v)} onToggleSplit={handleToggleSplit} onAddPane={handleAddPane}
        onClosePrimary={handleClosePrimary} onFocusPane={setFocusedPaneId} onUpdatePane={handleUpdatePane}
        onClosePane={handleClosePane} onPaneSending={handlePaneSending} onPaneLocal={handlePaneLocal} onPaneStatus={handlePaneStatus}
        onClearPaneRetry={handleClearPaneRetry} onConsumePromoted={handleConsumePromoted} registerRetryClear={registerRetryClear}
        onOpenHandoff={setHandoffSource} onOpenSecondLook={setSecondLookSource} onOpenFanout={setFanoutContext}
        onOpenSplitDiff={handleOpenSplitDiff} onCloseSplitDiff={closeSplitDiff} onClearPrimaryRace={clearPrimaryRace}
        onNotice={setPairNotice} onAddNode={() => setPairOpen(true)} onManage={() => setAgentNode(visibleExtras.find(p => p.paneId === focusedPaneId)?.nodeId ?? node.id)}/>
      : <div class="empty panel">{canManage && <>
        <button type="button" onClick={() => setAgentNode(nodes[0]?.id ?? 'local')}>{t('addAgent')}</button>
        {t('also')}<a href="#settings/agents">{t('setupLocal')}</a>{t('orOpen')} </>}
        <a href="#topology">{t('topologyPage')}</a> {t('pairOther')}</div>}
    {pairOpen && <PairModal close={() => setPairOpen(false)} onNotice={setPairNotice}
      onOpenColab={() => { setPairOpen(false); setColabOpen(true); }}/>}
    {colabOpen && <ColabModal close={() => setColabOpen(false)} onNotice={setPairNotice}/>}
    {canManage && agentNode && <Suspense fallback={null}><AgentManagerModal nodeId={agentNode} close={() => setAgentNode('')}/></Suspense>}
    {handoffSource && <Suspense fallback={null}><HandoffModal key={handoffSource.nodeId + ':' + handoffSource.adapterId + ':' + handoffSource.threadId}
      source={handoffSource} epoch={epoch} close={() => setHandoffSource(undefined)} onComplete={handleHandoffComplete}/></Suspense>}
    {secondLookSource && <Suspense fallback={null}><SecondLookModal key={secondLookSource.nodeId + ':' + secondLookSource.adapterId + ':' + secondLookSource.threadId}
      source={secondLookSource} epoch={epoch} canSplit={visibleExtras.length + 1 < maxCols} close={() => setSecondLookSource(undefined)} onOpenReview={handleOpenSecondLook}/></Suspense>}
    {fanoutContext && <Suspense fallback={null}><FanoutModal sourceNodeId={selection.node}
      sourceWorkspaceId={fanoutContext.workspaceId || selection.workspace}
      sourceWorkspaceName={fanoutContext.workspaceName}
      epoch={epoch} maxCols={maxCols} close={() => setFanoutContext(undefined)} onLaunched={handleFanoutLaunched}/></Suspense>}
  </section>;
}

function resolveRaceWorkspace(meta: RaceMeta, ...candidates: (string | undefined)[]): string {
  return [meta.workspaceId, ...candidates].find(id => Boolean(id && id !== meta.parentWorkspaceId)) ?? '';
}

function withRaceWorkspace(pane: SplitPaneState, resolved?: string): RaceMeta | undefined {
  if (!pane.raceMeta) return undefined;
  const ws = resolveRaceWorkspace(pane.raceMeta, resolved, pane.workspaceId);
  return ws && ws !== pane.raceMeta.workspaceId ? { ...pane.raceMeta, workspaceId: ws } : pane.raceMeta;
}

type RaceCompareTarget = {
  key: string; paneId: string; isPrimary: boolean; target: AgentTarget;
  title: string; workspaceId: string; canOpenFull: boolean; thread: string; raceMeta: RaceMeta;
};

type RaceDiffEntry =
  | { status: 'loading' }
  | { status: 'unresolved' }
  | { status: 'ok'; data: GitDiffResponse }
  | { status: 'error'; error: string };

function RaceDiffCompareDialog({ targets, epoch, close, onOpenFull }: {
  targets: RaceCompareTarget[];
  epoch: number;
  close: () => void;
  onOpenFull: (item: RaceCompareTarget) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [refreshTick, setRefreshTick] = useState(0);
  const [results, setResults] = useState<{ scope: string; entries: Record<string, RaceDiffEntry> }>();
  const targetsKey = JSON.stringify(targets.map(item => [item.key, item.target.node, item.target.adapter, item.workspaceId, item.raceMeta.branch]));

  useEffect(() => {
    const dialog = ref.current;
    const trigger = typeof document !== 'undefined' ? document.activeElement : null;
    dialog?.showModal?.();
    return () => {
      dialog?.close?.();
      if (typeof HTMLElement !== 'undefined' && trigger instanceof HTMLElement && trigger.isConnected) trigger.focus();
    };
  }, []);

  useEffect(() => {
    const abort = new AbortController();
    let active = true;
    const entries: Record<string, RaceDiffEntry> = Object.fromEntries(
      targets.map(item => [item.key, item.workspaceId ? { status: 'loading' } : { status: 'unresolved' }]),
    );
    setResults({ scope: targetsKey, entries });
    async function load(item: RaceCompareTarget) {
      let entry: RaceDiffEntry;
      try {
        const data = await readGitDiff(item.target, {
          workspace_id: item.workspaceId, scope: 'all', include_untracked: true,
        }, abort.signal);
        entry = { status: 'ok', data };
      } catch (err) {
        entry = { status: 'error', error: errorText(err) };
      }
      if (active && !abort.signal.aborted && getState().epoch === epoch) {
        setResults(prev => ({ scope: targetsKey, entries: { ...prev?.entries, [item.key]: entry } }));
      }
    }
    for (const item of targets) if (item.workspaceId) void load(item);
    return () => { active = false; abort.abort(); };
  }, [targetsKey, epoch, refreshTick]);

  return <dialog ref={ref} onPointerDown={dialogs.backdropDown} onClick={e => { if (dialogs.backdropClick(e)) close(); }}
    aria-label={t('raceCompareTitle')} onCancel={e => { e.preventDefault(); close(); }}
    style={{ maxWidth: 'min(96vw, 1520px)', width: '100%', height: 'min(88dvh, 920px)', display: 'flex', flexDirection: 'column', gap: '12px', overflow: 'hidden' }}>
    <div class="row wrap spread">
      <h2>{t('raceCompareTitle')}</h2>
      <div class="row">
        <button type="button" onClick={() => setRefreshTick(n => n + 1)}>{t('raceCompareRefresh')}</button>
        <button type="button" onClick={close}>{t('close')}</button>
      </div>
    </div>
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 340px), 1fr))', gap: '10px', flex: '1 1 auto', minHeight: 0, overflow: 'auto' }}>
      {targets.map(item => {
        const entry = results?.scope === targetsKey ? results.entries[item.key] : undefined;
        return <section key={item.key} data-race-compare-key={item.key}
          data-unresolved={!item.workspaceId ? 'true' : undefined}
          style={{ border: '1px solid var(--hair)', background: 'var(--panel)', display: 'flex', flexDirection: 'column', minWidth: 0, minHeight: 0 }}>
          <div class="cmd-race-bar">
            <strong>{item.title}</strong>
            <code title={item.raceMeta.branch}>{item.raceMeta.branch}</code>
            <button type="button" class="war-mini-btn" disabled={!item.canOpenFull} title={item.canOpenFull ? undefined : t('raceCompareWorkspacePending')} onClick={() => onOpenFull(item)}>{t('raceCompareOpenFull')}</button>
          </div>
          <div style={{ overflow: 'auto', padding: '10px', flex: '1 1 auto' }}>
            {!item.workspaceId && <p class="muted" role="status">{t('raceCompareWorkspacePending')}</p>}
            {item.workspaceId && (!entry || entry.status === 'loading') && <p class="muted">{t('reading')}</p>}
            {entry?.status === 'error' && <Notice error>{entry.error}</Notice>}
            {entry?.status === 'ok' && <>
              <div class="row wrap">
                <span class="badge">{t('raceCompareFiles', { count: entry.data.files.length })}</span>
                <span class="badge">{`+${entry.data.additions}`}</span>
                <span class="badge">{`-${entry.data.deletions}`}</span>
                {entry.data.truncated && <span class="badge">{t('shortPatch')}</span>}
                {entry.data.redacted && <span class="badge">{t('hiddenPatch')}</span>}
                {entry.data.binary && <span class="badge">{t('binaryPatch')}</span>}
              </div>
              {!entry.data.files.length && !entry.data.diff ? <p class="muted">{t('emptyPatch')}</p>
                : entry.data.files.map(file => <div key={file.path}>
                  <div class="row wrap spread">
                    <code>{file.path}</code>
                    <span>{`+${file.additions} -${file.deletions}`}</span>
                  </div>
                  <pre>{file.redacted ? t('hiddenPatch') : file.binary ? t('binaryPatch') : file.diff}</pre>
                </div>)}
            </>}
          </div>
        </section>;
      })}
    </div>
  </dialog>;
}
